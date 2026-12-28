// Checks of the scanner part of frontend/app.js, run by tests/test_scanner_frontend.py:
//   gjs tests/scanner_frontend_harness.js <path to the frontend folder>
// (gjs, because this machine has no node.) The real app.js is loaded with a small stand-in
// for the page (document, fetch, timers) and the scanner functions are driven against a
// fake server. No network, no real page. Every name and address here is invented.
const GLib = imports.gi.GLib;
const System = imports.system;

const FRONTEND = ARGV[0];
const read = name => new TextDecoder().decode(GLib.file_get_contents(`${FRONTEND}/${name}`)[1]);
const appSrc = read('app.js');
const htmlSrc = read('index.html');

let failures = 0;
let checks = 0;
function ok(cond, what) {
  checks++;
  if (!cond) { failures++; print(`FAIL: ${what}`); }
}
function eq(a, b, what) {
  const sa = JSON.stringify(a), sb = JSON.stringify(b);
  ok(sa === sb, `${what}\n      got      ${sa}\n      expected ${sb}`);
}

// ── stand-in page ────────────────────────────────────────────────
const created = [];
const doc = { activeElement: null, byId: new Map() };
const camel = s => s.replace(/-([a-z])/g, (_, c) => c.toUpperCase());

function matches(el, sel) {
  const parts = sel.match(/\.[\w-]+|\[data-[\w-]+(?:="[^"]*")?\]/g);
  if (!parts || parts.join('') !== sel) throw new Error(`selector not supported by the harness: ${sel}`);
  for (const p of parts) {
    if (p[0] === '.') { if (!el._classes.includes(p.slice(1))) return false; continue; }
    const m = p.match(/^\[data-([\w-]+)(?:="([^"]*)")?\]$/);
    const v = el.dataset[camel(m[1])];
    if (v === undefined) return false;
    if (m[2] !== undefined && v !== m[2]) return false;
  }
  return true;
}

class El {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.children = []; this.parentNode = null; this._attrs = {}; this.dataset = {};
    this._classes = []; this._text = ''; this.style = {}; this.hidden = false; this.disabled = false;
    this.checked = false; this.value = ''; this._listeners = {}; this.scrollTop = 0;
    this.selectionStart = null; this.selectionEnd = null;
    created.push(this);
  }
  get className() { return this._classes.join(' '); }
  set className(v) { this._classes = String(v).split(/\s+/).filter(Boolean); }
  get classList() {
    const self = this;
    return {
      add(c) { if (!self._classes.includes(c)) self._classes.push(c); },
      remove(c) { self._classes = self._classes.filter(x => x !== c); },
      contains(c) { return self._classes.includes(c); },
      toggle(c, force) {
        const want = force === undefined ? !self._classes.includes(c) : !!force;
        if (want) this.add(c); else this.remove(c);
        return want;
      },
    };
  }
  get textContent() { return this._text + this.children.map(c => c.textContent).join(''); }
  set textContent(v) { for (const c of this.children) c.parentNode = null; this.children = []; this._text = String(v); }
  set innerHTML(v) { throw new Error('innerHTML must not be used by the scanner page'); }
  get innerHTML() { throw new Error('innerHTML must not be read by the scanner page'); }
  appendChild(c) {
    if (!(c instanceof El)) throw new Error('only elements may be appended');
    if (c.parentNode) c.parentNode.children = c.parentNode.children.filter(x => x !== c);
    c.parentNode = this; this.children.push(c); return c;
  }
  append(...nodes) { for (const n of nodes) this.appendChild(n); }
  setAttribute(k, v) { if (k === 'hidden') this.hidden = true; this._attrs[k] = String(v); }
  getAttribute(k) { return k in this._attrs ? this._attrs[k] : null; }
  hasAttribute(k) { return k === 'hidden' ? this.hidden : k in this._attrs; }
  removeAttribute(k) { if (k === 'hidden') this.hidden = false; delete this._attrs[k]; }
  addEventListener(type, fn) { (this._listeners[type] = this._listeners[type] || []).push(fn); }
  fire(type, extra) {
    const ev = Object.assign({ type, target: this }, extra || {});
    for (let el = this; el; el = el.parentNode) for (const fn of (el._listeners[type] || [])) fn(ev);
  }
  contains(el) { for (let e = el; e; e = e.parentNode) if (e === this) return true; return false; }
  closest(sel) { for (let e = this; e; e = e.parentNode) if (matches(e, sel)) return e; return null; }
  querySelectorAll(sel) {
    const out = [];
    const walk = el => { for (const c of el.children) { if (matches(c, sel)) out.push(c); walk(c); } };
    walk(this); return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  focus(options) { doc.activeElement = this; this.focusOptions = options || null; }
  setSelectionRange(a, b) { this.selectionStart = a; this.selectionEnd = b; }
  scrollIntoView() {}
}

doc.createElement = tag => new El(tag);
doc.getElementById = id => doc.byId.get(id) || null;
doc.addEventListener = () => {};
doc.querySelectorAll = () => [];

// Page elements: every tag with an id inside the scanner tab of the real index.html.
const tabStart = htmlSrc.indexOf('id="stab-scanner"');
const tabEnd = htmlSrc.indexOf('<!-- ── History Tab');
ok(tabStart > 0 && tabEnd > tabStart, 'scanner tab block found in index.html');
const tabHtml = htmlSrc.slice(htmlSrc.lastIndexOf('<', tabStart), tabEnd);
for (const m of tabHtml.matchAll(/<([a-z0-9]+)\b([^>]*)>/g)) {
  const idm = m[2].match(/\bid="([^"]+)"/);
  if (!idm) continue;
  const el = new El(m[1]);
  const cls = m[2].match(/\bclass="([^"]+)"/);
  if (cls) el.className = cls[1];
  if (/\shidden(\s|$|>)/.test(m[2] + ' ')) el.hidden = true;
  if (/\sdisabled(\s|$)/.test(m[2] + ' ')) el.disabled = true;
  if (m[1] === 'select') el.value = 'auto';
  doc.byId.set(idm[1], el);
}
const panel = new El('div'); doc.byId.set('settings-panel', panel);
const $ = id => doc.byId.get(id);
$('stab-scanner').classList.add('active');
// The result rows live inside #scan-results in the real page; make that true here too.
created.length = 0;

// ── stand-in timers ──────────────────────────────────────────────
const timers = new Map();
let nextTimer = 1;
const fakeSetTimeout = (fn, ms) => { const id = nextTimer++; timers.set(id, { fn, ms }); return id; };
const fakeClearTimeout = id => { timers.delete(id); };
const timersOf = ms => Array.from(timers.entries()).filter(([, t]) => t.ms === ms);
async function flush() { for (let i = 0; i < 60; i++) await null; }
async function runTimers(ms) {
  for (const [id, t] of timersOf(ms)) { timers.delete(id); t.fn(); }
  await flush();
}

class FakeAbort {
  constructor() { this.signal = { aborted: false, _fns: [] }; }
  abort() { this.signal.aborted = true; for (const fn of this.signal._fns) fn(); }
}

// ── stand-in server ──────────────────────────────────────────────
const server = { calls: [], handler: null, hang: false };
function fakeFetch(url, opts) {
  const call = { url, method: (opts && opts.method) || 'GET', body: opts && opts.body ? JSON.parse(opts.body) : undefined, headers: (opts && opts.headers) || {} };
  server.calls.push(call);
  if (server.hang && opts && opts.signal) {
    return new Promise((_, reject) => opts.signal._fns.push(() => reject({ name: 'AbortError', message: 'aborted' })));
  }
  let r;
  try { r = server.handler(call); } catch (e) { return Promise.reject(e); }
  const status = r.status;
  return Promise.resolve({
    ok: status >= 200 && status < 300, status,
    body: r.stream ? { getReader: () => r.stream } : null,
    json: r.notJson ? () => Promise.reject(new Error('not json')) : () => Promise.resolve(JSON.parse(JSON.stringify(r.body))),
  });
}

const storage = () => { const m = new Map(); return { getItem: k => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, String(v)), removeItem: k => m.delete(k), _m: m }; };
const session = storage();
const consoleLog = { errors: [], warns: [] };
const fakeConsole = { log() {}, info() {}, debug() {}, warn: (...a) => consoleLog.warns.push(a.join(' ')), error: (...a) => consoleLog.errors.push(a.map(String).join(' ')) };

