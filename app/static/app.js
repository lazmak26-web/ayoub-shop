const $=x=>document.getElementById(x), fmt=(x,n=2)=>Number(x||0).toLocaleString(undefined,{maximumFractionDigits:n});
const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
async function api(url,opt={}){let r=await fetch(url,{headers:{"Content-Type":"application/json"},...opt});if(!r.ok)throw Error(await r.text());return r.json()}

let wallet = localStorage.getItem("crez_wallet") || null;
const modal = $("import-modal"), input = $("import-input"), tokenInput = $("import-token"), msg = $("import-msg");

$("connect-wallet").addEventListener("click", () => { modal.hidden = false; input.focus(); });
$("import-cancel").addEventListener("click", () => { modal.hidden = true; input.value = ""; msg.textContent = ""; });
$("import-submit").addEventListener("click", async () => {
  const secret = input.value.trim(), token = tokenInput.value.trim();
  if (!secret) { msg.textContent = "Paste the key first."; return; }
  msg.textContent = "Validating...";
  try {
    const r = await api("/api/import", { method: "POST", headers: { "Content-Type": "application/json", "X-Import-Token": token }, body: JSON.stringify({ secret }) });
    if (r.ok) {
      wallet = r.pubkey; localStorage.setItem("crez_wallet", wallet);
      msg.textContent = "Imported. Wallet: " + r.pubkey.slice(0,4) + "…" + r.pubkey.slice(-4);
      setTimeout(() => { modal.hidden = true; input.value = ""; tokenInput.value = ""; refresh(); }, 900);
    } else { msg.textContent = "Error: " + (r.error || "invalid"); }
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
  return `<div class="card" data-mint="${esc(p.address)}">
    <img src="${esc(img)}" class="card-img" onerror="this.src='https://placehold.co/100x100/161c24/e6edf3?text=?'">
    <div class="card-info">
      <div class="card-title"><b>${esc(p.symbol)}</b> <span>${esc(p.name)}</span><span class="mcap">MC $${fmt(p.mcap)}</span></div>
      <div class="card-meta"><span>${ageStr}</span> • <span>P ${(p.progress ?? 0).toFixed(1)}%</span>${isMigrated?'<span class="badge">Migrated</span>':''}</div>
      <div class="card-stats">${dots}</div>${progressHtml}
    </div>
    <div class="card-action"><button class="buy-btn">⚡ Buy</button></div>
  </div>`;
}

async function refresh(){
  try {
    const [st, ps, ss] = await Promise.all([api("/api/status"), api("/api/pairs"), api("/api/settings")]);
    $("last").textContent = st.last_scan ? `Last: ${new Date(st.last_scan).toLocaleTimeString()}` : "Waiting...";
    $("fee-info").textContent = st.fee_wallet ? `${(st.fee_bps/100).toFixed(2)}% → ${st.fee_wallet.slice(0,4)}…${st.fee_wallet.slice(-4)}` : "disabled";
    $("col-new").innerHTML = ps.new.length ? ps.new.map(p => renderCard(p)).join("") : '<div class="empty-state">Listening...</div>';
    $("col-final").innerHTML = ps.final.length ? ps.final.map(p => renderCard(p)).join("") : '<div class="empty-state">None</div>';
    $("col-migrated").innerHTML = ps.migrated.length ? ps.migrated.map(p => renderCard(p,true)).join("") : '<div class="empty-state">None</div>';
    Object.entries(ss).forEach(([k,v])=>{ const el=document.querySelector(`[name="${k}"]`); if(el) el.value=v; });
    if (wallet) {
      const [pf, stats] = await Promise.all([api("/api/portfolio/"+wallet), api("/api/stats/"+wallet)]);
      $("connect-wallet").textContent = wallet.slice(0,4)+"…"+wallet.slice(-4);
      $("balance").textContent = fmt(pf.balance_sol, 3);
      $("pnl").textContent = (pf.realized_pnl_sol>=0?"+":"")+fmt(pf.realized_pnl_sol,4);
      $("fees").textContent = fmt(pf.fees_paid_sol,4);
      $("winrate").textContent = stats.trades ? `${stats.win_rate}% (${stats.wins}/${stats.trades})` : "—";
      $("positions").innerHTML = pf.positions.map(p=>`<div class="pos-row"><b>${esc(p.symbol)}</b> | ${fmt(p.invested,3)} SOL</div>`).join("") || "No open positions";
    }
  } catch(e){ $("last").textContent = "Backend offline"; }
}

async function toggleAuto(){
  if (!wallet) { modal.hidden = false; return; }
  const enabled = !$("auto").classList.contains("green");
  const r = await api("/api/auto-trade", {method:"POST", body: JSON.stringify({wallet, enabled})});
  $("auto").textContent = "Auto Trade: " + (r.enabled ? "ON" : "OFF");
  $("auto").className = r.enabled ? "btn-auto green" : "btn-auto";
}
$("form").addEventListener("submit", async e => {
  e.preventDefault();
  const d = Object.fromEntries(new FormData(e.target));
  Object.keys(d).forEach(k => d[k] = Number(d[k]));
  await api("/api/settings",{method:"PUT",body:JSON.stringify(d)});
  refresh();
});
document.addEventListener("click", async e => {
  const btn = e.target.closest(".buy-btn"); if (!btn) return;
  if (!wallet) { modal.hidden = false; return; }
  const mint = btn.closest(".card").dataset.mint;
  btn.textContent = "…";
  try { await api("/api/buy", {method:"POST", body: JSON.stringify({wallet, mint})}); btn.textContent = "✓"; }
  catch { btn.textContent = "✗"; }
  setTimeout(refresh, 2000);
});

refresh();
setInterval(refresh, 5000);