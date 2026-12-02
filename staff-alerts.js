// New-order alert for the staff screens (app.html, staff.html).
// While a page is open, any site order still waiting (status "new") or Wolt order not yet accepted, that
// this device hasn't acknowledged, covers the whole screen, rings every few seconds and vibrates, until
// someone taps "open the order" or "seen". Browsers allow sound only after a first tap on the page.
(function () {
  const API = /^(localhost|127\.0\.0\.1)$|\.railway\.app$|(^|\.)bakeparty\.co\.il$/.test(location.hostname) ? '' : 'https://bake-party-production.up.railway.app';
  const token = () => { try { return localStorage.getItem('bp_token'); } catch (e) { return null; } };
  const ACK_KEY = 'bp_alert_ack';
  const acked = () => { try { return new Set(JSON.parse(localStorage.getItem(ACK_KEY) || '[]')); } catch (e) { return new Set(); } };
  const ack = id => { const s = acked(); s.add(id); try { localStorage.setItem(ACK_KEY, JSON.stringify([...s].slice(-200))); } catch (e) {} };
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  const css = document.createElement('style');
  css.textContent = `
  #bp-alert{position:fixed;inset:0;z-index:99999;display:none;flex-direction:column;align-items:center;justify-content:center;gap:18px;
    background:#E05276;color:#fff;text-align:center;padding:24px;font-family:'Rubik','Segoe UI',Tahoma,sans-serif;animation:bpPulse 1s infinite alternate}
  #bp-alert.open{display:flex}
  @keyframes bpPulse{from{background:#E05276}to{background:#B8264E}}
  #bp-alert .ic{font-size:84px;line-height:1}
  #bp-alert h1{margin:0;font-size:2.3em}
  #bp-alert .det{font-size:1.35em;line-height:1.5;max-width:560px}
  #bp-alert .more{font-size:1em;opacity:.9}
  #bp-alert button{border:none;border-radius:22px;font-family:inherit;font-weight:800;cursor:pointer;width:min(420px,90vw)}
  #bp-alert .go{background:#fff;color:#B8264E;font-size:1.5em;padding:20px}
  #bp-alert .seen{background:transparent;color:#fff;border:3px solid #fff;font-size:1.15em;padding:14px}`;
  document.head.appendChild(css);
  const box = document.createElement('div'); box.id = 'bp-alert'; box.setAttribute('role', 'alertdialog');
  box.innerHTML = '<div class="ic">🛒</div><h1></h1><div class="det"></div><div class="more"></div><button class="go" type="button"></button><button class="seen" type="button">ראיתי</button>';
  document.body.appendChild(box);

  let ctx = null, ringTimer = null, current = null;
  document.addEventListener('pointerdown', () => {
    try { ctx = ctx || new (window.AudioContext || window.webkitAudioContext)(); if (ctx.state === 'suspended') ctx.resume(); } catch (e) {}
  }, { capture: true });
  function ring() {
    try {
      ctx = ctx || new (window.AudioContext || window.webkitAudioContext)();
      if (ctx.state === 'suspended') ctx.resume();
      [0, .3, .6, 1.2, 1.5, 1.8].forEach((t, k) => { const o = ctx.createOscillator(), g = ctx.createGain();
        o.type = 'square'; o.frequency.value = k % 2 ? 1175 : 880; o.connect(g); g.connect(ctx.destination); g.gain.value = .35;
        o.start(ctx.currentTime + t); o.stop(ctx.currentTime + t + .22); });
    } catch (e) {}
    try { navigator.vibrate && navigator.vibrate([600, 200, 600, 200, 900]); } catch (e) {}
  }
  function show(list) {
    current = list[0];
    const o = current;
    box.querySelector('.ic').textContent = o.wolt ? '🛵' : '🛒';
    box.querySelector('h1').textContent = o.wolt ? 'הזמנת וולט חדשה!' : 'הזמנה חדשה באתר!';
    box.querySelector('.det').innerHTML = `<b>#${esc(o.number)}</b>${o.name ? ' · ' + esc(o.name) : ''}<br>${o.count} פריטים${o.total != null ? ' · ₪' + Number(o.total).toFixed(2) : ''}`;
    box.querySelector('.more').textContent = list.length > 1 ? `ועוד ${list.length - 1} הזמנות חדשות` : '';
    box.querySelector('.go').textContent = '📋 לפתיחת ההזמנה';
    if (!box.classList.contains('open')) { box.classList.add('open'); ring(); clearInterval(ringTimer); ringTimer = setInterval(ring, 6000); }
  }
  function hide() { box.classList.remove('open'); clearInterval(ringTimer); ringTimer = null; current = null; }
  box.querySelector('.seen').onclick = () => { if (current) ack(current.key); hide(); check(); };
  box.querySelector('.go').onclick = () => {
    const o = current; if (!o) return;
    ack(o.key); hide();
    const target = '/staff.html' + (o.wolt ? '#wolt' : '#order-' + o.id);
    if (location.pathname === '/staff.html') { location.hash = target.split('#')[1]; const el = document.querySelector(o.wolt ? '#wolt-list' : `.order[data-id="${o.id}"]`); el && el.scrollIntoView({ behavior: 'smooth', block: 'start' }); }
    else location.href = target;
  };

  async function get(path) {
    const r = await fetch(API + path, { headers: { Authorization: 'Bearer ' + token() } });
    return r.ok ? r.json() : null;
  }
  async function check() {
    if (!token()) return;
    try {
      const [site, wolt] = await Promise.all([get('/api/staff/orders?scope=active'), get('/api/staff/wolt-orders').catch(() => null)]);
      const seen = acked(), waiting = [];
      (site && site.orders || []).filter(o => o.status === 'new').forEach(o =>
        waiting.push({ key: 's' + o.id, id: o.id, number: o.number, name: o.name, count: (o.items || []).length, total: o.total }));
      (wolt && wolt.orders || []).filter(o => o.status === 'received').forEach(o =>
        waiting.push({ key: 'w' + o.id, id: o.id, wolt: true, number: o.number || '', name: o.name, count: (o.items || []).length, total: null }));
      const fresh = waiting.filter(o => !seen.has(o.key));
      if (fresh.length) show(fresh); else if (box.classList.contains('open')) hide();
    } catch (e) {}
  }
  check(); setInterval(check, 15000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) check(); });
  window.bpAlertCheck = check;
})();
