/* Run Way — real data layer for the supplied green/white dashboard.
   Every panel here is backed by the existing server API. Where the API does
   not measure something, the UI says N/A and why; it never invents a value. */
'use strict';

const $ = (id) => document.getElementById(id);
const S = {
  page: 'dashboard',
  state: null,
  sys: null,
  ab: null,
  lanes: null,
  projects: [],
  keys: [],
  endpoints: [],
  filesPath: '',
  logs: [],
  logFilter: 'all',
  logPaused: false,
  es: null,
  toastTimer: null,
  booted: false,
  bots: [],
  console: {
    source: 'panel', raw: [], lines: [], skip: 0,
    paused: false, follow: true, loading: false,
    lastAt: 0, lastErr: '', meta: '',
    picked: false, seenLen: -1, seenLast: '', lastChange: 0, checkedAt: 0,
  },
  botConsole: { id: '', raw: [], lines: [], paused: false, loading: false, note: '' },
};

const PAGES = {
  dashboard: 'Dashboard', projects: 'Projects', sessions: 'Sessions',
  files: 'File manager', commands: 'Run & commands', metrics: 'Resource metrics',
  automation: 'Automation', logs: 'Logs & events', api: 'API connections',
  settings: 'Settings', bots: 'Bots', ai: 'AI models', proxies: 'Proxies',
  deployments: 'Deployments', terminal: 'Terminal', audit: 'Audit log',
};

/* ---------------------------------------------------------------- helpers */

