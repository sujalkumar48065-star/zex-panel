/* Run Way — project workspace data layer for the supplied project page.
   Every action here hits the real panel API. Nothing is simulated: a Start
   that fails is reported as a failure, a file list is the node's file list,
   and metrics the node does not measure say N/A with the reason. */
'use strict';

const $ = (id) => document.getElementById(id);

const P = {
  projects: [],
  currentId: null,
  project: null,
  folder: '',
  logs: [],
  logRaw: [],
  logSkip: 0,
  logFollow: true,
  logPaused: false,
  logBusy: false,
  logOnline: true,
  logSource: 'runtime.log',
  logNote: '',
  cmdLines: [],
  nodeRoot: '',
  filter: '',
  envKeys: [],
  envDraft: [],
  envOriginal: [],
  tab: 'console',
  logTimer: null,
  statTimer: null,
  stats: {},
  busy: false,
};

const STATUS_CLASS = {
  RUNNING: 'running', SERVING: 'running', HEALTHY: 'running',
  STOPPED: 'stopped', IDLE: 'stopped', EMPTY: 'stopped', EXITED: 'stopped',
  ERROR: 'error', BACKOFF: 'error', THROTTLED: 'error', STALLED: 'error',
  DEPS_FAILED: 'error', BUILD_FAILED: 'error',
};

function safe(v) {
  return String(v == null ? '' : v).replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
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
  if (!s) return '—';
  if (s < 60) return s + 's';
  const m = Math.floor(s / 60), h = Math.floor(m / 60), d = Math.floor(h / 24);
  if (d) return d + 'd ' + (h % 24) + 'h';
  if (h) return h + 'h ' + String(m % 60).padStart(2, '0') + 'm';
  return m + 'm';
}

function fmtWhen(ts) {
  if (!ts) return '—';
  const n = Number(ts);
  const ms = n > 1e12 ? n : n * 1000;
  return new Date(ms).toLocaleString('en-GB', { hour12: false });
}

function ago(ts) {
  if (!ts) return 'never';
  const n = Number(ts);
  const ms = n > 1e12 ? n : n * 1000;
  const s = Math.max(0, Math.round((Date.now() - ms) / 1000));
  if (s < 60) return s + 's ago';
  if (s < 3600) return Math.floor(s / 60) + 'm ago';
  if (s < 86400) return Math.floor(s / 3600) + 'h ago';
  return Math.floor(s / 86400) + 'd ago';
}

function stateClass(status) {
  return STATUS_CLASS[String(status || '').toUpperCase()] || 'stopped';
}

function statusLabel(status) {
  const s = String(status || 'UNKNOWN').toUpperCase();
  return s === 'SERVING' ? 'SERVING' : s;
}

function toast(title, message, type) {
  const stack = $('toastStack');
  if (!stack) return;
  const node = document.createElement('div');
  node.className = 'toast ' + (type === 'success' ? '' : (type || ''));
  node.innerHTML = '<span class="toast-icon">' +
    (type === 'success' ? '✓' : type === 'error' ? '!' : '⚠') +
    '</span><div><b></b><small></small></div>';
  node.querySelector('b').textContent = title;
  node.querySelector('small').textContent = message || '';
  stack.append(node);
  setTimeout(() => {
    node.style.opacity = '0';
    node.style.transform = 'translateX(12px)';
    setTimeout(() => node.remove(), 250);
  }, 3600);
}

async function api(path, opts) {
  const options = Object.assign({ credentials: 'same-origin' }, opts || {});
  options.headers = Object.assign({ 'Content-Type': 'application/json' },
    (opts && opts.headers) || {});
  const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
  if (ctrl && !options.signal) options.signal = ctrl.signal;
  const limit = (opts && opts.timeout) || 25000;
  const timer = ctrl ? setTimeout(() => ctrl.abort(), limit) : null;
  let res;
  try {
    res = await fetch(path, options);
  } catch (e) {
    if (e && (e.name === 'AbortError' || e.code === 20)) {
      throw new Error('no answer in ' + Math.round(limit / 1000) + 's — the node did not respond');
    }
    throw e;
  } finally {
    if (timer) clearTimeout(timer);
  }
  let data = null;
  try { data = await res.json(); } catch (e) { data = null; }
  if (res.status === 401) {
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

function managed(id) {
  return P.projects.find((p) => p.id === id) || null;
}

/* ---------------------------------------------------------------- views */

async function loadProjects() {
  const data = await api('/api/v1/state');
  P.projects = (data.projects || []).filter((p) => p && p.managed && p.id);
  renderProjects();
}

function renderProjects() {
  const grid = $('projectGrid');
  if (!grid) return;
  grid.innerHTML = '';
  if (!P.projects.length) {
    const note = document.createElement('div');
    note.className = 'info-note';
    note.style.gridColumn = '1 / -1';
    note.textContent = 'No managed projects yet. Create one below — it stays stopped until you press Start.';
    grid.append(note);
  }
  P.projects.forEach((p) => {
    const el = document.createElement('article');
    el.className = 'card project-card';
    el.tabIndex = 0;
    el.setAttribute('role', 'button');
    el.setAttribute('aria-label', 'Open ' + (p.name || p.id));
    const status = statusLabel(p.status);
    const cpuNote = p.runtime === 'static' ? 'static files' : (p.entry || 'runtime');
    el.innerHTML =
      '<div class="project-top"><div class="project-icon">⌘</div>' +
      '<span class="status ' + stateClass(p.status) + '">● ' + safe(status) + '</span></div>' +
      '<h3>' + safe(p.name || p.id) + '</h3>' +
      '<p>' + safe(p.note || p.type || 'Project workspace') + '</p>' +
      '<div class="project-meta"><span>⌁ <b>' + safe(p.type || p.runtime || '—') + '</b></span>' +
      '<span>▤ <b>' + (p.file_count == null ? '—' : p.file_count + ' items') + '</b></span>' +
      '<span>◷ <b>' + (p.uptime_s ? fmtDur(p.uptime_s) : 'not running') + '</b></span></div>' +
      '<div class="openhint">Open workspace →</div>';
    el.onclick = () => openProject(p.id);
    el.onkeydown = (e) => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openProject(p.id); }
    };
    grid.append(el);
  });
  const add = document.createElement('button');
  add.className = 'card add-card';
  add.innerHTML = '<span><span class="plus">＋</span><b>Create a new project</b><br>' +
    '<small>Set up a separate runtime workspace</small></span>';
  add.onclick = openCreateProject;
  grid.append(add);
}

