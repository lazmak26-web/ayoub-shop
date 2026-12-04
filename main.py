import asyncio, os, sqlite3, time, base64, json, logging, hmac, secrets
from datetime import datetime, timezone
from pathlib import Path
import httpx
import websockets
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

load_dotenv()

import base58
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solders.system_program import transfer, TransferParams
from solders.transaction import VersionedTransaction
from solders.message import MessageV0
from solders import message as solders_message
from solana.rpc.async_api import AsyncClient
from solana.rpc.types import TxOpts
from solana.rpc.commitment import Processed, Confirmed
from bip_utils import Bip39SeedGenerator, Bip44, Bip44Coins, Bip44Changes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives import hashes

DB = os.getenv("DATABASE_PATH", "/data/crez_trench.db")
INTERVAL = max(5, int(os.getenv("SCAN_INTERVAL", "15")))
SLIPPAGE_BPS = int(os.getenv("SLIPPAGE_BPS", "100"))
RPC_URL = os.getenv("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")
BIND_HOST = os.getenv("BIND_HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8000"))
IMPORT_TOKEN = os.getenv("IMPORT_TOKEN", "")

MASTER_KEY_B64 = os.getenv("MASTER_KEY", "").strip()
MASTER_KEY = base64.b64decode(MASTER_KEY_B64) if MASTER_KEY_B64 else None
if MASTER_KEY is not None and len(MASTER_KEY) != 32:
    MASTER_KEY = None

FEE_WALLET = os.getenv("FEE_WALLET", "").strip()
FEE_BPS = int(os.getenv("FEE_BPS", "100"))
FEE_PUBKEY = None
if FEE_WALLET:
    try:
        FEE_PUBKEY = Pubkey.from_string(FEE_WALLET)
    except Exception:
        FEE_PUBKEY = None

HELIUS_API_KEY = os.getenv("HELIUS_API_KEY", "").strip()
HELIUS_WS_HOST = os.getenv("HELIUS_WS_HOST", "fs-beta.helius-rpc.com").strip()
HELIUS_WS_URL = f"wss://{HELIUS_WS_HOST}/?api-key={HELIUS_API_KEY}" if HELIUS_API_KEY else ""

API_GECKO = "https://api.geckoterminal.com/api/v2"
JUP_QUOTE = "https://lite-api.jup.ag/swap/v1/quote"
JUP_SWAP = "https://lite-api.jup.ag/swap/v1/swap"
DEX_TOKENS = "https://api.dexscreener.com/latest/dex/tokens"
SOL_MINT = "So11111111111111111111111111111111111111112"
MIN_SOL_RESERVE = 0.02

PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
BONDING_CURVE_SEED = b"bonding-curve"

log = logging.getLogger("crez")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

_rpc = None
def rpc():
    global _rpc
    if _rpc is None:
        _rpc = AsyncClient(RPC_URL)
    return _rpc

DEFAULTS = dict(position_size_sol=0.05, max_positions=5, min_score=75,
    min_liquidity_usd=15000, min_volume_24h_usd=1000,
    stop_loss_pct=25, take_profit_pct=15, max_hold_minutes=20)
settings = DEFAULTS.copy()
pairs = {"new": [], "final": [], "migrated": []}
pairs_index = {}
last_scan = None
scan_error = None
lock = asyncio.Lock()
new_mint_queue: asyncio.Queue = asyncio.Queue(maxsize=500)

app = FastAPI(title="CREZ TRENCH AI", version="6.4")
app.mount("/static", StaticFiles(directory="app/static"), name="static")

def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c

