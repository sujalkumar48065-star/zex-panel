/* Headless smoke test: run the real page scripts against a small DOM stub and
   a canned API, and report any runtime error during boot and first render. */
'use strict';
const fs = require('fs');
const vm = require('vm');

function makeEl(tag) {
  const el = {
    tagName: (tag || 'div').toUpperCase(),
    id: '', className: '', innerHTML: '', textContent: '', value: '',
    checked: false, disabled: false, readOnly: false, title: '', placeholder: '',
    style: {}, dataset: {}, options: [], files: null, scrollTop: 0, scrollHeight: 0,
    children: [], _q: {},
    classList: {
      add() {}, remove() {}, toggle() {}, contains() { return false; },
    },
    addEventListener() {}, removeEventListener() {}, append() {}, appendChild() {},
    remove() {}, setAttribute() {}, getAttribute() { return null; },
    focus() {}, select() {}, click() {}, reset() {}, setSelectionRange() {},
    querySelector(sel) {
      if (!el._q[sel]) el._q[sel] = makeEl('div');
      return el._q[sel];
    },
    querySelectorAll(sel) {
      // enough rows for the render loops that index into them
      const n = /health-row/.test(sel) ? 5 : /check-row/.test(sel) ? 4
        : /\.metric\b/.test(sel) ? 4 : 0;
      if (!el._q['all' + sel]) {
        el._q['all' + sel] = Array.from({ length: n }, () => makeEl('div'));
      }
      return el._q['all' + sel];
    },
  };
  return el;
}

function buildDom(html) {
  const byId = new Map();
  for (const m of html.matchAll(/id="([^"]+)"/g)) byId.set(m[1], makeEl('div'));
  const document = {
    readyState: 'complete',
    hidden: false,
    getElementById: (id) => byId.get(id) || (byId.set(id, makeEl('div')), byId.get(id)),
    createElement: (t) => makeEl(t),
    querySelector: () => null,
    querySelectorAll: (sel) => {
      if (sel === '.page') {
        return [...byId.keys()].filter((k) => k.indexOf('page-') === 0).map((k) => byId.get(k));
      }
      if (sel === '.nav button') return [];
      if (sel === '.tab' || sel === '.tabpane') return [];
      return [];
    },
    addEventListener() {},
    body: makeEl('body'),
  };
  return { document, byId };
}

const now = Math.floor(Date.now() / 1000);
const state = {
  projects: [
    { id: 'p1', name: 'Bot One', managed: true, status: 'RUNNING', runtime: 'worker',
      type: 'Worker', entry: 'main.py', start_cmd: 'python -u main.py', pid: 111,
      port: 8100, file_count: 3, uptime_s: 600, desired_state: 'running',
      last_build: { at: now - 100, ok: true } },
    { id: 'p2', name: 'Site', managed: true, status: 'SERVING', runtime: 'static',
      type: 'Static', entry: 'index.html', file_count: 1, desired_state: 'stopped' },
  ],
  stats: {}, logs: [{ t: now - 5, level: 'INFO', msg: 'hello event' }],
  settings: { node_watchdog: true }, endpoints: [],
};
const ab = {
  enabled: true, active: 'a',
  slots: {
    a: { ref: 'o/a', role: 'active', status: 'RUNNING', started: now - 3600, stop_at: now + 3600, age_s: 3600, remaining_s: 3600, last_seen: now - 10, live: true },
    b: { ref: 'o/b', role: 'standby', status: 'COMPLETE', started: 0, age_s: 0, remaining_s: 0, last_seen: now - 500, live: false },
  },
  handover: null, history: [], settings: { rotate_after_s: 42600, session_max_s: 43200, retry_limit: 3, retry_gap_s: 300, verify_timeout_s: 600 },
  ref_a: 'o/a', ref_b: 'o/b', cool_left: 0,
};
const sys = {
  panel: { version: '15.16.30' }, cpu_pct: 12, cpu: { count: 2 },
  memory: { total: 4e9, used: 1e9, pct: 25 }, disk: { total: 1e10, used: 2e9, pct: 20 },
  net_kbps: 30, node: { url: 'https://n', online: true, at: now - 10, host: 'h' },
  kaggle: { status: 'RUNNING' },
};
const routes = [
  [/\/api\/v1\/state/, state],
  [/\/api\/v1\/runtime\/sessions\/verify/, { ok: false, verdict: 'node-offline', detail: 'node not connected', ms: 1, summary: ab }],
  [/\/api\/v1\/runtime\/sessions/, ab],
  [/\/api\/v1\/system/, sys],
  [/\/api\/v1\/lanes/, { lanes: [], hosts: [], at: 0, node: 0, channels: {}, live: [] }],
  [/\/api\/v1\/node\/health/, { ok: true, host: 'd056c8599706', cores: 4, load: [0.0, 0.0058, 0.0649], mem_total: 3.3e10, mem_available: 3.2e10, disk_total: 8.7e12, disk_free: 2.7e12, uptime_s: 34000, project_count: 5, projects: { a: {}, b: {} } }],
  [/\/api\/v1\/logs(\?|$)/, { logs: [{ t: 1, level: 'INFO', msg: 'panel line' }], held: 1 }],
  [/\/api\/v1\/bots\/kaggle-node\/logs/, { logs: [{ t: 1, level: 'INFO', msg: 'node line' }], source: 'panel', online: false }],
  [/\/api\/v1\/bots/, { bots: [{ id: 'kaggle-node', name: 'Node', runtime: 'external', status: 'STALE', reachable: false, last_seen: 0 }] }],
  [/\/api\/v1\/settings/, { settings: { ntfy_topic: '', announcement: '', kaggle_ref: 'o/a', kaggle_ref_b: 'o/b' } }],
  [/\/api\/v1\/2fa/, { enabled: false }],
  [/\/api\/v1\/auth\/devices/, { devices: [] }],
  [/\/api\/v1\/health/, { ok: true }],
  [/\/api\/v1\/metrics/, { now: { cpu_pct: 0.4, mem_pct: 10.9, mem_used: 5.8e7, mem_limit: 5.3e8, disk_pct: 83.0, disk_used: 3.4e11, disk_total: 4.15e11, net_kbps: 2 }, series: [{ ts: 1, cpu_pct: 0.1 }, { ts: 2, cpu_pct: 0.4 }], probes: [] }],
  [/\/api\/v1\/projects\/p1\/logs\/tail/, { logs: ['line one', 'line two'] }],
  [/\/api\/v1\/projects\/p1\/files/, { entries: [] }],
  [/\/api\/v1\/projects\/p1\/stats/, { pid: 111, rss: 1048576, uptime_s: 600, port: 8100 }],
  [/\/api\/v1\/projects\/p1$/, { project: state.projects[0] }],
  [/\/api\/v1\/projects/, { projects: state.projects }],
];
function fetchStub(url) {
  const u = String(url);
  for (const [re, data] of routes) {
    if (re.test(u)) {
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(data), text: () => Promise.resolve(JSON.stringify(data)) });
    }
  }
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}), text: () => Promise.resolve('') });
}