function backToProjects() {
  stopTimers();
  $('detailView').classList.remove('active');
  $('projectsView').classList.add('active');
  $('crumbName').textContent = 'Projects';
  if (location.search) {
    try { history.replaceState(null, '', '/project'); } catch (e) {}
  }
  P.currentId = null;
  P.project = null;
  loadProjects().catch(() => {});
}

async function openProject(id) {
  if (!id) return;
  P.currentId = id;
  $('projectsView').classList.remove('active');
  $('detailView').classList.add('active');
  $('crumbName').textContent = 'Project';
  try {
    try { history.replaceState(null, '', '/project?id=' + encodeURIComponent(id)); } catch (e) {}
    await refreshProject(true);
    switchTab('console');
  } catch (err) {
    toast('Could not open project', err.message, 'error');
  }
}

async function refreshProject(initial) {
  const data = await api('/api/v1/projects/' + encodeURIComponent(P.currentId));
  P.project = data.project || null;
  if (!P.project) throw new Error('project not found');
  P.projectId = P.currentId;
  if (initial) {
    P.folder = '';
    P.filter = '';
    P.logSkip = 0;
    P.cmdLines = [];
    P.logPaused = false;
    P.logFollow = true;
    if ($('commandInput')) $('commandInput').value = '';
    if ($('filterInput')) $('filterInput').value = '';
    loadNodeRoot().catch(() => {});
  }
  renderDetail();
  await Promise.all([
    renderConsole().catch(() => {}),
    renderMetrics().catch(() => {}),
    renderFiles().catch(() => {}),
    renderEnv().catch(() => {}),
  ]);
  startTimers();
}

function renderDetail() {
  const p = P.project;
  if (!p) return;
  const status = statusLabel(p.status);
  $('detailName').textContent = p.name || p.id;
  $('detailDescription').textContent = (p.note || 'Project workspace') +
    ' · ' + (p.type || p.runtime || 'runtime');
  const badge = $('detailStatus');
  badge.className = 'status ' + stateClass(p.status);
  badge.textContent = '● ' + status;
  const running = ['RUNNING', 'SERVING'].includes(String(p.status).toUpperCase());
  $('detailActions').innerHTML =
    (running
      ? '<button class="btn danger" onclick="stopProject()">■ Stop</button>' +
        '<button class="btn" onclick="restartProject()">↻ Restart</button>'
      : '<button class="btn primary" onclick="startProject()">▶ Start</button>') +
    '<button class="btn" onclick="killProject()">✕ Kill</button>' +
    '<button class="btn" onclick="refreshProject()">⟳ Refresh</button>';
}

/* ---------------------------------------------------------------- console */

function normalizeLog(row) {
  if (row == null) return '';
  if (typeof row === 'string') return row;
  if (row.msg != null) {
    const t = row.t ? new Date(Number(row.t) * 1000).toLocaleTimeString('en-GB', { hour12: false }) + ' ' : '';
    return t + String(row.msg);
  }
  return String(row.line || row.text || JSON.stringify(row));
}

async function renderConsole() {
  return loadConsole(false);
}

async function loadConsole(force) {
  const p = P.project;
  if (!p) return;
  if (P.logPaused && !force) return;
  if (P.logBusy) return;
  P.logBusy = true;
  try {
    const id = encodeURIComponent(P.currentId);
    const tail = await api('/api/v1/projects/' + id + '/logs/tail?n=2000');
    let raw = (tail.logs || []).map(normalizeLog).filter((x) => x !== '');
    let source = tail.source || 'runtime.log';
    let online = tail.online !== false;
    let note = tail.note || '';
    if (!raw.length) {
      const ring = await api('/api/v1/projects/' + id + '/logs').catch(() => null);
      if (ring && (ring.logs || []).length) {
        raw = ring.logs.map(normalizeLog).filter((x) => x !== '');
        source = ring.source || 'node ring';
        online = ring.online !== false;
        note = note || ring.note || 'runtime.log is empty; showing the in-memory ring.';
      } else if (ring) {
        online = ring.online !== false;
        note = note || ring.note || '';
      }
    }
    P.logRaw = raw;
    P.logOnline = online;
    P.logSource = source;
    P.logNote = note;
    // A cleared view shows only lines that arrived after the clear. If the log
    // rotated (shorter than the clear marker) start again from the top.
    if (P.logSkip > raw.length) P.logSkip = 0;
    const visible = P.logSkip ? raw.slice(P.logSkip) : raw;
    P.logs = visible.slice(-6000);
    P.logErr = '';
  } catch (e) {
    P.logErr = e.message;
    P.logOnline = false;
  } finally {
    P.logBusy = false;
  }
  drawConsole();
}