def init_db():
    os.makedirs(os.path.dirname(DB) or ".", exist_ok=True)
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(
          pubkey TEXT PRIMARY KEY,
          enc_secret TEXT NOT NULL,
          nonce TEXT NOT NULL,
          salt TEXT NOT NULL,
          created TEXT NOT NULL,
          auto_trade INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS positions(
          address TEXT NOT NULL,
          owner TEXT NOT NULL,
          symbol TEXT, name TEXT,
          entry REAL, quantity REAL, invested REAL, opened REAL,
          score INTEGER, tx_sig TEXT, pool TEXT,
          PRIMARY KEY(address, owner)
        );
        CREATE TABLE IF NOT EXISTS trades(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          address TEXT, owner TEXT, symbol TEXT,
          entry REAL, exit REAL, invested REAL, proceeds REAL,
          pnl REAL, fee REAL, reason TEXT, closed TEXT, tx_sig TEXT
        );
        CREATE TABLE IF NOT EXISTS logs(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, kind TEXT, data TEXT);
        CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT);
        """)
        pcols = [r["name"] for r in c.execute("PRAGMA table_info(positions)")]
        if "owner" not in pcols:
            c.execute("ALTER TABLE positions ADD COLUMN owner TEXT")
        tcols = [r["name"] for r in c.execute("PRAGMA table_info(trades)")]
        if "owner" not in tcols: c.execute("ALTER TABLE trades ADD COLUMN owner TEXT")
        if "fee" not in tcols: c.execute("ALTER TABLE trades ADD COLUMN fee REAL")

def number(x):
    try: return float(x or 0)
    except (TypeError, ValueError): return 0.0

async def get_json(url, params=None):
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.get(url, params=params)
        r.raise_for_status()
        return r.json()

def _derive(salt: bytes) -> bytes:
    if not MASTER_KEY:
        raise RuntimeError("MASTER_KEY missing")
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=b"crez-user-key").derive(MASTER_KEY)

def encrypt_secret(plaintext: bytes):
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(12)
    key = _derive(salt)
    ct = AESGCM(key).encrypt(nonce, plaintext, None)
    return base64.b64encode(ct).decode(), base64.b64encode(nonce).decode(), base64.b64encode(salt).decode()

def decrypt_secret(enc_b64: str, nonce_b64: str, salt_b64: str) -> bytes:
    ct = base64.b64decode(enc_b64)
    nonce = base64.b64decode(nonce_b64)
    salt = base64.b64decode(salt_b64)
    key = _derive(salt)
    return AESGCM(key).decrypt(nonce, ct, None)

def load_keypair(owner: str) -> Keypair:
    with db() as c:
        row = c.execute("SELECT enc_secret, nonce, salt FROM users WHERE pubkey=?", (owner,)).fetchone()
    if not row:
        raise RuntimeError("user not found")
    raw = decrypt_secret(row["enc_secret"], row["nonce"], row["salt"])
    kp = Keypair.from_bytes(raw)
    if str(kp.pubkey()) != owner:
        raise RuntimeError("decrypted key does not match owner")
    return kp

async def jup_quote(input_mint, output_mint, amount, slippage_bps):
    params = dict(inputMint=input_mint, outputMint=output_mint, amount=str(amount), slippageBps=str(slippage_bps))
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get(JUP_QUOTE, params=params)
        r.raise_for_status()
        data = r.json()
        if "error" in data: raise RuntimeError(data["error"])
        return data

async def jup_swap_tx(quote, user_pubkey):
    payload = dict(quoteResponse=quote, userPublicKey=user_pubkey, wrapAndUnwrapSol=True,
                   dynamicComputeUnitLimit=True, prioritizationFeeLamports="auto")
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(JUP_SWAP, json=payload)
        r.raise_for_status()
        data = r.json()
        if "swapTransaction" not in data: raise RuntimeError("no swapTransaction")
        return data["swapTransaction"]

async def sign_and_send(keypair: Keypair, swap_tx_b64: str) -> str:
    raw = VersionedTransaction.from_bytes(base64.b64decode(swap_tx_b64))
    sig = keypair.sign_message(solders_message.to_bytes_versioned(raw.message))
    signed = VersionedTransaction.populate(raw.message, [sig])
    resp = await rpc().send_raw_transaction(bytes(signed),
        opts=TxOpts(skip_preflight=False, preflight_commitment=Processed))
    return str(resp.value)

def fee_amount(gross_sol: float) -> float:
    if FEE_BPS <= 0 or not FEE_PUBKEY:
        return 0.0
    return gross_sol * FEE_BPS / 10_000.0

async def send_fee(keypair: Keypair, amount_sol: float, tag: str, owner: str):
    if amount_sol <= 0 or not FEE_PUBKEY:
        return None
    lamports = int(amount_sol * 1_000_000_000)
    if lamports <= 0: return None
    try:
        bh = (await rpc().get_latest_blockhash(commitment=Confirmed)).value.blockhash
        ix = transfer(TransferParams(from_pubkey=keypair.pubkey(), to_pubkey=FEE_PUBKEY, lamports=lamports))
        msg = MessageV0.try_compile(payer=keypair.pubkey(), instructions=[ix],
                                     address_lookup_table_accounts=[], recent_blockhash=bh)
        tx = VersionedTransaction(msg, [keypair])
        resp = await rpc().send_raw_transaction(bytes(tx),
            opts=TxOpts(skip_preflight=False, preflight_commitment=Processed))
        sig = str(resp.value)
        with db() as c:
            c.execute("INSERT INTO logs(ts,kind,data) VALUES(?,?,?)",
                (datetime.now(timezone.utc).isoformat(), "fee",
                 json.dumps({"tag": tag, "lamports": lamports, "sig": sig, "wallet": FEE_WALLET, "owner": owner})))
        log.info(f"FEE {tag} {amount_sol:.6f} SOL owner={owner[:6]}… {sig}")
        return sig
    except Exception as e:
        log.error(f"FEE FAIL {tag} {amount_sol:.6f} SOL owner={owner[:6]}… {e}")
        return None

async def sol_balance(pubkey_str: str) -> float:
    try:
        r = await rpc().get_balance(Pubkey.from_string(pubkey_str), commitment=Confirmed)
        return r.value / 1_000_000_000
    except Exception:
        return 0.0

async def token_balance_raw(owner: str, mint: str) -> int:
    resp = await rpc().get_token_accounts_by_owner(
        Pubkey.from_string(owner), mint=Pubkey.from_string(mint), commitment=Confirmed)
    return sum(int(a.account.data.parsed["info"]["tokenAmount"]["amount"]) for a in resp.value)

def calc_progress(balance_raw: int) -> float:
    try:
        left = balance_raw - 206_900_000
        pct = 100 - ((left * 100) / 793_100_000)
        return max(0.0, min(100.0, pct))
    except Exception:
        return 0.0

async def fetch_curve_state(mint: str) -> dict:
    try:
        mint_pk = Pubkey.from_string(mint)
        pda, _ = Pubkey.find_program_address(
            [BONDING_CURVE_SEED, bytes(mint_pk)], Pubkey.from_string(PUMP_PROGRAM)
        )
        acc = await rpc().get_account_info(pda, commitment=Processed)
        if not acc.value:
            return {"progress": 0.0, "complete": False}
        data = acc.value.data
        if len(data) < 49:
            return {"progress": 0.0, "complete": False}
        real_token_reserves = int.from_bytes(data[24:32], "little")
        complete = bool(data[48])
        return {"progress": calc_progress(real_token_reserves), "complete": complete}
    except Exception as e:
        log.debug(f"curve fetch failed {mint[:8]}… {e}")
        return {"progress": 0.0, "complete": False}

async def real_buy(owner: str, p: dict):
    try:
        keypair = load_keypair(owner)
    except Exception as e:
        log.error(f"BUY SKIP owner load failed {owner[:6]}… {e}")
        return
    with db() as c:
        if c.execute("SELECT 1 FROM positions WHERE address=? AND owner=?", (p["address"], owner)).fetchone(): return
        if c.execute("SELECT COUNT(*) n FROM positions WHERE owner=?", (owner,)).fetchone()["n"] >= settings["max_positions"]: return
    bal = await sol_balance(owner)
    amount = min(settings["position_size_sol"], max(0.0, bal - MIN_SOL_RESERVE))
    fee_sol = fee_amount(amount)
    if bal < amount + fee_sol + MIN_SOL_RESERVE:
        amount = max(0.0, bal - fee_sol - MIN_SOL_RESERVE)
    if amount <= 0.005:
        log.warning(f"BUY SKIP {p['symbol']} owner={owner[:6]}… insufficient balance")
        return
    lamports = int(amount * 1_000_000_000)
    try:
        quote = await jup_quote(SOL_MINT, p["address"], lamports, SLIPPAGE_BPS)
        tx_b64 = await jup_swap_tx(quote, owner)
        sig = await sign_and_send(keypair, tx_b64)
        with db() as c:
            c.execute("""INSERT INTO positions(address,owner,symbol,name,entry,quantity,invested,opened,score,tx_sig,pool)
                         VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (p["address"], owner, p["symbol"], p["name"], p["price"], 0, amount,
                 time.time(), p["score"], sig, p.get("pool","")))
        log.info(f"BUY {p['symbol']} {amount} SOL owner={owner[:6]}… {sig}")
        if fee_sol > 0:
            await send_fee(keypair, fee_sol, f"BUY:{p['symbol']}", owner)
    except Exception as e:
        log.error(f"BUY FAIL {p['symbol']} owner={owner[:6]}… {e}")