async function run(pageFile, scriptFile, search, actions) {
  const html = fs.readFileSync(pageFile, 'utf8');
  const js = fs.readFileSync(scriptFile, 'utf8');
  const { document, byId } = buildDom(html);
  const loc = { hash: '', search: search || '', href: 'http://x/', origin: 'http://x', protocol: 'http:' };
  const ctx = {
    document, console,
    location: loc,
    history: { replaceState() {}, pushState() {} },
    window: { addEventListener() {}, scrollTo() {}, location: loc },
    fetch: fetchStub,
    EventSource: function () { return { close() {} }; },
    setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {},
    URLSearchParams, URL, Blob: function () {}, TextDecoder, TextEncoder,
    btoa: (s) => Buffer.from(s, 'binary').toString('base64'),
    atob: (s) => Buffer.from(s, 'base64').toString('binary'),
    unescape, escape, confirm: () => true, prompt: () => '', alert() {},
    FileReader: function () { return {}; },
    navigator: {},
  };
  ctx.globalThis = ctx;
  ctx.window = Object.assign(ctx.window, { document, fetch: fetchStub, history: ctx.history, EventSource: ctx.EventSource });
  vm.createContext(ctx);
  try {
    vm.runInContext(js, ctx, { filename: scriptFile });
    // let the boot promises settle
    await new Promise((r) => process.nextTick(r));
    await new Promise((r) => process.nextTick(r));
    for (const a of (actions || [])) {
      try { vm.runInContext(a, ctx, { filename: 'action' }); }
      catch (e) { console.log('ACTION FAIL', a, '→', e.message); }
      await new Promise((r) => process.nextTick(r));
      await new Promise((r) => process.nextTick(r));
    }
  } catch (e) {
    console.log('FAIL', scriptFile, '→', e && e.stack ? e.stack.split('\n').slice(0, 3).join(' | ') : e);
    return false;
  }
  // AUDIT RENDERS
  for (const [id, sel, want] of [['quota-text','',"used of"],['node-facts','',"d056c8599706"],
                                 ['m-mem','.statvalue',"GB"],['m-disk','.statvalue',"GB"],['m-cpu','.statvalue',"%"]]) {
    const el = byId.get(id);
    if (!el) continue;
    const target = sel ? (el._q[sel] || null) : el;
    const txt = target ? (String(target.innerHTML || '') + String(target.textContent || '') + String(target.value || '')) : '';
    if (txt.indexOf(want) < 0) console.log('  NOT RENDERED', id + (sel || ''), 'got', JSON.stringify(txt.slice(0,40)));
  }
  const probes = ['dash-workloads','dash-activity','project-body','sessions-list','file-list','project-metrics','node-facts','auto-status','log-count','project-summary'];
  for (const p of probes) {
    const el = byId.get(p);
    if (!el) continue;
    const h = String(el.innerHTML || '').replace(/\s+/g,' ').trim();
    const t = String(el.textContent || '').replace(/\s+/g,' ').trim();
    const shown = (h || t || el.value || '').slice(0,110);
    if (!shown) console.log('  EMPTY', p);
  }
  console.log('OK  ', scriptFile, '→ ids', byId.size);
  return true;
}

(async () => {
  let ok = true;
  ok = await run('verdant.html', 'verdant.js', '', [
    "go('projects')", "go('files')", "go('commands')", "go('metrics')",
    "go('automation')", "go('logs')", "go('api')", "go('settings')",
    "go('bots')", "go('ai')", "go('proxies')", "go('deployments')",
    "go('terminal')", "go('audit')", "go('dashboard')",
    "go('logs')", "setConsoleSource('panel')", "clearConsoleView()",
    "toggleConsolePause()", "toggleConsolePause()", "copyConsole()",
    "go('bots')", "botLogs('kaggle-node')",
    "go('sessions')", "verifySessionSwitch()",
  ]) && ok;
  ok = await run('project.html', 'project.js', '?id=p1', [
    "clearLogs()", "toggleLogPause()", "toggleLogPause()", "applyFilter()",
  ]) && ok;
  process.exit(ok ? 0 : 1);
})();