function drawConsole() {
  const term = $('terminal');
  if (!term) return;
  const p = P.project || {};
  const running = ['RUNNING', 'SERVING'].includes(String(p.status).toUpperCase());
  const controls = $('consoleControls');
  if (controls) {
    controls.innerHTML =
      (running
        ? '<button class="btn danger xs" onclick="stopProject()">■ Stop</button>' +
          '<button class="btn xs" onclick="restartProject()">↻ Restart</button>'
        : '<button class="btn primary xs" onclick="startProject()">▶ Start</button>') +
      '<button class="btn xs" onclick="killProject()">✕ Kill</button>' +
      '<button class="btn xs" onclick="toggleLogPause()">' + (P.logPaused ? '▶ Resume' : '⏸ Pause') + '</button>' +
      '<button class="btn xs" onclick="toggleLogFollow()">' + (P.logFollow ? '⇩ Following' : '⇩ Follow') + '</button>' +
      '<button class="btn xs" onclick="copyLogs()">⧉ Copy</button>' +
      '<button class="btn xs" onclick="clearLogs()">⌫ Clear view</button>' +
      '<button class="btn xs" onclick="downloadLogs()">↓ .log</button>';
  }
  const filter = String(P.filter || '').toLowerCase();
  let rows = P.logs || [];
  if (filter) rows = rows.filter((l) => String(l).toLowerCase().indexOf(filter) >= 0);
  const cmdRows = filter
    ? (P.cmdLines || []).filter((l) => String(l).toLowerCase().indexOf(filter) >= 0)
    : (P.cmdLines || []);
  const atBottom = term.scrollTop + term.clientHeight >= term.scrollHeight - 24;
  let text = '';
  if (P.logSkip && rows.length) text += '— view cleared · showing new output only —\n';
  if (rows.length) {
    text += rows.join('\n');
  } else if (P.logErr) {
    text += '[panel] ' + P.logErr;
  } else if (P.logSkip) {
    text += 'View cleared · waiting for new output…';
  } else if (running) {
    text += '[panel] Process is running but has not written a line yet.';
  } else {
    text += '[panel] This project is not running.\nPress Start to launch it. Logs appear here as soon as the process writes.';
  }
  if (cmdRows.length) {
    if (text) text += '\n\n';
    text += '── node commands (not in runtime.log) ──\n' + cmdRows.join('\n');
  }
  term.textContent = text;
  if (P.logFollow || atBottom || P.logSkip) term.scrollTop = term.scrollHeight;
  const stateEl = $('terminalState');
  if (stateEl) {
    stateEl.textContent = (running ? 'Process is running' : 'Process is not running') +
      ' · ' + (P.logPaused ? 'paused' : 'live every 2 s') +
      (P.logOnline ? '' : ' · node offline');
  }
  const meta = $('terminalMeta');
  if (meta) {
    meta.textContent = P.logSource + ' · ' + (P.logRaw || []).length + ' lines held' +
      ' · ' + (P.logOnline ? 'node answering' : 'last known output') +
      (P.logNote ? ' · ' + P.logNote : '');
  }
}

function applyFilter() {
  const input = $('filterInput');
  P.filter = input ? input.value.trim() : '';
  drawConsole();
}

function clearFilter() {
  if ($('filterInput')) $('filterInput').value = '';
  P.filter = '';
  drawConsole();
}

function sendCommand() { applyFilter(); }

function toggleLogPause() {
  P.logPaused = !P.logPaused;
  drawConsole();
  if (!P.logPaused) loadConsole(true).catch(() => {});
  toast(P.logPaused ? 'Console paused' : 'Console resumed',
    P.logPaused ? 'The process keeps writing; the view is frozen.' : 'Following live output again.',
    'success');
}

function toggleLogFollow() {
  P.logFollow = !P.logFollow;
  drawConsole();
  toast(P.logFollow ? 'Following the newest line' : 'Auto-scroll off',
    P.logFollow ? 'The console scrolls as new lines arrive.' : 'Scroll freely; press Follow to resume.',
    'success');
}

function copyLogs() {
  const text = ((P.logs || []).join('\n') + ((P.cmdLines || []).length
    ? '\n\n── node commands ──\n' + P.cmdLines.join('\n') : ''));
  if (!text.trim()) { toast('Nothing to copy yet', 'The console is empty.', 'warning'); return; }
  const done = () => toast('Copied console output', (P.logs || []).length + ' log lines.', 'success');
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text).then(done).catch(() => fallbackCopyProject(text, done));
  } else {
    fallbackCopyProject(text, done);
  }
}