const App = new Function('window', 'document', 'fetch', 'sessionStorage', 'localStorage', 'setTimeout', 'clearTimeout',
  'AbortController', 'console', 'requestAnimationFrame', 'setInterval', 'clearInterval',
  `${appSrc}\n;return App;`)({}, doc, fakeFetch, session, storage(), fakeSetTimeout, fakeClearTimeout, FakeAbort, fakeConsole,
  () => { throw new Error('requestAnimationFrame not expected'); },
  () => { throw new Error('setInterval must not be used by the scanner'); }, () => {});

const toasts = [];
App._toast = msg => toasts.push(msg);
App._updateAuthBadge = () => {};
App._renderCameraGrid = () => {};
App._openAuthModal = () => {};
App.adminToken = 'test-token';
App._scanBindEvents();

// ── test data ────────────────────────────────────────────────────
const NETWORKS = { networks: [
  { cidr: '10.9.1.0/24', interface: 'eth-a', source: 'interface', addresses: 254, selected: true },
  { cidr: '10.9.0.0/21', interface: 'eth-a', source: 'route', addresses: 2046, selected: true },
  { cidr: '10.7.7.0/24', interface: '', source: 'cameras', addresses: 254, selected: false },
], limit: 4096 };

const ch = (number, o) => Object.assign({ number, name: `Gate ${number}`, name_source: 'device', suggested_name: `Gate_${number}`,
  online: true, codec: 'H.265', resolution: '1920x1080', stream_path: `/Streaming/Channels/${number}01`, camera_ip: `10.9.8.${100 + number}`, configured_as: null }, o || {});