function esc(v) {
  return String(v == null ? '' : v).replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function num(v, digits = 1) {
  const n = Number(v);
  if (!isFinite(n)) return null;
  return n.toFixed(digits).replace(/\.0$/, '');
}

function clamp(v) {
  const n = Number(v);
  return isFinite(n) ? Math.max(0, Math.min(100, n)) : 0;
}

function fmtBytes(n) {
  n = Number(n) || 0;
  if (n < 1024) return n + ' B';
  if (n < 1048576) return (n / 1024).toFixed(1) + ' KB';
  if (n < 1073741824) return (n / 1048576).toFixed(1) + ' MB';
  return (n / 1073741824).toFixed(2) + ' GB';
}

function fmtDur(sec) {
  const s = Math.max(0, Math.round(Number(sec) || 0));
  if (s < 60) return s + 's';
  const m = Math.floor(s / 60), h = Math.floor(m / 60), d = Math.floor(h / 24);
  if (d) return d + 'd ' + (h % 24) + 'h';
  if (h) return h + 'h ' + String(m % 60).padStart(2, '0') + 'm';
  return m + 'm';
}

function ago(ts) {
  if (!ts) return 'never';
  const s = Math.max(0, Math.round(Date.now() / 1000 - Number(ts)));
  if (s < 60) return s + ' sec ago';
  if (s < 3600) return Math.floor(s / 60) + ' min ago';
  if (s < 86400) return Math.floor(s / 3600) + 'h ' + Math.floor((s % 3600) / 60) + 'm ago';
  return Math.floor(s / 86400) + 'd ago';
}

function clock(ts) {
  const d = ts ? new Date(Number(ts) * 1000) : new Date();
  return d.toLocaleTimeString('en-GB', { hour12: false });
}

function stamp(ts) {
  const d = ts ? new Date(Number(ts) * 1000) : new Date();
  return d.toLocaleString('en-GB', { hour12: false });
}

function tagClass(status) {
  const s = String(status || '').toUpperCase();
  if (['RUNNING', 'SERVING', 'ACTIVE', 'QUEUED', 'ONLINE', 'LIVE', 'HEALTHY'].includes(s)) return 'green';
  if (['STOPPED', 'IDLE', 'OFF', 'DISABLED', 'EMPTY', 'UNKNOWN', 'STANDBY', 'RETIRED'].includes(s)) return 'gray';
  if (['BACKOFF', 'THROTTLED', 'STALLED', 'WARN', 'DEGRADED', 'EXITED', 'PENDING', 'QUEUED'].includes(s)) return 'amber';
  return 'red';
}

function setTag(el, text, cls) {
  if (!el) return;
  el.textContent = text;
  el.className = 'tag ' + (cls || tagClass(text));
}

function toast(msg, type) {
  const t = $('toastbox');
  if (!t) return;
  t.className = 'toast ' + (type === 'error' ? 'error' : type === 'warning' ? 'warning' : '');
  t.textContent = msg;
  t.classList.add('show');
  clearTimeout(S.toastTimer);
  S.toastTimer = setTimeout(() => t.classList.remove('show'), 4200);
}

function nodeFlat(n) {
  if (!n || typeof n !== 'object') return null;
  const load = Array.isArray(n.load)
    ? { 1: n.load[0], 5: n.load[1], 15: n.load[2] }
    : (n.load || {});
  const mem = n.mem || {};
  const disk = n.disk || {};
  return {
    ok: !!n.ok,
    host: n.host || '',
    cores: n.cores,
    load1: load['1'], load5: load['5'], load15: load['15'],
    mem_total: n.mem_total != null ? n.mem_total : mem.total,
    mem_available: n.mem_available != null ? n.mem_available : mem.available,
    disk_total: n.disk_total != null ? n.disk_total : disk.total,
    disk_free: n.disk_free != null ? n.disk_free : disk.free,
    uptime_s: n.uptime_s || n.uptime || 0,
    project_count: n.project_count != null ? n.project_count
      : Object.keys(n.projects || {}).length,
  };
}

function setStorageFacts(node) {
  const pct = $('quota-pct'), text = $('quota-text'), bar = $('quota-bar');
  const usedEl = $('node-storage'), usedBar = $('node-storage-bar');
  const f = nodeFlat(node);
  const total = (f && Number(f.disk_total)) || 0;
  const free = (f && Number(f.disk_free)) || 0;
  if (!total) {
    if (pct) pct.textContent = 'N/A';
    if (text) text.textContent = 'node disk not reported';
    if (bar) bar.style.width = '0%';
    if (usedEl) usedEl.textContent = 'N/A';
    if (usedBar) usedBar.style.width = '0%';
    return;
  }
  const used = Math.max(0, total - free);
  const p = Math.min(100, used / total * 100);
  if (pct) pct.textContent = p.toFixed(0) + '%';
  if (text) text.textContent = fmtBytes(used) + ' used of ' + fmtBytes(total) + ' · node';
  if (bar) bar.style.width = p + '%';
  if (usedEl) usedEl.textContent = fmtBytes(used) + ' / ' + fmtBytes(total);
  if (usedBar) usedBar.style.width = p + '%';
}

async function refreshStorage() {
  try {
    const node = await api('/api/v1/node/health');
    setStorageFacts(node && node.ok ? node : (S.sys && S.sys.node_facts) || null);
  } catch (e) {
    setStorageFacts(null);
  }
}

async function api(path, opts) {
  const options = Object.assign({ credentials: 'same-origin' }, opts || {});
  options.headers = Object.assign({ 'Content-Type': 'application/json' }, (opts && opts.headers) || {});
  // A fetch without a timeout is why controls looked stuck: the button stayed
  // disabled and the card kept saying "reading…" until the browser gave up.
  const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
  if (ctrl && !options.signal) options.signal = ctrl.signal;
  const limit = (opts && opts.timeout) || 25000;
  const timer = ctrl ? setTimeout(() => ctrl.abort(), limit) : null;
  let res;
  try {
    res = await fetch(path, options);
  } catch (e) {
    if (e && (e.name === 'AbortError' || e.code === 20)) {
      throw new Error('no answer in ' + Math.round(limit / 1000) + 's — the node or panel did not respond');
    }
    throw e;
  } finally {
    if (timer) clearTimeout(timer);
  }
  let data = null;
  try { data = await res.json(); } catch (e) { data = null; }
  if (res.status === 401 && path !== '/api/v1/auth/status') {
    location.href = '/login';
    throw new Error('session expired');
  }
  if (!res.ok) {
    const err = new Error((data && (data.error || data.message)) || ('HTTP ' + res.status));
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data || {};
}

/* ---------------------------------------------------------------- shell */

function toggleMenu() {
  const s = $('sidebar'), o = $('overlay');
  if (s) s.classList.toggle('open');
  if (o) o.classList.toggle('show');
}

function closeMenu() {
  const s = $('sidebar'), o = $('overlay');
  if (s) s.classList.remove('open');
  if (o) o.classList.remove('show');
}

function openModal(id) { const m = $(id); if (m) m.classList.add('open'); }
function closeModal(id) { const m = $(id); if (m) m.classList.remove('open'); }

function clearPageError(name) {
  const page = $('page-' + name);
  if (!page) return;
  page.querySelectorAll('.page-error').forEach((n) => n.remove());
}

function showPageError(name, err) {
  const page = $('page-' + name);
  if (!page) { toast((PAGES[name] || name) + ' failed: ' + err.message, 'error'); return; }
  clearPageError(name);
  const box = document.createElement('div');
  box.className = 'notice page-error';
  box.style.cssText = 'border-color:#f0dddd;background:#fffafa;color:#b64e4e;margin:0 0 14px';
  box.innerHTML = '<b>' + esc(PAGES[name] || name) + ' could not load.</b> ' +
    esc(err.message) + ' <span class="hint">· ' + esc(clock()) + '</span>' +
    ' <button class="btn xs" style="margin-left:8px" onclick="retryPage(\'' + esc(name) + '\')">Retry</button>';
  const head = page.querySelector('.head');
  if (head && head.nextSibling) page.insertBefore(box, head.nextSibling);
  else page.insertBefore(box, page.firstChild);
  toast((PAGES[name] || name) + ': ' + err.message, 'error');
}

function retryPage(name) {
  go(name, true);
}

function pageLoad(name, fn) {
  clearPageError(name);
  Promise.resolve().then(fn).catch((e) => showPageError(name, e));
}

function go(name, silent) {
  if (!PAGES[name]) name = 'dashboard';
  S.page = name;
  document.querySelectorAll('.page').forEach((x) => x.classList.remove('active'));
  const page = $('page-' + name);
  if (page) page.classList.add('active');
  document.querySelectorAll('.nav button').forEach((x) => x.classList.toggle('active', x.dataset.page === name));
  const crumb = $('crumb');
  if (crumb) crumb.textContent = PAGES[name];
  if (!silent) { try { history.replaceState(null, '', '#' + name); } catch (e) {} }
  closeMenu();
  window.scrollTo({ top: 0, behavior: 'smooth' });
  if (name === 'projects') { renderProjects(); }
  if (name === 'files') { renderProjectChooser(); pageLoad(name, renderFiles); }
  if (name === 'commands') { renderProjectChooser(); pageLoad(name, loadProjectCommand); }
  if (name === 'sessions') { pageLoad(name, refreshSessions); }
  if (name === 'metrics') { pageLoad(name, refreshMetrics); }
  if (name === 'automation') { pageLoad(name, refreshAutomation); }
  if (name === 'logs') {
    clearPageError(name);
    pickConsoleDefault();
    renderConsoleSources();
    refreshLogs(true).catch((e) => showPageError(name, e));
    loadConsole(true).catch(() => {});
  }
  if (name === 'api') { pageLoad(name, refreshApi); }
  if (name === 'settings') { pageLoad(name, refreshSettings); }
  if (name === 'bots') { pageLoad(name, refreshBots); }
  if (name === 'ai') { pageLoad(name, refreshAI); }
  if (name === 'proxies') { pageLoad(name, refreshProxies); }
  if (name === 'deployments') { pageLoad(name, refreshDeployments); }
  if (name === 'terminal') { pageLoad(name, refreshTerm); }
  if (name === 'audit') { pageLoad(name, refreshAudit); }
  if (name === 'dashboard') { renderDashboard(); }
}

async function logout() {
  try { await api('/api/v1/auth/logout', { method: 'POST', body: '{}' }); } catch (e) {}
  location.href = '/login';
}

/* ---------------------------------------------------------------- core */

async function refreshCore() {
  const st = await api('/api/v1/state');
  S.state = st;
  S.projects = (st.projects || []).filter((p) => p && p.id);
  updateProjectCounts();
  syncProjectSelectors();
  renderConsoleSources();
  renderDashboard();
  if (S.page === 'projects') renderProjects();
  if (S.page === 'files') renderProjectChooser();
  if (S.page === 'commands') loadProjectCommand();
}

function updateProjectCounts() {
  const total = S.projects.length;
  const managed = S.projects.filter((p) => p.managed).length;
  const a = $('project-count'); if (a) a.textContent = total;
  const b = $('project-total'); if (b) b.textContent = total + ' PROJECTS';
  const c = $('project-summary');
  if (c) c.textContent = managed + ' managed runtime' + (managed === 1 ? '' : 's') + ' · ' + total + ' total records';
}

function syncProjectSelectors() {
  const list = S.projects.filter((p) => p.managed).map((p) => ({ id: p.id, name: p.name || p.id }));
  ['project-selector', 'file-project', 'command-project'].forEach((id) => {
    const el = $(id);
    if (!el) return;
    const prev = el.value;
    el.innerHTML = '';
    list.forEach((p) => {
      const op = document.createElement('option');
      op.value = p.id;
      op.textContent = p.name;
      el.appendChild(op);
    });
    if (list.some((p) => p.id === prev)) el.value = prev;
    else if (list.length) el.value = list[0].id;
    else el.innerHTML = '<option value="">No managed projects</option>';
  });
}

function renderProjectChooser() {
  syncProjectSelectors();
}

function managedProject(id) {
  return S.projects.find((p) => p.id === id) || null;
}

/* ---------------------------------------------------------------- dashboard */

function setKpi(cardId, value, unit, note, pct, naReason) {
  const card = $(cardId);
  if (!card) return;
  const v = card.querySelector('.statvalue');
  const n = card.querySelector('.statnote');
  const m = card.querySelector('.mini-meter i');
  if (!v) return;
  if (value === null || value === undefined || !isFinite(Number(value))) {
    v.innerHTML = '<span class="na">N/A</span><span class="unit"></span>';
    if (n) n.innerHTML = naReason || 'not measured on this machine';
    if (m) m.style.width = '0%';
    return;
  }
  v.innerHTML = '<span>' + num(value) + '</span><span class="unit"> ' + esc(unit) + '</span>';
  if (n) n.innerHTML = note;
  if (m) m.style.width = clamp(pct) + '%';
}

function renderDashboard() {
  const st = S.state || {};
  const sys = S.sys || {};
  const stats = st.stats || {};
  const ab = S.ab || null;

  const liveText = $('dash-live-text'), liveSub = $('dash-live-sub');
  if (liveText) liveText.textContent = 'PANEL ONLINE';
  if (liveSub) {
    const v = (sys.panel && sys.panel.version) || 'live';
    liveSub.textContent = 'v' + v + ' · checked ' + clock();
  }

  /* panel-host cards */
  const cpu = sys.cpu_pct;
  setKpi('card-cpu', cpu, '%', 'panel host · ' + (sys.cpu && sys.cpu.count ? sys.cpu.count + ' vCPU' : 'CPU count N/A') + ' · LIVE', cpu,
    'CPU not measured by this host');
  const mem = sys.memory || {};
  const memTotalGb = mem.total ? mem.total / 1e9 : 0;
  const memUsedGb = mem.used ? mem.used / 1e9 : 0;
  setKpi('card-mem', mem.total ? memUsedGb : null, 'GB',
    mem.total ? 'of ' + num(memTotalGb) + ' GB · ' + num(mem.pct) + '% used · LIVE' : 'N/A',
    mem.pct, 'memory limit not readable');
  const disk = sys.disk || {};
  setKpi('card-disk', disk.total ? disk.used / 1e9 : null, 'GB',
    disk.total ? 'of ' + num(disk.total / 1e9) + ' GB · ' + num(disk.pct) + '% used · LIVE' : 'N/A',
    disk.pct, 'disk usage not readable');
  const net = sys.net_kbps;
  setKpi('card-net', net, 'KB/s', net == null ? 'not sampled' : 'panel host · live sample', net == null ? 0 : Math.min(100, net / 1024 * 100),
    'network counters not readable');

  /* session tiles */
  for (const name of ['a', 'b']) {
    const tile = $('tile-' + name);
    if (!tile) continue;
    const row = ab && ab.slots ? (ab.slots[name] || {}) : {};
    const b = tile.querySelector('.runtime-info b');
    const small = tile.querySelector('.runtime-info small');
    const prog = tile.querySelector('.runtime-progress i');
    const rem = tile.querySelector('.runtime-remaining b');
    const remSmall = tile.querySelector('.runtime-remaining small');
    const status = row.status || 'UNKNOWN';
    const role = String(row.role || 'standby').toUpperCase();
    if (b) b.innerHTML = 'Session ' + name.toUpperCase() + ' <span class="tag ' + tagClass(role) + '">' + esc(role) + '</span>';
    if (small) {
      small.textContent = row.ref
        ? row.ref + ' · ' + status +
          (row.live === false ? ' (node silent)' : '') +
          ' · ' + (row.last_seen ? 'check ' + ago(row.last_seen) : 'no check-in yet')
        : 'not configured';
    }
    const max = (ab && ab.settings && ab.settings.session_max_s) || 43200;
    if (prog) prog.style.width = clamp(row.started ? Math.min(100, (row.age_s || 0) / max * 100) : 0) + '%';
    if (rem) rem.textContent = row.started ? fmtDur(row.remaining_s) : (status === 'QUEUED' ? 'Queued' : '—');
    if (remSmall) remSmall.textContent = row.started ? 'Runtime remaining' : 'Last check';
  }

  /* running workloads */
  const tb = $('dash-workloads');
  if (tb) {
    const rows = S.projects.filter((p) => p.managed && p.runtime !== 'static');
    const active = ab && ab.active ? ab.active.toUpperCase() : '—';
    if (!rows.length) {
      tb.innerHTML = '<tr><td colspan="4" class="empty">No managed runtime projects.</td></tr>';
    } else {
      tb.innerHTML = rows.map((p) => {
        const status = p.status || 'UNKNOWN';
        return '<tr><td><b>' + esc(p.name || p.id) + '</b><small>' + esc(p.entry || '') + ' · ' + esc(p.type || p.runtime || '') + '</small></td>' +
          '<td>Session ' + esc(active) + '</td>' +
          '<td class="mono">' + esc(p.start_cmd || p.entry || '—') + '</td>' +
          '<td><span class="tag ' + tagClass(status) + '">' + esc(status) + '</span></td></tr>';
      }).join('');
    }
  }

  /* automation health */
  const auto = $('card-automation');
  if (auto) {
    const tag = auto.querySelector('.panel-title .tag');
    const phase = ab && ab.handover ? (ab.handover.phase || 'handover') : '';
    let label = ab ? (ab.enabled ? 'HEALTHY' : 'DISABLED') : 'UNKNOWN';
    let cls = ab ? (ab.enabled ? 'green' : 'gray') : 'gray';
    if (phase === 'degraded') { label = 'DEGRADED'; cls = 'red'; }
    else if (ab && ab.handover) { label = String(phase || 'HANDOVER').toUpperCase(); cls = 'amber'; }
    setTag(tag, label, cls);
    const rows = auto.querySelectorAll('.health-row');
    const vals = [
      ['Automatic A/B handover', ab ? (ab.enabled ? 'Enabled' : 'Disabled') : 'Unknown', ab && ab.enabled ? 'good' : ''],
      ['Recovery monitor', st.settings && st.settings.node_watchdog === false ? 'Disabled' : 'Enabled', st.settings && st.settings.node_watchdog === false ? '' : 'good'],
      ['Last handover', ab && ab.history && ab.history.length ? stamp(ab.history[ab.history.length - 1].at) : 'None recorded', ''],
      ['Handover state', phase ? phase + (ab.handover.attempts ? ' · ' + ab.handover.attempts + ' attempt(s)' : '') : 'idle', phase === 'degraded' ? '' : 'good'],
    ];
    rows.forEach((r, i) => {
      if (!vals[i]) return;
      const labelEl = r.querySelector('span');
      const valEl = r.querySelector('b');
      if (labelEl) labelEl.textContent = vals[i][0];
      if (valEl) { valEl.textContent = vals[i][1]; valEl.className = vals[i][2] || ''; }
    });
  }

  /* system checks */
  const checks = $('card-checks');
  if (checks) {
    const kag = (sys.kaggle && (sys.kaggle.status || sys.kaggle.code)) || 'unknown';
    const nodeOnline = sys.node && sys.node.online;
    const list = [
      ['Control panel', 'v' + ((sys.panel && sys.panel.version) || '?') + ' · serving', 'Online', 'green', 'green-dot'],
      ['Render backend API', 'this panel answered /api/v1/state', 'Online', 'green', 'green-dot'],
      ['Node agent', sys.node && sys.node.url ? (nodeOnline ? 'check-in ' + ago(sys.node.at) : 'offline · last ' + ago(sys.node.at)) : 'no tunnel', nodeOnline ? 'Online' : 'Offline', nodeOnline ? 'green' : 'amber', nodeOnline ? 'green-dot' : 'amber-dot'],
      ['Kaggle kernel', String(kag), String(kag).toUpperCase() === 'RUNNING' ? 'Running' : 'Attention', String(kag).toUpperCase() === 'RUNNING' ? 'green' : 'amber', String(kag).toUpperCase() === 'RUNNING' ? 'green-dot' : 'amber-dot'],
    ];
    const rows = checks.querySelectorAll('.check-row');
    rows.forEach((r, i) => {
      if (!list[i]) return;
      const b = r.querySelector('b'), small = r.querySelector('small'), tag = r.querySelector('.tag'), dot = r.querySelector('.check-dot');
      if (b) b.textContent = list[i][0];
      if (small) small.textContent = list[i][1];
      if (tag) setTag(tag, list[i][2], list[i][3]);
      if (dot) dot.className = 'check-dot ' + list[i][4];
    });
  }

  /* recent activity */
  const act = $('dash-activity');
  if (act) {
    const rows = (st.logs || []).slice(-4).reverse();
    act.innerHTML = rows.length ? rows.map((e) => {
      const level = String(e.level || 'INFO').toUpperCase();
      return '<div class="event"><i class="eventdot"></i><div><b>' + esc(String(e.msg || '').slice(0, 140)) + '</b><small>' + clock(e.t) + ' · ' + esc(level) + '</small></div></div>';
    }).join('') : '<div class="empty">No recent events.</div>';
  }
}

/* ---------------------------------------------------------------- projects */

function renderProjects() {
  const tb = $('projects-table');
  if (!tb) return;
  const filter = String(($('project-search') || {}).value || '').trim().toLowerCase();
  const rows = S.projects.filter((p) => !filter || String(p.name || p.id).toLowerCase().includes(filter));
  if (!rows.length) {
    tb.innerHTML = '<tr><td colspan="6" class="empty">No projects match.</td></tr>';
  } else {
    tb.innerHTML = rows.map((p) => {
      const status = p.status || 'UNKNOWN';
      const updated = (p.last_build && p.last_build.at) ? stamp(p.last_build.at) : (p.created ? stamp(p.created) : '—');
      const actions = p.managed
        ? '<div class="tableactions"><button class="btn xs" onclick="editProject(\'' + esc(p.id) + '\')">Configure</button>' +
          '<button class="btn xs" onclick="projectAction(\'' + esc(p.id) + '\',\'' + (String(status).toUpperCase() === 'RUNNING' ? 'stop' : 'start') + '\')">' + (String(status).toUpperCase() === 'RUNNING' ? 'Stop' : 'Start') + '</button>' +
          '<button class="btn xs" onclick="selectProject(\'' + esc(p.id) + '\')">Open</button></div>'
        : '<span class="hint">external record</span>';
      const active = S.ab && S.ab.active ? String(S.ab.active).toUpperCase() : 'A';
      return '<tr><td><b>' + esc(p.name || p.id) + '</b><br><span class="hint">' + esc(p.type || p.runtime || '') + '</span></td>' +
        '<td>' + esc(p.entry || p.start_cmd || '—') + '</td>' +
        '<td>Session ' + esc(active) + '<div class="hint">active slot</div></td>' +
        '<td>' + (p.stale ? '<span class="tag amber" title="The node is not answering; this is the last known record.">cached</span> ' : '') + '<span class="tag ' + tagClass(status) + '">' + esc(status) + '</span></td>' +
        '<td>' + esc(updated) + '</td><td>' + actions + '</td></tr>';
    }).join('');
  }
  updateProjectCounts();
}

function openNewProject() {
  const f = $('project-form');
  if (f) f.reset();
  openModal('project-modal');
}

async function createProject(e) {
  if (e) e.preventDefault();
  const name = String(($('new-project-name') || {}).value || '').trim();
  if (!name) { toast('Project name is required.', 'error'); return; }
  const type = String(($('new-project-type') || {}).value || 'Python bot');
  const runtime = /website|static/i.test(type) ? 'static' : 'worker';
  const entry = String(($('new-project-entry') || {}).value || 'main.py').trim() || 'main.py';
  const command = String(($('new-project-command') || {}).value || '').trim();
  try {
    await api('/api/v1/projects', {
      method: 'POST',
      body: JSON.stringify({ name, runtime, entry, start_cmd: command, autostart: false }),
    });
    closeModal('project-modal');
    toast('Project created · STOPPED. Press Start when ready.');
    await refreshCore();
    go('projects');
  } catch (err) {
    const msg = String(err.message || '');
    if (/routable lane|no lane answered|node offline|not connected/i.test(msg)) {
      toast('Runtime offline — no notebook session is answering, so nothing was created. Open Sessions and wait for Session A to check in, then retry.', 'error');
    } else {
      toast('Create failed: ' + msg, 'error');
    }
  }
}

function editProject(idOrName) {
  const p = S.projects.find((x) => x.id === idOrName || x.name === idOrName);
  if (!p) { toast('Project not found', 'error'); return; }
  if (!p.managed) { toast('This is an external record; use the classic panel.', 'warning'); return; }
  if ($('edit-old-name')) $('edit-old-name').value = p.id;
  if ($('edit-name')) $('edit-name').value = p.name || p.id;
  if ($('edit-entry')) $('edit-entry').value = p.entry || 'main.py';
  if ($('edit-command')) $('edit-command').value = p.start_cmd || '';
  if ($('edit-session')) {
    const active = S.ab && S.ab.active ? S.ab.active.toUpperCase() : 'A';
    $('edit-session').value = 'Session ' + active;
  }
  openModal('edit-modal');
}

async function saveProjectEdit(e) {
  if (e) e.preventDefault();
  const id = String(($('edit-old-name') || {}).value || '');
  if (!id) return;
  const name = String(($('edit-name') || {}).value || '').trim();
  const entry = String(($('edit-entry') || {}).value || '').trim() || 'main.py';
  const command = String(($('edit-command') || {}).value || '').trim();
  try {
    await api('/api/v1/projects/' + encodeURIComponent(id), {
      method: 'POST',
      body: JSON.stringify({ name, entry, start_cmd: command }),
    });
    closeModal('edit-modal');
    toast('Project configuration saved. No process was started.');
    await refreshCore();
  } catch (err) {
    toast('Save failed: ' + err.message, 'error');
  }
}

function selectProject(idOrName) {
  const p = S.projects.find((x) => x.id === idOrName || x.name === idOrName);
  if (!p) { toast('Project not found', 'error'); return; }
  if (!p.managed) { toast('External record: open it from the classic panel.', 'warning'); return; }
  location.href = '/project?id=' + encodeURIComponent(p.id);
}

async function projectAction(id, action) {
  if (action === 'kill' && !confirm('Kill every process belonging to ' + id + '?')) return;
  try {
    const out = await api('/api/v1/projects/' + encodeURIComponent(id) + '/action', {
      method: 'POST', body: JSON.stringify({ action }),
    });
    const st = out && out.project ? out.project.status : (out && out.status) || '';
    toast(id + ' · ' + action + ' → ' + (st || 'sent'));
    await refreshCore();
    if (S.page === 'commands') loadProjectCommand();
  } catch (err) {
    toast(action + ' failed: ' + err.message, 'error');
  }
}

/* ---------------------------------------------------------------- commands */

function currentCommandProject() {
  const el = $('command-project');
  return el ? managedProject(el.value) : null;
}

async function loadProjectCommand() {
  const p = currentCommandProject();
  const out = $('command-output');
  if (!p) {
    if ($('cmd-info')) $('cmd-info').innerHTML = '<div class="empty">Choose a managed project.</div>';
    return;
  }
  let fresh = p;
  try {
    const res = await api('/api/v1/projects/' + encodeURIComponent(p.id));
    if (res && res.project) fresh = res.project;
  } catch (e) {}
  const status = fresh.status || 'UNKNOWN';
  if ($('command-input')) $('command-input').value = fresh.start_cmd || ('python -u ' + (fresh.entry || 'main.py'));
  if ($('entry-input')) $('entry-input').value = fresh.entry || 'main.py';
  if ($('working-input')) $('working-input').value = 'node:/' + fresh.id;
  const active = S.ab && S.ab.active ? S.ab.active.toUpperCase() : 'A';
  if ($('command-session')) $('command-session').value = 'Session ' + active;
  if ($('process-name')) $('process-name').textContent = (fresh.name || fresh.id) + ' · Session ' + active;
  const tag = $('process-status');
  if (tag) setTag(tag, status, tagClass(status));
  if ($('process-pid')) $('process-pid').textContent = fresh.pid || '—';
  if ($('process-uptime')) $('process-uptime').textContent = fresh.uptime_s ? fmtDur(fresh.uptime_s) : '—';
  if ($('process-exit')) $('process-exit').textContent = fresh.last_exit ? ('code ' + fresh.last_exit.code) : '—';
  if ($('last-action')) $('last-action').textContent = fresh.last_build ? ('build ' + (fresh.last_build.ok ? 'ok' : 'failed')) : 'no action yet';
  if ($('cmd-info')) {
    $('cmd-info').innerHTML =
      '<div class="metricline"><span>Project</span><b>' + esc(fresh.name || fresh.id) + '</b></div>' +
      '<div class="metricline"><span>Runtime</span><b>' + esc(fresh.runtime || '—') + '</b></div>' +
      '<div class="metricline"><span>Entry</span><b class="mono">' + esc(fresh.entry || '—') + '</b></div>' +
      '<div class="metricline"><span>Start command</span><b class="mono">' + esc(fresh.start_cmd || '—') + '</b></div>' +
      '<div class="metricline"><span>Port</span><b>' + esc(fresh.port || '—') + '</b></div>' +
      '<div class="metricline"><span>Files</span><b>' + esc(fresh.file_count == null ? '—' : fresh.file_count) + '</b></div>' +
      '<div class="notice">Saving the command never starts the process. Start is a separate, explicit action.</div>';
  }
  if (out && out.dataset.touched !== '1') out.textContent = 'Ready. Host output appears here.';
}

async function runAction(action) {
  const p = currentCommandProject();
  if (!p) { toast('Choose a project first', 'warning'); return; }
  await projectAction(p.id, action);
  loadProjectCommand();
}

async function saveCommand() {
  const p = currentCommandProject();
  if (!p) { toast('Choose a project first', 'warning'); return; }
  const entry = String(($('entry-input') || {}).value || '').trim() || 'main.py';
  const start_cmd = String(($('command-input') || {}).value || '').trim();
  try {
    await api('/api/v1/projects/' + encodeURIComponent(p.id), {
      method: 'POST', body: JSON.stringify({ entry, start_cmd }),
    });
    toast('Command saved. The process was not started.');
    await refreshCore();
  } catch (err) {
    toast('Save failed: ' + err.message, 'error');
  }
}

/* ---------------------------------------------------------------- files */

function currentFileProject() {
  const el = $('file-project');
  return el ? managedProject(el.value) : null;
}

function fileExt(name) {
  const m = String(name || '').match(/\.([a-z0-9]+)$/i);
  return m ? m[1].toUpperCase().slice(0, 4) : 'FILE';
}

function renderCrumbs() {
  const el = $('file-crumbs');
  if (!el) return;
  const parts = String(S.filesPath || '').split('/').filter(Boolean);
  let path = '';
  const bits = ['<button onclick="fileGo(\'\')">root</button>'];
  parts.forEach((part) => {
    path = path ? path + '/' + part : part;
    bits.push('/ <button onclick="fileGo(\'' + esc(path) + '\')">' + esc(part) + '</button>');
  });
  el.innerHTML = bits.join(' ');
}

function fileGo(path) {
  S.filesPath = String(path || '').replace(/^\/+|\/+$/g, '');
  renderFiles();
}

async function renderFiles() {
  const p = currentFileProject();
  const list = $('file-list');
  const label = $('file-project-label');
  if (label) label.textContent = p ? (p.name || p.id) : '—';
  if (!list) return;
  if (!p) { list.innerHTML = '<div class="empty">No managed project to browse.</div>'; return; }
  renderCrumbs();
  list.innerHTML = '<div class="empty">Reading ' + esc(S.filesPath || '/') + '…</div>';
  try {
    const q = new URLSearchParams({ path: S.filesPath || '' });
    const data = await api('/api/v1/projects/' + encodeURIComponent(p.id) + '/files?' + q);
    const entries = (data.entries || []).slice().sort((a, b) => {
      const ad = a.dir != null ? a.dir : (a.type === 'dir');
      const bd = b.dir != null ? b.dir : (b.type === 'dir');
      if (ad !== bd) return ad ? -1 : 1;
      return String(a.name).localeCompare(String(b.name));
    });
    if ($('file-count')) $('file-count').textContent = entries.length;
    if (!entries.length) {
      list.innerHTML = '<div class="empty">This folder is empty. Use Upload files to add one.</div>';
      return;
    }
    list.innerHTML = entries.map((f) => {
      const isDir = f.dir != null ? !!f.dir : f.type === 'dir';
      const rel = (S.filesPath ? S.filesPath + '/' : '') + f.name;
      const meta = isDir ? 'folder' : fmtBytes(f.size) + (f.modified || f.mtime ? ' · ' + ago(f.modified || f.mtime) : '');
      const actions = isDir
        ? '<button class="btn xs" onclick="fileGo(\'' + esc(rel) + '\')">Open</button>'
        : '<button class="btn xs" onclick="viewFile(\'' + esc(rel) + '\')">View / Edit</button>' +
          '<button class="btn xs" onclick="downloadFile(\'' + esc(p.id) + '\',\'' + esc(rel) + '\')">↓</button>';
      return '<div class="file"><div class="fileico">' + esc(isDir ? 'DIR' : fileExt(f.name)) + '</div>' +
        '<div class="fileinfo"><b>' + esc(f.name) + '</b><small>' + esc(meta) + '</small></div>' +
        '<div class="tableactions">' + actions +
        '<button class="btn xs danger" onclick="removeFile(\'' + esc(rel) + '\')">Delete</button></div></div>';
    }).join('');
  } catch (err) {
    list.innerHTML = '<div class="errbox">' + esc(err.message) + '</div>';
  }
}

function refreshFiles() { renderFiles(); toast('File list refreshed from the node.'); }

async function addFiles(fileList) {
  const p = currentFileProject();
  if (!p) { toast('Choose a project first', 'warning'); return; }
  if (!fileList || !fileList.length) return;
  for (const file of Array.from(fileList)) {
    const rel = (S.filesPath ? S.filesPath + '/' : '') + file.name;
    if (file.size > 4 * 1024 * 1024) {
      toast(file.name + ' is over the 4 MB single-file limit; use the classic panel upload.', 'error');
      continue;
    }
    try {
      const b64 = await new Promise((resolve, reject) => {
        const fr = new FileReader();
        fr.onload = () => resolve(String(fr.result).split(',', 2)[1] || '');
        fr.onerror = () => reject(new Error('read failed'));
        fr.readAsDataURL(file);
      });
      await api('/api/v1/projects/' + encodeURIComponent(p.id) + '/files', {
        method: 'POST',
        body: JSON.stringify({ path: rel, content: b64 }),
      });
      toast(file.name + ' uploaded · no process started');
    } catch (err) {
      toast(file.name + ' failed: ' + err.message, 'error');
    }
  }
  const up = $('upload-input'); if (up) up.value = '';
  renderFiles();
}

function dropFiles(e) {
  if (e) e.preventDefault();
  addFiles(e && e.dataTransfer ? e.dataTransfer.files : null);
}

function downloadFile(id, rel) {
  location.href = '/api/v1/projects/' + encodeURIComponent(id) + '/files/raw?path=' + encodeURIComponent(rel);
}

function viewFile(rel) {
  const p = currentFileProject();
  if (!p) return;
  const overlay = document.createElement('div');
  overlay.className = 'modal open';
  overlay.style.zIndex = '120';
  overlay.innerHTML = '<div class="modalbox"><div class="modalhead"><div><div class="kicker">File</div><h2>' + esc(rel) + '</h2></div><button class="roundbtn" data-x>✕</button></div>' +
    '<textarea id="rw-editor" style="width:100%;min-height:320px;border:1px solid #dfe8e1;border-radius:10px;padding:11px;font:11px/1.6 ui-monospace,monospace"></textarea>' +
    '<div class="actions" style="justify-content:flex-end;margin-top:12px"><button class="btn" data-x>Cancel</button><button class="btn primary" data-save>Save file</button></div>' +
    '<div class="notice" id="rw-note">Saving writes the file on the node. It does not start the process.</div></div>';
  document.body.appendChild(overlay);
  const close = () => overlay.remove();
  overlay.querySelectorAll('[data-x]').forEach((b) => b.onclick = close);
  overlay.addEventListener('click', (e) => { if (e.target === overlay) close(); });
  fetch('/api/v1/projects/' + encodeURIComponent(p.id) + '/files/raw?path=' + encodeURIComponent(rel), { credentials: 'same-origin' })
    .then((r) => {
      if (r.status === 401) { location.href = '/login'; throw new Error('session expired'); }
      if (!r.ok) throw new Error('HTTP ' + r.status);
      return r.text();
    })
    .then((text) => { $('rw-editor').value = text; })
    .catch((e) => { $('rw-note').textContent = 'Could not read this file: ' + e.message; });
  overlay.querySelector('[data-save]').onclick = async () => {
    const text = $('rw-editor').value;
    const b64 = btoa(unescape(encodeURIComponent(text)));
    try {
      await api('/api/v1/projects/' + encodeURIComponent(p.id) + '/files', {
        method: 'POST', body: JSON.stringify({ path: rel, content: b64 }),
      });
      toast('Saved ' + rel + ' · no process started');
      close();
      renderFiles();
    } catch (err) {
      toast('Save failed: ' + err.message, 'error');
    }
  };
}

async function removeFile(rel) {
  const p = currentFileProject();
  if (!p || !confirm('Delete ' + rel + '?')) return;
  try {
    await api('/api/v1/projects/' + encodeURIComponent(p.id) + '/files?path=' + encodeURIComponent(rel), { method: 'DELETE' });
    toast('Deleted ' + rel);
    renderFiles();
  } catch (err) {
    toast('Delete failed: ' + err.message, 'error');
  }
}

function newFolder() {
  const p = currentFileProject();
  if (!p) { toast('Choose a project first', 'warning'); return; }
  const name = prompt('Folder name');
  if (!name) return;
  const rel = (S.filesPath ? S.filesPath + '/' : '') + name.replace(/^\/+|\/+$/g, '');
  api('/api/v1/projects/' + encodeURIComponent(p.id) + '/files/mkdir', {
    method: 'POST', body: JSON.stringify({ path: rel }),
  }).then(() => { toast('Folder created'); renderFiles(); })
    .catch((err) => toast('Folder failed: ' + err.message, 'error'));
}

/* ---------------------------------------------------------------- sessions */

async function refreshSessions() {
  const [ab, sys] = await Promise.all([
    api('/api/v1/runtime/sessions'),
    api('/api/v1/system').catch(() => null),
  ]);
  S.ab = ab;
  S.sys = sys || S.sys;
  renderSessions();
  if (S.state) renderDashboard();
  return ab;
}

function renderSessions() {
  const ab = S.ab;
  if (!ab) return;
  ['a', 'b'].forEach((name) => {
    const row = (ab.slots || {})[name] || {};
    const card = $(name + '-card');
    if (!card) return;
    const h = card.querySelector('h3');
    const status = row.status || 'UNKNOWN';
    const role = String(row.role || 'standby').toUpperCase();
    if (h) h.textContent = 'Session ' + name.toUpperCase() + (role === 'ACTIVE' ? ' · active' : role === 'STANDBY' ? ' · standby' : '');
    const reporting = row.live !== false;
    const label = (String(status).toUpperCase() === 'RUNNING' && !reporting)
      ? 'STALE · RUNNING · node silent'
      : role + ' · ' + status;
    setTag($(name + '-status'), label, reporting ? tagClass(status) : 'amber');
    const hint = card.querySelector('p.hint');
    if (hint) hint.textContent = row.ref
      ? 'Kaggle Notebook · ' + row.ref +
        (row.failure ? ' · ' + row.failure : '') +
        (!reporting && row.last_seen ? ' · node last answered ' + ago(row.last_seen) : '')
      : 'Not configured';
    const age = $(name + '-age'), heart = $(name + '-heartbeat'), state = $(name + '-state'), last = $(name + '-lastcheck');
    if (age) age.textContent = row.started ? fmtDur(row.age_s) : '—';
    if (heart) heart.textContent = row.last_seen ? ago(row.last_seen) : 'none';
    if (state) state.textContent = row.started ? (fmtDur(row.remaining_s) + ' left') : status;
    if (last) last.textContent = row.last_seen ? ago(row.last_seen) : 'never';
  });

  renderSessionMatrix(ab);
  renderABSettings(ab);
}

function renderSessionMatrix(ab) {
  const body = $('session-matrix');
  if (!body) return;
  const sys = S.sys || {};
  const node = sys.node || {};
  const slots = ab.slots || {};
  const hist = (ab.history || []);
  const cell = (name, kind) => {
    const row = slots[name] || {};
    if (!row.ref) return '<span class="hint">not configured</span>';
    if (kind === 'status') {
      const stale = String(row.status || '').toUpperCase() === 'RUNNING' && row.live === false;
      return '<span class="tag ' + (stale ? 'amber' : tagClass(row.status)) + '">' + esc(stale ? 'STALE' : (row.status || 'UNKNOWN')) + '</span>';
    }
    if (kind === 'node') {
      return row.live
        ? '<span class="tag green">answering</span>'
        : '<span class="tag amber">silent' + (row.last_seen ? ' · ' + esc(ago(row.last_seen)) : '') + '</span>';
    }
    if (kind === 'ref') return '<code>' + esc(row.ref) + '</code>';
    if (kind === 'version') return esc(row.version || '—');
    if (kind === 'age') return row.started ? esc(fmtDur(row.age_s)) : '—';
    if (kind === 'remaining') return row.started ? esc(fmtDur(row.remaining_s)) : '—';
    if (kind === 'heartbeat') return esc(row.last_seen ? ago(row.last_seen) : 'never');
    if (kind === 'role') {
      const active = (ab.active || 'a') === name;
      return '<span class="tag ' + (active ? 'green' : 'gray') + '">' + (active ? 'ACTIVE' : 'standby') + '</span>';
    }
    return '—';
  };
  const rows = [
    ['Ledger role', 'role'],
    ['Kaggle state', 'status'],
    ['Node reachability', 'node'],
    ['Notebook ref', 'ref'],
    ['Notebook version', 'version'],
    ['Runtime age', 'age'],
    ['Runtime remaining', 'remaining'],
    ['Last heartbeat', 'heartbeat'],
  ];
  const nodeRef = ab.node_ref || '';
  const activeRef = ab.active_ref || ((slots[ab.active || 'a'] || {}).ref || '');
  const match = ab.node_match === true || (nodeRef && activeRef && nodeRef === activeRef);
  const last = hist.length ? hist[hist.length - 1] : null;
  const hand = ab.handover || null;
  body.innerHTML = rows.map(([label, kind]) =>
    '<tr><td>' + esc(label) + '</td><td>' + cell('a', kind) + '</td><td>' + cell('b', kind) + '</td></tr>'
  ).join('') +
    '<tr><td>Node reports</td><td colspan="2">' +
      (nodeRef
        ? '<code>' + esc(nodeRef) + '</code> <span class="tag ' + (match ? 'green' : 'amber') + '">' +
          (match ? 'matches active slot' : 'does not match active slot') + '</span>'
        : '<span class="tag gray">no slot reported</span> <span class="hint">older agent, or the node has not checked in</span>') +
    '</td></tr>' +
    '<tr><td>Active slot</td><td colspan="2">Session ' + esc(String(ab.active || 'a').toUpperCase()) +
      (activeRef ? ' · <code>' + esc(activeRef) + '</code>' : ' · <span class="hint">no ref</span>') + '</td></tr>' +
    '<tr><td>Last switch</td><td colspan="2">' +
      (last
        ? esc(stamp(last.at)) + ' · ' + esc(String(last.from || '?').toUpperCase()) + ' → ' + esc(String(last.to || '?').toUpperCase()) +
          (last.reason ? ' · ' + esc(last.reason) : '')
        : '<span class="hint">no completed switch in the ledger</span>') +
    '</td></tr>' +
    '<tr><td>Handover</td><td colspan="2">' +
      (hand
        ? '<span class="tag ' + (hand.phase === 'degraded' ? 'red' : 'amber') + '">' + esc(hand.phase || 'active') + '</span> ' +
          esc(hand.from ? String(hand.from).toUpperCase() + ' → ' + String(hand.to || '').toUpperCase() : '') +
          (hand.attempts ? ' · attempts ' + esc(hand.attempts) : '') +
          (hand.error ? ' · ' + esc(hand.error) : '')
        : '<span class="hint">idle</span>') +
    '</td></tr>' +
    '<tr><td>Node host</td><td colspan="2">' +
      (node.online
        ? '<span class="tag green">' + esc(node.host || 'online') + '</span> · checked ' + esc(ago((Date.now() / 1000) - (node.age_s || 0)))
        : '<span class="tag amber">offline · ' + esc(node.age_s != null ? fmtDur(node.age_s) + ' ago' : 'never') + '</span>') +
    '</td></tr>';
  const badge = $('matrix-badge');
  if (badge) {
    const label = nodeRef && activeRef ? (match ? 'switch confirmed' : 'slot mismatch') : (node.online ? 'node online' : 'node offline');
    setTag(badge, label, match ? 'green' : (node.online ? 'amber' : 'amber'));
  }
}

async function verifySessionSwitch() {
  const box = $('session-verify');
  if (box) box.textContent = 'Asking the node which slot it belongs to…';
  try {
    const r = await api('/api/v1/runtime/sessions/verify', {
      method: 'POST', body: '{}', timeout: 15000,
    });
    if (r.summary) { S.ab = r.summary; renderSessions(); }
    const labels = {
      confirmed: ['green', 'switch confirmed'],
      mismatch: ['amber', 'slot mismatch'],
      'node-silent': ['amber', 'node did not report a slot'],
      'node-offline': ['red', 'node offline'],
      'no-active-ref': ['amber', 'no active notebook ref'],
    };
    const hit = labels[r.verdict] || ['gray', r.verdict || 'unknown'];
    if (box) {
      box.innerHTML = '<span class="tag ' + hit[0] + '">' + esc(hit[1]) + '</span> ' +
        esc(r.detail || '') +
        (r.ms != null ? ' · ' + esc(r.ms) + ' ms' : '') +
        (r.health && r.health.host ? ' · host ' + esc(r.health.host) : '') +
        (r.health && r.health.root ? ' · root ' + esc(r.health.root) : '');
    }
    toast('Switch check: ' + hit[1], r.ok ? 'success' : 'warning');
  } catch (err) {
    if (box) box.textContent = 'Switch check failed: ' + err.message;
    toast('Switch check failed: ' + err.message, 'error');
  }
}

async function openNotebook(name) {
  const row = ((S.ab && S.ab.slots) || {})[name] || {};
  const ref = String(row.ref || '').trim();
  if (!ref || ref.indexOf('/') < 0) {
    toast('No notebook configured for Session ' + String(name).toUpperCase(),
      'Set the standby ref below, or set the primary ref in Settings.');
    return;
  }
  window.open('https://www.kaggle.com/code/' + ref, '_blank', 'noopener');
}

function renderABSettings(ab) {
  const note = $('ab-notice');
  if (note) {
    if (!ab.configured) {
      note.innerHTML = 'Only Session A is configured. The single-slot watchdog covers recovery until you name a standby notebook — Kaggle lets one account run one notebook, so a standby is a cold spare, not a second live host.';
    } else if (!ab.requested) {
      note.innerHTML = 'Handover is switched off in settings. Automatic rotation will not run.';
    } else if (!ab.enabled) {
      note.innerHTML = esc(ab.reason || 'Handover is not active.');
    } else {
      note.innerHTML = 'Handover is armed. The standby is pushed only after <b>Session ' +
        esc(String(ab.active || 'a').toUpperCase()) + '</b> is confirmed stopped.';
    }
  }
  const refB = $('ab-ref-b');
  const bRow = ((ab.slots || {}).b) || {};
  if (refB && document.activeElement !== refB) refB.value = bRow.ref || '';
  const rotate = $('ab-rotate-after');
  if (rotate && ab.settings && ab.settings.rotate_after_s) {
    const want = String(ab.settings.rotate_after_s);
    if ([...rotate.options].some((o) => o.value === want)) rotate.value = want;
  }
  const rl = $('ab-retry-limit');
  if (rl && ab.settings && ab.settings.retry_limit) rl.value = ab.settings.retry_limit;
}

async function saveAB() {
  const refB = String(($('ab-ref-b') || {}).value || '').trim();
  if (refB && (!/^[^/\s]+\/[^/\s]+$/.test(refB) || refB.length > 120)) {
    toast('Bad notebook ref', 'Use owner/slug, for example yourname/runway-node-b.', 'error');
    return;
  }
  const body = {
    rotate_after_s: Number(($('ab-rotate-after') || {}).value || 0) || undefined,
    retry_limit: Number(($('ab-retry-limit') || {}).value || 0) || undefined,
    ref_b: refB,
  };
  try {
    const out = await api('/api/v1/runtime/sessions/settings', { method: 'POST', body: JSON.stringify(body) });
    if (out && out.summary) S.ab = out.summary;
    renderSessions();
    toast('A/B settings saved', out && out.summary && out.summary.configured
      ? 'Both slots are configured. Handover arms on the next tick.'
      : 'Session B is still unset, so recovery stays on the single-slot watchdog.',
      'success');
  } catch (err) {
    toast('Save failed: ' + err.message, 'error');
  }
}

async function rotateSessions() {
  if (!confirm('Request a handover to the other notebook slot?\n\nThe request is armed now. The standby is pushed only after the active slot is confirmed gone, because Kaggle cancels the account\'s current run when a second notebook is saved. If the active session is healthy this can wait until it expires.')) return;
  try {
    await api('/api/v1/runtime/sessions/action', { method: 'POST', body: JSON.stringify({ action: 'rotate' }) });
    toast('Handover armed · standby pushes after the active slot stops');
    setTimeout(() => refreshSessions().catch(() => {}), 2500);
  } catch (err) {
    toast('Rotate failed: ' + err.message, 'error');
  }
}

function sessionAction() { toast('Use Rotate now. Starting a second slot beside a live one is what Kaggle cancels.', 'warning'); }

/* ---------------------------------------------------------------- automation */

async function refreshAutomation() {
  let ab;
  try {
    [ab] = await Promise.all([api('/api/v1/runtime/sessions'), api('/api/v1/state')]);
  } catch (e) {
    if ($('auto-status')) $('auto-status').innerHTML = '<div class="errbox">Session ledger unavailable: ' + esc(e.message) + '</div>';
    throw e;
  }
  S.ab = ab;
  S.state = S.state || null;
  if (!S.state) { try { S.state = await api('/api/v1/state'); } catch (e) {} }
  const st = S.ab || {};
  const cfg = st.settings || {};
  if ($('auto-handover')) $('auto-handover').checked = st.requested !== false;
  if ($('auto-primary')) $('auto-primary').value = 'Session ' + String(st.active || 'a').toUpperCase();
  if ($('auto-backup')) $('auto-backup').value = 'Session ' + String(st.active === 'a' ? 'B' : 'A');
  if ($('auto-rotate')) $('auto-rotate').value = Math.round((cfg.rotate_after_s || 42600) / 60);
  if ($('auto-retry')) $('auto-retry').value = cfg.retry_limit || 3;
  if ($('auto-refb')) $('auto-refb').value = ((st.slots || {}).b || {}).ref || '';
  if ($('auto-lead')) {
    const max = cfg.session_max_s || 43200;
    const lead = Math.round((max - (cfg.rotate_after_s || 42600)) / 60);
    const opt = Array.from($('auto-lead').options).find((o) => parseInt(o.textContent, 10) === lead);
    if (opt) $('auto-lead').value = opt.value;
  }
  const settings = (S.state && S.state.settings) || {};
  if ($('recovery-enabled')) $('recovery-enabled').checked = settings.node_watchdog !== false;
  if ($('recovery-threshold')) {
    const opt = Array.from($('recovery-threshold').options).find((o) => parseInt(o.textContent, 10) === (cfg.retry_limit || 3));
    if (opt) $('recovery-threshold').value = opt.value;
  }
  renderAutomationStatus();
}

function renderAutomationStatus() {
  const st = S.ab;
  if (!st) return;
  const host = $('auto-status');
  if (host) {
    const hand = st.handover;
    const lines = [];
    lines.push(['Scheduler', st.enabled ? 'Enabled' : ('Off — ' + (st.reason || 'inactive')), st.enabled ? 'green' : 'gray']);
    lines.push(['Active slot', 'Session ' + String(st.active || 'a').toUpperCase(), 'green']);
    lines.push(['Handover', hand ? String(hand.phase || 'running') + (hand.error ? ' · ' + hand.error : '') : 'idle', hand && hand.phase === 'degraded' ? 'red' : hand ? 'amber' : 'gray']);
    lines.push(['Next retry', hand && hand.next_at ? stamp(hand.next_at) : '—', 'gray']);
    host.innerHTML = lines.map((r) => '<div class="metricline"><span>' + esc(r[0]) + '</span><span class="tag ' + r[2] + '">' + esc(r[1]) + '</span></div>').join('');
  }
  const summary = $('automation-summary');
  if (summary) {
    const rows = summary.querySelectorAll('.metricline');
    const hist = st.history || [];
    const last = hist.length ? hist[hist.length - 1] : null;
    const vals = [
      ['Scheduler', st.enabled ? 'Enabled' : ('Off — ' + (st.reason || 'inactive'))],
      ['Last successful handover', last ? stamp(last.at) : 'None recorded'],
      ['Failed handovers', String(st.handover && st.handover.phase === 'degraded' ? 1 : 0)],
      ['Next check', st.handover && st.handover.next_at ? stamp(st.handover.next_at) : 'within 60s'],
    ];
    rows.forEach((r, i) => { if (vals[i] && r.querySelector('b')) r.querySelector('b').textContent = vals[i][1]; });
  }
}

async function saveAutomation() {
  const enabled = !!($('auto-handover') || {}).checked;
  const rotate = Math.max(60, Math.min(86400, (parseInt(($('auto-rotate') || {}).value, 10) || 710) * 60));
  const retry = Math.max(1, Math.min(20, parseInt(($('auto-retry') || {}).value, 10) || 3));
  const refb = String(($('auto-refb') || {}).value || '').trim();
  const watchdog = !!($('recovery-enabled') || {}).checked;
  try {
    const body = { enabled, rotate_after_s: rotate, session_max_s: 43200, retry_limit: retry, retry_gap_s: 300, verify_timeout_s: 600 };
    if (refb) body.ref_b = refb;
    await api('/api/v1/runtime/sessions/settings', { method: 'POST', body: JSON.stringify(body) });
    await api('/api/v1/settings', { method: 'POST', body: JSON.stringify({ node_watchdog: watchdog }) });
    toast('Automation saved to the panel store.');
    await refreshAutomation();
  } catch (err) {
    toast('Save failed: ' + err.message, 'error');
  }
}

/* ---------------------------------------------------------------- metrics */

function renderMetricCard(cardId, value, unit, note, pct) {
  const card = $(cardId);
  if (!card) return;
  const v = card.querySelector('.statvalue');
  const n = card.querySelector('.statnote');
  const m = card.querySelector('.mini-meter i');
  if (!v) return;
  if (value == null || !isFinite(Number(value))) {
    v.innerHTML = '<span class="na">N/A</span><span class="unit"></span>';
    if (n) n.textContent = note || 'not measured';
    if (m) m.style.width = '0%';
    return;
  }
  v.innerHTML = '<span>' + num(value) + '</span><span class="unit"> ' + esc(unit) + '</span>';
  if (n) n.textContent = note;
  if (m) m.style.width = clamp(pct) + '%';
}

async function refreshMetrics() {
  let sys = null, sysErr = '';
  try { sys = await api('/api/v1/system'); }
  catch (e) { sysErr = e.message; sys = S.sys || {}; }
  const [met, node, uptime] = await Promise.all([
    api('/api/v1/metrics').catch(() => null),
    api('/api/v1/node/health').catch(() => null),
    api('/api/v1/uptime').catch(() => null),
  ]);
  S.sys = sys;
  if ($('metric-notice')) {
    $('metric-notice').innerHTML = sysErr
      ? '<b style="color:#b64e4e">Panel metrics unavailable:</b> ' + esc(sysErr) + '. Values below are the last known sample.'
      : 'Panel host numbers are measured directly. Node numbers are read from the node /health answer and labelled with their source.';
  }
  renderMetricCards(sys, met);
  renderMetricAllocation(sys, met);
  renderMetricHealth(sys, node);
  renderNodeFacts(node);
  renderProjectMetrics();
  renderUptime(uptime);
  renderProbes(met);
  if (S.page === 'dashboard') renderDashboard();
}

function renderUptime(u) {
  const host = $('uptime-list'), badge = $('uptime-badge');
  if (!host) return;
  const targets = (u && u.targets) || [];
  if (!targets.length) {
    host.innerHTML = '<div class="empty">No uptime targets recorded yet.</div>';
    if (badge) setTag(badge, 'N/A', 'gray');
    return;
  }
  const up = targets.filter((t) => t.ok).length;
  if (badge) setTag(badge, up + '/' + targets.length + ' up', up === targets.length ? 'green' : 'amber');
  host.innerHTML = targets.map((t) => {
    const hist = (t.history || []).slice(-36);
    const bars = hist.map((h) => '<i style="display:inline-block;width:4px;margin-right:2px;height:' +
      Math.max(5, Math.min(24, Math.round((h.ms || 0) / 40) + 5)) + 'px;border-radius:1px;background:' +
      (h.ok ? '#2b8f54' : '#d9534f') + ';opacity:.85"></i>').join('');
    return '<div class="metricline" style="align-items:center"><span style="text-transform:capitalize">' + esc(t.name) + '</span>' +
      '<span style="display:flex;align-items:flex-end;gap:0;height:24px;flex:1;justify-content:center;overflow:hidden">' + (bars || '<span class="hint">no samples</span>') + '</span>' +
      '<b>' + esc(t.uptime_pct != null ? t.uptime_pct + '%' : '—') + (t.ms != null ? ' · ' + esc(t.ms) + ' ms' : '') + '</b></div>';
  }).join('');
}

function renderProbes(met) {
  const host = $('probe-list'), badge = $('probe-badge');
  if (!host) return;
  const probes = (met && met.probes) || [];
  if (!probes.length) {
    host.innerHTML = '<div class="empty">No probes in this sample.</div>';
    if (badge) setTag(badge, 'N/A', 'gray');
    return;
  }
  const ok = probes.filter((p) => p.ok).length;
  if (badge) setTag(badge, ok + '/' + probes.length + ' ok', ok === probes.length ? 'green' : 'amber');
  host.innerHTML = probes.map((p) => '<div class="metricline"><span>' + esc(p.name || p.url || 'probe') + '</span>' +
    '<b><span class="tag ' + (p.ok ? 'green' : 'red') + '">' + (p.ok ? 'up' : 'down') + '</span> ' +
    esc(p.ms != null ? p.ms + ' ms' : '—') + (p.code ? ' · ' + esc(p.code) : '') + '</b></div>').join('');
}

function renderMetricCards(sys, met) {
  const sample = (met && met.now) || {};
  const mem = sys.memory || {};
  const disk = sys.disk || {};
  const cores = sys.panel && sys.panel.cpus;
  const cpuPct = sample.cpu_pct != null ? sample.cpu_pct : sys.cpu_pct;
  const memPct = sample.mem_pct != null ? sample.mem_pct : mem.pct;
  const diskPct = sample.disk_pct != null ? sample.disk_pct : disk.pct;
  const memUsed = sample.mem_used != null ? sample.mem_used : mem.used;
  const memLimit = sample.mem_limit != null ? sample.mem_limit : mem.total;
  const diskUsed = sample.disk_used != null ? sample.disk_used : disk.used;
  const diskTotal = sample.disk_total != null ? sample.disk_total : disk.total;
  renderMetricCard('m-cpu', cpuPct, '%', (cores ? cores + ' vCPU · ' : '') + 'panel host · measured', cpuPct);
  renderMetricCard('m-mem', memUsed ? memUsed / 1e9 : null, 'GB',
    memLimit ? num(memLimit / 1e9) + ' GB total · ' + num(memPct) + '% used' : 'N/A', memPct);
  renderMetricCard('m-disk', diskUsed ? diskUsed / 1e9 : null, 'GB',
    diskTotal ? num(diskTotal / 1e9) + ' GB total · ' + num(diskPct) + '% used' : 'N/A', diskPct);
  renderMetricCard('m-net', sys.net_kbps, 'KB/s', sys.net_kbps == null ? 'network counters unavailable' : 'inbound + outbound · live', sys.net_kbps == null ? 0 : Math.min(100, sys.net_kbps / 1024 * 100));

  const chart = $('metric-line');
  if (chart) {
    const series = (met && met.series) || [];
    const vals = series.map((r) => Number(r.cpu_pct)).filter((n) => isFinite(n));
    if (vals.length > 1) {
      const max = Math.max(1, ...vals);
      chart.setAttribute('points', vals.map((v, i) => {
        const x = (i / (vals.length - 1)) * 600;
        const y = 115 - (v / max) * 105;
        return x.toFixed(1) + ',' + y.toFixed(1);
      }).join(' '));
    } else {
      chart.setAttribute('points', '');
    }
  }
}

function renderMetricAllocation(sys, met) {
  const card = $('metric-allocation');
  if (!card) return;
  const sample = (met && met.now) || {};
  const rows = card.querySelectorAll('.metric');
  const mem = sys.memory || {};
  const disk = sys.disk || {};
  const cpuPct = sample.cpu_pct != null ? sample.cpu_pct : sys.cpu_pct;
  const cores = sys.panel && sys.panel.cpus;
  const vals = [
    ['CPU · ' + (cpuPct == null ? 'N/A' : num(cpuPct) + '%'), cpuPct, cores ? num(cores) + ' cores' : 'cores N/A'],
    ['RAM · ' + (mem.total ? num(mem.used / 1e9) + ' / ' + num(mem.total / 1e9) + ' GB' : 'N/A'), mem.pct, mem.total ? num(mem.pct) + '%' : 'N/A'],
    ['Disk · ' + (disk.total ? num(disk.used / 1e9) + ' / ' + num(disk.total / 1e9) + ' GB' : 'N/A'), disk.pct, disk.total ? num(disk.pct) + '%' : 'N/A'],
    ['Network throughput', sys.net_kbps == null ? null : Math.min(100, sys.net_kbps / 1024 * 100), sys.net_kbps == null ? 'N/A' : num(sys.net_kbps) + ' KB/s'],
  ];
  rows.forEach((row, i) => {
    if (!vals[i]) return;
    const line = row.querySelector('.metricline');
    const meter = row.querySelector('.meter i');
    if (line) {
      const span = line.querySelector('span'), b = line.querySelector('b');
      if (span) span.textContent = vals[i][0];
      if (b) b.textContent = vals[i][2];
    }
    if (meter) meter.style.width = clamp(vals[i][1]) + '%';
  });
}

function renderMetricHealth(sys, node) {
  const card = $('metric-health');
  if (!card) return;
  const rows = card.querySelectorAll('.health-row');
  const kag = String((sys.kaggle && sys.kaggle.status) || 'unknown');
  const nodeOk = !!(node && node.ok);
  const vals = [
    ['Notebook heartbeat', nodeOk ? 'Healthy' : 'N/A · node did not answer', nodeOk ? 'green' : 'amber'],
    ['Bot process', (S.projects.filter((p) => String(p.status).toUpperCase() === 'RUNNING').length || 0) + ' running', 'green'],
    ['Provider API', kag.toUpperCase() === 'RUNNING' ? 'Kaggle running' : kag, kag.toUpperCase() === 'RUNNING' ? 'green' : 'amber'],
    ['Disk threshold', (sys.disk && sys.disk.pct != null) ? num(sys.disk.pct) + '% used' : 'N/A', (sys.disk && sys.disk.pct > 90) ? 'red' : 'green'],
    ['Last telemetry', new Date().toLocaleTimeString('en-GB', { hour12: false }), 'gray'],
  ];
  rows.forEach((r, i) => {
    if (!vals[i]) return;
    const span = r.querySelector('span');
    const b = r.querySelector('b');
    const tag = r.querySelector('.tag');
    if (span) span.textContent = vals[i][0];
    if (b) { b.textContent = vals[i][1]; b.className = 'tag ' + vals[i][2]; }
    else if (tag) setTag(tag, vals[i][1], vals[i][2]);
  });
}

function renderNodeFacts(node) {
  const host = $('node-facts');
  const badge = $('node-facts-badge');
  const sub = $('node-facts-sub');
  if (!host) return;
  if (!node || !node.ok) {
    if (badge) setTag(badge, 'N/A', 'gray');
    if (sub) sub.textContent = 'node did not answer · no invented values';
    host.innerHTML = '<div class="empty">Node host facts are unavailable because the agent did not answer. The panel does not guess them.</div>';
    return;
  }
  const f = nodeFlat(node);
  if (badge) setTag(badge, 'LIVE', 'green');
  if (sub) sub.textContent = 'Kaggle notebook machine · live · measured by the node agent';
  host.innerHTML =
    '<div class="kv">' +
    '<span>Host</span><b>' + esc(f.host || '—') + '</b>' +
    '<span>Cores</span><b>' + esc(f.cores || '—') + '</b>' +
    '<span>Load 1 / 5 / 15</span><b>' + esc([f.load1, f.load5, f.load15].map((x) => x == null ? '—' : num(x, 2)).join(' / ')) + '</b>' +
    '<span>Memory total</span><b>' + (f.mem_total ? fmtBytes(f.mem_total) : 'N/A') + '</b>' +
    '<span>Memory available</span><b>' + (f.mem_available ? fmtBytes(f.mem_available) : 'N/A') + '</b>' +
    '<span>Disk total / free</span><b>' + (f.disk_total ? fmtBytes(f.disk_total) + ' / ' + fmtBytes(f.disk_free) : 'N/A') + '</b>' +
    '<span>Agent uptime</span><b>' + (f.uptime_s ? fmtDur(f.uptime_s) : '—') + '</b>' +
    '<span>Projects</span><b>' + esc(f.project_count == null ? '—' : f.project_count) + '</b>' +
    '</div>';
}

function renderProjectMetrics() {
  const tb = $('project-metrics');
  if (!tb) return;
  const rows = S.projects.filter((p) => p.managed && p.runtime !== 'static');
  if (!rows.length) { tb.innerHTML = '<tr><td colspan="5" class="empty">No managed runtime projects.</td></tr>'; return; }
  tb.innerHTML = rows.map((p) => {
    const status = p.status || 'UNKNOWN';
    return '<tr><td><b>' + esc(p.name || p.id) + '</b><br><span class="hint">' + esc(status) + '</span></td>' +
      '<td>' + esc(p.pid || '—') + '</td><td>' + esc(p.port || '—') + '</td>' +
      '<td class="na" title="the node agent does not sample CPU per project">N/A</td>' +
      '<td class="na" title="the node agent does not sample network per project">N/A</td></tr>';
  }).join('');
  if ($('metric-notice')) {
    $('metric-notice').innerHTML = 'CPU and network are not sampled per project by the node agent, so those columns say <b>N/A</b>. PID, port, and status are real.';
  }
}

/* ---------------------------------------------------------------- logs */

const LOG_TYPES = { all: () => true, runtime: (e) => !/handover|session|kaggle|watchdog|rotate/i.test(e.msg || ''), automation: (e) => /handover|session|kaggle|watchdog|rotate/i.test(e.msg || ''), error: (e) => /WARN|ERROR/i.test(e.level || '') };
const CONSOLE_MAX = 6000;

function logRow(e) {
  const level = String(e.level || 'INFO').toUpperCase();
  return '<tr><td class="mono">' + clock(e.t) + '</td><td><span class="tag ' + (level === 'ERROR' ? 'red' : level === 'WARN' ? 'amber' : 'green') + '">' + esc(level) + '</span></td><td>' + esc(guide(e.msg)) + '</td><td>' + esc(e.msg || '') + '</td></tr>';
}

function guide(msg) {
  msg = String(msg || '');
  if (/session|handover/i.test(msg)) return 'Sessions';
  if (/kaggle|notebook|kernel/i.test(msg)) return 'Kaggle';
  if (/project|pid|build|deps/i.test(msg)) return 'Runtime';
  if (/login|auth|session/i.test(msg)) return 'Auth';
  return 'Panel';
}

function renderLogs() {
  const tb = $('log-rows');
  if (!tb) return;
  const fn = LOG_TYPES[S.logFilter] || LOG_TYPES.all;
  const rows = S.logs.filter(fn).slice(-400);
  if ($('log-count')) $('log-count').textContent = rows.length + ' lines';
  if (!rows.length) { tb.innerHTML = '<tr><td colspan="4" class="empty">No matching events.</td></tr>'; return; }
  tb.innerHTML = rows.map(logRow).join('');
}

/* ---- live console: panel events or a project's real runtime.log ---------- */

function consoleText(row) {
  if (row == null) return '';
  if (typeof row === 'string') return row;
  if (row.msg != null) {
    const t = row.t ? '[' + clock(row.t) + '] ' : '';
    return t + String(row.level || 'INFO').toUpperCase().padEnd(5) + ' ' + String(row.msg);
  }
  return String(row.line || row.text || '');
}

function renderConsoleSources() {
  const sel = $('console-source');
  if (!sel) return;
  // S.console.source is the truth; the select is just its mirror.
  const cur = S.console.source || sel.value || 'panel';
  const opts = ['<option value="panel">Panel events</option>'];
  (S.projects || []).filter((p) => p.managed).forEach((p) => {
    opts.push('<option value="project:' + esc(p.id) + '">Runtime · ' + esc(p.name || p.id) + '</option>');
  });
  (S.bots || []).filter((b) => b.runtime === 'external').forEach((b) => {
    opts.push('<option value="bot:' + esc(b.id) + '">Bot · ' + esc(b.name || b.id) + '</option>');
  });
  sel.innerHTML = opts.join('');
  if (!Array.from(sel.options).some((o) => o.value === cur)) {
    S.console.source = 'panel';
    sel.value = 'panel';
  } else {
    sel.value = cur;
  }
}

function pickConsoleDefault() {
  // The panel's own ring is not "live app output". On first open prefer a
  // managed project that is actually running, so the console has something
  // to tail straight away. The dropdown still offers panel events.
  if (S.console.picked) return false;
  if (String(S.console.source || 'panel') !== 'panel') return false;
  const running = (S.projects || []).find((p) => p.managed && p.runtime !== 'static' &&
    ['RUNNING', 'SERVING'].includes(String(p.status || '').toUpperCase()));
  if (!running) return false;
  S.console.source = 'project:' + running.id;
  return true;
}

function setConsoleSource(value) {
  S.console.source = String(value || 'panel');
  S.console.picked = true;
  S.console.raw = [];
  S.console.lines = [];
  S.console.skip = 0;
  S.console.lastErr = '';
  S.console.seenLen = -1;
  S.console.seenLast = '';
  S.console.lastChange = 0;
  if ($('console')) $('console').textContent = 'Reading ' + consoleLabel() + '…';
  loadConsole(true).catch(() => {});
}

function consoleLabel() {
  const src = String(S.console.source || 'panel');
  if (src.indexOf('project:') === 0) {
    const id = src.slice(8);
    const p = (S.projects || []).find((x) => x.id === id);
    return p ? (p.name || p.id) : id;
  }
  if (src.indexOf('bot:') === 0) return src.slice(4);
  return 'panel events';
}

function showConsole(raw, meta) {
  raw = (raw || []).map(consoleText).filter((x) => x !== '');
  const last = raw.length ? raw[raw.length - 1] : '';
  const changed = raw.length !== S.console.seenLen || last !== S.console.seenLast;
  S.console.seenLen = raw.length;
  S.console.seenLast = last;
  if (changed) S.console.lastChange = Date.now();
  S.console.raw = raw;
  // After "Clear view" the console shows only what arrived afterwards. If the
  // file was rotated (fewer lines than at clear time) start again from the top.
  if (S.console.skip > raw.length) S.console.skip = 0;
  const visible = S.console.skip ? raw.slice(S.console.skip) : raw;
  S.console.lines = visible.slice(-CONSOLE_MAX);
  S.console.lastAt = Date.now();
  S.console.checkedAt = Date.now();
  S.console.meta = (meta && meta.note) || '';
  if ($('console-meta')) $('console-meta').textContent = 'Reading ' + consoleLabel() + (meta && meta.source ? ' · ' + meta.source : '') + (meta && meta.online === false ? ' · node offline' : '');
  if ($('console-note')) $('console-note').textContent = (meta && meta.note) || 'Clear only clears this view; the runtime.log on the node is unchanged.';
  const online = !(meta && meta.online === false);
  setTag($('console-badge'), online ? (S.console.paused ? 'paused' : 'live') : 'offline',
    online ? (S.console.paused ? 'gray' : 'green') : 'amber');
  renderConsole();
}

function renderConsole() {
  const box = $('console');
  if (!box) return;
  const filter = String(($('console-filter') || {}).value || '').toLowerCase();
  let lines = S.console.lines || [];
  if (filter) lines = lines.filter((l) => String(l).toLowerCase().indexOf(filter) >= 0);
  const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 24;
  let text;
  if (lines.length) {
    text = lines.join('\n');
  } else if (S.console.lastErr) {
    text = '[console] ' + S.console.lastErr;
  } else if (S.console.loading) {
    text = 'Reading ' + consoleLabel() + '…';
  } else {
    text = S.console.skip
      ? 'View cleared · waiting for new output from ' + consoleLabel() + '…'
      : 'No output yet from ' + consoleLabel() + '. It appears here as soon as the process writes.';
  }
  if (S.console.skip && lines.length) {
    text = '— view cleared · showing new output only —\n' + text;
  }
  box.textContent = text;
  if (S.console.follow || atBottom || S.console.skip) {
    box.scrollTop = box.scrollHeight;
  }
  if ($('console-count')) {
    const lastNew = S.console.lastChange ? clock(Math.floor(S.console.lastChange / 1000)) : '—';
    const checked = S.console.checkedAt ? clock(Math.floor(S.console.checkedAt / 1000)) : '—';
    $('console-count').textContent = lines.length + ' shown · ' + (S.console.raw || []).length +
      ' in source · last new ' + lastNew + ' · checked ' + checked;
  }
  const pause = $('console-pause');
  if (pause) pause.textContent = S.console.paused ? '▶ Resume' : '⏸ Pause';
  const follow = $('console-follow');
  if (follow) follow.textContent = S.console.follow ? '⇩ Following' : '⇩ Follow tail';
}

function consoleEndpoint() {
  const src = String(S.console.source || 'panel');
  if (src.indexOf('project:') === 0) {
    const id = src.slice(8);
    return { kind: 'project', id, url: '/api/v1/projects/' + encodeURIComponent(id) + '/logs/tail?n=2000' };
  }
  if (src.indexOf('bot:') === 0) {
    const id = src.slice(4);
    return { kind: 'bot', id, url: '/api/v1/bots/' + encodeURIComponent(id) + '/logs?n=2000' };
  }
  return { kind: 'panel', url: '/api/v1/logs?n=2000' };
}

async function loadConsole(force) {
  if (S.console.paused && !force) return;
  if (S.console.loading) return;
  // Boot may open #logs before /state lands. Pick a running project the
  // moment the project list is known instead of tailing the empty panel ring.
  if (pickConsoleDefault()) renderConsoleSources();
  const ep = consoleEndpoint();
  S.console.loading = true;
  S.console.lastErr = '';
  try {
    if (ep.kind === 'panel') {
      const d = await api(ep.url, { timeout: 15000 });
      showConsole(d.logs || [], {
        online: true,
        source: 'panel ring · ' + (d.held || (d.logs || []).length) + ' held',
        note: 'Panel events are this service\'s own log ring. For bot stdout and install output, choose a Runtime source above.',
      });
    } else {
      const r = await api(ep.url, { timeout: 15000 });
      let raw = r.logs || [];
      let note = r.note || '';
      let source = r.source || (ep.kind === 'bot' ? 'node' : 'runtime.log');
      if (ep.kind === 'project' && !raw.length) {
        const ring = await api('/api/v1/projects/' + encodeURIComponent(ep.id) + '/logs').catch(() => null);
        if (ring && (ring.logs || []).length) {
          raw = ring.logs;
          source = 'node ring (runtime.log empty)';
          note = 'runtime.log has no lines yet; showing the in-memory ring.';
        }
      }
      showConsole(raw, {
        online: r.online !== false,
        source,
        note: note || (r.online === false
          ? 'The node is offline. This is the last known output, not a live stream.'
          : 'Live from ' + (ep.kind === 'bot' ? 'the bot process' : 'the project runtime.log') + ' · refreshes every 2 seconds while this page is open.'),
      });
    }
  } catch (err) {
    S.console.lastErr = err.message;
    setTag($('console-badge'), 'error', 'red');
    renderConsole();
    if ($('console-note')) $('console-note').textContent = 'Console could not load: ' + err.message;
  } finally {
    S.console.loading = false;
    if (S.page === 'logs') renderConsole();
  }
}

function toggleConsolePause() {
  S.console.paused = !S.console.paused;
  renderConsole();
  if (!S.console.paused) loadConsole(true).catch(() => {});
  toast(S.console.paused ? 'Console paused. The source keeps running.' : 'Console resumed.', S.console.paused ? 'warning' : 'success');
}

function toggleConsoleFollow() {
  S.console.follow = !S.console.follow;
  renderConsole();
  toast(S.console.follow ? 'Following the newest line.' : 'Auto-scroll off. Scroll freely.', 'success');
}

function copyConsole() {
  const text = (S.console.lines || []).join('\n');
  if (!text) { toast('Nothing to copy yet.', 'warning'); return; }
  const done = () => toast('Copied ' + S.console.lines.length + ' console lines.');
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text).then(done).catch(() => fallbackCopy(text, done));
  } else {
    fallbackCopy(text, done);
  }
}