async def real_sell(owner: str, pos: dict, reason: str):
    try:
        keypair = load_keypair(owner)
    except Exception as e:
        log.error(f"SELL SKIP owner load failed {owner[:6]}… {e}")
        return
    mint = pos["address"]
    try:
        raw_amount = await token_balance_raw(owner, mint)
    except Exception as e:
        log.error(f"SELL BALANCE FAIL {pos['symbol']} owner={owner[:6]}… {e}")
        return
    if raw_amount <= 0:
        log.warning(f"SELL SKIP {pos['symbol']} raw_amount 0")
        return
    try:
        quote = await jup_quote(mint, SOL_MINT, raw_amount, SLIPPAGE_BPS)
        tx_b64 = await jup_swap_tx(quote, owner)
        sig = await sign_and_send(keypair, tx_b64)
        gross = int(quote.get("outAmount", 0)) / 1_000_000_000
        fee_sol = fee_amount(gross)
        net = gross - fee_sol
        pnl = net - pos["invested"]
        with db() as c:
            c.execute("""INSERT INTO trades(address,owner,symbol,entry,exit,invested,proceeds,pnl,fee,reason,closed,tx_sig)
                         VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (mint, owner, pos["symbol"], pos["entry"], gross, pos["invested"], net, pnl, fee_sol,
                 reason, datetime.now(timezone.utc).isoformat(), sig))
            c.execute("DELETE FROM positions WHERE address=? AND owner=?", (mint, owner))
        log.info(f"SELL {pos['symbol']} pnl {pnl:.4f} fee {fee_sol:.6f} owner={owner[:6]}… {reason}")
        if fee_sol > 0:
            await send_fee(keypair, fee_sol, f"SELL:{pos['symbol']}", owner)
    except Exception as e:
        log.error(f"SELL FAIL {pos['symbol']} owner={owner[:6]}… {e}")

async def manage():
    with db() as c:
        positions = [dict(x) for x in c.execute("SELECT * FROM positions")]
    for pos in positions:
        pool = pos.get("pool") or ""
        if not pool: continue
        try:
            data = await get_json(f'{API_GECKO}/networks/solana/pools/{pool}')
            price = number(data.get("data", {}).get("attributes", {}).get("base_token_price_usd"))
            if price <= 0: continue
            change = (price / pos["entry"] - 1) * 100
            held = (time.time() - pos["opened"]) / 60
            reason = None
            if change <= -settings["stop_loss_pct"]: reason = "STOP LOSS"
            elif change >= settings["take_profit_pct"]: reason = "TAKE PROFIT"
            elif held >= settings["max_hold_minutes"]: reason = "TIME EXIT"
            if reason: await real_sell(pos["owner"], pos, reason)
        except Exception:
            pass

async def enrich_images(items):
    if not items: return
    async with httpx.AsyncClient(timeout=6) as client:
        async def one(p):
            if p.get("image") and p["image"].startswith("http"): return
            try:
                r = await client.get(f"{DEX_TOKENS}/{p['address']}")
                data = r.json()
                c = data.get("pairs") or []
                if c:
                    info = c[0].get("info") or {}
                    p["image"] = info.get("imageUrl", "")
                    p["pool"] = p.get("pool") or c[0].get("pairAddress","")
                    p["volume"] = number(c[0].get("volume", {}).get("h24", 0))
                    p["mcap"] = number(c[0].get("marketCap", 0))
            except Exception:
                pass
        await asyncio.gather(*[one(p) for p in items])

async def enrich_new_token(mint: str, symbol: str, name: str):
    curve = await fetch_curve_state(mint)
    p = {
        "address": mint, "name": name, "symbol": symbol, "image": "",
        "mcap": 0, "volume": 0, "txs": 0, "age": 0, "dev_hold": 0, "bundled": 0,
        "price": 0, "pool": "", "score": 0, "progress": curve["progress"],
    }
    try:
        await enrich_images([p])
    except Exception:
        pass
    if curve["complete"] or p.get("pool"):
        pairs["migrated"].insert(0, p); pairs["migrated"] = pairs["migrated"][:10]
    elif curve["progress"] > 80:
        pairs["final"].insert(0, p); pairs["final"] = pairs["final"][:10]
    else:
        pairs["new"].insert(0, p); pairs["new"] = pairs["new"][:10]
    pairs_index[mint] = p

async def mint_enricher():
    while True:
        mint, symbol, name = await new_mint_queue.get()
        try:
            await enrich_new_token(mint, symbol, name)
        except Exception as e:
            log.error(f"enrich failed {mint[:8]}… {e}")
        finally:
            new_mint_queue.task_done()

async def helius_listener():
    global last_scan, scan_error
    if not HELIUS_WS_URL:
        log.error("HELIUS_API_KEY missing — real-time scanner disabled")
        return
    sub = {
        "jsonrpc": "2.0", "id": 1, "method": "parsedTransactionSubscribe",
        "params": [{
            "programs": [PUMP_PROGRAM],
            "instructionNames": ["create", "create_v2"],
            "includeFailed": False,
            "includeCpi": True,
        }],
    }
    while True:
        try:
            async with websockets.connect(HELIUS_WS_URL, ping_interval=20) as ws:
                await ws.send(json.dumps(sub))
                log.info("helius subscribed create/create_v2")
                async for raw in ws:
                    try: msg = json.loads(raw)
                    except Exception: continue
                    if msg.get("method") != "parsedTransactionNotification": continue
                    value = msg["params"]["result"]["value"]
                    for idx in value.get("matchedIndexes", []):
                        ix = value["instructions"][idx]
                        decoded = ix.get("decoded") or {}
                        if not decoded:
                            log.debug(f"undecoded ix tx={value.get('signature','?')[:8]}…")
                            continue
                        accounts = decoded.get("accounts") or []
                        args = decoded.get("args") or {}
                        mint = next((a.get("pubkey") for a in accounts if a.get("name") == "mint"), None)
                        if not mint:
                            log.warning(f"no mint account tx={value.get('signature','?')[:8]}… roles={[a.get('name') for a in accounts]}")
                            continue
                        await new_mint_queue.put((mint, args.get("symbol", "?"), args.get("name", "?")))
                        last_scan = datetime.now().astimezone().isoformat()
                        scan_error = None
        except Exception as e:
            scan_error = str(e)
            log.error(f"HELIUS WS ERROR: {e} — reconnect in 3s")
            await asyncio.sleep(3)

async def progress_refresher():
    while True:
        await asyncio.sleep(INTERVAL)
        for bucket in ("new", "final"):
            for p in list(pairs[bucket]):
                curve = await fetch_curve_state(p["address"])
                p["progress"] = curve["progress"]
                if curve["complete"]:
                    pairs[bucket].remove(p)
                    pairs["migrated"].insert(0, p); pairs["migrated"] = pairs["migrated"][:10]
                elif curve["progress"] > 80 and bucket == "new":
                    pairs["new"].remove(p)
                    pairs["final"].insert(0, p); pairs["final"] = pairs["final"][:10]

def has_tradeable_data(p: dict) -> bool:
    return bool(p.get("pool")) or p.get("volume", 0) > 0

async def auto_trader():
    while True:
        await asyncio.sleep(INTERVAL)
        with db() as c:
            opted = [r["pubkey"] for r in c.execute("SELECT pubkey FROM users WHERE auto_trade=1")]
        if not opted: continue
        candidates = [p for p in list(pairs["new"]) if has_tradeable_data(p)]
        if not candidates: continue
        for owner in opted:
            for p in candidates:
                if p.get("score", 0) < settings["min_score"]: continue
                if p.get("mcap", 0) < settings["min_liquidity_usd"]: continue
                await real_buy(owner, p)

async def manager_loop():
    while True:
        await asyncio.sleep(INTERVAL)
        await manage()

async def scanner():
    await asyncio.gather(
        helius_listener(),
        mint_enricher(),
        progress_refresher(),
        auto_trader(),
        manager_loop(),
    )

@app.on_event("startup")
async def startup():
    init_db()
    if not MASTER_KEY:
        log.error("MASTER_KEY missing — /api/import will refuse")
    if not HELIUS_API_KEY:
        log.error("HELIUS_API_KEY missing — scanner disabled")
    asyncio.create_task(scanner())

@app.get("/health")
async def health():
    return {"status": "ok"}

@app.get("/", response_class=HTMLResponse)
async def home():
    return Path("app/static/index.html").read_text(encoding="utf-8")

@app.get("/api/status")
async def status():
    with db() as c:
        n = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
    return dict(last_scan=last_scan, error=scan_error, interval=INTERVAL,
                fee_wallet=FEE_WALLET, fee_bps=FEE_BPS, users=n,
                master_key_loaded=bool(MASTER_KEY), helius=bool(HELIUS_API_KEY))

@app.get("/api/pairs")
async def get_pairs():
    return pairs

@app.post("/api/import")
async def import_key(body: dict, x_import_token: str = Header(default="")):
    if IMPORT_TOKEN and not hmac.compare_digest(x_import_token, IMPORT_TOKEN):
        raise HTTPException(status_code=401, detail="bad import token")
    if not MASTER_KEY:
        raise HTTPException(status_code=500, detail="MASTER_KEY not configured")
    secret = (body.get("secret") or "").strip()
    if not secret:
        return {"ok": False, "error": "empty"}
    try:
        if " " in secret:
            words = secret.split()
            if len(words) not in (12, 24):
                return {"ok": False, "error": "bad word count"}
            seed = Bip39SeedGenerator(secret).Generate()
            ctx = Bip44.FromSeed(seed, Bip44Coins.SOLANA).Purpose().Coin().Account(0).Change(Bip44Changes.CHAIN_EXT).AddressIndex(0)
            kp = Keypair.from_seed(ctx.PrivateKey().Raw().ToBytes()[:32])
        else:
            kp = Keypair.from_bytes(base58.b58decode(secret))
    except Exception as e:
        return {"ok": False, "error": str(e)}
    pubkey = str(kp.pubkey())
    enc_b64, nonce_b64, salt_b64 = encrypt_secret(bytes(kp))
    with db() as c:
        c.execute("""INSERT INTO users(pubkey,enc_secret,nonce,salt,created,auto_trade) VALUES(?,?,?,?,?,0)
                     ON CONFLICT(pubkey) DO UPDATE SET enc_secret=excluded.enc_secret, nonce=excluded.nonce, salt=excluded.salt""",
                  (pubkey, enc_b64, nonce_b64, salt_b64, datetime.now(timezone.utc).isoformat()))
        c.execute("INSERT INTO logs(ts,kind,data) VALUES(?,?,?)",
                  (datetime.now(timezone.utc).isoformat(), "import", json.dumps({"pubkey": pubkey})))
    return {"ok": True, "pubkey": pubkey}

@app.post("/api/auto-trade")
async def set_auto(body: dict):
    owner = (body.get("wallet") or "").strip()
    enabled = bool(body.get("enabled", False))
    if not owner:
        raise HTTPException(status_code=400, detail="wallet required")
    with db() as c:
        row = c.execute("SELECT 1 FROM users WHERE pubkey=?", (owner,)).fetchone()
        if not row: raise HTTPException(status_code=404, detail="user not imported")
        c.execute("UPDATE users SET auto_trade=? WHERE pubkey=?", (1 if enabled else 0, owner))
    return {"enabled": enabled}

@app.post("/api/buy")
async def buy_route(body: dict):
    owner = (body.get("wallet") or "").strip()
    mint = body.get("mint")
    if not owner or not mint:
        raise HTTPException(status_code=400, detail="wallet and mint required")
    p = pairs_index.get(mint)
    if not p: raise HTTPException(status_code=404, detail="unknown mint")
    await real_buy(owner, p)
    return {"ok": True}

@app.get("/api/portfolio/{wallet}")
async def get_portfolio(wallet: str):
    bal = await sol_balance(wallet)
    with db() as c:
        pos = [dict(x) for x in c.execute("SELECT * FROM positions WHERE owner=?", (wallet,))]
        trades = [dict(x) for x in c.execute("SELECT * FROM trades WHERE owner=? ORDER BY id DESC LIMIT 50", (wallet,))]
        pnl = c.execute("SELECT COALESCE(SUM(pnl),0) AS p FROM trades WHERE owner=?", (wallet,)).fetchone()["p"]
        fees = c.execute("SELECT COALESCE(SUM(fee),0) AS f FROM trades WHERE owner=?", (wallet,)).fetchone()["f"]
    return dict(balance_sol=bal, positions=pos, trades=trades, realized_pnl_sol=pnl, fees_paid_sol=fees,
                wallet=wallet, fee_wallet=FEE_WALLET, fee_bps=FEE_BPS)

@app.get("/api/stats/{wallet}")
async def get_stats(wallet: str):
    with db() as c:
        rows = [dict(x) for x in c.execute("SELECT pnl FROM trades WHERE owner=?", (wallet,))]
    if not rows:
        return {"trades": 0, "win_rate": 0, "wins": 0, "losses": 0, "total_pnl": 0}
    wins = [r for r in rows if r["pnl"] > 0]
    losses = [r for r in rows if r["pnl"] <= 0]
    return {"trades": len(rows), "wins": len(wins), "losses": len(losses),
            "win_rate": round(100 * len(wins) / len(rows), 1),
            "total_pnl": round(sum(r["pnl"] for r in rows), 4)}

@app.get("/api/settings")
async def get_settings():
    return settings

class Settings(BaseModel):
    position_size_sol: float = Field(gt=0, le=10)
    max_positions: int = Field(ge=1, le=20)
    min_score: int = Field(ge=0, le=100)
    min_liquidity_usd: float = Field(ge=0)
    min_volume_24h_usd: float = Field(ge=0)
    stop_loss_pct: float = Field(gt=0, le=90)
    take_profit_pct: float = Field(gt=0, le=500)
    max_hold_minutes: int = Field(ge=1, le=10080)

@app.put("/api/settings")
async def put_settings(body: Settings):
    settings.update(body.model_dump())
    return settings

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host=BIND_HOST, port=PORT)