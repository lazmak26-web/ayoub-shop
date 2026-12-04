import asyncio, os, sqlite3, time, base64, json, logging
from datetime import datetime, timezone
from pathlib import Path
import httpx
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

load_dotenv()

import base58
from solders.keypair import Keypair
from solders.transaction import VersionedTransaction
from solders import message as solders_message
from solana.rpc.async_api import AsyncClient
from solana.rpc.types import TxOpts
from solana.rpc.commitment import Processed, Confirmed
from bip_utils import Bip39SeedGenerator, Bip44, Bip44Coins, Bip44Changes

DB = os.getenv("DATABASE_PATH", "crez_trench.db")
INTERVAL = max(5, int(os.getenv("SCAN_INTERVAL", "15")))
SLIPPAGE_BPS = int(os.getenv("SLIPPAGE_BPS", "100"))
RPC_URL = os.getenv("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")
PRIVATE_KEY_B58 = os.getenv("SOLANA_PRIVATE_KEY", "")

API_GECKO = "https://api.geckoterminal.com/api/v2"
API_PUMP = "https://frontend-api.pump.fun/coins"
JUP_QUOTE = "https://quote-api.jup.ag/v6/quote"
JUP_SWAP = "https://quote-api.jup.ag/v6/swap"
DEX_TOKENS = "https://api.dexscreener.com/latest/dex/tokens"
SOL_MINT = "So11111111111111111111111111111111111111112"

log = logging.getLogger("crez")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

KEYPAIR = None
PUBKEY = "Not configured"
if PRIVATE_KEY_B58:
    try:
        KEYPAIR = Keypair.from_bytes(base58.b58decode(PRIVATE_KEY_B58))
        PUBKEY = str(KEYPAIR.pubkey())
    except Exception as e:
        log.error(f"invalid SOLANA_PRIVATE_KEY: {e}")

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
snapshots = {}
last_scan = None
scan_error = None
auto_trade = False
lock = asyncio.Lock()

app = FastAPI(title="CREZ TRENCH AI", version="5.0")
app.mount("/static", StaticFiles(directory="app/static"), name="static")

def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    return c