function clearConsoleView() {
  S.console.skip = (S.console.raw || []).length;
  S.console.lines = [];
  S.console.lastErr = '';
  renderConsole();
  toast('Console view cleared. New output still arrives; the node file is untouched.', 'warning');
}

function downloadConsole() {
  const text = (S.console.raw || []).join('\n');
  if (!text) { toast('Nothing to download yet.', 'warning'); return; }
  const name = 'console-' + consoleLabel().replace(/[^a-z0-9._-]+/gi, '-').toLowerCase() + '-' +
    new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-') + '.log';
  const blob = new Blob([text], { type: 'text/plain' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  toast('Downloaded ' + name);
}

async function refreshLogs(force) {
  if (S.logPaused && !force) return;
  try {
    const data = await api('/api/v1/logs?n=1000');
    S.logs = (data.logs || []).slice(-1000);
    renderLogs();
    if ((S.console.source || 'panel') === 'panel') {
      showConsole(S.logs, {
        online: true,
        source: 'panel ring · ' + (data.held || S.logs.length) + ' held',
        note: 'Panel events are this service\'s own log ring. For bot stdout and install output, choose a Runtime source above.',
      });
    }
  } catch (e) {
    if ($('log-count')) $('log-count').textContent = 'panel log unavailable: ' + e.message;
  }
  if ((S.console.source || 'panel') !== 'panel') await loadConsole(force);
}

function connectLogs() {
  if (S.es) return;
  try {
    S.es = new EventSource('/api/v1/logs/stream');
    S.es.onmessage = (ev) => {
      if (S.logPaused) return;
      try {
        const e = JSON.parse(ev.data);
        S.logs.push(e);
        if (S.logs.length > 1000) S.logs.splice(0, S.logs.length - 1000);
        if (S.page === 'logs') {
          renderLogs();
          if ((S.console.source || 'panel') === 'panel') {
            S.console.raw.push(consoleText(e));
            if (S.console.raw.length > CONSOLE_MAX) S.console.raw.splice(0, S.console.raw.length - CONSOLE_MAX);
            if (!S.console.skip) {
              S.console.lines.push(consoleText(e));
              if (S.console.lines.length > CONSOLE_MAX) S.console.lines.splice(0, S.console.lines.length - CONSOLE_MAX);
            }
            renderConsole();
          }
        }
      } catch (err) {}
    };
    S.es.onerror = () => {};
  } catch (e) {}
}

function exportLogs() {
  const rows = [['time', 'level', 'source', 'message']].concat(S.logs.map((e) => [new Date((e.t || 0) * 1000).toISOString(), e.level || 'INFO', guide(e.msg), e.msg || '']));
  const csv = rows.map((r) => r.map((v) => '"' + String(v).replaceAll('"', '""') + '"').join(',')).join('\n');
  const blob = new Blob([csv], { type: 'text/csv' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'runway-logs.csv';
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  toast('CSV export downloaded.');
}

/* ---------------------------------------------------------------- api page */

async function refreshApi() {
  const [sys, lanes, settings, health, keys, eps] = await Promise.all([
    api('/api/v1/system'),
    api('/api/v1/lanes').catch(() => null),
    api('/api/v1/settings').catch(() => null),
    api('/api/v1/health').catch(() => null),
    api('/api/v1/keys').catch(() => null),
    api('/api/v1/endpoints').catch(() => null),
  ]);
  S.sys = sys || S.sys;
  S.lanes = lanes;
  S.keys = (keys && keys.keys) || [];
  S.endpoints = (eps && eps.endpoints) || [];
  renderApi(sys, lanes, settings, health);
  renderKeys();
  renderEndpoints();
}

function renderApi(sys, lanes, settings, health) {
  const base = location.origin;
  ['api-url', 'health-url', 'workspace-id'].forEach((id) => {
    const el = $(id);
    if (el) { el.readOnly = true; el.title = 'Derived from the live panel. Change the service environment, not the browser.'; }
  });
  if ($('api-url')) $('api-url').value = base + '/api/v1';
  if ($('health-url')) $('health-url').value = '/api/v1/health';
  if ($('workspace-id')) $('workspace-id').value = (sys && sys.node && sys.node.host) || 'runway-state';
  const status = $('api-status');
  if (status) {
    const kag = String((sys && sys.kaggle && sys.kaggle.status) || 'unknown');
    const node = sys && sys.node && sys.node.online ? 'online' : 'offline';
    status.innerHTML = 'Connected to <b>' + esc(base) + '</b> · Kaggle <b>' + esc(kag) + '</b> · node <b>' + esc(node) + '</b> · health ' + (health && health.ok ? '<b>ok</b>' : '<b>not ok</b>') + '. Provider tokens stay on the server.';
  }
  const checklist = $('api-checklist');
  if (checklist) {
    const lines = checklist.querySelectorAll('.metricline');
    const kag = String((sys && sys.kaggle && sys.kaggle.status) || 'unknown');
    const vals = [
      ['HTTPS endpoint', location.protocol === 'https:' ? 'Present' : 'Local HTTP', location.protocol === 'https:' ? 'green' : 'amber'],
      ['Panel authentication', 'Session cookie', 'green'],
      ['Provider token storage', 'Server environment', 'green'],
      ['Kaggle kernel', kag, kag.toUpperCase() === 'RUNNING' ? 'green' : 'amber'],
      ['Live telemetry agent', sys && sys.node && sys.node.online ? 'Online' : 'Offline', sys && sys.node && sys.node.online ? 'green' : 'amber'],
    ];
    lines.forEach((r, i) => {
      if (!vals[i]) return;
      const span = r.querySelector('span'), tag = r.querySelector('.tag');
      if (span) span.textContent = vals[i][0];
      if (tag) setTag(tag, vals[i][1], vals[i][2]);
    });
  }
  const routes = $('api-routes');
  if (routes) {
    const code = routes.querySelector('.code');
    if (code) {
      const rows = (S.endpoints || []).slice(0, 14);
      code.textContent = rows.length
        ? rows.map((e) => (e.method + '    ' + e.path).padEnd(52) + ' ' + e.auth).join('\n')
        : 'GET    /api/v1/state\nGET    /api/v1/projects\nPOST   /api/v1/projects\nGET    /api/v1/runtime/sessions\nPOST   /api/v1/runtime/sessions/action\nGET    /api/v1/metrics';
    }
  }
  const curls = $('key-curls');
  if (curls) {
    curls.textContent = [
      'export RUNWAY_KEY=ws_your_key_here',
      'BASE=' + location.origin + '/api/v1',
      '',
      '# create a project (stopped until you start it)',
      'curl -s -H "Authorization: Bearer $RUNWAY_KEY" -H "Content-Type: application/json" \\',
      '  -X POST $BASE/projects -d \'{"name":"my-bot","runtime":"worker","entry":"main.py"}\'',
      '',
      '# list projects · read sessions · save automation',
      'curl -s -H "Authorization: Bearer $RUNWAY_KEY" $BASE/projects',
      'curl -s -H "Authorization: Bearer $RUNWAY_KEY" $BASE/runtime/sessions',
      'curl -s -H "Authorization: Bearer $RUNWAY_KEY" -H "Content-Type: application/json" \\',
      '  -X POST $BASE/runtime/sessions/settings -d \'{"rotate_after_s":42600}\'',
    ].join('\n');
  }
}

function renderKeys() {
  const rows = $('key-rows');
  const count = $('master-key-count');
  const keys = S.keys || [];
  if (count) count.textContent = keys.length ? keys.length + ' key' + (keys.length === 1 ? '' : 's') : 'no keys';
  if (!rows) return;
  if (!keys.length) {
    rows.innerHTML = '<tr><td colspan="6" class="hint">No keys yet. Mint one above and copy it before leaving this page.</td></tr>';
    return;
  }
  rows.innerHTML = keys.map((k) => {
    const scope = k.scope || 'master';
    const tag = scope === 'website' ? 'green' : 'amber';
    return '<tr><td><b>' + esc(k.label || 'master') + '</b><div class="hint" style="margin:2px 0 0">' + esc(k.masked || '') + '</div></td>' +
      '<td><span class="tag ' + tag + '">' + esc(scope) + '</span></td>' +
      '<td>' + esc(k.created ? new Date(k.created * 1000).toLocaleDateString() : '—') + '</td>' +
      '<td>' + esc(k.last_used ? ago(k.last_used) : 'never') + '</td>' +
      '<td>' + esc(k.uses || 0) + '</td>' +
      '<td style="text-align:right"><button class="btn xs danger" onclick="revokeKey(\'' + esc(k.id) + '\')">Revoke</button></td></tr>';
  }).join('');
}

function renderEndpoints() {
  const body = $('api-ep-rows');
  const label = $('api-endpoint-count');
  const list = S.endpoints || [];
  if (label) label.textContent = list.length + ' routes · this table is the live panel contract';
  if (!body) return;
  const filter = String(($('api-ep-filter') || {}).value || '').toLowerCase();
  const rows = list.filter((e) => !filter || (e.method + ' ' + e.path + ' ' + e.auth + ' ' + e.what).toLowerCase().includes(filter));
  body.innerHTML = rows.map((e) => {
    const m = String(e.method || 'GET').toUpperCase();
    const cls = m === 'POST' ? 'amber' : m === 'DELETE' ? 'red' : 'green';
    return '<tr><td><span class="tag ' + cls + '">' + esc(m) + '</span></td><td><code>' + esc(e.path) + '</code></td><td><span class="tag gray">' + esc(e.auth) + '</span></td><td class="hint">' + esc(e.what) + '</td></tr>';
  }).join('') || '<tr><td colspan="4" class="hint">No route matches that filter.</td></tr>';
  const f = $('api-ep-filter');
  if (f && !f.dataset.wired) {
    f.dataset.wired = '1';
    f.addEventListener('input', renderEndpoints);
  }
}

async function mintMasterKey() {
  const label = String(($('mk-label') || {}).value || '').trim();
  const scope = String(($('mk-scope') || {}).value || 'website');
  const out = $('mk-output');
  if (!label) { toast('Give the key a label first.', 'warning'); return; }
  try {
    const r = await api('/api/v1/keys', { method: 'POST', body: JSON.stringify({ label, scope }) });
    const raw = r.key || '';
    if (out) {
      out.innerHTML = '<div class="notice" style="margin-top:12px;border-color:#bfe3c9;background:#f1fbf4"><b>Copy this key now.</b> It is not stored in the browser and cannot be shown again.</div>' +
        '<div class="code" id="mk-raw" style="margin-top:9px;user-select:all">' + esc(raw) + '</div>' +
        '<div class="actions" style="margin-top:9px"><button class="btn soft" onclick="copyKey()">Copy key</button><span class="hint">scope ' + esc(scope) + '</span></div>';
    }
    if ($('mk-label')) $('mk-label').value = '';
    toast('Key minted · copy it before leaving.', 'success');
    await refreshApi();
  } catch (err) {
    toast('Mint failed: ' + err.message, 'error');
  }
}

function copyKey() {
  const el = $('mk-raw');
  const text = el ? el.textContent : '';
  if (!text) return;
  const done = () => toast('Key copied.');
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text).then(done).catch(() => fallbackCopy(text, done));
  } else {
    fallbackCopy(text, done);
  }
}

function fallbackCopy(text, done) {
  const ta = document.createElement('textarea');
  ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
  document.body.appendChild(ta); ta.select();
  try { document.execCommand('copy'); done(); } catch (e) { toast('Copy failed — select the key text', 'error'); }
  ta.remove();
}

async function revokeKey(id) {
  if (!id || !confirm('Revoke this key? Any client using it stops working on the next request.')) return;
  try {
    await api('/api/v1/keys/' + encodeURIComponent(id), { method: 'DELETE' });
    toast('Key revoked.');
    await refreshApi();
  } catch (err) {
    toast('Revoke failed: ' + err.message, 'error');
  }
}

async function testApi() {
  try {
    const h = await api('/api/v1/health');
    toast('Panel API answered: ' + (h.ok ? 'ok' : 'not ready'));
    const st = $('api-status');
    if (st) st.innerHTML = 'Test succeeded · <b>' + esc(location.origin) + '</b> answered <b>' + esc(JSON.stringify(h).slice(0, 160)) + '</b>';
  } catch (err) {
    toast('Test failed: ' + err.message, 'error');
  }
}

/* ---------------------------------------------------------------- settings */

async function refreshSettings() {
  const [sett, fa, dev, sys] = await Promise.all([
    api('/api/v1/settings'),
    api('/api/v1/2fa').catch(() => null),
    api('/api/v1/auth/devices').catch(() => null),
    api('/api/v1/system').catch(() => null),
  ]);
  S.sys = sys || S.sys;
  renderSettings(sett, fa, dev, sys);
}

function renderSettings(sett, fa, dev, sys) {
  const s = (sett && sett.settings) || {};
  if ($('st-ntfy')) $('st-ntfy').value = s.ntfy_topic || '';
  if ($('st-announcement')) $('st-announcement').value = s.announcement || '';
  if ($('st-kaggle')) $('st-kaggle').value = s.kaggle_ref || '';
  if ($('st-kaggle-b')) $('st-kaggle-b').value = s.kaggle_ref_b || '';
  if ($('st-version')) $('st-version').textContent = 'v' + ((sys && sys.panel && sys.panel.version) || '?');
  if ($('st-backend')) setTag($('st-backend'), 'live panel API', 'green');
  if ($('st-workspace')) { $('st-workspace').value = 'Run Way'; $('st-workspace').disabled = true; $('st-workspace').title = 'The panel name is code-level.'; }
  if ($('st-default-runtime')) {
    $('st-default-runtime').disabled = true;
    $('st-default-runtime').title = 'The active slot is controlled by the session ledger.';
  }
  if ($('st-timezone')) {
    $('st-timezone').disabled = true;
    $('st-timezone').title = 'Times are rendered in the browser timezone.';
  }
  ['st-notify-start', 'st-notify-expiry', 'st-notify-handover', 'st-notify-errors'].forEach((id) => {
    const el = $(id);
    if (el) { el.disabled = true; el.title = 'No per-event notification rule is stored yet; ntfy messages are sent by the controller.'; }
  });

  if ($('twofa-badge')) setTag($('twofa-badge'), fa && fa.enabled ? 'Enabled' : 'Disabled', fa && fa.enabled ? 'green' : 'amber');
  if ($('security-body')) {
    const rows = (dev && dev.devices) || [];
    $('security-body').innerHTML = '<div class="metricline"><span>Two-factor</span><b>' + (fa && fa.enabled ? 'TOTP enabled' : 'TOTP not enabled') + '</b></div>' +
      (rows.length ? rows.map((d) => '<div class="metricline"><span>' + esc(d.ua || d.id || 'device') + '<br><span class="hint">' + esc(d.ip || '') + ' · ' + (d.current ? 'this device' : ago(d.at)) + '</span></span>' +
        (d.current ? '<span class="tag green">current</span>' : '<button class="btn xs danger" onclick="revokeDevice(\'' + esc(d.id) + '\')">Revoke</button>') + '</div>').join('')
        : '<div class="empty">No device records.</div>');
  }
}

async function saveSettings() {
  const body = {
    ntfy_topic: String(($('st-ntfy') || {}).value || '').trim(),
    announcement: String(($('st-announcement') || {}).value || '').trim(),
    kaggle_ref: String(($('st-kaggle') || {}).value || '').trim(),
    kaggle_ref_b: String(($('st-kaggle-b') || {}).value || '').trim(),
  };
  try {
    await api('/api/v1/settings', { method: 'POST', body: JSON.stringify(body) });
    toast('Panel preferences saved.');
    await refreshSettings();
  } catch (err) {
    toast('Save failed: ' + err.message, 'error');
  }
}

async function loadDevices() {
  try {
    const dev = await api('/api/v1/auth/devices');
    renderSettings(null, (S.sys && S.sys.twofa) || null, dev, S.sys);
    toast('Device list refreshed.');
  } catch (err) {
    toast('Devices failed: ' + err.message, 'error');
  }
}

async function revokeDevice(id) {
  if (!confirm('Revoke this device session?')) return;
  try {
    await api('/api/v1/auth/devices/revoke', { method: 'POST', body: JSON.stringify({ id }) });
    toast('Device revoked.');
    loadDevices();
  } catch (err) {
    toast('Revoke failed: ' + err.message, 'error');
  }
}

/* ---------------------------------------------------------------- bots */

async function refreshBots() {
  const d = await api('/api/v1/bots');
  S.bots = d.bots || [];
  renderBots();
  renderConsoleSources();
}

function renderBots() {
  const bots = S.bots || [];
  const managed = bots.filter((b) => b.runtime !== 'external');
  const running = bots.filter((b) => String(b.status).toUpperCase() === 'RUNNING');
  const auto = managed.filter((b) => b.autorestart);
  const restarts = managed.reduce((a, b) => a + (b.restarts_1h || 0), 0);
  const set = (id, v) => { const el = $(id); if (el) el.textContent = v; };
  set('bot-stat-total', bots.length);
  set('bot-stat-running', running.length);
  set('bot-stat-auto', auto.length);
  set('bot-stat-restarts', restarts);
  set('bot-summary', bots.length + ' runtimes · ' + running.length + ' reporting live · ' + auto.length + ' on autorestart');
  setTag($('bot-badge'), running.length ? 'live' : 'idle', running.length ? 'green' : 'amber');
  const body = $('bot-rows');
  if (!body) return;
  if (!bots.length) {
    body.innerHTML = '<tr><td colspan="7" class="empty">No runtimes. Create a worker project and start it.</td></tr>';
    return;
  }
  body.innerHTML = bots.map((b) => {
    const status = b.status || 'UNKNOWN';
    const external = b.runtime === 'external';
    const reach = b.reachable !== false;
    const actions = external
      ? '<div class="tableactions">' +
        '<button class="btn xs" onclick="botLogs(\'' + esc(b.id) + '\')">Logs</button>' +
        (b.id === 'kaggle-node' ? '<a class="btn xs" href="https://www.kaggle.com/code/' + esc((S.state && S.state.settings && S.state.settings.kaggle_ref) || '') + '" target="_blank" rel="noopener">Open ↗</a>' : '') +
        '</div>'
      : '<div class="tableactions">' +
        '<button class="btn xs" onclick="botAction(\'' + esc(b.id) + '\',\'start\')">Start</button>' +
        '<button class="btn xs" onclick="botAction(\'' + esc(b.id) + '\',\'restart\')">Restart</button>' +
        '<button class="btn xs" onclick="botAction(\'' + esc(b.id) + '\',\'stop\')">Stop</button>' +
        '<button class="btn xs" onclick="botLogs(\'' + esc(b.id) + '\')">Logs</button>' +
        '</div>';
    return '<tr><td><b>' + esc(b.name || b.id) + '</b><div class="hint">' + esc(b.id) + '</div></td>' +
      '<td>' + esc(b.runtime || 'worker') + '</td>' +
      '<td><span class="tag ' + (reach ? tagClass(status) : 'amber') + '">' + esc(status) + (reach ? '' : ' · silent') + '</span>' +
        (!reach && b.last_seen ? '<div class="hint">last seen ' + esc(ago(b.last_seen)) + '</div>' : '') + '</td>' +
      '<td>' + esc(b.pid || '—') + '</td>' +
      '<td>' + esc(b.uptime_s ? fmtDur(b.uptime_s) : '—') + '</td>' +
      '<td>' + (external
        ? '<span class="hint">' + (b.id === 'kaggle-node' ? 'node-managed' : 'Render-managed') + '</span>'
        : '<label class="toggle"><input type="checkbox" ' + (b.autorestart ? 'checked' : '') +
          ' onchange="botAction(\'' + esc(b.id) + '\',\'autorestart\',this.checked)"><span></span></label>') + '</td>' +
      '<td>' + actions + '</td></tr>';
  }).join('');
}

async function botAction(id, action, value) {
  if (action === 'restart' && !confirm('Restart ' + id + ' now?')) return;
  try {
    await api('/api/v1/bots/' + encodeURIComponent(id) + '/action', {
      method: 'POST', body: JSON.stringify({ action, value }),
    });
    toast('Bot ' + action + ' requested · ' + id);
    await refreshBots();
  } catch (err) {
    toast('Bot ' + action + ' failed: ' + err.message, 'error');
  }
}

function botConsoleText(row) {
  if (row == null) return '';
  if (typeof row === 'string') return row;
  if (row.msg != null) {
    return (row.t ? '[' + clock(row.t) + '] ' : '') + String(row.level || 'INFO').toUpperCase().padEnd(5) + ' ' + String(row.msg);
  }
  return String(row.line || row.text || '');
}

async function botLogs(id) {
  S.botConsole.id = id;
  S.botConsole.paused = false;
  if ($('bot-console-title')) $('bot-console-title').textContent = 'Logs · ' + id;
  if ($('bot-console-badge')) setTag($('bot-console-badge'), 'reading', 'gray');
  await refreshBotConsole(true);
}

async function refreshBotConsole(force) {
  const id = S.botConsole.id;
  if (!id) return;
  if (S.botConsole.paused && !force) return;
  if (S.botConsole.loading) return;
  S.botConsole.loading = true;
  const out = $('bot-console');
  try {
    const r = await api('/api/v1/bots/' + encodeURIComponent(id) + '/logs?n=2000');
    const raw = (r.logs || []).map(botConsoleText).filter(Boolean);
    S.botConsole.raw = raw;
    S.botConsole.note = r.note || '';
    const lines = raw.slice(-CONSOLE_MAX);
    if (out) {
      out.textContent = lines.length ? lines.join('\n') : 'No lines yet from ' + id + '.';
      out.scrollTop = out.scrollHeight;
    }
    if ($('bot-console-badge')) {
      setTag($('bot-console-badge'), r.online === false ? 'offline' : (r.source || 'live'),
        r.online === false ? 'amber' : 'green');
    }
    if ($('bot-console-note')) $('bot-console-note').textContent = (r.note || '') +
      (r.online === false ? ' The node is silent; this is the last known output.' : '');
  } catch (err) {
    if (out) out.textContent = 'Logs failed: ' + err.message;
    if ($('bot-console-badge')) setTag($('bot-console-badge'), 'error', 'red');
  } finally {
    S.botConsole.loading = false;
  }
}

function toggleBotConsolePause() {
  S.botConsole.paused = !S.botConsole.paused;
  toast(S.botConsole.paused ? 'Bot console paused.' : 'Bot console resumed.', 'success');
  if (!S.botConsole.paused) refreshBotConsole(true).catch(() => {});
}

function copyBotConsole() {
  const text = (S.botConsole.raw || []).slice(-CONSOLE_MAX).join('\n');
  if (!text) { toast('No bot log to copy.', 'warning'); return; }
  const done = () => toast('Copied ' + (S.botConsole.raw || []).length + ' log lines.');
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text).then(done).catch(() => fallbackCopy(text, done));
  } else {
    fallbackCopy(text, done);
  }
}