const dev = (ip, kind, o) => Object.assign({ ip, kind, vendor: 'hikvision', model: 'NVR-X', name: '', name_source: 'device', http_port: 80,
  https: false, rtsp_port: 554, found_by: ['port-sweep'], state: 'read', message: '', login_label: 'stored login 1', behind_recorder: null, channels: [] }, o || {});

// A recorder that reports which channels are online, and one that does not (online: null).
const RECORDER = dev('10.9.8.5', 'recorder', { name: 'Main recorder', channels: [
  ch(1), ch(2, { name: 'Yard', suggested_name: 'Yard' }), ch(3, { online: false }), ch(4, { configured_as: 'Dock_4' }),
] });
const SILENT_RECORDER = dev('10.9.8.6', 'recorder', { vendor: 'dahua', name: 'Yard recorder', channels: [
  ch(1, { online: null, name: 'Gate east', suggested_name: 'Gate_east', stream_path: '/cam/realmonitor?channel=1&subtype=0', camera_ip: null }),
  ch(2, { online: null, name: 'Store', suggested_name: 'Store', stream_path: '/cam/realmonitor?channel=2&subtype=0', camera_ip: null }),
] });
const ALL = [RECORDER, SILENT_RECORDER];

function job(state, phase, devices, o) {
  return Object.assign({ job_id: 'job-1', state, phase, started_at: 1, elapsed_sec: 3.2, deadline_sec: 30,
    progress: { hosts_total: 508, hosts_swept: 254, devices_found: devices.length, devices_identified: 0, devices_read: 0, devices_to_read: 0 },
    summary: { recorders: 2, cameras: 0, channels: 6, online: 3, already_added: 1, need_attention: 0 }, warnings: [], devices }, o || {});
}

