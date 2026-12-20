"""The Settings panel: one self-contained HTML page, no build step.

Why an iframe and not declarative widgets: the declarative vocabulary has no
table or data-bound repeater, so a row per stream with its own controls cannot be
expressed there. ``iframe`` onto an app route is the supported escape hatch (same
shape as aw-app-tunnel and aw-app-secrets).

Rules this page is written around:

* The iframe sandbox has NO ``allow-modals``: ``confirm()``/``alert()``/``prompt()``
  silently do nothing, so every confirmation is inline DOM (a two-click button that
  names the stream). A test asserts the script contains none of them.
* Every row action calls ``/api/apps/obs-studio/streams/<that row's id>/...``, the
  same tool bodies agents use. The page holds no policy: Needs action comes from
  the server (``needs_action.py``).
* A stream key value goes browser to the Secrets app (``POST /api/apps/secrets/secrets``)
  and nowhere else. OBS routes only ever receive the secret NAME. The password
  field is cleared after the save and the key is never rendered, stored in page
  state, or logged. Settings shows only whether the named secret exists.
* Data is rendered with ``textContent`` only: stream ids, URLs and error text come
  from outside this page.
"""

PANEL_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>OBS Studio</title>
<style>
:root{--fg:var(--color-text,#e8e8e8);--mut:var(--color-text-muted,#9aa0a6);--bd:var(--color-border,rgba(128,128,128,.35));
--ok:#2e9e5b;--bad:#d64545;--warn:#d6a03a;--acc:var(--color-accent,#4c8dff);--card:var(--color-surface,rgba(128,128,128,.08))}
*{box-sizing:border-box}body{margin:0;padding:12px;font:13px/1.45 system-ui,sans-serif;color:var(--fg);background:transparent}
h2{font-size:14px;margin:16px 0 6px}h2:first-child{margin-top:0}
.card{border:1px solid var(--bd);background:var(--card);border-radius:8px;padding:10px;margin:8px 0;max-width:900px}
.row{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin:6px 0}
label{display:block;color:var(--mut);font-size:11px;margin-top:6px}
input,select{width:100%;max-width:520px;padding:5px 7px;border:1px solid var(--bd);border-radius:5px;background:transparent;color:var(--fg);font:inherit}
input[type=checkbox]{width:auto}
button{padding:5px 10px;border:1px solid var(--bd);border-radius:5px;background:transparent;color:var(--fg);font:inherit;cursor:pointer}
button.primary{background:var(--acc);border-color:var(--acc);color:#fff}button.danger{border-color:var(--bad);color:var(--bad)}
button.armed{background:var(--bad);color:#fff;border-color:var(--bad)}button:disabled{opacity:.45;cursor:not-allowed}
.light{display:inline-block;width:10px;height:10px;border-radius:50%;background:var(--mut);margin-right:6px}
.light.ok{background:var(--ok)}.light.bad{background:var(--bad)}.light.warn{background:var(--warn)}
.pill{display:inline-block;padding:1px 7px;border-radius:10px;border:1px solid var(--bd);font-size:11px;margin:2px 4px 2px 0}
.pill.ok{border-color:var(--ok);color:var(--ok)}.pill.bad{border-color:var(--bad);color:var(--bad)}.pill.unk{color:var(--mut)}
.msg{font-size:12px;margin:4px 0;white-space:pre-wrap;word-break:break-word}.msg.bad{color:var(--bad)}.msg.ok{color:var(--ok)}
.mut{color:var(--mut)}.need{border-left:3px solid var(--warn);padding-left:8px;margin:6px 0}
.shot{max-width:100%;border:1px solid var(--bd);border-radius:5px;margin-top:6px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:0 12px}
</style></head><body>
<div id="banner" class="msg bad"></div>

<h2>Host</h2>
<div class="card" id="host-card">
  <div class="row"><select id="host-select"></select><button id="host-save">Use this host</button>
  <button id="install-btn" class="primary">Install / Update OBS</button><button id="refresh-btn">Refresh</button></div>
  <div class="msg" id="host-msg"></div>
</div>

<h2>Needs action</h2>
<div class="card" id="needs"></div>

<h2>Streams</h2>
<div id="streams"></div>

<h2>Add a stream</h2>
<div class="card" id="add-card">
  <div class="grid">
    <div><label for="a-id">Name (id: a-z, 0-9, dash)</label><input id="a-id" placeholder="radio"></div>
    <div><label for="a-url">Page URL to stream</label><input id="a-url" placeholder="https://..."></div>
    <div><label for="a-audio">Audio</label><select id="a-audio"><option value="page">page</option><option value="off">off</option></select></div>
    <div><label for="a-yt">YouTube broadcast id (optional)</label><input id="a-yt"></div>
    <div><label for="a-keyname">Stream key secret name</label><input id="a-keyname" placeholder="youtube_stream_key_radio"></div>
    <div><label for="a-key">Stream key (stored in Secrets, never shown again)</label><input id="a-key" type="password" autocomplete="off"></div>
    <div><label for="a-pagekey">Page key secret name (optional)</label><input id="a-pagekey"></div>
    <div><label for="a-audioup">Audio upstream, https base URL (optional)</label><input id="a-audioup"></div>
    <div><label for="a-audiokey">Audio key secret name (with audio upstream)</label><input id="a-audiokey"></div>
  </div>
  <div class="row"><label><input type="checkbox" id="a-auto"> autostart</label>
  <label><input type="checkbox" id="a-grant" checked> let obs-studio read this key without asking each time</label></div>
  <div class="row"><button id="add-btn" class="primary">Add stream</button></div>
  <div class="msg" id="add-msg"></div>
</div>

<h2>Health monitor</h2>
<div class="card">
  <div class="row"><label>Check every (s) <input type="number" id="m-int" min="30" max="3600" style="width:90px"></label>
  <label><input type="checkbox" id="m-auto"> auto-restart</label>
  <label>Restarts per hour <input type="number" id="m-cap" min="0" max="20" style="width:70px"></label>
  <button id="m-save">Save monitor settings</button></div>
  <div class="msg" id="m-msg"></div>
  <div class="msg mut">Each check verifies every stream the Mac has been told to run, restarts only that stream when it is confirmed unhealthy (once, then once more after one interval), and then stops and reports. A stream you stopped is never restarted. Off: failures are reported, nothing is restarted. Per stream, Recovery can also be "alert, never auto-restart": it is still verified and alerted every check, but nothing automatic touches its OBS.</div>
</div>

<script>
const API = '/api/apps/obs-studio';
const SECRETS = '/api/apps/secrets';
const LOCAL = ['127.0.0.1', 'localhost', '::1'];
let state = null, monitor = null, secretsList = null, hostsLoaded = false, pollTimer = null;
const verifyCache = {}, notes = {}, shots = {};

function el(tag, cls, text) { const n = document.createElement(tag); if (cls) n.className = cls; if (text !== undefined) n.textContent = text; return n; }
function $(id) { return document.getElementById(id); }
function banner(m) { const b = $('banner'); b.textContent = m || ''; b.style.display = m ? 'block' : 'none'; }
function errText(d, status, what) { return (d && (d.error || d.detail)) ? (typeof (d.error || d.detail) === 'string' ? (d.error || d.detail) : JSON.stringify(d.error || d.detail)) : (what + ' failed (HTTP ' + status + ')'); }

async function call(method, url, body) {
  let res;
  try { res = await fetch(url, {method, headers: body ? {'Content-Type': 'application/json'} : {}, body: body ? JSON.stringify(body) : undefined}); }
  catch (e) { return {ok: false, status: 0, data: {error: 'network error: ' + e.message}}; }
  const data = await res.json().catch(() => ({}));
  return {ok: res.ok && data.ok !== false, status: res.status, data};
}
function msg(node, text, kind) { node.textContent = text; node.className = 'msg ' + (kind || ''); }

async function loadSecrets() {
  const r = await call('GET', SECRETS + '/secrets');
  secretsList = r.ok ? (r.data.secrets || []) : null;
}
function secretState(name) {
  if (!name) return 'none';
  if (secretsList === null) return 'unknown';
  return secretsList.some(s => s.name === name) ? 'exists' : 'missing';
}

async function loadHosts() {
  const sel = $('host-select');
  const r = await call('GET', API + '/hosts');
  sel.textContent = '';
  const cur = state && state.remote_host_id;
  if (!r.ok) {
    const o = el('option', '', cur ? cur + ' (current; list unavailable)' : 'host list unavailable'); o.value = cur || ''; sel.appendChild(o);
    msg($('host-msg'), 'Could not list linked hosts: ' + errText(r.data, r.status, 'listing hosts'), 'bad');
    return;
  }
  const hosts = r.data.hosts || [];
  if (!hosts.some(h => h.id === cur)) { const o = el('option', '', cur ? cur + ' (not in the linked list)' : 'choose a host'); o.value = cur || ''; sel.appendChild(o); }
  hosts.forEach(h => { const o = el('option', '', (h.name || h.id) + ' (' + h.id + ')' + (h.online === false ? ' - offline' : '')); o.value = h.id; if (h.id === cur) o.selected = true; sel.appendChild(o); });
  hostsLoaded = true;
}

async function loadMonitor() {
  const r = await call('GET', API + '/monitor');
  monitor = r.ok ? r.data.result : null;
  if (!monitor) return;
  const m = $('m-msg');
  if (!m.dataset.hold) {
    if (!document.activeElement || !['m-int', 'm-cap', 'm-auto'].includes(document.activeElement.id)) {
      $('m-int').value = monitor.interval_s; $('m-cap').value = monitor.restart_cap_per_hour; $('m-auto').checked = !!monitor.auto_restart;
    }
    msg(m, monitor.checked_at ? 'Last check ' + new Date(monitor.checked_at * 1000).toLocaleTimeString() + '.' : 'No check has run yet.', '');
  }
}

async function refresh() {
  await loadMonitor();
  const r = await call('GET', API + '/panel/state');
  if (!r.ok) { banner('Could not read the OBS state: ' + errText(r.data, r.status, 'state')); return; }
  banner('');
  state = r.data;
  if (!hostsLoaded) await loadHosts();
  render();
}

function lightFor(st) {
  if (['sending'].includes(st)) return 'ok';
  if (['running', 'starting', 'covered', 'retrying', 'installing', 'stopped'].includes(st)) return st === 'stopped' ? '' : 'warn';
  return st ? 'bad' : '';
}

function render() {
  const hs = state.host_state || 'unknown';
  let line = 'Host ' + (state.remote_host_id || '(none)') + ': ' + hs;
  if (state.agent_version) line += ', agent v' + state.agent_version + (state.shipped_agent_version ? ' (this app ships v' + state.shipped_agent_version + ')' : '');
  if (state.install_phase) line += ', install phase: ' + state.install_phase;
  if (state.host_error) line += '. ' + state.host_error;
  const hm = $('host-msg');
  if (!hm.dataset.hold) msg(hm, line, ['host_offline', 'host_not_found', 'unreachable', 'setup_error'].includes(hs) ? 'bad' : '');
  renderNeeds(); renderStreams();
}

function renderNeeds() {
  const box = $('needs'); box.textContent = '';
  const items = (state.needs_action || []).slice();
  Object.keys(verifyCache).forEach(sid => (verifyCache[sid].needs || []).forEach(i => items.push(i)));
  if (!items.length) { box.appendChild(el('div', 'mut', ['host_offline', 'host_not_found', 'unreachable'].includes(state.host_state) ? 'Cannot tell: the host did not answer.' : 'Nothing known to need action. Press Verify on a stream to check it in depth.')); return; }
  items.forEach(it => {
    const d = el('div', 'need'); d.appendChild(el('div', '', it.text));
    if (it.action) {
      const b = el('button', 'primary', it.action.label);
      const out = el('div', 'msg');
      b.onclick = () => fix(it, b, out);
      d.appendChild(b); d.appendChild(out);
    }
    box.appendChild(d);
  });
}

async function fix(it, btn, out) {
  btn.disabled = true; msg(out, 'working...', '');
  let r;
  if (it.action.kind === 'install') r = await call('POST', API + '/install');
  else if (it.action.kind === 'reconcile') r = await call('POST', API + '/streams/' + encodeURIComponent(it.stream) + '/reconcile');
  else if (it.action.kind === 'ensure-scope') r = await call('POST', API + '/ensure-scope');
  else if (it.action.kind === 'sync-secrets') r = await call('POST', API + '/streams/' + encodeURIComponent(it.stream) + '/sync-secrets');
  btn.disabled = false;
  msg(out, r.ok ? 'Done: ' + summarize(r.data) : 'FAILED: ' + errText(r.data, r.status, it.action.label), r.ok ? 'ok' : 'bad');
  if (r.ok) { delete verifyCache[it.stream]; refresh(); }
}
function summarize(d) { const x = d.result || d; if (x.scope) return x.changed ? 'scope updated' : 'scope already covers it'; return x.state ? String(x.state) : (x.page_key ? 'page key ' + x.page_key : 'ok'); }

function pill(label, ok, detail) {
  const p = el('span', 'pill ' + (ok === true ? 'ok' : ok === false ? 'bad' : 'unk'), label + ': ' + (ok === true ? 'ok' : ok === false ? 'fail' : 'not checked'));
  if (detail) p.title = detail;
  return p;
}

function renderStreams() {
  const box = $('streams');
  if (document.activeElement && document.activeElement.dataset && document.activeElement.dataset.k) return; // never rebuild under a field being edited
  box.textContent = '';
  const ids = Object.keys(state.streams || {});
  if (!ids.length) box.appendChild(el('div', 'mut card', 'No streams yet. Add one below.'));
  ids.forEach(sid => box.appendChild(streamCard(sid, state.streams[sid])));
}

function field(sid, k, label, value, type) {
  const w = el('div'); w.appendChild(el('label', '', label));
  const i = el('input'); i.dataset.k = sid + ':' + k; i.value = value || ''; if (type) i.type = type; w.appendChild(i); return [w, i];
}

function streamCard(sid, s) {
  const spec = s.spec || {}, st = s.state || 'unknown';
  const running = ['running', 'sending', 'starting', 'covered', 'retrying', 'silent'].includes(st);
  const c = el('div', 'card');
  const head = el('div', 'row'); const l = el('span', 'light ' + lightFor(st)); head.appendChild(l);
  const t = el('strong', '', sid); head.appendChild(t); head.appendChild(el('span', 'mut', st + (s.error ? ' - ' + s.error : '')));
  c.appendChild(head);
  if (!s.spec) { c.appendChild(el('div', 'msg bad', 'The Mac runs this stream but the registry does not know it.')); return c; }

  const v = verifyCache[sid];
  const layers = el('div');
  const vr = v && v.result;
  if (vr) {
    layers.appendChild(pill('process', (vr.process || {}).ok, (vr.process || {}).error));
    layers.appendChild(pill('websocket', (vr.websocket || {}).ok, (vr.websocket || {}).error));
    layers.appendChild(pill('page', (vr.page || {}).ok, (vr.page || {}).error));
    layers.appendChild(pill('audio', (vr.audio || {}).ok, (vr.audio || {}).error));
    layers.appendChild(pill('key', vr.key_matches_vault === null || vr.key_matches_vault === undefined ? null : vr.key_matches_vault, vr.reason));
    const yt = vr.youtube || {};
    layers.appendChild(pill('YouTube', yt.live === true ? true : (yt.live === false ? false : null), yt.state || yt.error));
    layers.appendChild(el('span', 'mut', ' checked ' + v.at));
    ['process', 'websocket', 'page', 'audio'].forEach(k => { const e = (vr[k] || {}).error; if (e) layers.appendChild(el('div', 'msg bad', k + ': ' + e)); });
    if ((vr.page || {}).warning && !(vr.page || {}).error) layers.appendChild(el('div', 'msg bad', 'page: ' + vr.page.warning));
  } else layers.appendChild(el('div', 'mut', 'Not verified yet: press Verify.'));
  c.appendChild(layers);

  const mon = monitor && monitor.streams && monitor.streams[sid];
  if (mon && mon.episode) {
    const ep = mon.episode;
    c.appendChild(el('div', 'msg ' + (ep.failed ? 'bad' : ''), 'Monitor: ' + (ep.failed ? 'gave up after ' + ep.attempts + ' restart(s). ' : 'restarted ' + ep.attempts + ' time(s) so far. ') + (ep.reason || '')));
  } else if (mon && mon.intent === false) c.appendChild(el('div', 'msg mut', 'Monitor: not watching (stopped on purpose).'));
  const monMode = spec.monitor === false ? 'off' : (spec.auto_restart === false ? 'alert' : 'on');
  const monRow = el('div', 'row'); const monSel = el('select'); monSel.dataset.k = sid + ':recovery';
  [['on', 'Monitor and auto-restart'], ['alert', 'Monitor and alert, never auto-restart'], ['off', 'Not monitored (silent)']].forEach(([v, label]) => {
    const o = el('option', '', label); o.value = v; if (v === monMode) o.selected = true; monSel.appendChild(o); });
  const monLab = el('label', '', 'Recovery '); monLab.appendChild(monSel); monRow.appendChild(monLab);
  monSel.onchange = async () => {
    monSel.disabled = true;
    const v = monSel.value, body = {monitor: v !== 'off', auto_restart: v === 'on' || v === 'off'};
    const r = await call('PATCH', API + '/streams/' + encodeURIComponent(sid), body);
    const mac = r.ok && r.data && r.data.result && r.data.result.enforced;
    const echoed = mac && mac.monitor === body.monitor && mac.stream_auto_restart === body.auto_restart;
    notes[sid] = r.ok
      ? (echoed ? {t: 'Saved, and the Mac confirms it enforces this for ' + sid + '.', k: 'ok'}
                : {t: 'Saved here, but the Mac did not confirm it: do not rely on it until the line below says so.', k: 'bad'})
      : {t: 'FAILED: ' + errText(r.data, r.status, 'save'), k: 'bad'};
    refresh();
  };
  c.appendChild(monRow);
  const rec = s.recovery;     // what the Mac enforces; the veto leads, because a held stream still reads starting/retrying
  if (!rec || !rec.enforced) c.appendChild(el('div', 'msg mut', 'Effective on the Mac: unknown (no agent data).'));
  else {
    const e = rec.enforced;
    const eff = !e.monitor ? 'not monitored, never restarted automatically'
      : (rec.veto ? 'NOT restarted automatically: ' + rec.veto : 'monitored, restarts allowed');
    c.appendChild(el('div', 'msg ' + (rec.in_sync === false || rec.veto ? 'bad' : 'mut'), 'Effective on the Mac: ' + eff + (rec.in_sync === false ? ' (differs from what is saved: Reconcile)' : '') + '.'));
  }
  const grid = el('div', 'grid');
  const [w1, url] = field(sid, 'page_url', 'Page URL', spec.page_url);
  const [w2, yt] = field(sid, 'youtube_broadcast_id', 'YouTube broadcast id', spec.youtube_broadcast_id);
  const [w3, keyname] = field(sid, 'stream_key_secret', 'Stream key secret name', spec.stream_key_secret);
  const [w4, pagekey] = field(sid, 'page_key_secret', 'Page key secret name', spec.page_key_secret);
  const [w5, rtmp] = field(sid, 'rtmp_server', 'RTMP server (blank = YouTube)', spec.rtmp_server);
  const [w6, audioup] = field(sid, 'audio_upstream', 'Audio upstream (https base URL, optional)', spec.audio_upstream);
  const [w7, audiokey] = field(sid, 'audio_key_secret', 'Audio key secret name', spec.audio_key_secret);
  [w1, w2, w3, w4, w5, w6, w7].forEach(w => grid.appendChild(w));
  const wa = el('div'); wa.appendChild(el('label', '', 'Audio'));
  const audio = el('select'); audio.dataset.k = sid + ':audio';
  ['page', 'off'].forEach(x => { const o = el('option', '', x); o.value = x; if ((spec.audio || 'off') === x) o.selected = true; audio.appendChild(o); }); wa.appendChild(audio); grid.appendChild(wa);
  c.appendChild(grid);
  const feed = el('input'); feed.type = 'checkbox'; feed.checked = !!spec.office_feed; feed.dataset.k = sid + ':office_feed';
  const fl = el('label'); fl.appendChild(feed); fl.appendChild(document.createTextNode(' Office feed (keep the Office hub and DJ now-playing fed; live, no stop needed)')); c.appendChild(fl);
  const auto = el('input'); auto.type = 'checkbox'; auto.checked = !!spec.autostart; auto.dataset.k = sid + ':autostart';
  const al = el('label'); al.appendChild(auto); al.appendChild(document.createTextNode(' autostart')); c.appendChild(al);
  const ks = secretState(spec.stream_key_secret);
  c.appendChild(el('div', 'mut', 'Stream key secret: ' + (ks === 'exists' ? 'exists in Secrets' : ks === 'missing' ? 'MISSING in Secrets' : ks === 'none' ? 'no secret named' : 'could not check Secrets')));
  const kr = el('div', 'row'); const newkey = el('input'); newkey.type = 'password'; newkey.autocomplete = 'off'; newkey.placeholder = 'new stream key (stored in Secrets, never shown)'; newkey.dataset.k = sid + ':newkey';
  const setkey = el('button', '', 'Store key in Secrets'); kr.appendChild(newkey); kr.appendChild(setkey); c.appendChild(kr);

  const note = el('div', 'msg'); if (notes[sid]) msg(note, notes[sid].t, notes[sid].k);
  const say = (t, k) => { notes[sid] = {t, k}; msg(note, t, k); };

  const save = el('button', '', 'Save changes'); save.disabled = running; if (running) save.title = 'Stop the stream to edit it';
  save.onclick = async () => {
    const body = {page_url: url.value.trim(), audio: audio.value, autostart: auto.checked, rtmp_server: rtmp.value.trim(),
      stream_key_secret: keyname.value.trim(), page_key_secret: pagekey.value.trim(),
      office_feed: feed.checked, audio_upstream: audioup.value.trim(), audio_key_secret: audiokey.value.trim(), youtube_broadcast_id: yt.value.trim()};
    say('saving...', ''); const r = await call('PATCH', API + '/streams/' + encodeURIComponent(sid), body);
    say(r.ok ? 'Saved.' : 'FAILED: ' + errText(r.data, r.status, 'save'), r.ok ? 'ok' : 'bad'); refresh();
  };
  setkey.onclick = async () => {
    const name = keyname.value.trim();
    if (!name || !newkey.value) { say('Enter the secret name above and the key to store.', 'bad'); return; }
    const r = await storeSecret(name, newkey.value, true); newkey.value = '';
    say(r.ok ? 'Key stored under ' + name + '. Press Save changes if you changed the name.' : 'FAILED: ' + r.error, r.ok ? 'ok' : 'bad'); await loadSecrets(); render();
  };

  const bar = el('div', 'row');
  const mk = (label, cls, fn) => { const b = el('button', cls || '', label); b.onclick = () => fn(b); bar.appendChild(b); return b; };
  const realIngest = !spec.rtmp_server || !LOCAL.includes(hostOf(spec.rtmp_server));
  const act = async (verb, label, takeover) => {
    say(label + '...', '');
    const q = verb === 'start' || verb === 'restart' ? '?takeover=' + (takeover ? 'true' : 'false') : '';
    const r = await call('POST', API + '/streams/' + encodeURIComponent(sid) + '/' + verb + q);
    say(r.ok ? label + ': ' + summarize(r.data) : label + ' FAILED: ' + errText(r.data, r.status, label), r.ok ? 'ok' : 'bad');
    delete verifyCache[sid]; refresh();
  };
  const guarded = (verb, label) => mk(label, verb === 'start' ? 'primary' : '', async (b) => {
    if (!realIngest) return act(verb, label, false);
    // armed lives on this button element: a redraw replaces the button and with it the confirmation
    if (b.dataset.armed !== '1') { b.dataset.armed = '1'; b.className = 'armed'; b.textContent = 'Confirm: ' + label + ' "' + sid + '" and take over the live broadcast'; setTimeout(() => { b.dataset.armed = ''; b.className = verb === 'start' ? 'primary' : ''; b.textContent = label; }, 8000); return; }
    b.dataset.armed = ''; act(verb, label, true);
  });
  guarded('start', 'Start');
  mk('Stop', '', () => act('stop', 'Stop', false));
  guarded('restart', 'Restart');
  mk('Verify', '', async (b) => {
    b.disabled = true; say('verifying (about 5 s)...', '');
    const r = await call('GET', API + '/streams/' + encodeURIComponent(sid) + '/verify'); b.disabled = false;
    if (!r.ok) { delete verifyCache[sid]; say('Verify FAILED: ' + errText(r.data, r.status, 'verify'), 'bad'); renderNeeds(); return; }
    verifyCache[sid] = {result: r.data.result, needs: r.data.needs_action || [], at: new Date().toLocaleTimeString()};
    say(r.data.result.ok ? 'Verify: all layers pass.' : 'Verify: not healthy, see the failing layers.', r.data.result.ok ? 'ok' : 'bad'); render();
  });
  mk('Screenshot', '', async () => {
    say('capturing...', '');
    const res = await fetch(API + '/streams/' + encodeURIComponent(sid) + '/screenshot.png').catch(e => null);
    if (!res || !res.ok) { const d = res ? await res.json().catch(() => ({})) : {}; say('Screenshot FAILED: ' + errText(d, res ? res.status : 0, 'screenshot'), 'bad'); return; }
    if (shots[sid]) URL.revokeObjectURL(shots[sid]); shots[sid] = URL.createObjectURL(await res.blob()); say('Screenshot captured ' + new Date().toLocaleTimeString() + '.', 'ok'); render();
  });
  const rm = mk('Remove', 'danger', async (b) => {
    if (b.dataset.armed !== '1') { b.dataset.armed = '1'; b.className = 'armed'; b.textContent = 'Confirm: remove "' + sid + '"'; setTimeout(() => { b.dataset.armed = ''; b.className = 'danger'; b.textContent = 'Remove'; }, 8000); return; }
    b.dataset.armed = ''; say('removing...', '');
    const r = await call('DELETE', API + '/streams/' + encodeURIComponent(sid));
    say(r.ok ? 'Removed.' : 'Remove FAILED: ' + errText(r.data, r.status, 'remove'), r.ok ? 'ok' : 'bad'); refresh();
  });
  rm.disabled = running; if (running) rm.title = 'Stop the stream first';
  bar.insertBefore(save, bar.firstChild);
  c.appendChild(bar); c.appendChild(note);
  if (shots[sid]) { const img = el('img', 'shot'); img.src = shots[sid]; img.alt = 'program output of ' + sid; c.appendChild(img); }
  return c;
}

function hostOf(u) { try { return new URL(u).hostname; } catch (e) { return ''; } }

// The key goes browser -> Secrets app only. Optionally grants agent:obs-studio an unattended read
// (the policy call keeps the secret's current gate setting and only adds this one caller).
async function storeSecret(name, value, grant) {
  const w = await call('POST', SECRETS + '/secrets', {name, value, description: 'OBS Studio stream key'});
  if (!w.ok) return {ok: false, error: errText(w.data, w.status, 'storing the secret')};
  if (grant) {
    await loadSecrets();
    const cur = (secretsList || []).find(s => s.name === name) || {};
    const have = String(cur.auto_approve_for || '').split(',').map(x => x.trim()).filter(Boolean);
    if (!have.includes('agent:obs-studio')) have.push('agent:obs-studio');
    const p = await call('PUT', SECRETS + '/policies/' + encodeURIComponent(name), {auto_approve: !!cur.auto_approve, auto_approve_for: have.join(','), updated_by: 'obs-studio settings', note: 'allow obs-studio to read its stream key'});
    if (!p.ok) return {ok: false, error: 'the key was stored, but allowing obs-studio to read it failed: ' + errText(p.data, p.status, 'policy')};
  }
  return {ok: true};
}

$('host-save').onclick = async () => {
  const v = $('host-select').value; const hm = $('host-msg');
  if (!v) { msg(hm, 'Choose a host first.', 'bad'); return; }
  const r = await call('POST', '/api/apps/obs-studio/config', {config: {remote_host_id: v}});
  hm.dataset.hold = '1'; msg(hm, r.ok ? 'Host saved: ' + v : 'FAILED to save the host: ' + errText(r.data, r.status, 'save host'), r.ok ? 'ok' : 'bad');
  setTimeout(() => { delete hm.dataset.hold; }, 6000); refresh();
};
$('m-save').onclick = async () => {
  const m = $('m-msg');
  const cfg = {monitor_interval_s: parseInt($('m-int').value, 10), auto_restart: $('m-auto').checked, restart_cap_per_hour: parseInt($('m-cap').value, 10)};
  if (!(cfg.monitor_interval_s >= 30) || !(cfg.restart_cap_per_hour >= 0)) { msg(m, 'Interval must be at least 30 s and the cap 0 or more.', 'bad'); return; }
  // Only the RESTRICTIVE part of a change reaches the Mac before the save, and it is saved only if the
  // Mac echoes it back: a saved-but-undelivered restriction would read as protection that is not there.
  // The relaxing part is applied after a successful save, so a failed save never leaves the Mac more
  // permissive than the saved setting (a mixed change, auto-restart on with a lower cap, stays safe).
  const was = monitor || {};
  const apply = (p) => call('POST', API + '/monitor/apply', p);
  const echoed = (a, p) => a.ok && a.data && a.data.agent && a.data.agent.auto_restart === p.auto_restart && a.data.agent.restart_cap_per_hour === p.restart_cap_per_hour;
  const wasOn = was.auto_restart === undefined || was.auto_restart === null ? true : !!was.auto_restart;
  const wasCap = was.restart_cap_per_hour == null ? cfg.restart_cap_per_hour : was.restart_cap_per_hour;
  const first = {auto_restart: wasOn && cfg.auto_restart, restart_cap_per_hour: Math.min(wasCap, cfg.restart_cap_per_hour)};
  const restricts = (wasOn && !cfg.auto_restart) || cfg.restart_cap_per_hour < wasCap;
  let r, note = 'Saved, and the Mac confirms it.';
  if (restricts) {
    const a = await apply(first);
    if (!echoed(a, first)) { m.dataset.hold = '1'; msg(m, 'NOT saved: the Mac did not confirm the restriction (' + (a.ok ? 'its reply did not match' : errText(a.data, a.status, 'apply')) + '). Nothing changed.', 'bad'); setTimeout(() => { delete m.dataset.hold; }, 8000); return; }
  }
  r = await call('POST', '/api/apps/obs-studio/config', {config: cfg});
  if (r.ok && (first.auto_restart !== cfg.auto_restart || first.restart_cap_per_hour !== cfg.restart_cap_per_hour || !restricts)) {
    const full = {auto_restart: cfg.auto_restart, restart_cap_per_hour: cfg.restart_cap_per_hour};
    const a = await apply(full);
    if (!echoed(a, full)) note = 'Saved here, but the Mac did not confirm it yet (' + (a.ok ? 'its reply did not match' : errText(a.data, a.status, 'apply')) + '); the monitor retries at its next check.';
  }
  m.dataset.hold = '1'; msg(m, r.ok ? note : 'FAILED to save: ' + errText(r.data, r.status, 'save monitor settings'), r.ok ? (note.startsWith('Saved, and') ? 'ok' : 'bad') : 'bad');
  setTimeout(() => { delete m.dataset.hold; }, 8000); refresh();
};
$('refresh-btn').onclick = () => { hostsLoaded = false; loadSecrets().then(refresh); };
$('install-btn').onclick = async (ev) => {
  const b = ev.target, hm = $('host-msg'); b.disabled = true; hm.dataset.hold = '1'; msg(hm, 'Starting the install...', '');
  const r = await call('POST', API + '/install'); b.disabled = false;
  msg(hm, r.ok ? 'Install started on the Mac (' + summarize(r.data) + '). The phase shows below as it runs; it can take a minute.' : 'Install FAILED to start: ' + errText(r.data, r.status, 'install'), r.ok ? 'ok' : 'bad');
  setTimeout(() => { delete hm.dataset.hold; }, 90000); refresh();
};
$('a-id').oninput = () => { const k = $('a-keyname'); if (!k.dataset.edited) k.value = $('a-id').value ? 'youtube_stream_key_' + $('a-id').value : ''; };
$('a-keyname').oninput = () => { $('a-keyname').dataset.edited = '1'; };
$('add-btn').onclick = async () => {
  const m = $('add-msg'), id = $('a-id').value.trim(), url = $('a-url').value.trim(), keyname = $('a-keyname').value.trim(), key = $('a-key').value;
  if (!id || !url) { msg(m, 'A name and a page URL are required.', 'bad'); return; }
  if (key && !keyname) { msg(m, 'Give the key a secret name.', 'bad'); return; }
  await loadSecrets();
  if (state && state.streams && state.streams[id]) { msg(m, 'A stream named "' + id + '" already exists. Nothing was changed.', 'bad'); return; }
  if (key && secretState(keyname) === 'exists') { msg(m, 'A secret named "' + keyname + '" already exists, and Add never overwrites a stored key. Pick another secret name, or rotate that key from its stream row.', 'bad'); return; }
  if (key) { msg(m, 'Storing the key in Secrets...', ''); const s = await storeSecret(keyname, key, $('a-grant').checked); $('a-key').value = ''; if (!s.ok) { msg(m, 'FAILED: ' + s.error, 'bad'); return; } }
  const spec = {id, page_url: url, audio: $('a-audio').value, autostart: $('a-auto').checked};
  if (keyname) spec.stream_key_secret = keyname;
  if ($('a-pagekey').value.trim()) spec.page_key_secret = $('a-pagekey').value.trim();
  if ($('a-audioup').value.trim()) spec.audio_upstream = $('a-audioup').value.trim();
  if ($('a-audiokey').value.trim()) spec.audio_key_secret = $('a-audiokey').value.trim();
  if ($('a-yt').value.trim()) spec.youtube_broadcast_id = $('a-yt').value.trim();
  msg(m, 'Adding...', '');
  const r = await call('POST', API + '/streams', spec);
  msg(m, r.ok ? 'Added "' + id + '". ' + ((r.data.result || {}).page_key || '') : 'FAILED: ' + errText(r.data, r.status, 'add'), r.ok ? 'ok' : 'bad');
  if (r.ok) ['a-id', 'a-url', 'a-yt', 'a-keyname', 'a-pagekey', 'a-audioup', 'a-audiokey'].forEach(x => $(x).value = '');
  await loadSecrets(); refresh();
};

loadSecrets().then(refresh);
pollTimer = setInterval(refresh, 10000);
</script></body></html>
"""