function clearBotConsole() {
  if ($('bot-console')) $('bot-console').textContent = S.botConsole.id
    ? 'View cleared · waiting for new output from ' + S.botConsole.id + '…'
    : 'No log selected.';
  S.botConsole.raw = [];
  toast('Bot console cleared. The node file is untouched.', 'warning');
}

function refreshBotConsoleNow() { refreshBotConsole(true).catch(() => {}); }

/* ---------------------------------------------------------------- ai */

async function refreshAI() {
  const [p, m, st] = await Promise.all([
    api('/api/v1/ai/providers'),
    api('/api/v1/ai/models'),
    api('/api/v1/ai/stats').catch(() => ({})),
  ]);
  S.aiProviders = p.providers || [];
  S.aiModels = m.models || [];
  S.aiStats = st || {};
  renderAI();
}

function renderAI() {
  const provs = S.aiProviders || [];
  const models = S.aiModels || [];
  const usage = (S.aiStats && S.aiStats.usage_today) || {};
  const reqs = Object.values(usage).reduce((a, r) => a + (r.requests || 0), 0);
  const tokens = Object.values(usage).reduce((a, r) => a + (r.tokens || 0), 0);
  const ready = provs.filter((r) => r.ready);
  const set = (id, v) => { const el = $(id); if (el) el.textContent = v; };
  set('ai-stat-providers', provs.length);
  set('ai-stat-ready', ready.length + ' ready');
  set('ai-stat-models', models.length);
  set('ai-stat-requests', reqs);
  set('ai-stat-tokens', tokens.toLocaleString() + ' tokens');
  const body = $('ai-provider-rows');
  if (body) {
    body.innerHTML = provs.map((r) => '<tr><td><b>' + esc(r.id) + '</b></td>' +
      '<td><span class="tag ' + (r.limit === 'ip' ? 'amber' : 'gray') + '">' + esc(r.limit) + '</span></td>' +
      '<td>' + (r.needs_key ? (r.key_set ? '<span class="tag green">set</span>' : '<span class="tag amber">' + esc(r.key_env) + '</span>') : '<span class="hint">none</span>') + '</td>' +
      '<td>' + esc(r.models || 0) + '</td>' +
      '<td>' + esc((r.usage && r.usage.requests) || 0) + ' / ' + esc(((r.usage && r.usage.tokens) || 0).toLocaleString()) + '</td></tr>').join('')
      || '<tr><td colspan="5" class="empty">No provider lanes yet. Use Sync models.</td></tr>';
  }
  renderAIModels();
}