const scanState = () => App._scan;
const rows = () => $('scan-results').querySelectorAll('.scan-ch-row');
const rowOf = key => rows().find(r => r.dataset.scanKey === key);
const boxOf = key => rowOf(key).querySelector('[data-scan-role="check"]');
const inputOf = key => rowOf(key).querySelector('[data-scan-role="name"]');
const selected = () => Array.from(scanState().selected).sort();
const resetServer = handler => { server.calls = []; server.handler = handler; server.hang = false; };
const requests = () => server.calls.map(c => `${c.method} ${c.url}`);

// Put the page into "scan job-1 has ended with these devices".
async function showFinished(devices) {
  let current = job('done', 'done', devices);
  resetServer(c => {
    if (c.url === '/api/scanner/networks') return { status: 200, body: NETWORKS };
    if (c.url === '/api/scanner/scans' && c.method === 'POST') return { status: 202, body: { job_id: 'job-1' } };
    if (c.url === '/api/scanner/scans/job-1') return { status: 200, body: current };
    return { status: 404, body: { detail: 'nope' } };
  });
  App._scanClear();
  $('btn-scan-start').fire('click');
  await flush();
  return { set: next => { current = next; } };
}

async function main() {
  // ── what a start request holds ────────────────────────────────
  eq(App._scanStartBody(['10.9.8.0/24'], '', '', '', 'auto', true), { body: { targets: ['10.9.8.0/24'], read_cameras: 'auto' } },
    'the chosen "automatic" is sent, not left to the server\'s own setting');
  eq(App._scanStartBody(['x'], '', '', '', 'none', true).body.read_cameras, 'none', 'read_cameras none is sent');
  eq(App._scanStartBody(['x'], '', '', '', 'all', true).body.read_cameras, 'all', 'read_cameras all is sent');
  eq(App._scanStartBody(['x'], '', '', '', 'bogus', true), { body: { targets: ['x'] } }, 'an unknown read_cameras word is not sent');
  const noneOption = (htmlSrc.match(/<option value="none">([^<]*)</) || [])[1] || '';
  ok(noneOption !== '' && !/do not log in/i.test(noneOption), `the "none" choice does not promise that nothing is logged into (${noneOption})`);

  // ── address total of the ticked networks: the union, as the server counts ──
  const net = (cidr, addresses) => ({ cidr, addresses });
  eq(App._scanAddressTotal([net('10.9.1.0/24', 254), net('10.9.0.0/21', 2046)]), 2046, 'a network inside another ticked one is counted once');
  eq(App._scanAddressTotal([net('10.9.0.0/21', 2046), net('10.9.1.0/24', 254)]), 2046, 'whatever the order');
  eq(App._scanAddressTotal([net('10.9.1.0/24', 254), net('10.9.0.0/20', 4094)]), 4094, 'a /24 inside a /20: 4094, within the limit');
  eq(App._scanAddressTotal([net('10.9.1.0/24', 254), net('10.9.8.0/24', 254)]), 508, 'networks that do not touch are added up');
  eq(App._scanAddressTotal([net('10.9.1.0/24', 254), net('10.9.1.0/24', 254)]), 254, 'the same network twice counts once');
  eq(App._scanAddressTotal([net('10.9.1.7/32', 1), net('10.9.1.0/24', 254), net('odd text', 9)]), 263, 'one address inside a network; unreadable text is counted as given');
  eq(App._scanAddressTotal(undefined), 0, 'no list');
  eq(App._scanCidrRange('10.9.1.74/24'), { start: 168362240, end: 168362495 }, 'range of a network written with a host address');
  eq(App._scanCidrRange('300.1.1.1/24'), null, 'not an address');

  resetServer(c => (c.url === '/api/scanner/networks' ? { status: 200, body: NETWORKS } : { status: 404, body: {} }));
  App._openScannerTab();
  await flush();
  ok($('scan-net-total').textContent.startsWith('2046 addresses ticked'), `default ticks: the total is the union (${$('scan-net-total').textContent})`);
  ok(!$('scan-net-total').classList.contains('is-error'), 'no warning for the server\'s own default choice');
  scanState().networks = [net('10.9.1.0/24', 254), net('10.9.0.0/20', 4094)];
  App._scanRenderNetTotal();
  ok(!$('scan-net-total').classList.contains('is-error') && $('scan-net-total').textContent.startsWith('4094 '),
    `interface network inside an on-link /20: no false "untick a network" (${$('scan-net-total').textContent})`);
  scanState().networks = [net('10.9.0.0/20', 4094), net('10.20.0.0/24', 254)];
  App._scanRenderNetTotal();
  ok($('scan-net-total').classList.contains('is-error') && $('scan-net-total').textContent.includes('4348'), 'really too many addresses are still warned about');
  scanState().networks = NETWORKS.networks;

  // ── bulk select: channels whose device does not report online state ──
  await showFinished(ALL);
  eq(rows().length, 6, 'both recorders are on the page');
  $('btn-scan-select-new').fire('click');
  eq(selected(), ['10.9.8.5|1', '10.9.8.5|2', '10.9.8.6|1', '10.9.8.6|2'],
    'select all: online channels and channels with unknown state; not the offline one, not the added one');
  $('btn-scan-select-none').fire('click');
  $('scan-results').querySelectorAll('[data-scan-action="select-item"]')[1].fire('click');
  eq(selected(), ['10.9.8.6|1', '10.9.8.6|2'], 'the per-recorder button ticks channels with unknown state too');
  eq(toasts.filter(t => /Nothing/.test(t)), [], 'no "nothing to select" message when rows were ticked');
  $('btn-scan-select-none').fire('click');

  // ── bulk select acts only on rows the search shows ────────────
  $('scan-filter').value = 'yard'; $('scan-filter').fire('input');
  eq(rows().filter(r => !r.hidden).map(r => r.dataset.scanKey), ['10.9.8.5|2', '10.9.8.6|1', '10.9.8.6|2'], 'search: three rows shown (name or recorder name)');
  $('btn-scan-select-new').fire('click');
  eq(selected(), ['10.9.8.5|2', '10.9.8.6|1', '10.9.8.6|2'], 'select all ticks only the rows the search shows');
  eq($('btn-scan-add').textContent, 'Add selected (3)', 'and the Add button counts those');
  $('btn-scan-select-none').fire('click');
  $('scan-filter').value = 'store'; $('scan-filter').fire('input');
  $('scan-results').querySelectorAll('[data-scan-action="select-item"]')[1].fire('click');
  eq(selected(), ['10.9.8.6|2'], 'the per-recorder button, too, ticks only rows the search shows');
  $('btn-scan-select-none').fire('click');
  $('scan-filter').value = ''; $('scan-filter').fire('input');
  $('btn-scan-select-new').fire('click');
  eq(selected().length, 4, 'without a search text all rows count again');
  $('btn-scan-select-none').fire('click');

  // ── a redraw puts the cursor back without scrolling the list ──
  const page = await showFinished([RECORDER]);
  const field = inputOf('10.9.8.5|1');
  field.value = 'North_Gate'; field.focus(); field.setSelectionRange(3, 3); field.fire('input');
  page.set(job('done', 'done', ALL));
  await App._scanRefreshJob();
  ok(doc.activeElement === inputOf('10.9.8.5|1') && doc.activeElement !== field, 'the list was redrawn and the cursor is back in the same field');
  eq(doc.activeElement.focusOptions, { preventScroll: true }, 'the cursor is put back without scrolling the list to it');

  // ── after "Add selected" the counts follow the server's job ───
  const afterAdd = await showFinished(ALL);
  boxOf('10.9.8.5|1').checked = true; boxOf('10.9.8.5|1').fire('change');
  boxOf('10.9.8.6|1').checked = true; boxOf('10.9.8.6|1').fire('change');
  const added = JSON.parse(JSON.stringify(ALL));
  added[0].channels[0].configured_as = 'Gate_1';
  added[1].channels[0].configured_as = 'Gate_east';
  resetServer(c => {
    if (c.url === '/api/scanner/scans/job-1/add') {
      return { status: 200, body: { results: c.body.items.map(i => ({ ip: i.ip, channel: i.channel, name: i.name, status: 'added', detail: '' })) } };
    }
    if (c.url === '/api/scanner/scans/job-1') {
      return { status: 200, body: job('done', 'done', added, { summary: { recorders: 2, cameras: 0, channels: 6, online: 3, already_added: 3, need_attention: 0 } }) };
    }
    return { status: 404, body: {} };
  });
  $('btn-scan-add').fire('click');
  await flush();
  eq(requests(), ['POST /api/scanner/scans/job-1/add', 'GET /api/scanner/scans/job-1'], 'after adding, the job is fetched once more');
  ok($('scan-count').textContent.includes('3 already added'), `the summary line counts the cameras just added (${$('scan-count').textContent})`);
  const headers = $('scan-results').querySelectorAll('.scan-item-header').map(h => h.textContent);
  ok(headers[0].includes('2 already added') && headers[1].includes('1 already added'), `each recorder counts them too (${headers.join(' | ')})`);
  eq(rowOf('10.9.8.5|1').querySelector('.scan-ch-result').textContent, 'Added', 'the answer on the row stays');
  eq(timers.size, 0, 'no timer left after adding');
  eq(scanState().polling, false, 'and the page is not left in "scanning"');
  eq($('btn-scan-start').textContent, 'Start scan', 'the start button is as before');

  // the refresh failing changes nothing on the page
  await showFinished(ALL);
  boxOf('10.9.8.5|2').checked = true; boxOf('10.9.8.5|2').fire('change');
  resetServer(c => {
    if (c.url === '/api/scanner/scans/job-1/add') {
      return { status: 200, body: { results: c.body.items.map(i => ({ ip: i.ip, channel: i.channel, name: i.name, status: 'added', detail: '' })) } };
    }
    throw new Error('connection refused');
  });
  $('btn-scan-add').fire('click');
  await flush();
  eq(rowOf('10.9.8.5|2').querySelector('.scan-ch-result').textContent, 'Added', 'a failed refresh leaves the row answers');
  ok($('scan-status').textContent.includes('1 added'), `and the result message (${$('scan-status').textContent})`);

  // ── contact lost before the first answer (page reload while the server restarts) ──
  App._scanClear();
  scanState().jobId = null;
  session.setItem('rapidalert_scan_job', 'job-7');
  let down = true;
  resetServer(c => {
    if (c.url === '/api/scanner/networks') return { status: 200, body: NETWORKS };
    if (c.url === '/api/scanner/scans/job-7' && !down) return { status: 200, body: job('done', 'done', [RECORDER], { job_id: 'job-7' }) };
    throw new Error('connection refused');
  });
  App._openScannerTab();
  await flush();
  for (let i = 0; i < 6; i++) await runTimers(700);
  ok($('scan-status').textContent.includes('Show scan again'), `after the failed polls the page points at the button (${$('scan-status').textContent})`);
  eq($('btn-scan-start').textContent, 'Show scan again', 'and the button really has that text, though no row was ever shown');
  eq(scanState().job, null, '(no job was ever received)');
  down = false;
  server.calls = [];
  $('btn-scan-start').fire('click');
  await flush();
  eq(requests(), ['GET /api/scanner/scans/job-7'], 'pressing it shows the stored scan; no new scan is started');
  eq(rows().length, 4, 'the scan is on the page');
  eq($('btn-scan-start').textContent, 'Start scan', 'a finished scan: the button starts a new one again');

  // ── live picture of a channel ─────────────────────────────────
  const shown = []; const revoked = [];
  globalThis.Blob = class { constructor(parts) { this.bytes = Array.from(parts[0]); } };
  globalThis.URL = { createObjectURL: b => { shown.push(b.bytes); return `blob:${shown.length}`; }, revokeObjectURL: u => revoked.push(u) };
  await showFinished(ALL);
  let feed = null; let refuse = null;
  const makeFeed = () => { const f = { waiting: [], queue: [] };
    f.push = r => { if (f.waiting.length) f.waiting.shift()(r); else f.queue.push(r); };
    f.read = () => (f.queue.length ? Promise.resolve(f.queue.shift()) : new Promise(res => f.waiting.push(res)));
    return f; };
  const jobHandler = server.handler;
  server.handler = c => {
    if (!c.url.includes('/preview?')) return jobHandler(c);
    if (refuse) return refuse;
    feed = makeFeed();
    return { status: 200, stream: feed };
  };
  const viewKey = '10.9.8.5|1';
  const viewOf = key => rowOf(key).querySelector('[data-scan-role="view"]');
  server.calls = [];
  viewOf(viewKey).fire('click', { target: viewOf(viewKey) });
  await flush();
  eq(requests(), ['GET /api/scanner/scans/job-1/preview?ip=10.9.8.5&channel=1'], 'View asks for the picture of that channel');
  ok(server.calls[0].headers.Authorization, 'with the sign-in header');
  ok(!$('scan-view').hidden && $('scan-view-title').textContent.includes('Gate 1'), 'the picture box opens with the name');
  feed.push({ done: false, value: new Uint8Array([0, 0, 0, 2, 7]) });
  await flush();
  eq(shown, [], 'half a picture is not shown');
  feed.push({ done: false, value: new Uint8Array([8, 0, 0, 0, 1, 9, 0, 0]) });
  await flush();
  eq(shown, [[9]], 'of two pictures that came together the newest is shown');
  ok($('scan-view-note').hidden, 'and the note goes away');
  feed.push({ done: false, value: new Uint8Array([0, 1, 5]) });
  await flush();
  eq(shown, [[9], [5]], 'a length cut in two is put together');
  eq(revoked, ['blob:1'], 'the picture before is let go');
  const firstView = App._scanView;
  viewOf('10.9.8.6|1').fire('click', { target: viewOf('10.9.8.6|1') });
  await flush();
  ok(firstView.ctl.signal.aborted, 'another View ends the first picture');
  feed.push({ done: true });
  await flush();
  ok(!$('btn-scan-view-again').hidden && $('scan-view-note').textContent.includes('stopped'), 'a picture that ends says so and can be shown again');
  refuse = { status: 502, body: { detail: 'No picture came from this camera.' } };
  $('btn-scan-view-again').fire('click');
  await flush();
  ok($('scan-view-note').textContent.includes('No picture came'), 'the reason of the server is shown');
  rowOf(viewKey).querySelector('.scan-ch-name').fire('click', { target: rowOf(viewKey).querySelector('.scan-ch-name') });
  await flush();
  eq(App._scanView.key, viewKey, 'a click on the name shows that camera too');
  const lastView = App._scanView;
  App._scanPanelClosed();
  ok($('scan-view').hidden && lastView.ctl.signal.aborted, 'closing the settings closes the picture');

  // ── the server no longer keeps a scan that was running ────────
  App._scanClear();
  let gone = false;
  resetServer(c => {
    if (c.url === '/api/scanner/scans' && c.method === 'POST') return { status: 202, body: { job_id: 'job-8' } };
    if (c.url === '/api/scanner/scans/job-8') {
      return gone ? { status: 404, body: { detail: 'not known' } } : { status: 200, body: job('running', 'read', [RECORDER], { job_id: 'job-8' }) };
    }
    return { status: 404, body: {} };
  });
  $('btn-scan-start').fire('click');
  await flush();
  ok($('scan-progress-wrap').classList.contains('is-running') && $('scan-phase').textContent.startsWith('Reading names'), 'running: the progress block says so');
  gone = true;
  await runTimers(700);
  ok($('scan-status').textContent.includes('no longer keeps this scan'), 'the page says the scan is gone');
  eq($('scan-phase').textContent, 'Scan failed', 'and the progress block no longer shows the running phase');
  ok(!$('scan-progress-wrap').classList.contains('is-running') && $('scan-progress-wrap').classList.contains('is-failed'), 'nor the running colour');
  eq(timers.size, 0, 'no timer left');
  eq($('btn-scan-start').textContent, 'Start scan', 'the button starts a new scan');

  // ── the location facts next to a camera's name in the camera table ────────
  const cameraRow = cam => {
    const cell = new El('td');
    const part = (tag, cls) => { const el = new El(tag); el.className = cls; cell.append(el); return el; };
    const row = { facts: part('span', 'loc-facts'), input: part('input', 'loc-pick'), about: part('div', 'loc-about') };
    row.input.dataset.locCam = cam;
    App._locFillCameraInput(row.input);
    return row;
  };
  App._locSetData({ locations: [], cameras: {} });
  eq(cameraRow('Yard').facts.textContent, '', 'no list uploaded yet: nothing is said about the location');
  App._locSetData({
    locations: [{ location_id: 'L-1', name: 'Store', type: 'ROOM', description: 'store' },
                { location_id: 'L-2', name: 'Ramp', type: '', description: '<b>North</b> side' }],
    cameras: { Yard: 'L-1', Dock: 'L-2' },
  });
  const yard = cameraRow('Yard'), dock = cameraRow('Dock');
  eq([yard.facts.textContent, yard.input.value, yard.about.textContent], ['ROOM · L-1', 'Store', ''], 'type and ID; a description that repeats the name is left out');
  eq([dock.facts.textContent, dock.about.textContent], ['L-2', '<b>North</b> side'], 'no type: the ID alone; text of the file stays text');
  eq(cameraRow('Gate').facts.textContent, 'No location', 'a camera without a location says so');
  resetServer(() => ({ status: 200, body: { status: 'ok' } }));
  yard.input.value = 'Ramp';
  await App._locOnCameraPick(yard.input);
  eq(yard.facts.textContent, 'L-2', 'another location picked: the facts follow');
  yard.input.value = '';
  await App._locOnCameraPick(yard.input);
  eq([yard.facts.textContent, yard.about.textContent], ['No location', ''], 'location taken away: the facts go');

  // ── picture stream under the video ─────────────────────────────
  // Firefox reports an error when a picture's address is cleared; that must not reopen the stream.
  {
    const img = new El('img'), eid = App._eid('Yard');
    img.isConnected = true;
    Object.defineProperty(img, 'src', { get() { return this.getAttribute('src') || ''; }, set(v) { this.setAttribute('src', v); } });
    doc.byId.set(`cam-card-img-${eid}`, img);
    const wanted = App._streamWanted;
    App._streamWanted = () => true;
    App._attachMjpegStream('Yard');
    ok(img.src.includes('/stream'), 'the picture stream is attached');
    img.onerror(); await runTimers(1500);
    ok(img.src.includes('&retry='), 'a stream that broke is tried again');
    App._detachDirectStream('Yard');
    img.onerror(); await runTimers(1500);
    eq(img.getAttribute('src'), null, 'a stream that was closed on purpose stays closed');
    App._streamWanted = wanted;
    doc.byId.delete(`cam-card-img-${eid}`);
  }

  eq(consoleLog.errors, [], 'no error was logged by the page code');
}

const loop = new GLib.MainLoop(null, false);
let exitCode = 0;
main().then(() => {
  print(`${checks} checks, ${failures} failed`);
  exitCode = failures ? 1 : 0;
  loop.quit();
}, e => {
  print(`HARNESS ERROR: ${e}\n${e && e.stack}`);
  print(`${checks} checks so far, ${failures} failed`);
  exitCode = 2;
  loop.quit();
});
loop.run();
System.exit(exitCode);