function fallbackCopyProject(text, done) {
  const ta = document.createElement('textarea');
  ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
  document.body.appendChild(ta); ta.select();
  try { document.execCommand('copy'); done(); } catch (e) {
    toast('Copy failed', 'Select the console text manually.', 'error');
  }
  ta.remove();
}

function clearLogs() {
  P.logSkip = (P.logRaw || []).length;
  P.logs = [];
  P.cmdLines = [];
  P.logErr = '';
  drawConsole();
  toast('Console view cleared', 'Only the browser view. runtime.log on the node is untouched.', 'warning');
}

function downloadLogs() {
  const text = (P.logRaw || []).join('\n') +
    ((P.cmdLines || []).length ? '\n\n── node commands ──\n' + P.cmdLines.join('\n') : '');
  if (!text.trim()) { toast('Nothing to download yet', 'The console is empty.', 'warning'); return; }
  const blob = new Blob([text], { type: 'text/plain' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = (P.currentId || 'project') + '-' + new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-') + '.log';
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  toast('Log file downloaded', a.download, 'success');
}

function shq(value) {
  return "'" + String(value || '').replace(/'/g, "'\\''") + "'";
}

async function loadNodeRoot() {
  try {
    const h = await api('/api/v1/node/health');
    if (h && h.root) P.nodeRoot = String(h.root);
  } catch (e) {}
  if (!P.nodeRoot) P.nodeRoot = '/root/nexora-projects';
}

async function runNodeCommand() {
  const input = $('commandInput');
  const cmd = input ? input.value.trim() : '';
  if (!P.currentId) { toast('Open a project first', 'The command needs a project folder.', 'warning'); return; }
  if (!cmd) { toast('Type a command first', 'For example: pip install -r requirements.txt', 'warning'); return; }
  if (!P.nodeRoot) await loadNodeRoot();
  const full = 'cd ' + shq(P.nodeRoot.replace(/\/+$/, '') + '/' + P.currentId) + ' && ' + cmd;
  P.cmdLines.push('$ ' + cmd);
  P.logFollow = true;
  drawConsole();
  if (input) input.value = '';
  toast('Running on the node', cmd, 'success');
  try {
    const r = await api('/api/v1/term', {
      method: 'POST',
      body: JSON.stringify({ cmd: full, session: 'project:' + P.currentId, timeout: 300 }),
      timeout: 330000,
    });
    const out = String(r.out || '(no output)');
    P.cmdLines.push(out);
    P.cmdLines.push('· exit ' + r.code + ' · ' + r.ms + ' ms · cwd ' + r.cwd);
    if (P.cmdLines.length > 3000) P.cmdLines.splice(0, P.cmdLines.length - 3000);
    drawConsole();
    toast('Command finished', 'exit ' + r.code + ' · ' + r.ms + ' ms', r.code === 0 ? 'success' : 'warning');
    loadConsole(true).catch(() => {});
  } catch (e) {
    P.cmdLines.push('[panel] ' + e.message);
    drawConsole();
    toast('Command failed', e.message, 'error');
  }
}

/* ---------------------------------------------------------------- actions */

async function act(action) {
  if (P.busy) return;
  P.busy = true;
  try {
    const out = await api('/api/v1/projects/' + encodeURIComponent(P.currentId) + '/action', {
      method: 'POST', body: JSON.stringify({ action }),
    });
    const rec = out.project || out;
    const status = rec && rec.status ? rec.status : '';
    toast(action + ' accepted', P.currentId + ' → ' + (status || 'request sent'),
      status && stateClass(status) === 'error' ? 'warning' : 'success');
    await refreshProject();
  } catch (err) {
    toast(action + ' failed', err.message, 'error');
  } finally {
    P.busy = false;
  }
}

function startProject() {
  if (!P.project) return;
  if (['RUNNING', 'SERVING'].includes(String(P.project.status).toUpperCase())) {
    toast('Already running', 'This project is already running.', 'warning');
    return;
  }
  act('start');
}

function stopProject() {
  if (!P.project) return;
  act('stop');
}

function restartProject() {
  if (!P.project) return;
  act('restart');
}

function killProject() {
  if (!P.project) return;
  confirmAction('Kill the process?',
    'This force-stops ' + (P.project.name || P.project.id) +
    '. Use it when Stop did not take effect; unsaved process state is lost.',
    () => act('kill'));
}

/* ---------------------------------------------------------------- metrics */

async function renderMetrics() {
  const p = P.project;
  if (!p) return;
  let stats = {};
  try {
    stats = await api('/api/v1/projects/' + encodeURIComponent(P.currentId) + '/stats');
  } catch (e) { stats = {}; }
  P.stats = stats || {};
  const running = ['RUNNING', 'SERVING'].includes(String(p.status).toUpperCase());
  const uptime = (stats && stats.uptime_s) || p.uptime_s || 0;
  const rss = stats && stats.rss ? stats.rss : 0;
  const files = p.file_count;

  $('projectMetrics').innerHTML = [
    card('Process state', statusLabel(p.status), running ? 'Measured on the node' : 'Last known state',
      running ? 100 : 0, stateClass(p.status) === 'error'),
    card('Uptime', running ? fmtDur(uptime) : '—', running ? 'Measured from process start' : 'Starts when the process runs',
      running ? Math.min(100, uptime / 3600 * 100) : 0),
    card('Memory (RSS)', rss ? fmtBytes(rss) : 'N/A', rss ? 'Resident set · measured' : 'Not reported while stopped',
      rss ? Math.min(100, rss / (512 * 1048576) * 100) : 0),
    card('Project files', files == null ? 'N/A' : String(files), 'Persistent store on the node',
      files == null ? 0 : Math.min(100, files)),
  ].join('');

  const rows = [
    ['Process ID', p.pid || stats.pid || '—'],
    ['Port', p.port || stats.port || '—'],
    ['Entry file', p.entry || '—'],
    ['Start command', p.start_cmd || '—'],
    ['Restart policy', p.restart_policy || '—'],
    ['Last exit', p.last_exit && p.last_exit.code != null ? 'code ' + p.last_exit.code : '—'],
  ];
  $('resourceBars').innerHTML = rows.map((r) =>
    '<div class="healthrow"><span>' + safe(r[0]) + '</span><b class="mono">' + safe(r[1]) + '</b></div>'
  ).join('') +
    '<div class="info-note">CPU is not sampled per project by the node agent, so no CPU percentage is shown. ' +
    'Memory RSS, uptime, PID and port are real measurements.</div>';

  const badge = $('healthBadge');
  badge.className = 'status ' + stateClass(p.status);
  badge.textContent = statusLabel(p.status);
  const health = [
    ['Process', running ? 'Running' : statusLabel(p.status)],
    ['Runtime provider', 'Kaggle notebook node'],
    ['Heartbeat', P.stats && P.stats.state ? 'state ' + P.stats.state : (running ? 'process alive' : '—')],
    ['Files on node', files == null ? 'N/A' : String(files)],
    ['Uptime', running ? fmtDur(uptime) : '—'],
  ];
  $('healthRows').innerHTML = health.map((r) =>
    '<div class="healthrow"><span>' + safe(r[0]) + '</span><b>' + safe(r[1]) + '</b></div>').join('');
}

function card(label, value, sub, pct, bad) {
  return '<div class="card metric-card"><div class="metric-label">' + safe(label) +
    '<span class="metric-icon">' + (bad ? '!' : '⌁') + '</span></div>' +
    '<div class="metric-value">' + safe(value) + '</div>' +
    '<div class="metric-sub">' + safe(sub) + '</div>' +
    '<div class="meter"><i style="width:' + Math.max(0, Math.min(100, pct || 0)) + '%"></i></div></div>';
}

/* ---------------------------------------------------------------- files */

function renderCrumbs() {
  const el = $('breadcrumbs');
  if (!el) return;
  const parts = String(P.folder || '').split('/').filter(Boolean);
  let path = '';
  const bits = ['<button onclick="navigateFolder(\'\')">⌂ Root</button>'];
  parts.forEach((part) => {
    path = path ? path + '/' + part : part;
    bits.push('<span>›</span><button onclick="navigateFolder(\'' + safe(path) + '\')">' + safe(part) + '</button>');
  });
  el.innerHTML = bits.join('');
}

async function renderFiles() {
  const list = $('fileList');
  if (!list || !P.project) return;
  renderCrumbs();
  list.innerHTML = '<div class="empty">Reading /' + safe(P.folder) + '…</div>';
  try {
    const q = new URLSearchParams({ path: P.folder || '' });
    const data = await api('/api/v1/projects/' + encodeURIComponent(P.currentId) + '/files?' + q);
    renderFileList(data.entries || []);
  } catch (err) {
    list.innerHTML = '<div class="empty">Could not list files: ' + safe(err.message) + '</div>';
  }
}

function renderFileList(entries) {
  const list = $('fileList');
  if (!list) return;
  entries = entries.slice().sort((a, b) => {
    const ad = a.type === 'dir' || a.dir;
    const bd = b.type === 'dir' || b.dir;
    if (ad !== bd) return ad ? -1 : 1;
    return String(a.name).localeCompare(String(b.name));
  });
  list.innerHTML = '';
  if (!entries.length && !P.folder) {
    list.innerHTML = '<div class="empty">This project folder is empty. Upload a file or create a folder to get started.</div>';
    return;
  }
  entries.forEach((f) => {
    const isDir = f.type === 'dir' || f.dir;
    const rel = (P.folder ? P.folder + '/' : '') + f.name;
    const row = document.createElement('div');
    row.className = 'file-row';
    const actions = isDir
      ? '<button class="btn xs" onclick="navigateFolder(\'' + safe(rel) + '\')">Open folder</button>'
      : '<button class="btn xs" onclick="viewFile(\'' + safe(rel) + '\')">View / Edit</button>' +
        '<button class="btn xs" onclick="downloadFile(\'' + safe(rel) + '\')">↓ Download</button>';
    row.innerHTML = '<div class="file-main"><div class="file-ico ' + (isDir ? 'folder' : '') + '">' +
      (isDir ? '▰' : '▤') + '</div><div class="file-info"><b>' + safe(f.name) + '</b><small>' +
      (isDir ? 'Folder' : fmtBytes(f.size) + (f.mtime ? ' · ' + ago(f.mtime) : '')) +
      '</small></div></div><div class="file-actions">' + actions +
      '<button class="btn danger xs" onclick="deleteFile(\'' + safe(rel) + '\')">Delete</button></div>';
    list.append(row);
  });
}

function navigateFolder(path) {
  P.folder = String(path || '').replace(/^\/+|\/+$/g, '');
  renderFiles();
}

function createFolder() {
  if (!P.project) return;
  showModal('Create folder',
    '<div class="field"><label>Folder name</label><input id="folderName" placeholder="e.g. assets"></div>' +
    '<p class="hint">New folder location: /' + safe(P.folder || '') + '</p>',
    [{ label: 'Cancel', fn: closeModal }, {
      label: 'Create folder', primary: true, fn: () => {
        const name = ($('folderName') || {}).value || '';
        if (!name.trim() || /[\\/]/.test(name)) {
          toast('Invalid folder name', 'Enter a name without slashes.', 'error');
          return;
        }
        const rel = (P.folder ? P.folder + '/' : '') + name.trim();
        api('/api/v1/projects/' + encodeURIComponent(P.currentId) + '/files/mkdir', {
          method: 'POST', body: JSON.stringify({ path: rel }),
        }).then(() => {
          closeModal();
          renderFiles();
          toast('Folder created', name.trim() + ' was created on the node.', 'success');
        }).catch((err) => toast('Folder failed', err.message, 'error'));
      },
    }]);
}

function uploadFiles(fileList) {
  if (!P.project || !fileList || !fileList.length) return;
  const files = Array.from(fileList);
  let done = 0, failed = 0;
  const next = () => {
    const file = files.shift();
    if (!file) {
      $('uploadInput').value = '';
      renderFiles();
      renderProjects();
      toast('Upload finished', done + ' uploaded' + (failed ? ', ' + failed + ' failed' : '') +
        '. No process was started.', failed ? 'warning' : 'success');
      return;
    }
    if (file.size > 24 * 1024 * 1024) {
      failed++;
      toast('File too large', file.name + ' is over the 24 MB single-request limit.', 'error');
      next();
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      const b64 = String(reader.result || '').split(',', 2)[1] || '';
      const rel = (P.folder ? P.folder + '/' : '') + file.name;
      api('/api/v1/projects/' + encodeURIComponent(P.currentId) + '/files', {
        method: 'POST', body: JSON.stringify({ path: rel, content: b64 }),
      }).then(() => { done++; next(); })
        .catch((err) => {
          failed++;
          toast('Upload failed', file.name + ': ' + err.message, 'error');
          next();
        });
    };
    reader.onerror = () => {
      failed++;
      toast('Upload failed', 'Could not read ' + file.name, 'error');
      next();
    };
    reader.readAsDataURL(file);
  };
  next();
}

function downloadFile(rel) {
  if (!P.project) return;
  location.href = '/api/v1/projects/' + encodeURIComponent(P.currentId) +
    '/files/raw?path=' + encodeURIComponent(rel);
}

async function viewFile(rel) {
  if (!P.project) return;
  let text = '';
  try {
    const res = await fetch('/api/v1/projects/' + encodeURIComponent(P.currentId) +
      '/files/raw?path=' + encodeURIComponent(rel), { credentials: 'same-origin' });
    if (res.status === 401) { location.href = '/login'; return; }
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const buf = await res.arrayBuffer();
    text = new TextDecoder('utf-8', { fatal: false }).decode(buf);
    if (text.indexOf('\u0000') !== -1) {
      toast('Binary file', rel + ' looks binary. Download it instead of editing.', 'warning');
      return;
    }
  } catch (err) {
    toast('Could not read file', err.message, 'error');
    return;
  }
  showModal('View / Edit · ' + rel,
    '<textarea class="editor" id="fileEditor" spellcheck="false"></textarea>' +
    '<p class="hint">Saving writes the file on the node. It never starts or restarts the process.</p>',
    [{ label: 'Close', fn: closeModal }, {
      label: 'Save changes', primary: true, fn: () => {
        const body = ($('fileEditor') || {}).value || '';
        const b64 = btoa(unescape(encodeURIComponent(body)));
        api('/api/v1/projects/' + encodeURIComponent(P.currentId) + '/files', {
          method: 'POST', body: JSON.stringify({ path: rel, content: b64 }),
        }).then(() => {
          closeModal();
          renderFiles();
          toast('File saved', rel + ' was written on the node. No process was started.', 'success');
        }).catch((err) => toast('Save failed', err.message, 'error'));
      },
    }], true);
  const ed = $('fileEditor');
  if (ed) ed.value = text;
}

function deleteFile(rel) {
  if (!P.project) return;
  confirmAction('Delete ' + rel + '?',
    'This removes the file or folder from persistent project storage on the node. It cannot be undone.',
    () => {
      api('/api/v1/projects/' + encodeURIComponent(P.currentId) + '/files?path=' +
        encodeURIComponent(rel), { method: 'DELETE' })
        .then(() => {
          renderFiles();
          renderProjects();
          toast('Deleted', rel + ' was removed.', 'warning');
        })
        .catch((err) => toast('Delete failed', err.message, 'error'));
    });
}

/* ---------------------------------------------------------------- env */

async function renderEnv() {
  const data = await api('/api/v1/projects/' + encodeURIComponent(P.currentId));
  const p = data.project || {};
  P.envOriginal = (p.env_keys || Object.keys(p.env || {})).slice();
  P.envDraft = P.envOriginal.map((k) => ({
    key: k,
    value: '',
    masked: (p.env && p.env[k]) || '••••••••',
    original: true,
  }));
  drawEnv();
}

function drawEnv() {
  const host = $('envList');
  if (!host) return;
  if (!P.envDraft.length) {
    host.innerHTML = '<div class="empty">No environment variables yet.</div>';
    return;
  }
  host.innerHTML = '';
  P.envDraft.forEach((e, i) => {
    const row = document.createElement('div');
    row.className = 'env-row';
    row.innerHTML =
      '<input aria-label="Variable key" value="' + safe(e.key) + '" placeholder="KEY"' +
      (e.original ? ' readonly title="Rename by removing and adding a new key"' : '') +
      ' oninput="P.envDraft[' + i + '].key=this.value">' +
      '<input aria-label="Variable value" type="password" value="" placeholder="' +
      (e.original ? escapeAttr(e.masked) + ' · leave blank to keep' : 'Value') + '"' +
      ' oninput="P.envDraft[' + i + '].value=this.value">' +
      '<button class="btn danger xs" onclick="removeEnv(' + i + ')">Remove</button>';
    host.append(row);
  });
}

function escapeAttr(v) {
  return String(v == null ? '' : v).replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function addEnv() {
  P.envDraft.push({ key: '', value: '', masked: '', original: false });
  drawEnv();
  toast('Variable added', 'Fill in the key and value, then save.', 'success');
}

function removeEnv(i) {
  P.envDraft.splice(i, 1);
  drawEnv();
  toast('Variable removed', 'Save environment to apply this change.', 'warning');
}

function saveEnvironment() {
  if (!P.project) return;
  const set = {};
  const seen = new Set();
  for (const e of P.envDraft) {
    const key = String(e.key || '').trim();
    if (!key) { toast('Variable key required', 'Every row needs a key; remove empty rows.', 'error'); return; }
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(key)) {
      toast('Invalid variable key', key + ' is not a valid environment name.', 'error');
      return;
    }
    if (seen.has(key)) { toast('Duplicate variable', 'Each key must be unique.', 'error'); return; }
    seen.add(key);
    if (String(e.value || '').length) set[key] = e.value;
  }
  const unset = P.envOriginal.filter((k) => !seen.has(k));
  api('/api/v1/projects/' + encodeURIComponent(P.currentId) + '/action', {
    method: 'POST', body: JSON.stringify({ action: 'env', set, unset }),
  }).then(() => {
    toast('Environment saved',
      'Applied to the node project. New values reach the process on the next start.', 'success');
    renderEnv().catch(() => {});
  }).catch((err) => toast('Save failed', err.message, 'error'));
}

/* ---------------------------------------------------------------- settings */

function renderSettingsTab() {
  const p = P.project;
  if (!p) return;
  $('settingName').value = p.name || p.id;
  $('settingDescription').value = p.note || '';
  const rt = $('settingRuntime');
  if (rt) {
    rt.innerHTML = '<option>Python</option><option>Node.js</option><option>Custom command</option>';
    const label = p.runtime === 'static' ? 'Custom command'
      : (String(p.entry || '').match(/\.js$/) ? 'Node.js' : 'Python');
    rt.value = label;
    rt.disabled = true;
    rt.title = 'The runtime kind is fixed after creation. It can be changed from the classic panel.';
  }
  $('settingEntry').value = p.entry || '';
  $('settingCommand').value = p.start_cmd || '';
  $('settingDirectory').value = 'node:/' + p.id;
  $('settingDirectory').readOnly = true;
  $('infoId').textContent = p.id;
  $('infoCreated').textContent = fmtWhen(p.created);
  $('infoDeploy').textContent = p.last_build
    ? (p.last_build.ok ? 'build ok' : 'build failed') + ' · ' + ago(p.last_build.at)
    : 'Not built';
}

function saveProjectSettings() {
  if (!P.project) return;
  const name = String(($('settingName') || {}).value || '').trim();
  if (!name) { toast('Project name required', 'Enter a project name.', 'error'); return; }
  const body = {
    name,
    note: String(($('settingDescription') || {}).value || '').trim(),
    entry: String(($('settingEntry') || {}).value || '').trim() || 'main.py',
    start_cmd: String(($('settingCommand') || {}).value || '').trim(),
  };
  api('/api/v1/projects/' + encodeURIComponent(P.currentId), {
    method: 'POST', body: JSON.stringify(body),
  }).then(() => {
    toast('Settings saved', 'Configuration stored. Nothing was started or restarted.', 'success');
    return refreshProject();
  }).catch((err) => toast('Save failed', err.message, 'error'));
}

function deleteCurrentProject() {
  if (!P.project) return;
  const name = P.project.name || P.project.id;
  confirmAction('Delete project ' + name + '?',
    'This removes the project record and its persistent files on the node. This cannot be undone. ' +
    'Running processes are killed first.',
    () => {
      api('/api/v1/projects/' + encodeURIComponent(P.currentId), { method: 'DELETE' })
        .then(() => {
          closeModal();
          toast('Project deleted', name + ' was removed.', 'warning');
          backToProjects();
        })
        .catch((err) => toast('Delete failed', err.message, 'error'));
    });
}

/* ---------------------------------------------------------------- create */

function openCreateProject() {
  showModal('Create project',
    '<div class="formgrid">' +
    '<div class="field full"><label>Project name</label><input id="newName" placeholder="e.g. My Telegram Bot" maxlength="48"></div>' +
    '<div class="field full"><label>Description</label><textarea id="newDesc" placeholder="What does this project run?"></textarea></div>' +
    '<div class="field"><label>Runtime</label><select id="newRuntime"><option>Python</option><option>Node.js</option><option>Custom command</option></select></div>' +
    '<div class="field"><label>Entry file</label><input id="newEntry" value="main.py"></div>' +
    '</div>' +
    '<div class="info-note">Creating a project only writes its record and starter files. It stays stopped — upload files and set the start command before pressing Start.</div>',
    [{ label: 'Cancel', fn: closeModal }, { label: 'Create project', primary: true, fn: createProject }]);
}

async function createProject() {
  const name = String(($('newName') || {}).value || '').trim();
  if (!name) {
    toast('Project name required', 'Enter a name before creating the project.', 'warning');
    if ($('newName')) $('newName').focus();
    return;
  }
  const runtimeLabel = String(($('newRuntime') || {}).value || 'Python');
  const entry = String(($('newEntry') || {}).value || '').trim() ||
    (runtimeLabel === 'Node.js' ? 'index.js' : 'main.py');
  const body = {
    name,
    runtime: 'worker',
    entry,
    start_cmd: runtimeLabel === 'Node.js' ? 'node ' + entry : 'python -u ' + entry,
    note: String(($('newDesc') || {}).value || '').trim(),
    autostart: false,
  };
  try {
    const out = await api('/api/v1/projects', { method: 'POST', body: JSON.stringify(body) });
    closeModal();
    const rec = out.project || {};
    toast('Project created', name + ' is stopped. Upload files and press Start when ready.', 'success');
    await loadProjects();
    if (rec.id) openProject(rec.id);
    else backToProjects();
  } catch (err) {
    toast('Create failed', err.message, 'error');
  }
}

/* ---------------------------------------------------------------- tabs */

function switchTab(tab) {
  P.tab = tab;
  document.querySelectorAll('.tab').forEach((b) => b.classList.toggle('active', b.dataset.tab === tab));
  document.querySelectorAll('.tabpane').forEach((p) => p.classList.toggle('active', p.id === 'pane-' + tab));
  if (tab === 'files') renderFiles().catch(() => {});
  if (tab === 'environment') renderEnv().catch(() => {});
  if (tab === 'settings') renderSettingsTab();
  const crumb = $('crumbName');
  if (crumb) crumb.textContent = (P.project && P.project.name) || 'Project';
}

/* ---------------------------------------------------------------- modal */

function showModal(title, body, actions, wide) {
  const t = $('modalTitle'), b = $('modalBody'), f = $('modalFoot'), m = $('modal');
  if (!t || !b || !f || !m) return;
  t.textContent = title;
  b.innerHTML = body;
  m.classList.toggle('wide', !!wide);
  f.innerHTML = '';
  (actions || []).forEach((a) => {
    const btn = document.createElement('button');
    btn.className = 'btn' + (a.primary ? ' primary' : '');
    btn.textContent = a.label;
    btn.onclick = a.fn;
    f.append(btn);
  });
  $('modalBackdrop').classList.add('show');
}

function closeModal() {
  const back = $('modalBackdrop');
  if (back) back.classList.remove('show');
}

function backdropClose(e) {
  if (e.target === $('modalBackdrop')) closeModal();
}

function confirmAction(title, description, yes) {
  showModal(title,
    '<p style="font-size:11px;color:#68786d;margin:0">' + safe(description) + '</p>',
    [{ label: 'Cancel', fn: closeModal }, {
      label: 'Confirm', primary: true, fn: () => { closeModal(); yes(); },
    }]);
}

/* ---------------------------------------------------------------- timers */

function startTimers() {
  stopTimers();
  const detail = $('detailView');
  if (!detail || !detail.classList.contains('active')) return;
  P.logTimer = setInterval(() => {
    if (document.hidden || !P.currentId) return;
    if (P.tab === 'console') loadConsole(false).catch(() => {});
  }, 2000);
  P.statTimer = setInterval(() => {
    if (document.hidden || !P.currentId) return;
    refreshProject().catch(() => {});
  }, 20000);
}

function stopTimers() {
  if (P.logTimer) clearInterval(P.logTimer);
  if (P.statTimer) clearInterval(P.statTimer);
  P.logTimer = null;
  P.statTimer = null;
}

/* ---------------------------------------------------------------- boot */

function bind() {
  document.querySelectorAll('.tab').forEach((b) => {
    b.addEventListener('click', () => switchTab(b.dataset.tab));
  });
  const input = $('commandInput');
  if (input) {
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); runNodeCommand(); }
    });
  }
  const term = $('terminal');
  if (term) {
    term.addEventListener('scroll', () => {
      P.logFollow = term.scrollTop + term.clientHeight >= term.scrollHeight - 24;
    });
  }
}

async function boot() {
  bind();
  try {
    await loadProjects();
  } catch (err) {
    toast('Could not load projects', err.message, 'error');
    return;
  }
  const id = new URLSearchParams(location.search).get('id');
  if (id) openProject(id);
}

if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
else boot();