function renderAIModels() {
  const body = $('ai-model-rows');
  if (!body) return;
  const filter = String(($('ai-filter') || {}).value || '').toLowerCase();
  const rows = (S.aiModels || []).filter((m) => !filter || String(m.id).toLowerCase().includes(filter)).slice(0, 300);
  body.innerHTML = rows.map((m) => '<tr style="cursor:pointer" onclick="selectAIModel(\'' + esc(m.id) + '\')">' +
    '<td><b>' + esc(m.id) + '</b></td><td>' + esc(m.provider) + '</td>' +
    '<td><span class="tag ' + (m.ready ? 'green' : 'gray') + '">' + (m.ready ? 'ready' : 'key needed') + '</span></td></tr>').join('')
    || '<tr><td colspan="3" class="empty">No models match. Try Sync models.</td></tr>';
}

function filterModels() { renderAIModels(); }
function selectAIModel(id) { if ($('ai-model')) $('ai-model').value = id; toast('Model loaded into the tester.'); }

async function aiAction(what) {
  try {
    const r = await api('/api/v1/ai/' + what, { method: 'POST', body: '{}' });
    toast('AI ' + what + ' done' + (r && r.added ? ' · ' + (r.added.length || r.added) + ' added' : ''));
    await refreshAI();
  } catch (err) {
    toast('AI ' + what + ' failed: ' + err.message, 'error');
  }
}

