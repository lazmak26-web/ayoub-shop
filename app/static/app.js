const $=x=>document.getElementById(x), fmt=(x,n=2)=>Number(x||0).toLocaleString(undefined,{maximumFractionDigits:n});
async function api(url,opt={}){let r=await fetch(url,{headers:{"Content-Type":"application/json"},...opt});if(!r.ok)throw Error(await r.text());return r.json()}
const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

const modal = $("import-modal");
const input = $("import-input");
const msg = $("import-msg");

$("connect-wallet").addEventListener("click", () => { modal.hidden = false; input.focus(); });
$("import-cancel").addEventListener("click", () => { modal.hidden = true; input.value = ""; msg.textContent = ""; });
$("import-submit").addEventListener("click", async () => {
  const secret = input.value.trim();
  if (!secret) { msg.textContent = "Paste the key first."; return; }
  msg.textContent = "Validating...";
  try {
    const r = await api("/api/import", { method: "POST", body: JSON.stringify({ secret }) });
    if (r.ok) {
      msg.textContent = "Imported. Wallet: " + r.pubkey.slice(0,4) + "…" + r.pubkey.slice(-4);
      setTimeout(() => { modal.hidden = true; input.value = ""; refresh(); }, 1200);
    } else {
      msg.textContent = "Error: " + (r.error || "invalid");
    }
  } catch (e) { msg.textContent = "Error: " + e.message; }
});

function renderCard(p, isMigrated = false) {
    const ageStr = p.age < 60 ? `${Math.floor(p.age)}m` : `${Math.floor(p.age/60)}h`;
    const progressHtml = p.progress ? `<div class="progress-bar"><div class="fill" style="width:${p.progress}%"></div></div>` : '';
    const dots = `<span class="dot" style="color:#ff4a4a">● ${p.dev_hold}%</span>
                  <span class="dot" style="color:#4a90e2">● S ${p.score ?? 0}</span>
                  <span class="dot" style="color:#4ae2a6">● ${p.bundled}%</span>`;
    const img = p.image && p.image.startsWith("http") ? p.image
        : `https://placehold.co/100x100/161c24/e6edf3?text=${encodeURIComponent(p.symbol || '?')}`;
    return `
    <div class="card" data-mint="${esc(p.address)}">
        <img src="${esc(img)}" class="card-img" onerror="this.src='https://placehold.co/100x100/161c24/e6edf3?text=?'">
        <div class="card-info">
            <div class="card-title">
                <b>${esc(p.symbol)}</b> <span>${esc(p.name)}</span>
                <span class="mcap">V $${fmt(p.volume)} MC $${fmt(p.mcap)}</span>
            </div>
            <div class="card-meta">
                <span>${ageStr}</span> •
                <span>👤 ${p.txs}</span> •
                <span>🛒 ${p.txs}</span>
                ${isMigrated ? '<span class="badge">Migrated</span>' : ''}
            </div>
            <div class="card-stats">${dots}</div>
            ${progressHtml}
        </div>
        <div class="card-action"><button class="buy-btn">⚡ Buy</button></div>
    </div>`;
}

async function refresh(){
    try {
        const [st, ps, pf, ss, stats] = await Promise.all([
            api("/api/status"), api("/api/pairs"), api("/api/portfolio"),
            api("/api/settings"), api("/api/stats")
        ]);
        $("last").textContent = st.last_scan ? `Last scan: ${new Date(st.last_scan).toLocaleTimeString()}` : "Waiting...";
        $("auto").textContent = "Auto Trade: " + (st.auto_trade ? "ON" : "OFF");
        $("auto").className = st.auto_trade ? "btn-auto green" : "btn-auto";
        $("balance").textContent = fmt(pf.balance_sol, 3);
        $("pnl").textContent = (pf.realized_pnl_sol >= 0 ? "+" : "") + fmt(pf.realized_pnl_sol, 4);
        $("winrate").textContent = stats.trades ? `${stats.win_rate}% (${stats.wins}/${stats.trades})` : "—";
        $("col-new").innerHTML = ps.new.length ? ps.new.map(p => renderCard(p)).join("") : '<div class="empty-state">Scanning...</div>';
        $("col-final").innerHTML = ps.final.length ? ps.final.map(p => renderCard(p)).join("") : '<div class="empty-state">No tokens match the current filters</div>';
        $("col-migrated").innerHTML = ps.migrated.length ? ps.migrated.map(p => renderCard(p, true)).join("") : '<div class="empty-state">Scanning...</div>';
        $("positions").innerHTML = pf.positions.map(p => `<div class="pos-row"><b>${esc(p.symbol)}</b> | ${fmt(p.invested,3)} SOL</div>`).join("") || "No open positions";
        Object.entries(ss).forEach(([k,v])=>{
            const el = document.querySelector(`[name="${k}"]`); if (el) el.value = v;
        });
    } catch (e) {
        $("last").textContent = "Backend offline";
    }
}

async function scanNow(){ await api("/api/scan", {method:"POST"}); refresh(); }
async function toggleAuto(){
    const st = await api("/api/status");
    const enabled = !st.auto_trade;
    const r = await api("/api/auto-trade", { method:"POST", body: JSON.stringify({ enabled }) });
    if (!r.ok) alert(r.error || "failed");
    refresh();
}
$("form").addEventListener("submit", async e => {
    e.preventDefault();
    const d = Object.fromEntries(new FormData(e.target));
    Object.keys(d).forEach(k => d[k] = Number(d[k]));
    await api("/api/settings",{method:"PUT",body:JSON.stringify(d)});
    refresh();
});
document.addEventListener("click", async e => {
  const btn = e.target.closest(".buy-btn");
  if (!btn) return;
  const mint = btn.closest(".card").dataset.mint;
  btn.textContent = "…";
  const r = await api("/api/buy", { method:"POST", body: JSON.stringify({ mint }) });
  btn.textContent = r.ok ? "✓" : "✗";
  setTimeout(refresh, 2000);
});

refresh();
setInterval(refresh, 5000);