(() => {
  const $ = id => document.getElementById(id);
  const meta = document.querySelector('meta[name=csrf-token]');
  const csrf = () => (meta ? meta.content : '');
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
  const clock = t => (t ? new Date(t).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit', second: '2-digit'}) : '-');

  document.querySelectorAll('time[data-t]').forEach(el => {
    el.textContent = new Date(el.dataset.t).toLocaleString([], {dateStyle: 'medium', timeStyle: 'medium'});
  });
  document.addEventListener('submit', e => {
    const m = e.target.dataset && e.target.dataset.confirm;
    if (m && !window.confirm(m)) e.preventDefault();
  });

  const live = $('live'), sel = $('sess'), q = $('q'), st = $('st'), scan = $('scan'), codeIn = $('code');
  const org = live && live.dataset.org === '1';
  let lastOk = null, prev = {}, first = true;

  const flaps = (n, flip) => String(n).padStart(2, '0').split('').map(d => `<span class="flap${flip ? ' flip' : ''}">${d}</span>`).join('');
  const setBar = s => {
    const bar = $('bar');
    bar.className = 'statusbar ' + s;
    bar.innerHTML = s === 'live' ? `<i class="dot live"></i>Live, last updated ${clock(lastOk)}`
      : s === 'stale' ? `<i class="dot"></i>Disconnected. Showing stale data${lastOk ? ' from ' + clock(lastOk) : ''}. Retrying every 3 seconds.`
      : '<i class="dot"></i>Your session ended or you no longer have access. <a href="/login">Sign in again</a>';
  };

  function render(d) {
    const sid = sel && sel.value ? +sel.value : null;
    const list = d.sessions.filter(s => !sid || s.id === sid);
    $('cards').innerHTML = list.map(s => {
      const flip = first || (prev[s.id] !== undefined && prev[s.id] !== s.checked_in);
      prev[s.id] = s.checked_in;
      const pct = Math.min(100, Math.round(100 * s.checked_in / s.capacity)), reg = Math.min(100, Math.round(100 * s.registered / s.capacity));
      const left = s.capacity - s.registered;
      return `<div class="counter"><div class="row between"><span class="name">${esc(s.title)}</span><span class="badge ${esc(s.status)}">${esc(s.status)}</span></div>
        <div class="flaps">${flaps(s.checked_in, flip)}<span class="sep">of</span>${flaps(s.registered, false)}</div>
        <div class="meter"><i class="reg" style="width:${reg}%"></i><i style="width:${pct}%"></i></div>
        <div class="tiny">Capacity ${s.capacity}, ${left} seat${left === 1 ? '' : 's'} left</div></div>`;
    }).join('') || '<div class="counter empty">No sessions yet.</div>';
    first = false;
    const filtered = (q && q.value.trim()) || (st && st.value !== 'all');
    const cols = org ? 5 : 4;
    $('rows').querySelector('tbody').innerHTML = d.rows.length ? d.rows.map(r => `<tr>
      <td><b>${esc(r.name)}</b>${r.email ? `<div class="tiny">${esc(r.email)}</div>` : ''}</td><td>${esc(r.session)}</td>
      <td><span class="badge ${esc(r.status)}">${r.status === 'checked_in' ? 'Checked in' : 'Registered'}</span></td><td>${clock(r.checked_in_at)}</td>
      ${org ? `<td>${r.code_state === 'active' ? `<form method="post" action="/organizer/registrations/${r.registration_id}/revoke" data-confirm="Revoke this participant's active code?"><input type="hidden" name="csrf_token" value="${esc(csrf())}"><button class="btn small">Revoke</button></form>` : `<span class="tiny">${esc(r.code_state)}</span>`}</td>` : ''}</tr>`).join('')
      : `<tr><td colspan="${cols}" class="empty">${filtered ? 'No participants match these filters.' : 'No registrations to show yet.'}</td></tr>`;
  }

  async function load() {
    const p = new URLSearchParams({limit: live.dataset.limit || 100, status: live.dataset.status || (st && st.value) || 'all',
      session_page: live.dataset.sessionPage || 1});
    if (sel && sel.value) p.set('session_id', sel.value);
    if (q && q.value.trim()) p.set('q', q.value.trim());
    const ctl = new AbortController(), to = setTimeout(() => ctl.abort(), 4000);
    try {
      const r = await fetch('/api/live?' + p, {headers: {Accept: 'application/json'}, signal: ctl.signal, cache: 'no-store'});
      if (r.status === 401 || r.status === 403) return setBar('denied');
      if (!r.ok) throw new Error(r.status);
      render(await r.json()); lastOk = new Date(); setBar('live');
    } catch (e) { setBar('stale'); } finally { clearTimeout(to); }
  }

  if (live) {
    let t;
    [sel, st].forEach(el => el && el.addEventListener('change', () => { first = true; load(); }));
    if (q) q.addEventListener('input', () => { clearTimeout(t); t = setTimeout(load, 250); });
    load(); setInterval(() => { if (!document.hidden) load(); }, 3000);
  }

  if (codeIn) codeIn.addEventListener('input', () => {
    const v = codeIn.value.toUpperCase().replace(/[^A-Z0-9]/g, '').slice(0, 8);
    codeIn.value = v.length > 4 ? v.slice(0, 4) + '-' + v.slice(4) : v;
  });

  if (scan) scan.addEventListener('submit', async e => {
    e.preventDefault();
    const code = codeIn.value.trim(), res = $('result'), btn = scan.querySelector('button');
    if (!code) return;
    btn.disabled = true;
    try {
      const r = await fetch('/api/checkin', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf()},
        body: JSON.stringify({session_id: +sel.value, code})});
      const d = await r.json();
      const ok = d.result === 'accepted', dup = d.result === 'duplicate';
      res.hidden = false; res.className = 'result ' + (ok ? 'ok' : dup ? 'warn' : 'bad');
      res.innerHTML = `<b>${ok ? 'Checked in' : dup ? 'Already counted' : 'Not accepted'}${d.participant ? ': ' + esc(d.participant) : ''}</b>${esc(d.message || d.error || '')}${d.checked_in_at ? ` First checked in at ${clock(d.checked_in_at)}.` : ''}`;
      if (ok || dup) { codeIn.value = ''; }
      codeIn.focus(); load();
    } catch (err) {
      res.hidden = false; res.className = 'result bad';
      res.innerHTML = '<b>No connection</b>Nothing was recorded. Press Check in again; repeating a scan is safe.';
    } finally { btn.disabled = false; }
  });
})();