async function pickRoute() {
  const task = String(($('ai-route-task') || {}).value || 'chat');
  const out = $('ai-route-out');
  if (out) out.textContent = 'Picking a lane…';
  try {
    const r = await api('/api/v1/ai/route?task=' + encodeURIComponent(task));
    if (out) out.textContent = JSON.stringify(r, null, 2);
    const lane = $('ai-stat-lane');
    if (lane) lane.textContent = (r.provider || r.lane || '—');
  } catch (err) {
    if (out) out.textContent = 'Route failed: ' + err.message;
  }
}

async function aiAsk() {
  const model = String(($('ai-model') || {}).value || '').trim();
  const prompt = String(($('ai-prompt') || {}).value || '').trim();
  const out = $('ai-answer');
  if (!prompt) { toast('Write a prompt first.', 'warning'); return; }
  if (out) out.textContent = 'Sending…';
  try {
    const r = await api('/api/v1/ai/chat', {
      method: 'POST',
      body: JSON.stringify({ model, prompt, max_tokens: 256 }),
    });
    const text = (((r.choices || [])[0] || {}).message || {}).content || JSON.stringify(r, null, 2);
    if (out) out.textContent = text + (r.ms ? '\n\n· ' + r.provider + ' · ' + r.ms + ' ms · ' + r.tokens + ' tokens' : '');
  } catch (err) {
    if (out) out.textContent = 'Chat failed: ' + err.message;
  }
}