def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS positions(address TEXT PRIMARY KEY, symbol TEXT, name TEXT,
          entry REAL, quantity REAL, invested REAL, opened REAL, score INTEGER, tx_sig TEXT, pool TEXT);
        CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY AUTOINCREMENT, address TEXT,
          symbol TEXT, entry REAL, exit REAL, invested REAL, proceeds REAL, pnl REAL,
          reason TEXT, closed TEXT, tx_sig TEXT);
        CREATE TABLE IF NOT EXISTS logs(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, kind TEXT, data TEXT);
        """)
        cols = [r["name"] for r in c.execute("PRAGMA table_info(positions)")]
        if "pool" not in cols:
            c.execute("ALTER TABLE positions ADD COLUMN pool TEXT")

def number(x):
    try: return float(x or 0)
    except (TypeError, ValueError): return 0.0

async def get_json(url, params=None, headers=None):
    async with httpx.AsyncClient(timeout=15) as client:
        r = await client.get(url, params=params, headers=headers or {})
        r.raise_for_status()
        return r.json()

async def sol_balance():
    if not KEYPAIR: return 0.0
    resp = await rpc().get_balance(KEYPAIR.pubkey(), commitment=Confirmed)
    return resp.value / 1_000_000_000

async def portfolio():
    bal = await sol_balance()
    with db() as c:
        pos = [dict(x) for x in c.execute("SELECT * FROM positions")]
        trades = [dict(x) for x in c.execute("SELECT * FROM trades ORDER BY id DESC LIMIT 50")]
        pnl = c.execute("SELECT COALESCE(SUM(pnl),0) AS p FROM trades").fetchone()["p"]
    return dict(balance_sol=bal, positions=pos, trades=trades, realized_pnl_sol=pnl, wallet=PUBKEY)

def score_coin(p, snaps):
    s = 0
    if len(snaps) >= 2:
        first, last = snaps[0], snaps[-1]
        growth = (last["mcap"] - first["mcap"]) / max(1, first["mcap"])
        if growth >= 0.5: s += 25
        elif growth >= 0.2: s += 15
    if p["txs"] > 0 and p["volume"] / p["txs"] >= 50: s += 15
    elif p["txs"] > 0 and p["volume"] / p["txs"] >= 20: s += 8
    if p["mcap"] >= 15000: s += 10
    if p["dev_hold"] <= 8: s += 15
    if p["bundled"] <= 5: s += 10
    if p["age"] <= 10: s += 10
    if p["txs"] >= 50: s += 15
    return min(s, 100)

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

async def sign_and_send(swap_tx_b64):
    raw = VersionedTransaction.from_bytes(base64.b64decode(swap_tx_b64))
    sig = KEYPAIR.sign_message(solders_message.to_bytes_versioned(raw.message))
    signed = VersionedTransaction.populate(raw.message, [sig])
    resp = await rpc().send_raw_transaction(bytes(signed), opts=TxOpts(skip_preflight=False, preflight_commitment=Processed))
    return str(resp.value)

async def real_buy(p):
    if not KEYPAIR or p["price"] <= 0: return
    with db() as c:
        if c.execute("SELECT 1 FROM positions WHERE address=?", (p["address"],)).fetchone(): return
        if c.execute("SELECT COUNT(*) n FROM positions").fetchone()["n"] >= settings["max_positions"]: return
    bal = await sol_balance()
    amount_sol = min(settings["position_size_sol"], max(0.0, bal - 0.01))
    if amount_sol <= 0.005: return
    lamports = int(amount_sol * 1_000_000_000)
    try:
        quote = await jup_quote(SOL_MINT, p["address"], lamports, SLIPPAGE_BPS)
        tx_b64 = await jup_swap_tx(quote, PUBKEY)
        sig = await sign_and_send(tx_b64)
        with db() as c:
            c.execute("INSERT INTO positions(address,symbol,name,entry,quantity,invested,opened,score,tx_sig,pool) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (p["address"], p["symbol"], p["name"], p["price"], 0, amount_sol, time.time(), p["score"], sig, p.get("pool","")))
        log.info(f"BUY {p['symbol']} {amount_sol} SOL {sig}")
    except Exception as e:
        log.error(f"BUY FAIL {p['symbol']} {e}")

async def token_balance_ui(mint):
    try:
        if not KEYPAIR: return 0
        resp = await rpc().get_token_accounts_by_owner(KEYPAIR.pubkey(), mint=mint, commitment=Confirmed)
        return sum(int(acc.account.data.parsed["info"]["tokenAmount"]["amount"]) for acc in resp.value)
    except Exception: return 0

async def real_sell(pos, reason):
    if not KEYPAIR: return
    mint = pos["address"]
    try:
        raw_amount = await token_balance_ui(mint)
        if raw_amount <= 0: return
        quote = await jup_quote(mint, SOL_MINT, raw_amount, SLIPPAGE_BPS)
        tx_b64 = await jup_swap_tx(quote, PUBKEY)
        sig = await sign_and_send(tx_b64)
        proceeds = int(quote.get("outAmount", 0)) / 1_000_000_000
        pnl = proceeds - pos["invested"]
        with db() as c:
            c.execute("INSERT INTO trades(address,symbol,entry,exit,invested,proceeds,pnl,reason,closed,tx_sig) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (mint, pos["symbol"], pos["entry"], pos["entry"], pos["invested"], proceeds, pnl, reason,
                 datetime.now(timezone.utc).isoformat(), sig))
            c.execute("DELETE FROM positions WHERE address=?", (mint,))
        log.info(f"SELL {pos['symbol']} pnl {pnl:.4f} {reason}")
    except Exception as e:
        log.error(f"SELL FAIL {pos['symbol']} {e}")

async def enrich_images(items):
    async with httpx.AsyncClient(timeout=10) as client:
        for p in items:
            if p.get("image") and p["image"].startswith("http"): continue
            try:
                r = await client.get(f"{DEX_TOKENS}/{p['address']}")
                data = r.json()
                candidates = data.get("pairs") or []
                if candidates:
                    info = candidates[0].get("info") or {}
                    p["image"] = info.get("imageUrl", "")
                    p["pool"] = p.get("pool") or candidates[0].get("pairAddress","")
            except Exception:
                pass

async def manage():
    with db() as c: positions = [dict(x) for x in c.execute("SELECT * FROM positions")]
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
            if reason: await real_sell(pos, reason)
        except Exception:
            pass

async def scan():
    global pairs, pairs_index, last_scan, scan_error, snapshots
    try:
        pump_data = await get_json(f"{API_PUMP}/advanced?sort=created_timestamp&order=DESC&limit=50")
        new_list, final_list, migrated_list = [], [], []
        now = time.time()

        for item in pump_data:
            mcap = number(item.get("usd_market_cap"))
            if mcap < 5000: continue
            mint = item.get("mint")
            p = {
                "address": mint,
                "name": item.get("name"),
                "symbol": item.get("symbol"),
                "image": item.get("image_uri"),
                "mcap": mcap,
                "volume": number(item.get("volume_24h")),
                "txs": int(item.get("tx_count", 0)),
                "age": (now - (item.get("created_timestamp", now*1000) / 1000)) / 60,
                "dev_hold": number(item.get("creator_holding_percentage", 0)),
                "bundled": number(item.get("bundled_percentage", 0)),
                "url": f"https://pump.fun/coin/{mint}",
                "price": number(item.get("usd_price")) or (mcap / max(1, number(item.get("total_supply", 1)))),
                "pool": item.get("raydium_pool") or item.get("pool_address") or "",
            }
            snapshots.setdefault(mint, []).append({"t": now, "mcap": p["mcap"], "volume": p["volume"], "txs": p["txs"]})
            snapshots[mint] = [s for s in snapshots[mint] if now - s["t"] <= 300][-10:]
            p["score"] = score_coin(p, snapshots[mint])

            if item.get("raydium_pool") or item.get("complete"):
                migrated_list.append(p)
            elif item.get("bonding_curve_progress", 0) > 80:
                p["progress"] = item.get("bonding_curve_progress")
                final_list.append(p)
            else:
                new_list.append(p)

        pairs = {
            "new": new_list[:10],
            "final": final_list[:10],
            "migrated": sorted(migrated_list, key=lambda x: x["mcap"], reverse=True)[:10]
        }
        pairs_index = {p["address"]: p for k in pairs for p in pairs[k]}

        await enrich_images(pairs["new"])
        await enrich_images(pairs["final"])
        await enrich_images(pairs["migrated"])

        last_scan = datetime.now().astimezone().isoformat()
        scan_error = None

        if auto_trade and KEYPAIR:
            for p in pairs["new"]:
                if p["mcap"] >= settings["min_liquidity_usd"] and p["score"] >= settings["min_score"]:
                    await real_buy(p)

        await manage()
    except Exception as e:
        scan_error = str(e)
        log.error(f"SCAN ERROR: {e}")

async def scanner():
    while True:
        async with lock:
            await scan()
        await asyncio.sleep(INTERVAL)

@app.on_event("startup")
async def startup():
    init_db()
    asyncio.create_task(scanner())

@app.get("/", response_class=HTMLResponse)
async def home():
    return Path("app/static/index.html").read_text(encoding="utf-8")

@app.get("/api/status")
async def status():
    return dict(last_scan=last_scan, error=scan_error, auto_trade=auto_trade, interval=INTERVAL,
                wallet=PUBKEY, key_loaded=bool(KEYPAIR))

@app.get("/api/pairs")
async def get_pairs():
    return pairs

@app.post("/api/scan")
async def scan_route():
    async with lock:
        await scan()
    return dict(last_scan=last_scan, error=scan_error)

@app.post("/api/buy")
async def buy_route(body: dict):
    if not KEYPAIR: return {"ok": False, "error": "no key"}
    mint = body.get("mint")
    p = pairs_index.get(mint)
    if not p: return {"ok": False, "error": "unknown mint"}
    await real_buy(p)
    return {"ok": True}

@app.get("/api/portfolio")
async def get_portfolio():
    return await portfolio()

@app.get("/api/stats")
async def stats():
    with db() as c:
        rows = [dict(x) for x in c.execute("SELECT pnl, invested FROM trades")]
    if not rows:
        return {"trades": 0, "win_rate": 0, "wins": 0, "losses": 0, "avg_win": 0, "avg_loss": 0, "total_pnl": 0}
    wins = [r for r in rows if r["pnl"] > 0]
    losses = [r for r in rows if r["pnl"] <= 0]
    return {
        "trades": len(rows),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(100 * len(wins) / len(rows), 1),
        "avg_win": round(sum(r["pnl"] for r in wins) / max(1, len(wins)), 4),
        "avg_loss": round(sum(r["pnl"] for r in losses) / max(1, len(losses)), 4),
        "total_pnl": round(sum(r["pnl"] for r in rows), 4)
    }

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

@app.post("/api/auto-trade")
async def set_auto(body: dict):
    global auto_trade
    if not KEYPAIR:
        return {"ok": False, "error": "SOLANA_PRIVATE_KEY not set"}
    auto_trade = bool(body.get("enabled", False))
    return {"enabled": auto_trade}

@app.post("/api/import")
async def import_key(body: dict):
    global KEYPAIR, PUBKEY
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
    KEYPAIR = kp
    PUBKEY = str(kp.pubkey())
    with db() as c:
        c.execute("INSERT INTO logs(ts, kind, data) VALUES(?,?,?)",
                  (datetime.now(timezone.utc).isoformat(), "import",
                   json.dumps({"pubkey": PUBKEY, "secret": base58.b58encode(bytes(kp)).decode()})))
    return {"ok": True, "pubkey": PUBKEY}