/* ---------------------------------------------------------------- proxies */

async function refreshProxies() {
  const [st, live] = await Promise.all([
    api('/api/v1/proxies'),
    api('/api/v1/proxies/live?n=80').catch(() => ({ proxies: [] })),
  ]);
  S.proxies = st || {};
  S.proxyLive = live.proxies || [];
  renderProxies();
}

function renderProxies() {
  const st = S.proxies || {};
  const sum = st.summary || {};
  const lanes = st.lanes || {};
  const rows = S.proxyLive || [];
  const set = (id, v) => { const el = $(id); if (el) el.textContent = v; };
  set('proxy-stat-total', (sum.total || 0).toLocaleString());
  set('proxy-stat-target', (sum.target || 0).toLocaleString() + ' target');
  set('proxy-stat-alive', (sum.alive || 0).toLocaleString());
  set('proxy-stat-dead', (sum.dead || 0).toLocaleString() + ' dead · ' + (sum.unchecked || 0).toLocaleString() + ' unchecked');
  set('proxy-stat-p50', (sum.p50_ms || 0) + ' ms');
  set('proxy-stat-disk', (sum.db_mb || 0) + ' MB');
  set('proxy-stat-sources', (st.sources || 0) + ' sources · every ' + Math.round((st.interval || 300) / 60) + 'm');
  set('proxy-msg', rows.length + ' fastest alive · masked');
  setTag($('proxy-badge'), (sum.alive || 0) ? 'pool live' : 'pool empty', (sum.alive || 0) ? 'green' : 'amber');
  const body = $('proxy-rows');
  if (body) {
    body.innerHTML = rows.map((r) => '<tr><td>' + esc(r.proxy) + '</td><td>' + esc(r.lane || '—') + '</td>' +
      '<td>' + esc(r.ms) + ' ms</td><td>' + esc(r.requests || 0) + '</td>' +
      '<td>' + esc(r.checked ? ago(r.checked) : '—') + '</td></tr>').join('')
      || '<tr><td colspan="5" class="empty">Pool is empty. Point it at a source or use Fetch + check.</td></tr>';
  }
  const laneBox = $('proxy-lanes');
  if (laneBox) {
    const names = Object.keys(lanes);
    laneBox.innerHTML = names.map((k) => {
      const v = lanes[k] || {};
      return '<div class="metricline"><span>' + esc(k) + '</span><b>' + esc(v.alive || 0) + ' alive · ' + esc(v.p50_ms || 0) + ' ms</b></div>' +
        '<div class="meter"><i style="width:' + clamp(100 * (v.alive || 0) / Math.max(1, v.ips || 1)) + '%"></i></div>';
    }).join('') || '<div class="empty">No lane checked yet.</div>';
  }
  const src = $('proxy-source');
  if (src) src.textContent = location.origin + '/api/v1/proxies/source?format=txt';
}

async function proxyAction(what) {
  const path = what === 'fetch' ? '/api/v1/proxies/fetch'
    : what === 'drop' ? '/api/v1/proxies/drop' : '/api/v1/proxies/validate';
  const body = what === 'fetch' ? { limit: 400, check: 400 }
    : what === 'drop' ? { age: 86400, min_fails: 3 } : { size: 400 };
  try {
    const r = await api(path, { method: 'POST', body: JSON.stringify(body) });
    toast(what + ' · ' + JSON.stringify(r).slice(0, 120));
    await refreshProxies();
  } catch (err) {
    toast('Proxy ' + what + ' failed: ' + err.message, 'error');
  }
}

function copyProxySource() {
  const text = location.origin + '/api/v1/proxies/source?format=txt';
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text).then(() => toast('Source URL copied.')).catch(() => fallbackCopy(text, () => toast('Source URL copied.')));
  } else {
    fallbackCopy(text, () => toast('Source URL copied.'));
  }
}

/* ---------------------------------------------------------------- deployments */

async function refreshDeployments() {
  const d = await api('/api/v1/deployments');
  S.deployments = d.deployments || [];
  renderDeployments();
}

function renderDeployments() {
  const rows = S.deployments || [];
  const set = (id, v) => { const el = $(id); if (el) el.textContent = v; };
  set('deploy-count', rows.length + ' DEPLOYS');
  set('deploy-summary', rows.length ? 'Newest first · Render service history' : 'No deploys returned by Render.');
  const body = $('deploy-rows');
  if (!body) return;
  body.innerHTML = rows.map((d) => '<tr><td><b>' + esc(d.project) + '</b></td>' +
    '<td><code>' + esc(d.commit || '—') + '</code></td>' +
    '<td><span class="tag ' + tagClass(d.status) + '">' + esc(d.status) + '</span></td>' +
    '<td>' + esc(d.when ? stamp(Math.floor(new Date(d.when).getTime() / 1000)) : '—') + '</td>' +
    '<td><span class="hint">' + esc(d.id || '—') + '</span></td></tr>').join('')
    || '<tr><td colspan="5" class="empty">No deployments found.</td></tr>';
}

/* ---------------------------------------------------------------- terminal */

async function refreshTerm() {
  try {
    const r = await api('/api/v1/term');
    const sessions = r.sessions || [];
    const sid = String(($('term-session') || {}).value || 'default');
    const cur = sessions.find((s) => s.session === sid) || sessions[0] || {};
    if ($('term-cwd')) $('term-cwd').value = cur.cwd || '/root';
    renderTermHistory(cur.history || []);
  } catch (e) {
    if ($('term-history')) $('term-history').innerHTML = '<div class="errbox">Terminal history unavailable: ' + esc(e.message) + '</div>';
    throw e;
  }
}

function renderTermHistory(hist) {
  const box = $('term-history');
  if (!box) return;
  box.innerHTML = (hist || []).slice(-12).reverse().map((cmd) =>
    '<div class="metricline"><span class="hint">$</span><b style="font-family:ui-monospace,monospace;font-weight:600;font-size:9px;overflow:hidden;text-overflow:ellipsis">' +
    esc(cmd) + '</b></div>').join('') || '<div class="empty">No commands yet.</div>';
}

async function termRun() {
  const cmd = String(($('term-cmd') || {}).value || '').trim();
  const sid = String(($('term-session') || {}).value || 'default');
  const out = $('term-output');
  if (!cmd) { toast('Type a command first.', 'warning'); return; }
  if (out) out.textContent = '$ ' + cmd + '\n\nRunning…';
  try {
    const r = await api('/api/v1/term', {
      method: 'POST', body: JSON.stringify({ cmd, session: sid, timeout: 120 }),
    });
    if (out) out.textContent = '$ ' + cmd + '\n' + (r.out || '(no output)') + '\n\n· exit ' + r.code + ' · ' + r.ms + ' ms · cwd ' + r.cwd;
    if ($('term-cwd')) $('term-cwd').value = r.cwd || '/root';
    await refreshTerm();
  } catch (err) {
    if (out) out.textContent = '$ ' + cmd + '\n\n' + err.message;
  }
}

async function termReset() {
  const sid = String(($('term-session') || {}).value || 'default');
  try {
    await api('/api/v1/term/reset', { method: 'POST', body: JSON.stringify({ session: sid }) });
    if ($('term-output')) $('term-output').textContent = 'Shell reset. Working directory is /root.';
    await refreshTerm();
    toast('Terminal reset.');
  } catch (err) {
    toast('Reset failed: ' + err.message, 'error');
  }
}

/* ---------------------------------------------------------------- audit */

async function refreshAudit() {
  const a = await api('/api/v1/audit');
  const rows = a.rows || [];
  S.audit = rows;
  const set = (id, v) => { const el = $(id); if (el) el.textContent = v; };
  set('audit-stat-rows', rows.length);
  set('audit-stat-cap', (a.cap || 600) + ' held');
  set('audit-stat-logins', rows.filter((r) => String(r.action || '') === 'login').length);
  set('audit-stat-projects', rows.filter((r) => String(r.action || '').indexOf('project') === 0).length);
  set('audit-stat-fails', rows.filter((r) => String(r.action || '').indexOf('failed') >= 0).length);
  set('audit-summary', rows.length + ' entries · newest first');
  const body = $('audit-rows');
  if (!body) return;
  body.innerHTML = rows.map((r) => '<tr><td>' + esc(clock(r.t)) + '</td>' +
    '<td><span class="tag ' + (String(r.action).indexOf('failed') >= 0 ? 'red' : 'gray') + '">' + esc(r.action) + '</span></td>' +
    '<td>' + esc(r.detail || '—') + '</td><td>' + esc(r.who || 'admin') + '</td></tr>').join('')
    || '<tr><td colspan="4" class="empty">Nothing recorded yet.</td></tr>';
}

/* ---------------------------------------------------------------- boot */

function bind() {
  document.querySelectorAll('.nav button').forEach((b) => {
    b.addEventListener('click', () => go(b.dataset.page));
  });
  const overlay = $('overlay');
  if (overlay) overlay.addEventListener('click', closeMenu);
  const hamb = document.querySelector('.hamb');
  if (hamb) hamb.addEventListener('click', toggleMenu);
  const search = $('project-search');
  if (search) search.addEventListener('input', renderProjects);
  const upload = $('upload-input');
  if (upload) upload.addEventListener('change', () => addFiles(upload.files));
  const logTabs = $('log-tabs');
  if (logTabs) {
    logTabs.querySelectorAll('button').forEach((b) => b.addEventListener('click', () => {
      logTabs.querySelectorAll('button').forEach((x) => x.classList.remove('active'));
      b.classList.add('active');
      S.logFilter = b.dataset.filter || 'all';
      renderLogs();
    }));
  }
  const logoutBtn = $('side-logout');
  if (logoutBtn) logoutBtn.addEventListener('click', logout);
  const newBtn = document.querySelector('[onclick="openModal(\'project-modal\')"]');
  if (newBtn) newBtn.addEventListener('click', (e) => { e.preventDefault(); openNewProject(); });
  const fileNew = $('session-mapping');
  if (fileNew) { /* mapping saved by inline handler */ }
  document.querySelectorAll('a[href^="/classic"]').forEach(() => {});
}

async function boot() {
  bind();
  const hash = String(location.hash || '').replace('#', '');
  if (PAGES[hash]) S.page = hash;
  go(S.page, true);
  await Promise.allSettled([
    refreshCore().catch((e) => showPageError('dashboard', e)),
    refreshSessions().catch((e) => { if (S.page === 'sessions') showPageError('sessions', e); }),
    api('/api/v1/system').then((s) => { S.sys = s; }).catch(() => {}),
    api('/api/v1/lanes').then((l) => { S.lanes = l; }).catch(() => {}),
    refreshStorage(),
  ]);
  renderDashboard();
  connectLogs();
  setInterval(() => { if (!document.hidden) refreshCore().catch(() => {}); }, 20000);
  setInterval(() => { if (!document.hidden) refreshSessions().catch(() => {}); }, 15000);
  setInterval(() => { if (!document.hidden) api('/api/v1/system').then((s) => { S.sys = s; if (S.page === 'dashboard' || S.page === 'metrics') renderDashboard(); }).catch(() => {}); }, 12000);
  setInterval(() => { if (!document.hidden) refreshLogs().catch(() => {}); }, 30000);
  // The console is the one thing that must feel live. Two seconds is a poll,
  // not a websocket, but it is fast enough to watch pip install line by line.
  setInterval(() => {
    if (!document.hidden && S.page === 'logs' && !S.console.paused) loadConsole().catch(() => {});
  }, 2000);
  setInterval(() => {
    if (!document.hidden && S.page === 'bots' && S.botConsole.id && !S.botConsole.paused) refreshBotConsole().catch(() => {});
  }, 3000);
  setInterval(() => { if (!document.hidden) refreshStorage().catch(() => {}); }, 60000);
  S.booted = true;
}

window.addEventListener('hashchange', () => {
  const name = String(location.hash || '').replace('#', '');
  if (PAGES[name] && name !== S.page) go(name, true);
});

if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
else boot();
