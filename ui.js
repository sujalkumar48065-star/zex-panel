/* Nexora Cloud — control centre.
 *
 * One file, no framework, no build step. Every view talks to the panel API;
 * the panel forwards project work to the Kaggle node. Nothing here holds
 * secrets: the session cookie is HttpOnly and the node token never leaves the
 * server.
 */
'use strict';

/* ------------------------------------------------------------------ utils */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
}[c]));

const bytes = (n) => {
  n = Number(n) || 0;
  if (n < 1024) return n + ' B';
  const u = ['KB', 'MB', 'GB', 'TB', 'PB'];
  let i = -1;
  do { n /= 1024; i++; } while (n >= 1024 && i < u.length - 1);
  return n.toFixed(n < 10 ? 2 : 1) + ' ' + u[i];
};

const secs = (s) => {
  s = Math.max(0, Math.floor(Number(s) || 0));
  if (s < 60) return s + 's';
  const m = Math.floor(s / 60);
  if (m < 60) return m + 'm ' + (s % 60) + 's';
  const h = Math.floor(m / 60);
  if (h < 24) return h + 'h ' + (m % 60) + 'm';
  return Math.floor(h / 24) + 'd ' + (h % 24) + 'h';
};

const ago = (ts) => {
  const s = Math.floor(Date.now() / 1000) - Number(ts || 0);
  if (!ts) return 'never';
  return s < 5 ? 'just now' : secs(s) + ' ago';
};

const clock = (ts) => new Date((Number(ts) || 0) * 1000)
  .toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });

const b64 = (str) => {
  const raw = new TextEncoder().encode(str);
  let out = '';
  for (const b of raw) out += String.fromCharCode(b);
  return btoa(out);
};

async function api(path, opts = {}) {
  const init = { credentials: 'same-origin', headers: {}, ...opts };
  const saved = localStorage.getItem('nx_token');
  if (saved) init.headers.Authorization = 'Bearer ' + saved;
  if (init.body && typeof init.body !== 'string') {
    init.body = JSON.stringify(init.body);
    init.headers['Content-Type'] = 'application/json';
  }
  const res = await fetch('/api/v1' + path, init);
  let data = null;
  const text = await res.text();
  try { data = text ? JSON.parse(text) : {}; } catch { data = { raw: text }; }
  if (res.status === 401 && !(data && data.totp)) { localStorage.removeItem('nx_token'); showGate(); throw new Error('signed out'); }
  if (!res.ok) {
    const err = new Error((data && (data.error || data.message)) || ('HTTP ' + res.status));
    err.status = res.status; err.data = data;
    throw err;
  }
  return data;
}


function withTimeout(promise, ms) {
  return new Promise((resolve, reject) => {
    const t = setTimeout(() => reject(new Error('timeout after ' + ms + 'ms')), ms);
    Promise.resolve(promise).then(
      (v) => { clearTimeout(t); resolve(v); },
      (e) => { clearTimeout(t); reject(e); },
    );
  });
}

/* ------------------------------------------------------- shared fragments */

function kv(k, v) {
  return `<div class="kv"><span>${k}</span><b>${v == null ? '—' : v}</b></div>`;
}

function spark(values, cls = '') {
  const vals = (values || []).map((v) => Number(v) || 0);
  if (vals.length < 2) return `<div class="spark empty ${cls}">collecting samples…</div>`;
  const max = Math.max.apply(null, vals) || 1;
  const step = 100 / (vals.length - 1);
  const points = vals.map((v, i) => `${(i * step).toFixed(2)},${(100 - (v / max) * 92 - 4).toFixed(2)}`).join(' ');
  const area = `0,100 ${points} 100,100`;
  return `<svg class="spark ${cls}" viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
    <polygon points="${area}" fill="currentColor" opacity=".08"></polygon>
    <polyline points="${points}"></polyline>
  </svg>`;
}

/* ------------------------------------------------------------------ chrome */

function toast(msg, kind = '') {
  const host = $('#toasts');
  const el = document.createElement('div');
  el.className = kind;
  el.textContent = msg;
  host.appendChild(el);
  setTimeout(() => { el.style.opacity = '0'; setTimeout(() => el.remove(), 300); }, 3600);
}

function modal(title, bodyHTML, footerHTML) {
  // Layer the modal over whatever is already in modalHost (usually the
  // project drawer). Replacing innerHTML here used to close the drawer as a
  // side effect of saving a file or adding an env var.
  const host = $('#modalHost');
  const root = document.createElement('div');
  root.className = 'modal';
  root.innerHTML = `<div class="modal-card">
    <div class="modal-h"><h3 style="margin:0;font-size:14px">${esc(title)}</h3>
      <div class="spacer" style="flex:1"></div>
      <button class="iconbtn" data-close="1">✕</button></div>
    <div class="modal-b">${bodyHTML}</div>
    ${footerHTML ? `<div class="modal-f">${footerHTML}</div>` : ''}
  </div>`;
  host.appendChild(root);
  const close = () => { root.remove(); };
  root.querySelectorAll('[data-close]').forEach((b) => b.onclick = close);
  root.onclick = (e) => { if (e.target.classList.contains('modal')) close(); };
  return { close, root };
}

function showGate() {
  // A stale drawer/modal must never sit on top of the login form after a
  // session expires or the user signs out.
  const host = $('#modalHost');
  if (host) host.innerHTML = '';
  $('#gate').classList.remove('hidden');
  $('#app').classList.add('hidden');
}

function showApp() {
  $('#gate').classList.add('hidden');
  $('#app').classList.remove('hidden');
}

/* ------------------------------------------------------------------ state */

const S = {
  view: 'dashboard',
  projects: [],
  project: null,
  drawerTab: 'overview',
  system: null,
  about: null,
  endpoints: [],
  keys: [],
  settings: {},
  logs: [],
  filesPath: '',
  filesPid: '',
  nodeRoot: '',
  nodeEntries: [],
  busy: false,
};

const VIEWS = {
  dashboard: { title: 'Dashboard', crumb: 'workspace' },
  projects: { title: 'Projects & environments', crumb: 'workspace' },
  files: { title: 'File manager', crumb: 'workspace' },
  backend: { title: 'Backend manager', crumb: 'workspace' },
  api: { title: 'APIs & permissions', crumb: 'workspace' },
  bots: { title: 'Bot hosting', crumb: 'compute' },
  ai: { title: 'AI models', crumb: 'workspace' },
  proxies: { title: 'Proxy pool', crumb: 'workspace' },
  node: { title: 'Kaggle node', crumb: 'compute' },
  terminal: { title: 'Terminal', crumb: 'compute' },
  panel: { title: 'Panel', crumb: 'system' },
  audit: { title: 'Audit log', crumb: 'system' },
  github: { title: 'Fallback compute', crumb: 'compute' },
  deployments: { title: 'Deployments', crumb: 'compute' },
  monitor: { title: 'Monitoring & control', crumb: 'system' },
  logs: { title: 'Logs', crumb: 'system' },
  settings: { title: 'Settings', crumb: 'system' },
  docs: { title: 'Manual', crumb: 'system' },
  about: { title: 'About', crumb: 'system' },
};

function go(view) {
  // A project drawer belongs to the view that opened it. Without this, a
  // drawer opened from Files stayed glued over every later view (Proxies,
  // Node, Logs), hiding the page the user just clicked.
  const overlay = $('#modalHost');
  if (overlay) overlay.innerHTML = '';
  S.view = view;
  const meta = VIEWS[view] || VIEWS.dashboard;
  $('#viewTitle').textContent = meta.title;
  $('#crumb').textContent = meta.crumb;
  $$('.nav').forEach((b) => b.classList.toggle('active', b.dataset.view === view));
  $$('#bottomnav button').forEach((b) => b.classList.toggle('on', b.dataset.view === view));
  history.replaceState(null, '', '#' + view);
  render();
}

/* ------------------------------------------------------------------ render */

async function render() {
  const host = $('#view');
  host.innerHTML = `<div class="empty">loading…</div>`;
  try {
    switch (S.view) {
      case 'dashboard': await viewDashboard(host); break;
      case 'projects': await viewProjects(host); break;
      case 'files': await viewFiles(host); break;
      case 'backend': await viewBackend(host); break;
      case 'api': await viewApi(host); break;
      case 'bots': await viewBots(host); break;
      case 'ai': await viewAI(host); break;
      case 'proxies': await viewProxies(host); break;
      case 'node': await viewNode(host); break;
      case 'terminal': await viewTerminal(host); break;
      case 'panel': await viewPanel(host); break;
      case 'audit': await viewAudit(host); break;
      case 'github': await viewGithub(host); break;
      case 'deployments': await viewDeployments(host); break;
      case 'monitor': await viewMonitor(host); break;
      case 'logs': await viewLogs(host); break;
      case 'settings': await viewSettings(host); break;
      case 'docs': await viewDocs(host); break;
      case 'about': await viewAbout(host); break;
      default: await viewDashboard(host);
    }
  } catch (e) {
    host.innerHTML = `<div class="banner bad">Could not load this view: ${esc(e.message)}</div>`;
  }
}

/* ---------------------------------------------------------------- dashboard */

function statCard(k, v, unit, meta, pct, cls = '') {
  return `<div class="stat">
    <div class="k">${esc(k)}</div>
    <div class="v">${esc(v)}${unit ? `<small>${esc(unit)}</small>` : ''}</div>
    <div class="m">${esc(meta || '')}</div>
    ${pct == null ? '' : `<div class="bar ${cls}"><i style="width:${Math.min(100, Math.max(0, pct))}%"></i></div>`}
  </div>`;
}

async function loadSystem() {
  S.system = await api('/system');
  api('/ready').then((r) => { S.ready = r; updateChrome(S.system || {}); }).catch(() => {});
  return S.system;
}

// One platform, one button. The line is ordered by what the host can carry,
// so the first card is the machine that does the work and the last is a clock.
function hostButtons(fleet) {
  const rows = (fleet && fleet.hosts) || [];
  if (!rows.length) return '<div class="empty">no hosts configured</div>';
  return `<div class="hostgrid">${rows.map((h, i) => {
    const cap = [
      h.vcpu ? `${h.vcpu} vCPU` : '',
      h.ram_gb ? `${h.ram_gb} GB RAM` : '',
      h.disk_gb ? `${h.disk_gb} GB disk` : '',
    ].filter(Boolean).join(' · ');
    const pill = h.live ? 'ok' : (h.hosting === false ? '' : 'warn');
    return `<a class="hostbtn" ${h.link ? `href="${esc(h.link)}" target="_blank" rel="noopener"` : 'href="#" data-nolink="1"'}>
      <span class="hb-top"><span class="hb-rank">${i + 1}</span>
        <span class="hb-name">${esc(h.name)}</span>
        <span class="pill ${pill}">${esc(h.role || h.kind || 'host')}</span></span>
      <span class="hb-cap mono">${esc(cap || h.limit || 'edge')}</span>
      <span class="hb-lim">${esc(h.limit || '')}</span>
      <span class="hb-state"><span class="dot ${h.live ? 'RUNNING' : 'STOPPED'}"></span>${esc(h.status || '')}</span>
    </a>`;
  }).join('')}</div>`;
}

async function viewDashboard(host) {
  const [sys, state, met, fleet, nhNow] = await Promise.all([
    loadSystem(),
    api('/state'),
    api('/metrics?probes=0').catch(() => ({ series: [] })),
    api('/lanes').catch(() => ({ hosts: [] })),
    withTimeout(api('/node/health'), 9000).catch(() => null),
  ]);
  S.projects = state.projects || [];
  const node = sys.node || {};
  const mem = sys.memory || {};
  const disk = sys.disk || {};
  const cpu = sys.cpu || {};
  const net = sys.net || {};
  const proj = sys.projects || {};
  const reqs = sys.requests || {};
  const kag = sys.kaggle || {};
  const panel = sys.panel || {};
  const series = met.series || [];
  const running = S.projects.filter((p) => ['RUNNING', 'SERVING'].includes(p.status)).length;
  const liveApp = S.projects.find((p) => p.runtime === 'python' && ['RUNNING', 'SERVING'].includes(p.status));

  const nh = node.online ? nhNow : null;

  const pctCls = (v) => (v > 88 ? 'bad' : v > 70 ? 'warn' : 'ok');
  const num = (v, d = 0) => (v == null || Number.isNaN(Number(v)) ? '—' : Number(v).toFixed(d));
  const kagStatus = typeof kag.status === 'string' ? kag.status : 'unknown';
  const nodeMemPct = nh && nh.mem_total
    ? Math.round(100 * (1 - (nh.mem_available || 0) / nh.mem_total)) : null;
  const nodeProjects = nh ? Object.entries(nh.projects || {}) : [];
  const oversize = (nh && nh.oversize) || [];
  const t = mem.total || 1;
  const share = (v) => Math.max(0, Math.min(100, (Number(v) || 0) / t * 100)).toFixed(2);
  const cpuSeries = series.map((p) => Number(p.cpu_pct) || 0);
  const netSeries = series.map((p) => Number(p.net_kbps) || 0);

  host.innerHTML = `
    <div class="card" style="overflow:hidden;position:relative">
      <div style="display:grid;grid-template-columns:1.25fr .75fr;gap:0">
        <div style="padding:26px 26px 24px">
          <div class="pill ok" style="margin-bottom:12px">
            <span class="live ${node.online ? '' : 'off'}"></span>
            ${node.online ? 'kaggle node live' : 'kaggle node offline'}
          </div>
          <h1 style="margin:0 0 8px;font-size:27px">The node does the work.</h1>
          <p class="sub" style="max-width:52ch">${nh
            ? `${nh.cores} cores, ${bytes(nh.mem_total)} RAM and ${bytes(nh.disk_free)} free disk, running ${nodeProjects.length} project${nodeProjects.length === 1 ? '' : 's'}. Render only holds the URL, the logs and this panel.`
            : 'The panel is up. The Kaggle node is not reachable right now — files are safe in node-data, processes are not.'}</p>
          <div style="display:flex;gap:9px;margin-top:18px;flex-wrap:wrap">
            <button class="btn primary" id="goTerm">Terminal</button>
            <button class="btn" id="goNode">Node detail</button>
            ${liveApp ? `<a class="btn" href="/p/${encodeURIComponent(liveApp.id)}/app/" target="_blank" rel="noopener">Open ${esc(liveApp.name || liveApp.id)}</a>` : ''}
            <button class="btn ghost" id="newProject">New project</button>
            <button class="btn ghost" id="pushNode">${node.online ? 'Restart node session' : 'Push node version'}</button>
          </div>
        </div>
        <div style="background:radial-gradient(400px 300px at 70% 20%,rgba(153,105,255,.24),transparent 65%)">
          <img src="/assets/art.webp" alt="" style="width:100%;height:100%;object-fit:cover;opacity:.85;display:block">
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-h">
        <h3>Hosts, by capacity</h3>
        <span class="hint">Kaggle carries the work · everything under it is a backup path</span>
        <span class="spacer" style="flex:1"></span>
        <button class="btn sm ghost" id="goLanes">Lane detail</button>
      </div>
      <div class="card-b">${hostButtons(fleet)}</div>
    </div>

    <div class="card">
      <div class="card-h">
        <h3>Kaggle node</h3>
        <span class="pill ${node.online ? 'ok' : 'bad'}">
          <span class="live ${node.online ? '' : 'off'}"></span>
          ${node.online ? 'live' : 'offline'}</span>
        <span class="spacer" style="flex:1"></span>
        <span class="hint">${node.online ? `tunnel seen ${ago(node.at || (Date.now() / 1000 - (node.age_s || 0)))}` : 'no tunnel'}</span>
      </div>
      <div class="card-b">
        ${nh ? `
          <div class="grid g4">
            ${statCard('Cores', String(nh.cores ?? '—'), '', `load ${(nh.load || []).map((x) => Number(x).toFixed(2)).join(' / ') || '—'} · root`, null)}
            ${statCard('Node memory', bytes((nh.mem_total || 0) - (nh.mem_available || 0)), '', `${bytes(nh.mem_available)} free of ${bytes(nh.mem_total)}`, nodeMemPct, nodeMemPct == null ? '' : pctCls(nodeMemPct))}
            ${statCard('Node disk', bytes(nh.disk_free), 'free', `of ${bytes(nh.disk_total)} · ${bytes(nh.persist_bytes)} persisted`, null)}
            ${statCard('Node uptime', secs(nh.uptime || 0), '', `session cap 12 h · ${kagStatus}`, null)}
          </div>
          <div class="hr"></div>
          <div class="grid g2">
            <div>
              ${kv('Tunnel', `<span class="mono" style="font-size:11px">${esc(node.url || '—')}</span>`)}
              ${kv('Persistence', nh.git ? `git ready · ${bytes(nh.persist_bytes)} in tree` : 'not initialised')}
              ${kv('Oversize files', `${oversize.length} over ${bytes(nh.persist_file_max)}${oversize.length ? ' · disk only' : ''}`)}
            </div>
            <div>
              ${nodeProjects.length ? nodeProjects.map(([id, st]) => kv(id,
                `<span class="dot ${esc((st && st.status) || 'STOPPED')}"></span>
                 ${esc((st && st.status) || 'STOPPED')}${st && st.port ? ' · :' + st.port : ''}${st && st.pid ? ' · pid ' + st.pid : ''}`)).join('')
                : '<div class="empty">No projects on the node yet.</div>'}
            </div>
          </div>
        ` : `
          <div class="empty" style="margin-bottom:14px">
            ${node.online ? 'The node did not answer the health probe.' : 'The node is offline. Project files are still in the node-data branch and will be cloned on the next boot.'}
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap">
            <button class="btn primary" id="pushNode2">Push node version</button>
            <button class="btn" id="goTerm2">Terminal</button>
          </div>
        `}
      </div>
    </div>

    <div class="card">
      <div class="card-h"><h3>Panel</h3><span class="hint">Render free tier · this box only holds the API, logs and URL</span>
        <span class="spacer" style="flex:1"></span>
        <button class="btn sm ghost" id="goPanel">Panel detail</button></div>
      <div class="card-b">
        <div class="grid g4">
          ${statCard('CPU', num(cpu.pct, 1), '%', `${num(cpu.cores, 2)} of ${num(cpu.quota, 2)} core · ${cpu.threads ?? '—'} threads`, cpu.pct, pctCls(cpu.pct || 0))}
          ${statCard('Memory', bytes(mem.used), '', `${bytes(mem.cache)} cache · ${bytes(mem.available)} free of ${bytes(mem.total)}`, mem.pct, pctCls(mem.pct || 0))}
          ${statCard('Disk', bytes(disk.used), '', `${bytes(disk.free)} free of ${bytes(disk.total)} · shared host`, disk.pct, pctCls(disk.pct || 0))}
          ${statCard('Requests', String(reqs.total ?? 0), '', `${reqs.get ?? 0} GET · ${reqs.post ?? 0} POST · ${reqs.errors ?? 0} 5xx · ${reqs.client_errors ?? 0} 4xx · up ${secs(panel.uptime_s || 0)}`, null)}
        </div>
      </div>
    </div>

    <div class="grid g2">
      <div class="card">
        <div class="card-h"><h3>Panel telemetry</h3>
          <span class="spacer" style="flex:1"></span>
          <span class="hint">${series.length} points · 15 s each</span></div>
        <div class="card-b">
          <div class="trow"><span>CPU</span><b>${num(cpu.pct, 1)}%</b>
            <span class="hint">${num(cpu.cores, 2)} of ${num(cpu.quota, 2)} core quota${cpu.throttled ? ` · throttled ${cpu.throttled}×` : ''}</span></div>
          ${spark(cpuSeries, 'ok')}
          <div class="trow" style="margin-top:14px"><span>Network</span><b>${num(net.kbps, 1)} kB/s</b>
            <span class="hint">rx ${bytes(net.rx)} · tx ${bytes(net.tx)}</span></div>
          ${spark(netSeries, 'net')}
          <div class="trow" style="margin-top:16px"><span>Memory composition</span><b>${bytes(mem.used)}</b>
            <span class="hint">of ${bytes(mem.total)} · ${num(mem.pct, 1)}%</span></div>
          <div class="mstack">
            <i class="anon" style="width:${share(mem.anon)}%"></i>
            <i class="kern" style="width:${share(mem.kernel)}%"></i>
            <i class="cache" style="width:${share(mem.cache)}%"></i>
            <i class="free" style="width:${share(mem.available)}%"></i>
          </div>
          <div class="legend">
            <span><i class="anon"></i>anon ${bytes(mem.anon)}</span>
            <span><i class="kern"></i>kernel ${bytes(mem.kernel)}</span>
            <span><i class="cache"></i>cache ${bytes(mem.cache)}</span>
            <span><i class="free"></i>free ${bytes(mem.available)}</span>
          </div>
          <p class="sub" style="margin:12px 0 0;font-size:12px">Cache is page cache from reads and
            uploads — the kernel drops it under pressure, so it is not counted as used.</p>
        </div>
      </div>

      <div class="card">
        <div class="card-h"><h3>Recent activity</h3>
          <span class="spacer" style="flex:1"></span>
          <button class="btn sm ghost" id="goLogs">All logs</button></div>
        <div class="card-b" style="max-height:420px;overflow-y:auto">
          ${(state.logs || []).slice(-40).reverse().map((l) => `
            <div class="logline"><span class="t">${esc(l.t || '')}</span>
              <span class="l ${esc(l.level)}">${esc(l.level)}</span>
              <span class="m">${esc(l.msg)}</span></div>`).join('') || '<div class="empty">Nothing logged yet.</div>'}
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-h"><h3>Projects</h3><span class="spacer" style="flex:1"></span>
        <span class="hint">${S.projects.length} total · ${running} live</span></div>
      <div class="card-b">
        <div class="pgrid">
          ${S.projects.map((p) => `
            <div class="pcard" data-pid="${esc(p.id)}">
              <div class="name"><span class="dot ${esc(p.status)}"></span>${esc(p.name || p.id)}</div>
              <div class="meta">${esc(p.runtime || p.type || '')} · ${esc(p.status)} ${p.port ? '· :' + p.port : ''}</div>
            </div>`).join('') || '<div class="empty">No projects yet.</div>'}
        </div>
      </div>
    </div>`;

  $('#newProject').onclick = () => newProjectModal();
  const gd = $('#goDocs');
  if (gd) gd.onclick = () => go('docs');
  $('#goTerm').onclick = () => go('terminal');
  $('#goNode').onclick = () => go('node');
  const gl = $('#goLanes');
  if (gl) gl.onclick = () => go('node');
  $('#goPanel').onclick = () => go('panel');
  $('#goLogs').onclick = () => go('logs');
  $('#pushNode').onclick = () => pushNode();
  const p2 = $('#pushNode2');
  if (p2) p2.onclick = () => pushNode();
  const t2 = $('#goTerm2');
  if (t2) t2.onclick = () => go('terminal');
  $$('.pcard', host).forEach((c) => c.onclick = () => openProject(c.dataset.pid));
}

/* ------------------------------------------------------------------ panel */

async function viewPanel(host) {
  const [sys, jan, cf, rend] = await Promise.all([
    loadSystem(),
    api('/janitor').catch(() => ({ last: {}, every_s: 300, logs_held: 0, log_cap: 0, tmp_bytes: 0, upload_sessions: 0 })),
    api('/cloudflare').catch(() => ({ configured: false })),
    api('/render').catch(() => ({ services: [] })),
  ]);
  const mem = sys.memory || {};
  const cpu = sys.cpu || {};
  const disk = sys.disk || {};
  const net = sys.net || {};
  const reqs = sys.requests || {};
  const load = sys.load || {};
  const panel = sys.panel || {};
  const render = sys.render || {};
  const last = jan.last || {};
  const next = last.at ? Math.max(0, (last.at + (jan.every_s || 300)) - Date.now() / 1000) : (jan.every_s || 300);
  const t = mem.total || 1;
  const share = (v) => Math.max(0, Math.min(100, (Number(v) || 0) / t * 100)).toFixed(2);
  const num = (v, d = 0) => (v == null || Number.isNaN(Number(v)) ? '—' : Number(v).toFixed(d));
  const svcs = rend.services || [];
  const cfUrl = cf.url || '';

  host.innerHTML = `
    <div class="grid g2">
      <div class="card">
        <div class="card-h"><h3>Panel resources</h3><span class="hint">Render · ${esc(render.name || 'Run Way Cloud')}</span></div>
        <div class="card-b">
          ${kv('CPU', `${num(cpu.pct, 1)}% of ${num(cpu.quota, 2)} core · ${num(cpu.cores, 2)} used · ${cpu.threads ?? '—'} threads`)}
          ${kv('Throttling', `${cpu.throttled ?? 0} of ${cpu.periods ?? 0} periods`)}
          ${kv('Memory', `${bytes(mem.used)} of ${bytes(mem.total)} · ${num(mem.pct, 1)}%`)}
          ${kv('Anon / kernel', `${bytes(mem.anon)} / ${bytes(mem.kernel)}`)}
          ${kv('Page cache', bytes(mem.cache))}
          ${kv('Raw cgroup current', bytes(mem.current))}
          ${kv('Disk', `${bytes(disk.used)} of ${bytes(disk.total)} · ${bytes(disk.free)} free`)}
          ${kv('Disk path', `<span class="mono" style="font-size:11px">${esc(disk.path || '/')}</span>`)}
          ${kv('Network', `${num(net.kbps, 1)} kB/s · rx ${bytes(net.rx)} · tx ${bytes(net.tx)}`)}
          ${kv('Host load', `${num(load['1'], 2)} / ${num(load['5'], 2)} / ${num(load['15'], 2)} · host-wide, noisy`)}
          ${kv('Requests', `${reqs.total ?? 0} total · ${reqs.get ?? 0} GET · ${reqs.post ?? 0} POST · ${reqs.errors ?? 0} 5xx · ${reqs.client_errors ?? 0} 4xx · ${num(reqs.per_min, 2)}/min`)}
          ${kv('Runtime', `python ${esc(panel.python || '—')} · pid ${panel.pid || '—'} · ${secs(panel.uptime_s || 0)} up`)}
        </div>
      </div>

      <div class="card">
        <div class="card-h"><h3>Janitor</h3>
          <span class="spacer" style="flex:1"></span>
          <span class="hint">every ${jan.every_s || 300}s</span></div>
        <div class="card-b">
          <div class="grid g2">
            ${statCard('Last run', last.at ? ago(last.at) : 'never', '', `${last.files || 0} files · ${bytes(last.bytes || 0)} freed`, null)}
            ${statCard('Next run', secs(next), '', 'automatic', null)}
          </div>
          <div class="hr"></div>
          ${kv('Log ring', `${jan.logs_held ?? 0} of ${jan.log_cap ?? 0} lines · trimmed every run`)}
          ${kv('Tmp files', bytes(jan.tmp_bytes ?? 0))}
          ${kv('Stale uploads dropped', String(last.uploads ?? 0))}
          ${kv('Node temp', last.node ? 'cleaned on the node' : ((sys.node || {}).online ? 'not cleaned yet' : 'node offline'))}
          ${kv('Memory composition', `<span class="mono" style="font-size:11px">anon ${bytes(mem.anon)} · kernel ${bytes(mem.kernel)} · cache ${bytes(mem.cache)} · free ${bytes(mem.available)}</span>`)}
          <div class="mstack">
            <i class="anon" style="width:${share(mem.anon)}%"></i>
            <i class="kern" style="width:${share(mem.kernel)}%"></i>
            <i class="cache" style="width:${share(mem.cache)}%"></i>
            <i class="free" style="width:${share(mem.available)}%"></i>
          </div>
          <div style="display:flex;gap:8px;margin-top:14px;flex-wrap:wrap">
            <button class="btn sm primary" id="janRun">Clean now</button>
            <button class="btn sm ghost" id="janLogs">Open logs</button>
          </div>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-h"><h3>Cloudflare edge</h3>
        <span class="pill ${cf.worker_exists ? 'ok' : 'warn'}">
          <span class="live ${cf.worker_exists ? '' : 'off'}"></span>
          ${cf.worker_exists ? 'worker live' : 'not published'}</span>
        <span class="spacer" style="flex:1"></span>
        <span class="hint">front door · Render is the origin</span></div>
      <div class="card-b">
        <div class="grid g2">
          <div>
            ${kv('Edge URL', cfUrl ? `<a href="${esc(cfUrl)}" target="_blank" rel="noopener">${esc(cfUrl)}</a>` : 'not published yet')}
            ${kv('Origin', `<span class="mono" style="font-size:11px">${esc(cf.origin || '—')}</span>`)}
            ${kv('Worker', `${esc(cf.worker || '—')} · ${cf.worker_exists ? 'uploaded' : 'missing'}`)}
            ${kv('Account', esc(cf.account || '—'))}
            ${kv('Last publish', cf.published ? ago(cf.published) : 'never')}
            ${kv('Site bytes', bytes(cf.site_bytes || 0))}
          </div>
          <div>
            <p class="sub" style="margin:0 0 10px">The worker proxies every request to Render,
              caches <code>/ui.js</code> and <code>/assets/</code>, and serves this page when
              Render is asleep. Edit it, publish, and the edge updates in one call.</p>
            <div style="display:flex;gap:8px;flex-wrap:wrap">
              <button class="btn sm primary" id="cfPublish">Publish to Cloudflare</button>
              ${cfUrl ? `<a class="btn sm ghost" href="${esc(cfUrl)}/__site" target="_blank" rel="noopener">Preview site</a>` : ''}
              ${cfUrl ? `<a class="btn sm ghost" href="${esc(cfUrl)}/__edge" target="_blank" rel="noopener">Edge status</a>` : ''}
            </div>
          </div>
        </div>
        <div class="hr"></div>
        <label class="hint" for="cfSite">Backup / wake page HTML</label>
        <textarea id="cfSite" class="mono" rows="12" spellcheck="false"
          style="width:100%;margin-top:8px;background:#08070f;color:#c9b6ff;border:1px solid rgba(199,180,255,.18);border-radius:12px;padding:12px;font-size:12px">${esc(cf.html || '')}</textarea>
        <div style="display:flex;gap:8px;margin-top:10px;flex-wrap:wrap">
          <button class="btn sm" id="cfSave">Save site</button>
          <button class="btn sm ghost" id="cfSavePublish">Save &amp; publish</button>
          <span class="hint" id="cfMsg"></span>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-h"><h3>Render services</h3>
        <span class="spacer" style="flex:1"></span>
        <span class="hint">${svcs.length} service${svcs.length === 1 ? '' : 's'} · everything else deleted</span></div>
      <div class="card-b">
        ${svcs.length ? svcs.map((s) => kv(s.name,
          `${esc(s.type || '')} · ${s.suspended === 'suspended' ? 'suspended' : 'active'}
           ${s.url ? `· <a href="${esc(s.url)}" target="_blank" rel="noopener">${esc(s.url)}</a>` : ''}`)).join('')
          : '<div class="empty">Render API did not answer.</div>'}
        <p class="sub" style="margin:12px 0 0">Only <code>Run Way Cloud</code> stays. Project code,
          files and databases live on the Kaggle node — not here.</p>
      </div>
    </div>`;

  const cfMsg = (t, cls) => { const el = $('#cfMsg'); if (el) { el.textContent = t; el.className = 'hint ' + (cls || ''); } };
  $('#janRun').onclick = async () => {
    try { const r = await api('/janitor', { method: 'POST', body: {} }); toast(`cleaned ${r.files} files · ${bytes(r.bytes)}`, 'ok'); render(); }
    catch (e) { toast(e.message, 'err'); }
  };
  $('#janLogs').onclick = () => go('logs');
  const site = () => ($('#cfSite') ? $('#cfSite').value : '');
  $('#cfSave').onclick = async () => {
    try { const r = await api('/cloudflare/site', { method: 'POST', body: { html: site() } }); cfMsg(`saved ${bytes(r.bytes)}`, 'ok'); }
    catch (e) { cfMsg(e.message, 'bad'); }
  };
  $('#cfSavePublish').onclick = async () => {
    cfMsg('publishing…');
    try {
      const r = await api('/cloudflare/site', { method: 'POST', body: { html: site(), publish: true } });
      cfMsg(`published · ${r.url || 'worker uploaded'}`, 'ok');
      render();
    } catch (e) { cfMsg(e.message, 'bad'); }
  };
  $('#cfPublish').onclick = async () => {
    cfMsg('publishing…');
    try {
      const r = await api('/cloudflare/publish', { method: 'POST', body: {} });
      cfMsg(`published · ${r.url || 'worker uploaded'}`, 'ok');
      toast('edge updated', 'ok');
      render();
    } catch (e) { cfMsg(e.message, 'bad'); }
  };
}

/* ---------------------------------------------------------------- projects */

const HEALTH_TONE = {
  healthy: 'RUNNING', serving: 'RUNNING', up: 'RUNNING',
  stalled: 'STALLED', starting: 'STARTING', backoff: 'BACKOFF', throttled: 'THROTTLED',
  deps_failed: 'DEPS_FAILED', error: 'ERROR', stopped: 'STOPPED',
  offline: 'ERROR', unknown: 'STOPPED',
};

function healthState(p) {
  const h = p.health || {};
  return h.state || (p.healthy ? 'healthy' : (p.status || '').toLowerCase());
}

function healthTone(p) {
  return HEALTH_TONE[healthState(p)] || (p.status === 'RUNNING' || p.status === 'SERVING' ? 'RUNNING' : 'STOPPED');
}

function healthWord(p) {
  const st = healthState(p);
  if (st === 'healthy') return 'healthy';
  if (st === 'serving') return 'serving';
  if (st === 'stalled') return 'stalled';
  if (st === 'starting') return 'starting';
  if (st === 'backoff') return 'backoff ' + (p.retry_in ? secs(p.retry_in) : '');
  if (st === 'throttled') return 'throttled ' + (p.retry_in ? secs(p.retry_in) : '');
  return st;
}

async function viewProjects(host) {
  const data = await api('/projects');
  S.projects = data.projects || [];
  $('#badgeProjects').textContent = S.projects.filter((p) => p.managed).length;

  host.innerHTML = `
    <div class="card">
      <div class="card-h">
        <h3>Projects &amp; environments</h3>
        <span class="hint">${S.projects.filter((p) => p.managed).length} managed</span>
        <span class="spacer" style="flex:1"></span>
        <button class="btn sm ghost" id="tplOpen">Templates</button>
        <button class="btn sm primary" id="newProject">New project</button>
      </div>
      <div class="card-b">
        <div class="pgrid">
          ${S.projects.map((p) => {
            const tone = healthTone(p);
            const cpu = Number(p.cpu_s) || 0;
            const rss = Number(p.rss_bytes) || 0;
            const cpuPct = Math.min(100, Math.round(cpu * 100 / 60));
            return `
            <div class="pcard" data-pid="${esc(p.id)}">
              <div class="name"><span class="dot ${esc(tone)}${['STALLED', 'BACKOFF', 'THROTTLED'].includes(tone) ? ' pulse' : ''}"></span>${esc(p.name || p.id)}</div>
              <div class="meta">${esc(p.runtime || p.type || 'external')} · ${esc(healthWord(p))}${p.port ? ' · port ' + p.port : ''}</div>
              ${p.managed && p.runtime !== 'static' ? `<div class="bar" title="cpu ${cpu.toFixed(1)}s · rss ${bytes(rss)}"><i class="${cpuPct > 88 ? 'bad' : cpuPct > 70 ? 'warn' : ''}" style="width:${Math.max(2, cpuPct)}%"></i></div>` : ''}
              <div class="foot">
                ${p.managed ? `<span class="chip">${esc(p.runtime || '')}</span>` : '<span class="chip">external</span>'}
                ${p.autostart ? '<span class="chip">autostart</span>' : ''}
                ${p.managed && p.runtime !== 'static' ? `<span class="chip">${esc(p.python || 'agent py')}</span>` : ''}
                ${p.url ? `<span class="chip">/p/${esc(p.id)}/</span>` : ''}
              </div>
            </div>`; }).join('') || '<div class="empty">No projects. Create one.</div>'}
        </div>
      </div>
    </div>`;

  $('#newProject').onclick = () => newProjectModal();
  const tp = $('#tplOpen');
  if (tp) tp.onclick = () => templatesModal();
  $$('.pcard', host).forEach((c) => c.onclick = () => openProject(c.dataset.pid));
}

async function newProjectModal() {
  const pys = await api('/node/pythons').catch(() => ({ pythons: [] }));
  const list = pys.pythons || [];
  const m = modal('New project', `
    <div class="field"><label>Name</label>
      <input id="npName" placeholder="my-bot" autocomplete="off"></div>
    <div class="field"><label>Runtime</label>
      <select id="npRuntime">
        <option value="worker">worker — background process, no port (Telegram bots)</option>
        <option value="python">python — own port, proxied at /p/&lt;id&gt;/app/</option>
        <option value="static">static — files served at /p/&lt;id&gt;/</option>
      </select></div>
    <div class="field"><label>Entry point</label>
      <input id="npEntry" value="main.py" autocomplete="off"></div>
    <div class="field"><label>Interpreter</label>
      <select id="npPy">
        <option value="">agent default (${esc((list.find((x) => x.current) || {}).version || 'auto')})</option>
        ${list.map((x) => `<option value="${esc(x.path)}">${esc(x.version || '?')} — ${esc(x.path)}</option>`).join('')}
      </select></div>
    <div class="field"><label>Restart policy</label>
      <select id="npPolicy">
        <option value="always">always — supervisor restarts it</option>
        <option value="on-failure">on-failure — only after a non-zero exit</option>
        <option value="never">never — manual start only</option>
      </select></div>
    <div class="field"><label>Health path (python only, optional)</label>
      <input id="npHealth" placeholder="/health" autocomplete="off"></div>
    <label style="display:flex;gap:9px;align-items:center;font-size:12.5px;color:var(--dim)">
      <input type="checkbox" id="npAuto" checked style="width:auto"> start automatically
    </label>`,
    `<button class="btn" data-close="1">Cancel</button>
     <button class="btn primary" id="npCreate">Create</button>`);
  m.root.querySelector('#npCreate').onclick = async () => {
    const name = m.root.querySelector('#npName').value.trim();
    if (!name) return toast('Name required', 'err');
    try {
      const res = await api('/projects', {
        method: 'POST',
        body: {
          name,
          runtime: m.root.querySelector('#npRuntime').value,
          entry: m.root.querySelector('#npEntry').value.trim() || 'main.py',
          python: m.root.querySelector('#npPy').value,
          restart_policy: m.root.querySelector('#npPolicy').value,
          health_path: m.root.querySelector('#npHealth').value.trim(),
          autostart: m.root.querySelector('#npAuto').checked,
        },
      });
      m.close();
      toast('Created ' + (res.project?.id || name), 'ok');
      render();
    } catch (e) { toast(e.message, 'err'); }
  };
}

async function pushNode(ref) {
  try {
    toast('Rendering notebook…');
    const r = await api('/kaggle/push', { method: 'POST', body: ref ? { ref } : {} });
    toast(r.error ? r.error : `Version pushed → ${r.ref || 'primary'}`,
          r.error ? 'err' : 'ok');
    render();
  } catch (e) { toast(e.message, 'err'); }
}

/* ------------------------------------------------------------ project drawer */

async function openProject(pid) {
  S.project = pid;
  S.drawerTab = 'overview';
  const host = $('#modalHost');
  host.innerHTML = `<div class="drawer"><div class="drawer-panel" id="drawerPanel"></div></div>`;
  host.querySelector('.drawer').onclick = (e) => {
    if (e.target.classList.contains('drawer')) host.innerHTML = '';
  };
  await renderDrawer();
}

async function renderDrawer() {
  const panel = $('#drawerPanel');
  if (!panel) return;
  let rec = null;
  try { rec = (await api('/projects/' + encodeURIComponent(S.project))).project; }
  catch (e) { panel.innerHTML = `<div class="drawer-b"><div class="banner bad">${esc(e.message)}</div></div>`; return; }

  const tabs = ['overview', 'files', 'env', 'logs', 'data', 'keys', 'security'];
  panel.innerHTML = `
    <div class="drawer-h">
      <span class="dot ${esc(rec.status)}" style="width:9px;height:9px"></span>
      <div><div style="font-weight:700">${esc(rec.name || rec.id)}</div>
        <div style="font-size:11px;color:var(--faint);font-family:var(--mono)">${esc(rec.id)} · ${esc(rec.runtime)} · ${esc(rec.status)}</div></div>
      <span class="spacer" style="flex:1"></span>
      ${rec.runtime !== 'static' ? '<button class="btn sm" id="dKill" title="Kill the process group and anything it spawned">Kill all</button>' : ''}
      <button class="btn sm" id="dRestart">Restart</button>
      <button class="btn sm danger" id="dDelete">Delete</button>
      <button class="iconbtn" data-close="1">✕</button>
    </div>
    <div class="tabs">
      ${tabs.map((t) => `<button class="tab ${t === S.drawerTab ? 'active' : ''}" data-tab="${t}">${t}</button>`).join('')}
    </div>
    <div class="drawer-b" id="drawerBody"></div>`;

  panel.querySelectorAll('[data-close]').forEach((b) => b.onclick = () => { $('#modalHost').innerHTML = ''; });
  panel.querySelectorAll('.tab').forEach((b) => b.onclick = () => { S.drawerTab = b.dataset.tab; renderDrawer(); });
  panel.querySelector('#dRestart').onclick = () => projectAction('restart');
  const dk = panel.querySelector('#dKill');
  if (dk) dk.onclick = () => projectAction('kill', true);
  panel.querySelector('#dDelete').onclick = () => deleteProject(rec);

  const body = panel.querySelector('#drawerBody');
  try {
    switch (S.drawerTab) {
      case 'overview': await tabOverview(body, rec); wireDrawerActions(body, rec); break;
      case 'files': await tabFiles(body, rec); break;
      case 'env': body.innerHTML = tabEnv(rec); wireEnv(body, rec); break;
      case 'logs': await tabLogs(body, rec); break;
      case 'data': await tabData(body, rec); break;
      case 'keys': await tabKeys(body, rec); break;
      case 'security': await tabSecurity(body, rec); break;
    }
  } catch (e) {
    body.innerHTML = `<div class="banner bad">${esc(e.message)}</div>`;
  }
}

async function tabOverview(body, rec) {
  const [pysRes, deps] = await Promise.all([
    api('/node/pythons').catch(() => ({ pythons: [] })),
    api(`/projects/${encodeURIComponent(rec.id)}/deps`).catch(() => null),
  ]);
  const pys = pysRes.pythons || [];
  const h = rec.health || {};
  const checks = h.checks || [];
  const tone = healthTone(rec);
  const cpu = Number(rec.cpu_s) || 0;
  const rss = Number(rec.rss_bytes) || 0;
  const policy = rec.restart_policy || 'always';
  const d = deps || {};
  const diff = d.diff || {};
  const sched = (rec.schedule || []).map((e) => ({ ...e }));

  const checkRow = (c) => `<div class="check">
    <span class="${c.ok ? 'ok' : 'no'}">${c.ok ? '●' : '○'}</span>
    <span style="min-width:86px;color:var(--text-3)">${esc(c.name)}</span>
    <span style="flex:1">${esc(c.detail || '')}</span>
    ${c.ms != null ? `<span class="hint">${c.ms} ms</span>` : ''}
  </div>`;

  const diffLine = (label, items, fmt) => (items && items.length)
    ? `<div style="margin-top:6px"><span class="hint">${label}</span> <span class="mono" style="font-size:11.5px">${items.map(fmt).map(esc).join(', ')}</span></div>` : '';

  body.innerHTML = `
    <div class="card"><div class="card-h"><h3>Health</h3>
      <span class="spacer" style="flex:1"></span>
      <span class="pill ${h.ok === true ? 'ok' : h.ok === false ? 'bad' : ''}">${esc(healthWord(rec))}</span></div>
      <div class="card-b">
        <div class="healthline"><span class="dot ${esc(tone)}"></span>
          <span>${esc(h.detail || 'no probe configured')}</span></div>
        ${checks.length ? `<div style="margin-top:12px">${checks.map(checkRow).join('')}</div>` : ''}
        <div class="kv" style="margin-top:12px">
          <div class="k">Interpreter</div><div class="v mono">${esc(rec.interpreter || rec.python || 'agent default')}</div>
          <div class="k">Uptime</div><div class="v">${rec.uptime ? secs(rec.uptime) : '—'}</div>
          <div class="k">CPU</div><div class="v">${cpu.toFixed(1)} s · ${rss ? bytes(rss) + ' rss' : '—'}</div>
          <div class="k">Last exit</div><div class="v">${rec.last_exit ? 'code ' + esc(rec.last_exit.code) + ' · ' + ago(rec.last_exit.at) : '—'}</div>
          <div class="k">Restart budget</div><div class="v">${rec.budget_in ? 'held ' + secs(rec.budget_in) : 'free'}</div>
          <div class="k">PID</div><div class="v mono">${rec.pid || '—'}</div>
          <div class="k">Created</div><div class="v">${rec.created ? new Date(rec.created * 1000).toLocaleString() : '—'}</div>
        </div>
        <div class="grid g3" style="margin-top:14px">
          <button class="btn" data-act="start">Start</button>
          <button class="btn" data-act="stop">Stop</button>
          <button class="btn" data-act="restart">Restart</button>
        </div>
        ${rec.budget_in ? `<button class="btn sm ghost" id="btnBudget" style="margin-top:10px">Reset restart budget</button>` : ''}
      </div></div>

    <div class="card"><div class="card-h"><h3>Runtime settings</h3></div><div class="card-b">
      <div class="grid g2">
        <div class="field"><label>Interpreter</label>
          <select id="ovPy">
            <option value="">agent default</option>
            ${pys.map((x) => `<option value="${esc(x.path)}" ${rec.python === x.path ? 'selected' : ''}>${esc(x.version || '?')} — ${esc(x.path)}</option>`).join('')}
            ${rec.python && !pys.some((x) => x.path === rec.python) ? `<option value="${esc(rec.python)}" selected>${esc(rec.python)}</option>` : ''}
          </select></div>
        <div class="field"><label>Restart policy</label>
          <select id="ovPolicy">
            <option value="always" ${policy === 'always' ? 'selected' : ''}>always</option>
            <option value="on-failure" ${policy === 'on-failure' ? 'selected' : ''}>on-failure</option>
            <option value="never" ${policy === 'never' ? 'selected' : ''}>never</option>
          </select></div>
        <div class="field"><label>Health path</label>
          <input id="ovHealth" value="${esc(rec.health_path || '')}" placeholder="/health" autocomplete="off"></div>
        <div class="field"><label>Heartbeat file</label>
          <input id="ovHeart" value="${esc(rec.heartbeat_file || '')}" placeholder="worker.heartbeat" autocomplete="off"></div>
        <div class="field"><label>Stall after (seconds)</label>
          <input id="ovStall" value="${esc(rec.stall_s || 900)}" inputmode="numeric" autocomplete="off"></div>
        <div class="field"><label>Entry point</label>
          <input id="ovEntry" value="${esc(rec.entry || 'main.py')}" autocomplete="off"></div>
        <div class="field"><label>Build command</label>
          <input id="ovBuild" value="${esc(rec.build_cmd || '')}" placeholder="pip install -r requirements.txt" autocomplete="off"></div>
        <div class="field"><label>Start command</label>
          <input id="ovStart" value="${esc(rec.start_cmd || '')}" placeholder="python main.py (blank = entry point)" autocomplete="off"></div>
      </div>
      <label style="display:flex;gap:9px;align-items:center;font-size:12.5px;color:var(--text-2);margin-top:4px">
        <input type="checkbox" id="ovAuto" ${rec.autostart ? 'checked' : ''} style="width:auto">
        start automatically and let the supervisor restart it
      </label>
      <div style="display:flex;gap:8px;margin-top:12px;flex-wrap:wrap">
        <button class="btn sm primary" id="ovSave">Save runtime</button>
        <span class="hint" id="ovMsg"></span>
      </div>
    </div></div>

    <div class="card"><div class="card-h"><h3>Dependencies</h3>
      <span class="spacer" style="flex:1"></span>
      <span class="pill ${d.ready ? 'ok' : 'bad'}">${d.ready ? 'ready' : 'not installed'}</span></div>
      <div class="card-b">
        ${d.detail ? `<div class="banner">${esc(d.detail)}</div>` : ''}
        ${d.last_build && d.last_build.ok === false ? `<div class="banner bad">${esc(d.last_build.phase || 'BUILD_FAILED')}${d.last_build.tail && d.last_build.tail.length ? ': ' + esc(d.last_build.tail.slice(-3).join(' · ')) : ''}</div>` : ''}
        <div class="kv">
          <div class="k">Installed</div><div class="v">${d.count ?? 0} packages</div>
          <div class="k">Interpreter</div><div class="v mono">${esc(d.python || '—')}</div>
          <div class="k">requirements</div><div class="v">${d.requirements ? 'present' : 'none'}</div>
          <div class="k">Installed at</div><div class="v">${d.stamp && d.stamp.at ? ago(d.stamp.at) : '—'}</div>
        </div>
        ${diffLine('added', diff.added, (x) => '+' + x)}
        ${diffLine('removed', diff.removed, (x) => '−' + x)}
        ${diffLine('changed', diff.changed, (x) => `${x.name} ${x.from}→${x.to}`)}
        <div style="display:flex;gap:8px;margin-top:12px;flex-wrap:wrap">
          <button class="btn sm" id="btnDeps">Install requirements.txt</button>
          <span class="hint">pip runs with the selected interpreter, into .deps</span>
        </div>
      </div></div>

    <div class="card"><div class="card-h"><h3>Schedule</h3>
      <span class="spacer" style="flex:1"></span><span class="hint">node clock</span></div>
      <div class="card-b">
        <div id="schedList"></div>
        <div class="sched-row" style="margin-top:10px">
          <select id="scAction">
            <option value="restart">restart</option>
            <option value="start">start</option>
            <option value="stop">stop</option>
            <option value="ping">ping health path</option>
          </select>
          <select id="scMode">
            <option value="every">every (seconds)</option>
            <option value="at">daily at (HH:MM)</option>
          </select>
          <input id="scValue" placeholder="3600 or 04:30" autocomplete="off">
          <button class="btn sm ghost" id="scAdd">add</button>
        </div>
        <div style="display:flex;gap:8px;margin-top:10px;flex-wrap:wrap">
          <button class="btn sm primary" id="schedSave">Save schedule</button>
          <span class="hint">restart counts against the restart budget</span>
        </div>
      </div></div>

    <div class="card"><div class="card-h"><h3>Deploy a folder or zip</h3></div><div class="card-b">
      <div class="drop" id="dropZone">Drop a .zip here, or click to choose.<br>
        <span style="font-size:11px;color:var(--faint)">Wrapping folder is stripped. main.py must land at the root.</span></div>
      <input type="file" id="zipInput" accept=".zip" class="hidden">
      <div style="display:flex;gap:9px;margin-top:12px">
        <button class="btn sm ghost" id="btnPersist">Back up to git now</button>
        <button class="btn sm" id="btnNewFile">New file</button>
      </div>
    </div></div>`;

  const paintSched = () => {
    const box = body.querySelector('#schedList');
    box.innerHTML = sched.length ? sched.map((e, i) => `
      <div class="sched-row">
        <span class="chip">${esc(e.action)}</span>
        <span class="mono" style="font-size:11.5px">${e.every ? 'every ' + secs(e.every) : 'daily ' + esc(e.at || '—')}</span>
        <span class="hint">${e.last ? 'last ' + ago(e.last) : 'never run'}</span>
        <button class="btn xs danger" data-sdel="${i}">×</button>
      </div>`).join('') : '<div class="empty">No scheduled actions.</div>';
    box.querySelectorAll('[data-sdel]').forEach((b) => b.onclick = () => {
      sched.splice(Number(b.dataset.sdel), 1); paintSched();
    });
  };
  paintSched();

  body.querySelector('#scAdd').onclick = () => {
    const action = body.querySelector('#scAction').value;
    const mode = body.querySelector('#scMode').value;
    const value = body.querySelector('#scValue').value.trim();
    if (!value) return toast('Give a time or interval', 'err');
    const entry = { action, enabled: true };
    if (mode === 'every') {
      const n = Math.max(30, Math.min(604800, parseInt(value, 10) || 0));
      if (!n) return toast('Seconds required', 'err');
      entry.every = n;
    } else {
      if (!/^\d{1,2}:\d{2}$/.test(value)) return toast('Use HH:MM', 'err');
      entry.at = value;
    }
    sched.push(entry); paintSched();
    body.querySelector('#scValue').value = '';
  };

  body.querySelector('#schedSave').onclick = async () => {
    try {
      await api(`/projects/${encodeURIComponent(rec.id)}`, { method: 'POST', body: { schedule: sched } });
      toast('Schedule saved', 'ok'); renderDrawer();
    } catch (e) { toast(e.message, 'err'); }
  };

  body.querySelector('#ovSave').onclick = async () => {
    const msg = body.querySelector('#ovMsg');
    msg.textContent = 'saving…';
    try {
      await api(`/projects/${encodeURIComponent(rec.id)}`, {
        method: 'POST',
        body: {
          python: body.querySelector('#ovPy').value,
          restart_policy: body.querySelector('#ovPolicy').value,
          health_path: body.querySelector('#ovHealth').value.trim(),
          heartbeat_file: body.querySelector('#ovHeart').value.trim(),
          stall_s: parseInt(body.querySelector('#ovStall').value, 10) || 900,
          entry: body.querySelector('#ovEntry').value.trim() || 'main.py',
          build_cmd: body.querySelector('#ovBuild').value.trim(),
          start_cmd: body.querySelector('#ovStart').value.trim(),
          autostart: body.querySelector('#ovAuto').checked,
        },
      });
      msg.textContent = 'saved';
      toast('Runtime saved', 'ok');
      renderDrawer();
    } catch (e) { msg.textContent = e.message; }
  };

  const bud = body.querySelector('#btnBudget');
  if (bud) bud.onclick = async () => {
    try {
      await api(`/projects/${encodeURIComponent(rec.id)}/action`, { method: 'POST', body: { action: 'reset-budget' } });
      toast('Budget reset', 'ok'); renderDrawer();
    } catch (e) { toast(e.message, 'err'); }
  };
}

function wireDrawerActions(root, rec) {
  root.querySelectorAll('[data-act]').forEach((b) => b.onclick = () => projectAction(b.dataset.act));
  const dz = root.querySelector('#dropZone');
  const input = root.querySelector('#zipInput');
  if (dz && input) {
    dz.onclick = () => input.click();
    dz.ondragover = (e) => { e.preventDefault(); dz.classList.add('over'); };
    dz.ondragleave = () => dz.classList.remove('over');
    dz.ondrop = (e) => { e.preventDefault(); dz.classList.remove('over'); if (e.dataTransfer.files[0]) uploadZip(e.dataTransfer.files[0]); };
    input.onchange = () => { if (input.files[0]) uploadZip(input.files[0]); };
  }
  const persist = root.querySelector('#btnPersist');
  if (persist) persist.onclick = async () => {
    try {
      const r = await api('/node/proc', { method: 'POST', body: { action: 'sync' } });
      toast(r.ok ? 'committed to node-data' : ('sync failed: ' + (r.detail || r.error || 'unknown')), r.ok ? 'ok' : 'err');
    } catch (e) { toast(e.message, 'err'); }
  };
  const deps = root.querySelector('#btnDeps');
  if (deps) deps.onclick = () => installDeps();
  const nf = root.querySelector('#btnNewFile');
  if (nf) nf.onclick = () => newFileModal();
}

async function uploadZip(file) {
  if (file.size > 1024 * 1024 * 1024) return toast('Zip is over 1 GB', 'err');
  toast('Uploading ' + file.name + ' (' + bytes(file.size) + ')…');
  try {
    const r = await uploadBlob(S.project, file.name, file, 'zip');
    toast(`unpacked ${r.files || 0} file${r.files === 1 ? '' : 's'}${r.stripped ? ' (stripped ' + r.stripped + ')' : ''}`, 'ok');
    renderDrawer();
  } catch (e) { toast(e.message, 'err'); }
}

async function installDeps() {
  toast('Installing dependencies…');
  try {
    const r = await api(`/projects/${encodeURIComponent(S.project)}/deps`, { method: 'POST', body: {} });
    toast(r.ok ? 'Dependencies ready' : 'Install failed — see logs', r.ok ? 'ok' : 'err');
  } catch (e) { toast(e.message, 'err'); }
}

function newFileModal() {
  const m = modal('New file', `
    <div class="field"><label>Path</label><input id="nfPath" placeholder="main.py"></div>
    <div class="field"><label>Contents</label><textarea id="nfBody" rows="10" class="mono"></textarea></div>`,
    `<button class="btn" data-close="1">Cancel</button><button class="btn primary" id="nfSave">Save</button>`);
  m.root.querySelector('#nfSave').onclick = async () => {
    const path = m.root.querySelector('#nfPath').value.trim();
    if (!path) return toast('Path required', 'err');
    try {
      await api(`/projects/${encodeURIComponent(S.project)}/files`, {
        method: 'POST', body: { path, content: b64(m.root.querySelector('#nfBody').value) },
      });
      m.close(); toast('Saved', 'ok'); renderDrawer();
    } catch (e) { toast(e.message, 'err'); }
  };
}

async function projectAction(action, confirmFirst) {
  if (confirmFirst && !window.confirm(`Kill every process belonging to ${S.project}?\n\nThe wrapper, its children and anything left running in the project directory.`)) return;
  try {
    const r = await api(`/projects/${encodeURIComponent(S.project)}/action`, { method: 'POST', body: { action } });
    if (action === 'kill') toast(`killed ${r.killed ?? 0} group${(r.killed ?? 0) === 1 ? '' : 's'}`, 'ok');
    else toast(action + ' ok', 'ok');
    renderDrawer();
  } catch (e) { toast(e.message, 'err'); }
}

function deleteProject(rec) {
  const m = modal('Delete project', `<p class="sub">This removes <strong>${esc(rec.id)}</strong> and every file in it. It cannot be undone.</p>`,
    `<button class="btn" data-close="1">Cancel</button><button class="btn danger" id="dYes">Delete</button>`);
  m.root.querySelector('#dYes').onclick = async () => {
    try {
      await api('/projects/' + encodeURIComponent(rec.id), { method: 'DELETE' });
      m.close(); $('#modalHost').innerHTML = ''; toast('Deleted', 'ok'); render();
    } catch (e) { toast(e.message, 'err'); }
  };
}

async function tabFiles(body, rec) {
  const path = S.filesPath || '';
  const data = await api(`/projects/${encodeURIComponent(rec.id)}/files?path=${encodeURIComponent(path)}`);
  S.filesPath = data.path || '';
  const up = S.filesPath.split('/').filter(Boolean).slice(0, -1).join('/');
  body.innerHTML = `
    <div style="display:flex;gap:9px;align-items:center;flex-wrap:wrap">
      <span class="chip">/${esc(S.filesPath)}</span>
      <button class="btn sm ghost" id="fUp">↑ up</button>
      <button class="btn sm ghost" id="fNew">new folder</button>
      <span class="spacer" style="flex:1"></span>
      <button class="btn sm" id="fUpload">upload</button>
    </div>
    <div class="card"><div class="card-b" style="padding:0">
      <table><thead><tr><th>name</th><th>type</th><th>size</th><th></th></tr></thead><tbody>
      ${(data.entries || []).map((e) => `<tr>
        <td class="mono">${e.type === 'dir' ? '📁 ' : ''}${esc(e.name)}</td>
        <td>${esc(e.type)}</td><td>${e.type === 'dir' ? '—' : bytes(e.size)}</td>
        <td style="text-align:right">
          ${e.type === 'dir'
            ? `<button class="btn sm ghost" data-open="${esc(e.name)}">open</button>`
            : `<button class="btn sm ghost" data-edit="${esc(e.name)}">edit</button>`}
          <button class="btn sm danger" data-del="${esc(e.name)}">×</button>
        </td></tr>`).join('') || '<tr><td colspan="4" class="empty">Empty folder</td></tr>'}
      </tbody></table>
    </div></div>`;

  const join = (n) => [S.filesPath, n].filter(Boolean).join('/');
  body.querySelector('#fUp').onclick = () => { S.filesPath = up; renderDrawer(); };
  body.querySelector('#fNew').onclick = async () => {
    const name = prompt('Folder name');
    if (!name) return;
    try {
      await api(`/projects/${encodeURIComponent(rec.id)}/files/mkdir`, { method: 'POST', body: { path: join(name) } });
      renderDrawer();
    } catch (e) { toast(e.message, 'err'); }
  };
  body.querySelector('#fUpload').onclick = () => {
    const inp = document.createElement('input');
    inp.type = 'file';
    inp.onchange = async () => {
      const f = inp.files[0];
      if (!f) return;
      const kind = f.name.endsWith('.zip') ? 'zip' : 'file';
      try {
        await uploadBlob(rec.id, join(f.name), f, kind);
        toast('Uploaded ' + bytes(f.size), 'ok'); renderDrawer();
      } catch (e) { toast(e.message, 'err'); }
    };
    inp.click();
  };
  body.querySelectorAll('[data-open]').forEach((b) => b.onclick = () => {
    S.filesPath = join(b.dataset.open); renderDrawer();
  });
  body.querySelectorAll('[data-del]').forEach((b) => b.onclick = async () => {
    try {
      await api(`/projects/${encodeURIComponent(rec.id)}/files?path=${encodeURIComponent(join(b.dataset.del))}`, { method: 'DELETE' });
      renderDrawer();
    } catch (e) { toast(e.message, 'err'); }
  });
  body.querySelectorAll('[data-edit]').forEach((b) => b.onclick = async () => {
    const rel = join(b.dataset.edit);
    try {
      const saved = localStorage.getItem('nx_token');
      const raw = await fetch(`/api/v1/projects/${encodeURIComponent(rec.id)}/files/raw?path=${encodeURIComponent(rel)}`,
        { credentials: 'same-origin', headers: saved ? { Authorization: 'Bearer ' + saved } : {} });
      if (!raw.ok) throw new Error('cannot read');
      const text = await raw.text();
      const m = modal('Edit ' + rel, `<textarea id="edBody" rows="16" class="mono">${esc(text)}</textarea>`,
        `<button class="btn" data-close="1">Cancel</button><button class="btn primary" id="edSave">Save</button>`);
      m.root.querySelector('#edSave').onclick = async () => {
        await api(`/projects/${encodeURIComponent(rec.id)}/files`, { method: 'POST', body: { path: rel, content: b64(m.root.querySelector('#edBody').value) } });
        m.close(); toast('Saved', 'ok');
      };
    } catch (e) { toast(e.message, 'err'); }
  });
}

function tabEnv(rec) {
  const env = rec.env || {};
  const keys = rec.env_keys || Object.keys(env);
  const rows = keys.map((k) => [k, env[k] == null ? '' : String(env[k])]);
  return `
    <div class="card"><div class="card-h"><h3>Environment</h3>
      <span class="hint">injected at start · values never leave the node</span></div>
      <div class="card-b" style="padding:0">
        <table><thead><tr><th>key</th><th>value</th><th></th></tr></thead><tbody id="envRows">
        ${rows.map(([k, v]) => `<tr>
          <td class="mono">${esc(k)}</td>
          <td class="mono" style="color:var(--text-3)">${esc(v || '—')}</td>
          <td style="text-align:right"><button class="btn xs ghost" data-envedit="${esc(k)}">edit</button>
            <button class="btn xs danger" data-envdel="${esc(k)}">×</button></td>
        </tr>`).join('') || '<tr><td colspan="3" class="empty">No variables set</td></tr>'}
        </tbody></table>
      </div>
    </div>
    <div class="card"><div class="card-b">
      <p class="sub" style="margin:0 0 12px">The panel only stores key names. Existing values read as
        <span class="mono">••••••••</span> and are never sent back to this browser.</p>
      <div class="grid g2">
        <div class="field"><label>Key</label><input id="envK" placeholder="BOT_TOKEN" class="mono" autocomplete="off"></div>
        <div class="field"><label>Value</label><input id="envV" type="password" placeholder="new value" class="mono" autocomplete="new-password"></div>
      </div>
      <button class="btn primary sm" id="envAdd" style="margin-top:12px">Save variable</button>
    </div></div>`;
}

function wireEnv(body, rec) {
  const set = async (payload) => {
    const r = await api('/projects/' + encodeURIComponent(rec.id) + '/action',
      { method: 'POST', body: { action: 'env', ...payload } });
    toast('Environment saved', 'ok');
    Object.assign(rec, r.project || {});
    renderDrawer();
  };
  body.querySelector('#envAdd').onclick = () => {
    const k = body.querySelector('#envK').value.trim();
    const v = body.querySelector('#envV').value;
    if (!k) return toast('Key required', 'err');
    if (!v) return toast('Value required — use × to remove a key', 'err');
    set({ set: { [k]: v } });
  };
  body.querySelectorAll('[data-envedit]').forEach((b) => b.onclick = () => {
    const k = b.dataset.envedit;
    const v = window.prompt('New value for ' + k + ' (leave empty to cancel)');
    if (v) set({ set: { [k]: v } });
  });
  body.querySelectorAll('[data-envdel]').forEach((b) => b.onclick = () => {
    if (!window.confirm('Remove ' + b.dataset.envdel + '?')) return;
    set({ unset: [b.dataset.envdel] });
  });
}

async function tabLogs(body, rec) {
  let source = S.logSource || 'ring';
  let all = [];
  let timer = null;

  body.innerHTML = `
    <div class="card"><div class="card-b">
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
        <input id="logQ" placeholder="search output…" autocomplete="off" style="flex:1;min-width:160px">
        <select id="logLevel" style="max-width:130px">
          <option value="">all levels</option>
        </select>
        <select id="logSource" style="max-width:180px">
          <option value="ring">agent ring (recent)</option>
          <option value="tail">runtime.log (survives crash)</option>
        </select>
        <label style="display:flex;gap:6px;align-items:center;font-size:12px;color:var(--text-2)">
          <input type="checkbox" id="logAuto" style="width:auto"> follow
        </label>
        <button class="btn sm" id="logRefresh">Refresh</button>
        <span class="chip" id="logCount">0 lines</span>
      </div>
    </div></div>
    <div class="card"><div class="card-b" id="logBox" style="max-height:480px;overflow-y:auto;padding:12px 14px">
      <div class="empty">Loading…</div>
    </div></div>`;

  const box = body.querySelector('#logBox');
  const q = body.querySelector('#logQ');
  const lv = body.querySelector('#logLevel');
  const src = body.querySelector('#logSource');
  const cnt = body.querySelector('#logCount');
  const auto = body.querySelector('#logAuto');
  src.value = source;

  const fetchRows = async () => {
    const path = source === 'tail'
      ? `/projects/${encodeURIComponent(rec.id)}/logs/tail?n=800`
      : `/projects/${encodeURIComponent(rec.id)}/logs`;
    const d = await api(path);
    return d.logs || [];
  };

  const paint = () => {
    const needle = q.value.trim().toLowerCase();
    const level = lv.value;
    const rows = all.filter((l) =>
      (!level || l.level === level) &&
      (!needle || (l.msg || '').toLowerCase().includes(needle)));
    box.innerHTML = logLines(rows);
    cnt.textContent = `${rows.length} / ${all.length} lines`;
    if (auto.checked) box.scrollTop = box.scrollHeight;
  };

  const load = async () => {
    try {
      all = await fetchRows();
      const levels = [...new Set(all.map((l) => l.level))].sort();
      const keep = lv.value;
      lv.innerHTML = '<option value="">all levels</option>' +
        levels.map((l) => `<option value="${esc(l)}">${esc(l)}</option>`).join('');
      lv.value = levels.includes(keep) ? keep : '';
      paint();
    } catch (e) {
      box.innerHTML = `<div class="banner bad">${esc(e.message)}</div>`;
    }
  };

  const stopFollow = () => { if (timer) { clearInterval(timer); timer = null; } };
  const startFollow = () => {
    stopFollow();
    timer = setInterval(async () => {
      try { all = await fetchRows(); paint(); } catch {}
    }, 5000);
  };

  q.oninput = paint;
  lv.onchange = paint;
  src.onchange = () => {
    source = src.value;
    S.logSource = source;
    load();
    if (auto.checked) startFollow();
  };
  body.querySelector('#logRefresh').onclick = () => load();
  auto.onchange = (e) => { if (e.target.checked) startFollow(); else stopFollow(); };
  await load();
  // The drawer replaces its body on re-render; stop polling when it does.
  const guard = setInterval(() => {
    if (!document.body.contains(box)) { stopFollow(); clearInterval(guard); }
  }, 2000);
}

function logLines(rows) {
  return rows.map((l) => `<div class="logline">
    <span class="t">${esc(l.clock || clock(l.t))}</span>
    <span class="l ${esc(l.level)}">${esc(l.level)}</span>
    <span class="m">${esc(l.msg)}</span></div>`).join('')
    || '<div class="empty">Nothing matches.</div>';
}

async function tabData(body, rec) {
  body.innerHTML = `
    <div class="card"><div class="card-b">
      <div style="display:flex;gap:9px">
        <input id="collName" placeholder="collection name" class="mono" style="max-width:260px">
        <button class="btn sm" id="collLoad">Load</button>
      </div>
      <pre id="collBody" style="margin-top:12px">—</pre>
    </div></div>`;
  body.querySelector('#collLoad').onclick = async () => {
    const coll = body.querySelector('#collName').value.trim();
    if (!coll) return;
    try {
      const d = await api(`/projects/${encodeURIComponent(rec.id)}/data/${encodeURIComponent(coll)}`);
      body.querySelector('#collBody').textContent = JSON.stringify(d.data || [], null, 2);
    } catch (e) { toast(e.message, 'err'); }
  };
}

async function tabKeys(body, rec) {
  const all = await api('/keys');
  const mine = (all.keys || []).filter((k) => k.project === rec.id);
  body.innerHTML = `
    <div class="card"><div class="card-h"><h3>Project keys</h3>
      <span class="hint">read · normal · full</span></div>
      <div class="card-b" style="padding:0">
        <table><thead><tr><th>label</th><th>scope</th><th>uses</th><th></th></tr></thead><tbody>
        ${mine.map((k) => `<tr><td>${esc(k.label)}</td>
          <td><span class="mtag">${esc(k.scope)}</span></td>
          <td>${k.uses || 0}</td>
          <td style="text-align:right"><button class="btn sm danger" data-kdel="${esc(k.id)}">revoke</button></td>
        </tr>`).join('') || '<tr><td colspan="4" class="empty">No keys</td></tr>'}
        </tbody></table>
      </div>
    </div>
    <div class="card"><div class="card-b">
      <div class="grid g2">
        <div class="field"><label>Label</label><input id="kLabel" placeholder="ci"></div>
        <div class="field"><label>Scope</label>
          <select id="kScope">
            <option value="read">read — GET only</option>
            <option value="normal">normal — GET + POST</option>
            <option value="full">full — everything</option>
          </select></div>
      </div>
      <button class="btn primary sm" id="kMint" style="margin-top:12px">Mint key</button>
      <div id="kOut" style="margin-top:12px"></div>
    </div></div>`;
  body.querySelector('#kMint').onclick = async () => {
    try {
      const r = await api(`/projects/${encodeURIComponent(rec.id)}/keys`, {
        method: 'POST',
        body: { label: body.querySelector('#kLabel').value.trim(), scope: body.querySelector('#kScope').value },
      });
      const raw = r.key?.key || r.key || '';
      body.querySelector('#kOut').innerHTML = `<div class="banner ok">Copy it now — it is not shown again.</div>
        <pre style="margin-top:9px">${esc(raw)}</pre>`;
    } catch (e) { toast(e.message, 'err'); }
  };
  body.querySelectorAll('[data-kdel]').forEach((b) => b.onclick = async () => {
    try {
      await api(`/projects/${encodeURIComponent(rec.id)}/keys/${encodeURIComponent(b.dataset.kdel)}`, { method: 'DELETE' });
      renderDrawer();
    } catch (e) { toast(e.message, 'err'); }
  });
}

async function tabSecurity(body, rec) {
  let scan = null;
  try { scan = await api(`/node/scan?id=${encodeURIComponent(rec.id)}`); } catch (e) { scan = { error: e.message }; }
  body.innerHTML = `
    <div class="card"><div class="card-h"><h3>Integrity</h3></div><div class="card-b">
      ${scan.error ? `<div class="banner bad">${esc(scan.error)}</div>` : `
        <div class="kv">
          <div class="k">files</div><div class="v">${scan.files}</div>
          <div class="k">changed</div><div class="v">${(scan.changed || []).length}</div>
          <div class="k">findings</div><div class="v">${(scan.findings || []).length}</div>
        </div>
        ${(scan.findings || []).map((f) => `<div class="banner" style="margin-top:9px">${esc(f.path)} — ${esc(f.why)}</div>`).join('')}`}
      <button class="btn sm" id="sealNow" style="margin-top:12px">Seal baseline</button>
    </div></div>`;
  body.querySelector('#sealNow').onclick = async () => {
    try {
      await api(`/node/scan?id=${encodeURIComponent(rec.id)}&seal=1`);
      toast('Baseline sealed', 'ok'); renderDrawer();
    } catch (e) { toast(e.message, 'err'); }
  };
}

/* ------------------------------------------------------------------- files */

async function viewFiles(host) {
  const data = await api('/projects');
  S.projects = data.projects || [];
  host.innerHTML = `
    <div class="grid g2">
      <div class="card"><div class="card-h"><h3>Project files</h3></div><div class="card-b">
        <div class="field"><label>Project</label>
          <select id="fmProject">
            ${S.projects.filter((p) => p.managed).map((p) => `<option value="${esc(p.id)}">${esc(p.name || p.id)}</option>`).join('')}
          </select></div>
        <button class="btn primary sm" id="fmOpen" style="margin-top:12px">Open file manager</button>
      </div></div>
      <div class="card"><div class="card-h"><h3>Node workspace</h3></div><div class="card-b">
        <p class="sub">Browse the raw tree on the Kaggle box. Everything a local agent
          can reach: projects, data, logs.</p>
        <button class="btn sm" id="nodeBrowse" style="margin-top:10px">Browse /</button>
      </div></div>
    </div>
    <div class="card" id="fmBody"><div class="empty">Pick a project to browse its files.</div></div>`;

  host.querySelector('#fmOpen').onclick = () => {
    S.project = host.querySelector('#fmProject').value;
    S.filesPath = '';
    openProject(S.project).then(() => { S.drawerTab = 'files'; renderDrawer(); });
  };
  host.querySelector('#nodeBrowse').onclick = () => nodeBrowser('');
  if (host.querySelector('#fmProject')?.options.length) {
    const open = host.querySelector('#fmOpen');
    setTimeout(() => open && open.click(), 30);
  }
}

async function nodeBrowser(path) {
  S.nodeRoot = path;
  let data;
  try { data = await api(`/node/fs?path=${encodeURIComponent(path)}`); }
  catch (e) { return toast(e.message, 'err'); }
  const host = $('#fmBody');
  host.innerHTML = `
    <div class="card-h"><h3>node:/${esc(data.path || '')}</h3>
      <span class="spacer" style="flex:1"></span>
      <button class="btn sm ghost" id="nUp">↑ up</button></div>
    <div class="card-b" style="padding:0"><table><thead><tr><th>name</th><th>size</th><th></th></tr></thead><tbody>
      ${(data.entries || []).map((e) => `<tr>
        <td class="mono">${e.dir ? '📁 ' : ''}${esc(e.name)}</td>
        <td>${e.dir ? '—' : bytes(e.size)}</td>
        <td style="text-align:right">${e.dir ? `<button class="btn sm ghost" data-nopen="${esc(e.name)}">open</button>` : ''}</td>
      </tr>`).join('') || '<tr><td colspan="3" class="empty">Empty</td></tr>'}
    </tbody></table></div>`;
  const up = (data.path || '').split('/').filter(Boolean).slice(0, -1).join('/');
  host.querySelector('#nUp').onclick = () => nodeBrowser(up);
  host.querySelectorAll('[data-nopen]').forEach((b) => b.onclick = () => nodeBrowser([data.path, b.dataset.nopen].filter(Boolean).join('/')));
}

/* ----------------------------------------------------------------- backend */

async function viewBackend(host) {
  const [state, procs] = await Promise.all([api('/state'), api('/processes')]);
  S.projects = state.projects || [];
  const managed = S.projects.filter((p) => p.managed);
  host.innerHTML = `
    <div class="grid g3">
      ${['worker', 'python', 'static'].map((rt) => `
        <div class="stat"><div class="k">${rt}</div>
          <div class="v">${managed.filter((p) => p.runtime === rt).length}</div>
          <div class="m">${rt === 'worker' ? 'background, no port' : rt === 'python' ? 'own port, proxied' : 'files only'}</div>
        </div>`).join('')}
    </div>
    <div class="card"><div class="card-h"><h3>Running processes</h3>
      <span class="hint">panel side</span></div>
      <div class="card-b" style="padding:0"><table><thead><tr><th>pid</th><th>cpu %</th><th>rss</th><th>cmd</th></tr></thead><tbody>
        ${(procs.processes || []).map((p) => `<tr>
          <td class="mono">${p.pid}</td><td>${p.cpu ?? '—'}</td><td>${bytes(p.rss)}</td>
          <td class="mono" style="max-width:520px;overflow:hidden;text-overflow:ellipsis">${esc(p.cmd)}</td>
        </tr>`).join('') || '<tr><td colspan="4" class="empty">none</td></tr>'}
      </tbody></table></div>
    </div>
    <div class="card"><div class="card-h"><h3>Managed backends</h3></div>
      <div class="card-b" style="padding:0"><table><thead><tr><th>project</th><th>runtime</th><th>port</th><th>status</th><th></th></tr></thead><tbody>
        ${managed.map((p) => `<tr><td>${esc(p.name || p.id)}</td><td>${esc(p.runtime)}</td>
          <td class="mono">${p.port || '—'}</td><td>${esc(p.status)}</td>
          <td style="text-align:right"><button class="btn sm" data-pid="${esc(p.id)}">manage</button></td></tr>`).join('')
          || '<tr><td colspan="5" class="empty">No managed backends</td></tr>'}
      </tbody></table></div>
    </div>`;
  host.querySelectorAll('[data-pid]').forEach((b) => b.onclick = () => openProject(b.dataset.pid));
}

/* --------------------------------------------------------------------- api */

async function viewApi(host) {
  const [eps, keys] = await Promise.all([api('/endpoints'), api('/keys')]);
  S.endpoints = eps.endpoints || [];
  S.keys = keys.keys || [];
  host.innerHTML = `
    <div class="card"><div class="card-h"><h3>Endpoints</h3>
      <span class="hint">${eps.count} routes</span>
      <span class="spacer" style="flex:1"></span>
      <input id="epFilter" placeholder="filter" style="max-width:200px"></div>
      <div class="card-b" style="padding:0;max-height:520px;overflow-y:auto">
        <table id="epTable"><thead><tr><th>method</th><th>path</th><th>auth</th><th>what</th></tr></thead><tbody>
          ${S.endpoints.map((e) => `<tr>
            <td><span class="mtag ${esc(e.method)}">${esc(e.method)}</span></td>
            <td class="mono">${esc(e.path)}</td>
            <td><span class="chip">${esc(e.auth)}</span></td>
            <td style="color:var(--dim)">${esc(e.what)}</td>
          </tr>`).join('')}
        </tbody></table>
      </div>
    </div>

    <div class="card"><div class="card-h"><h3>Keys</h3>
      <span class="hint">master + project</span></div>
      <div class="card-b" style="padding:0"><table><thead><tr><th>label</th><th>scope</th><th>project</th><th>uses</th><th></th></tr></thead><tbody>
        ${S.keys.map((k) => `<tr><td>${esc(k.label)}</td>
          <td><span class="mtag">${esc(k.scope || 'master')}</span></td>
          <td class="mono">${esc(k.project || '—')}</td>
          <td>${k.uses || 0}</td>
          <td style="text-align:right"><button class="btn sm danger" data-kdel="${esc(k.id)}">revoke</button></td>
        </tr>`).join('') || '<tr><td colspan="5" class="empty">No keys</td></tr>'}
      </tbody></table></div>
    </div>

    <div class="card"><div class="card-h"><h3>Mint a master key</h3></div><div class="card-b">
      <div style="display:flex;gap:9px;flex-wrap:wrap">
        <input id="mkLabel" placeholder="label" style="max-width:240px">
        <button class="btn primary sm" id="mkGo">Mint</button>
      </div>
      <div id="mkOut" style="margin-top:12px"></div>
    </div></div>`;

  const filter = host.querySelector('#epFilter');
  filter.oninput = () => {
    const q = filter.value.toLowerCase();
    $$('#epTable tbody tr', host).forEach((tr) => {
      tr.style.display = tr.textContent.toLowerCase().includes(q) ? '' : 'none';
    });
  };
  host.querySelector('#mkGo').onclick = async () => {
    try {
      const r = await api('/keys', { method: 'POST', body: { label: host.querySelector('#mkLabel').value.trim() } });
      host.querySelector('#mkOut').innerHTML = `<div class="banner ok">Copy it now.</div><pre style="margin-top:9px">${esc(r.key?.key || r.key || '')}</pre>`;
    } catch (e) { toast(e.message, 'err'); }
  };
  host.querySelectorAll('[data-kdel]').forEach((b) => b.onclick = async () => {
    try { await api('/keys/' + encodeURIComponent(b.dataset.kdel), { method: 'DELETE' }); render(); }
    catch (e) { toast(e.message, 'err'); }
  });
}

/* -------------------------------------------------------------------- node */

// One lane, all of it. Three sources stay separate on purpose: the row says
// what policy allows, the channel says whether the host is polling, and the
// agent says what the host is doing right now. A single green dot would be
// three answers flattened into the least useful one.
function laneKv(pairs) {
  const rows = pairs
    .filter(([, v]) => v !== undefined && v !== null && v !== '')
    .map(([k, v]) => `<tr><td class="hint" style="width:38%">${esc(k)}</td><td>${v}</td></tr>`)
    .join('');
  return `<table><tbody>${rows || '<tr><td class="empty">nothing to show</td></tr>'}</tbody></table>`;
}

function laneLinkHTML(url) {
  if (!url) return '<span class="hint">no link</span>';
  return `<a href="${esc(url)}" target="_blank" rel="noopener" class="mono">${esc(url)}</a>`;
}

function laneStatsHTML(d) {
  const h = d.health || {};
  const c = d.channel || {};
  const ok = !!d.live;
  const load = Array.isArray(h.load) ? h.load.join(' / ') : (h.load || '—');
  const head = d.kind === 'actions' ? actionsStrip(d) : `<div class="grid g4">
    ${statCard('Cores', h.cores ?? '—', '', ok ? (d.kind || 'lane') : 'no answer', null)}
    ${statCard('Memory', bytes(h.mem_total || 0), '', h.mem_total ? `${bytes(h.mem_used || 0)} used · ${bytes(h.mem_available || 0)} free` : 'not reported', h.mem_pct ?? null, 'ok')}
    ${statCard('Disk', bytes(h.disk_used || 0), '', h.disk_total ? `${bytes(h.disk_free || 0)} free of ${bytes(h.disk_total || 0)}` : 'not reported', h.disk_pct ?? null, 'ok')}
    ${statCard('Uptime', h.uptime ? secs(h.uptime) : '—', '', c.age_s != null ? `poll ${c.age_s}s ago` : 'not polling', null)}
  </div>`;

  const base = laneKv([
    ['link', laneLinkHTML(d.link)],
    ['status', `${esc(d.status || '')}${d.routable === false ? ' · <span class="pill warn">not routable</span>' : ''}`],
    ['detail', esc(d.detail || '')],
    ['channel', c.id ? `<span class="mono">${esc(c.id)}</span> ${c.host ? `<span class="hint">${esc(c.host)}</span>` : ''}` : '<span class="hint">none</span>'],
    ['poll', c.age_s != null ? `${esc(String(c.age_s))}s ago · ${esc(String(c.hits ?? 0))} hits · ${esc(String(c.queued ?? 0))} queued` : '<span class="hint">never</span>'],
    ['load', esc(String(load))],
    ['fails', String(d.fails ?? 0)],
    ['quarantine', d.quarantine_left ? secs(d.quarantine_left) + ' left' : 'none'],
    ['root', h.root ? `<span class="mono">${esc(h.root)}</span>` : ''],
    ['projects', h.projects_total ? `${esc(String(h.projects_alive ?? 0))} alive of ${esc(String(h.projects_total))}` : ''],
    ['note', esc(d.note || '')],
  ]);

  let extra = '';
  if (d.kind === 'kaggle' && Array.isArray(d.slots)) {
    extra += `<h4 style="margin:18px 0 6px;font-size:12px;text-transform:uppercase;letter-spacing:.08em;color:var(--text-2)">slots</h4>
      <table><thead><tr><th>ref</th><th>status</th></tr></thead><tbody>
      ${d.slots.map((x) => `<tr><td class="mono">${esc(x.ref)}</td><td>${esc(x.status)}</td></tr>`).join('') || '<tr><td colspan="2" class="empty">none</td></tr>'}
      </tbody></table>
      ${d.cool_left ? `<div class="hint" style="margin-top:8px">pushes blocked for ${esc(secs(d.cool_left))}</div>` : ''}`;
  }
  if (d.kind === 'actions') {
    extra += `<h4 style="margin:18px 0 6px;font-size:12px;text-transform:uppercase;letter-spacing:.08em;color:var(--text-2)">runs</h4>
      ${actionsRunsTable(d.runs)}
      ${d.actions && d.actions.url ? `<div class="hint" style="margin-top:8px"><a href="${esc(d.actions.url)}" target="_blank" rel="noopener">all runs ↗</a></div>` : ''}`;
  }
  if (d.kind === 'panel' && d.panel) {
    extra += `<h4 style="margin:18px 0 6px;font-size:12px;text-transform:uppercase;letter-spacing:.08em;color:var(--text-2)">panel</h4>
      ${laneKv([
        ['build', esc(d.panel.version || '')],
        ['up', secs(d.panel.uptime || 0)],
        ['role', d.panel.standby ? 'standby — reads, never writes' : 'primary — writes the store'],
        ['origins', (d.panel.origins || []).map((o) => `<span class="mono">${esc(String(o).replace('https://', ''))}</span>`).join('<br>')],
      ])}`;
  }
  if (d.kind === 'edge' && d.edge) {
    const e = d.edge;
    extra += `<h4 style="margin:18px 0 6px;font-size:12px;text-transform:uppercase;letter-spacing:.08em;color:var(--text-2)">edge</h4>
      ${laneKv([
        ['worker', esc(e.worker || '')],
        ['url', laneLinkHTML(e.url)],
        ['kv', e.kv ? `<span class="mono">${esc(e.kv)}</span>` : '<span class="hint">none — no snapshot store</span>'],
        ['snapshot', e.snapshot ? `${esc(secs(Math.max(0, Math.floor(Date.now() / 1000) - e.snapshot)))} old` : '<span class="hint">never pushed</span>'],
        ['published', e.published ? esc(new Date(e.published * 1000).toLocaleString()) : ''],
        ['origins', (e.origins || []).map((o) => `<span class="mono">${esc(String(o).replace('https://', ''))}</span>`).join('<br>')],
      ])}`;
  }
  if (d.health_error) {
    extra += `<div class="banner bad" style="margin-top:14px">agent did not answer: ${esc(d.health_error)}`
      + (d.health_hint ? `<br><span class="hint">${esc(d.health_hint)}</span>` : '') + `</div>`;
  }
  return head + `<div style="margin-top:16px">${base}</div>` + extra;
}

// A GitHub runner is a clock, not a box. There are no cores to report and no
// disk to fill, so the card shows the only three things that are true of it:
// what the workflow is doing, when it last did it, and the link to the runs.
function actionsStrip(d) {
  const a = d.actions || {};
  const last = a.last || (d.runs || [])[0] || null;
  const when = last && last.created ? new Date(last.created).toLocaleString() : 'never';
  const pill = d.live ? '<span class="pill ok">running</span>'
    : (last && last.conclusion === 'success' ? '<span class="pill ok">idle</span>'
      : (last ? `<span class="pill warn">${esc(last.conclusion || last.status || '?')}</span>`
        : '<span class="pill">never run</span>'));
  return `<div class="grid g3">
    ${statCard('State', d.live ? 'running' : (d.status || 'idle'), '', d.detail || '', null)}
    ${statCard('Last run', when, '', last ? `${esc(last.event || '')} · ${esc(last.conclusion || last.status || '?')}` : 'dispatch it from here', null)}
    ${statCard('Runs', String((d.runs || []).length), '', 'of the last ten', null)}
  </div>
  <div style="margin-top:10px">${pill} <span class="hint">${esc(a.workflow || 'ai-lane.yml')} · 12-hour schedule · 6-hour job cap</span></div>`;
}

function actionsRunsTable(runs) {
  if (!runs || !runs.length) return '<div class="empty">no runs yet</div>';
  return `<table><thead><tr><th>started</th><th>event</th><th>status</th><th></th></tr></thead><tbody>
    ${runs.slice(0, 6).map((r) => `<tr>
      <td class="mono">${esc(r.created ? new Date(r.created).toLocaleString() : '?')}</td>
      <td>${esc(r.event || '')}</td>
      <td>${r.status === 'completed'
        ? (r.conclusion === 'success' ? '<span class="pill ok">success</span>' : `<span class="pill warn">${esc(r.conclusion || '?')}</span>`)
        : `<span class="pill ok">${esc(r.status || '?')}</span>`}</td>
      <td style="text-align:right">${r.url ? `<a class="btn sm ghost" href="${esc(r.url)}" target="_blank" rel="noopener">Log ↗</a>` : ''}</td>
    </tr>`).join('')}
  </tbody></table>`;
}

async function viewLaneStats(id) {
  const m = modal(`Lane · ${id}`, '<div class="empty">reading the lane…</div>');
  const body = m.root.querySelector('.modal-b');
  let d;
  try {
    d = await api('/lanes/' + encodeURIComponent(id) + '/stats');
  } catch (e) {
    body.innerHTML = `<div class="banner bad">${esc(e.message)}</div>`;
    return;
  }
  body.innerHTML = laneStatsHTML(d);
}

async function viewNode(host) {
  const [sys, health, kag, lanes] = await Promise.all([
    loadSystem(),
    api('/node/health').catch((e) => ({ error: e.message })),
    api('/kaggle/status').catch(() => ({ slots: [] })),
    api('/lanes').catch(() => ({ lanes: [] })),
  ]);
  const node = sys.node || {};
  const ok = !health.error;
  host.innerHTML = `
    ${ok ? '' : `<div class="banner bad">Node unreachable: ${esc(health.error)}. Push a fresh version or wait for the tunnel.</div>`}
    <div class="grid g4">
      ${statCard('Cores', health.cores ?? '—', '', ok ? 'kaggle cpu' : 'offline', null)}
      ${statCard('Memory', bytes(health.mem_total || 0), '', `${bytes(health.mem_available || 0)} free`, ok ? Math.round(100 * (1 - (health.mem_available || 0) / (health.mem_total || 1))) : 0, 'ok')}
      ${statCard('Disk', bytes((health.disk_total || 0) - (health.disk_free || 0)), '', `${bytes(health.disk_free || 0)} free`, ok ? Math.round(100 * (1 - (health.disk_free || 0) / (health.disk_total || 1))) : 0, 'ok')}
      ${statCard('Uptime', health.uptime ? secs(health.uptime) : '—', '', node.online ? 'tunnel live' : 'no tunnel', null)}
    </div>

    <div class="card"><div class="card-h"><h3>Lanes</h3>
      <span class="hint">every host that can carry work — the panel dials whichever checked in last</span></div>
      <div class="card-b" style="padding:0"><table><thead><tr><th>lane</th><th>capacity</th><th>state</th><th>detail</th><th></th></tr></thead><tbody>
        ${(lanes.lanes || []).map((L) => `<tr>
          <td><b>${esc(L.name || L.id)}</b> <span class="pill">${esc(L.role || L.kind || '')}</span></td>
          <td class="mono hint">${[
            L.vcpu ? `${L.vcpu} vCPU` : '',
            L.ram_gb ? `${L.ram_gb} GB` : '',
            L.disk_gb ? `${L.disk_gb} GB disk` : '',
          ].filter(Boolean).join(' · ') || '—'}</td>
          <td>${L.live ? `<span class="pill ok">${esc(L.status)}</span>`
              : (L.enabled === false ? '<span class="pill">off</span>'
                 : `<span class="pill warn">${esc(L.status)}</span>`)}</td>
          <td class="hint">${esc(L.detail || L.note || '')}</td>
          <td style="text-align:right;white-space:nowrap">
            <button class="btn sm ghost" data-lstats="${esc(L.id)}">Stats</button>
            ${L.link ? `<a class="btn sm ghost" href="${esc(L.link)}" target="_blank" rel="noopener">Open ↗</a>` : ''}
            <button class="btn sm ghost" data-iso="${esc(L.id)}" data-left="${L.quarantine_left || 0}">${L.quarantine_left ? 'Restore' : 'Isolate'}</button>
            <button class="btn sm ghost" data-lane="${esc(L.id)}" data-on="${L.enabled === false ? '1' : '0'}">${L.enabled === false ? 'Enable' : 'Disable'}</button>
          </td>
        </tr>`).join('') || '<tr><td colspan="5" class="empty">no lanes configured</td></tr>'}
      </tbody></table></div>
      <div class="card-b" style="border-top:1px solid var(--line);display:flex;gap:9px;flex-wrap:wrap">
        <button class="btn sm" id="nDeploy">Deploy panel</button>
        <span class="hint">live: ${esc((lanes.live || []).join(' · ') || 'none')}${lanes.node && lanes.node.lane ? ' · node on ' + esc(lanes.node.lane) : ''}</span>
      </div>
    </div>

    <div class="card" id="laneLive"><div class="card-h"><h3>Lightning AI</h3>
      <span class="spacer" style="flex:1"></span>
      <button class="btn sm ghost" id="lnStats">Stats</button>
      <a class="btn sm" href="https://lightning.ai/" target="_blank" rel="noopener">Open studio ↗</a></div>
      <div class="card-b" id="laneLiveBody"><div class="empty">reading…</div></div></div>

    <div class="card" id="laneActions"><div class="card-h"><h3>Google Colab</h3>
      <span class="spacer" style="flex:1"></span>
      <button class="btn sm ghost" id="clStats">Stats</button>
      <a class="btn sm ghost" id="clOpen" href="https://github.com" target="_blank" rel="noopener">Runs ↗</a>
      <button class="btn sm" id="clRun">Run now</button></div>
      <div class="card-b" id="laneActionsBody"><div class="empty">reading…</div></div></div>

    <div class="card"><div class="card-h"><h3>Kernel slots</h3>
      <span class="hint">a save queues a cancel on that slug; two slugs survive it</span></div>
      <div class="card-b" style="padding:0"><table><thead><tr><th>slot</th><th>ref</th><th>status</th><th></th></tr></thead><tbody>
        ${(kag.slots || []).map((s2, i) => `<tr>
          <td>${i === 0 ? '<span class="pill ok">primary</span>' : '<span class="pill">backup</span>'}</td>
          <td class="mono">${esc(s2.ref)}</td>
          <td>${s2.status === 'RUNNING' ? '<span class="pill ok">running</span>' : `<span class="pill warn">${esc(s2.status)}</span>`}</td>
          <td style="text-align:right"><button class="btn sm ghost" data-push="${esc(s2.ref)}">Push</button></td>
        </tr>`).join('') || '<tr><td colspan="4" class="empty">no slots configured</td></tr>'}
      </tbody></table></div>
      <div class="card-b" style="border-top:1px solid var(--line);display:flex;gap:9px;flex-wrap:wrap">
        <button class="btn sm" id="nPushB" ${(kag.slots || []).length > 1 ? '' : 'disabled'}>Push backup</button>
        <button class="btn sm ghost" id="nCool" ${kag.cool_left ? '' : 'title="block pushes while kaggle throttles the account"'}>${kag.cool_left ? `Cooling ${secs(kag.cool_left)} left` : 'Cool 90m'}</button>
        <span class="hint">live: ${esc(kag.live || 'none')}</span>
      </div>
    </div>

    <div class="grid g2">
      <div class="card"><div class="card-h"><h3>Tunnel</h3></div><div class="card-b">
        <div class="kv">
          <div class="k">mode</div><div class="v">${node.mode === 'poll' ? '<span class="pill ok">outbound poll</span>' : '<span class="pill">tunnel</span>'}${node.lane ? ' <span class="pill">' + esc(node.lane) + '</span>' : ''}</div>
          <div class="k">url</div><div class="v">${esc(node.url || (node.mode === 'poll' ? 'none — reverse channel' : '—'))}</div>
          <div class="k">last seen</div><div class="v">${node.age_s != null ? secs(node.age_s) + ' ago' : '—'}</div>
          <div class="k">sessions</div><div class="v">${node.sessions ?? 0}</div>
          <div class="k">host</div><div class="v">${esc(node.host || '—')}</div>
        </div>
        <div style="display:flex;gap:9px;margin-top:14px;flex-wrap:wrap">
          <button class="btn sm" id="nPush">Push new version</button>
          <button class="btn sm" id="nPrune">Prune sessions</button>
          <button class="btn sm ghost" id="nSync">Sync state repo</button>
        </div>
      </div></div>

      <div class="card"><div class="card-h"><h3>Shell</h3><span class="hint">runs on the node</span></div><div class="card-b">
        <div class="field"><label>Command</label><input id="nCmd" class="mono" placeholder="uname -a"></div>
        <button class="btn primary sm" id="nRun" style="margin-top:10px">Run</button>
        <pre id="nOut" style="margin-top:12px">—</pre>
      </div></div>
    </div>

    <div class="card"><div class="card-h"><h3>Projects on the node</h3></div>
      <div class="card-b" style="padding:0"><table><thead><tr><th>id</th><th>runtime</th><th>port</th><th>pid</th><th>alive</th></tr></thead><tbody>
        ${Object.entries(health.projects || {}).map(([id, p]) => `<tr>
          <td class="mono">${esc(id)}</td><td>${esc(p.runtime)}</td>
          <td class="mono">${p.port || '—'}</td><td class="mono">${p.os_pid || '—'}</td>
          <td>${p.alive ? '<span class="pill ok">live</span>' : '<span class="pill">stopped</span>'}</td>
        </tr>`).join('') || '<tr><td colspan="5" class="empty">none</td></tr>'}
      </tbody></table></div>
    </div>`;

  host.querySelector('#nPush').onclick = () => pushNode();
  const pushB = host.querySelector('#nPushB');
  if (pushB) pushB.onclick = () => pushNode('backup');
  const cool = host.querySelector('#nCool');
  if (cool) cool.onclick = async () => {
    try {
      const mins = kag.cool_left ? 0 : 90;
      const r = await api('/kaggle/cool', { method: 'POST', body: { minutes: mins } });
      toast(r.cool_left ? `Cooling ${secs(r.cool_left)}` : 'Cooldown cleared', 'ok');
      render();
    } catch (e) { toast(e.message, 'err'); }
  };
  host.querySelectorAll('[data-push]').forEach((b) => {
    b.onclick = () => pushNode(b.dataset.push);
  });
  host.querySelectorAll('[data-lstats]').forEach((b) => {
    b.onclick = () => viewLaneStats(b.dataset.lstats);
  });
  host.querySelectorAll('[data-iso]').forEach((b) => {
    b.onclick = async () => {
      const lid = b.dataset.iso;
      const restore = Number(b.dataset.left) > 0;
      b.disabled = true;
      try {
        await api(restore ? '/lanes/restore' : '/lanes/quarantine', {
          method: 'POST',
          body: restore ? { id: lid } : { id: lid, seconds: 900, reason: 'isolated from the panel' },
        });
        toast(restore ? `${lid} routable again` : `${lid} isolated for 15m`, 'ok');
        render();
      } catch (e) { b.disabled = false; toast(e.message, 'err'); }
    };
  });
  host.querySelectorAll('[data-lane]').forEach((b) => {
    b.onclick = async () => {
      b.disabled = true;
      try {
        await api('/lanes', { method: 'POST', body: { id: b.dataset.lane, enabled: b.dataset.on === '1' } });
        toast(b.dataset.on === '1' ? 'lane enabled' : 'lane disabled', 'ok');
        render();
      } catch (e) { b.disabled = false; toast(e.message, 'err'); }
    };
  });
  const clBtn = host.querySelector('#clStats');
  if (clBtn) clBtn.onclick = () => viewLaneStats('colab');
  const clRun = host.querySelector('#clRun');
  if (clRun) clRun.onclick = async () => {
    clRun.disabled = true;
    try {
      const r = await api('/actions/dispatch', { method: 'POST', body: { minutes: 340 } });
      toast(`colab lane dispatched${r.minutes ? ` for ${r.minutes}m` : ''}`, 'ok');
      if (r.url) window.open(r.url, '_blank', 'noopener');
      setTimeout(() => render(), 4000);
    } catch (e) { toast(e.message, 'err'); }
    clRun.disabled = false;
  };
  const clBody = host.querySelector('#laneActionsBody');
  if (clBody) {
    api('/lanes/colab/stats?probe=0').then((d) => {
      if (!host.isConnected) return;
      clBody.innerHTML = actionsStrip(d);
      const open = host.querySelector('#clOpen');
      if (open && d.link) open.href = d.link;
      const hint = document.createElement('div');
      hint.style.marginTop = '10px';
      hint.innerHTML = actionsRunsTable(d.runs);
      clBody.appendChild(hint);
    }).catch((e) => {
      if (!host.isConnected) return;
      clBody.innerHTML = `<div class="banner bad">${esc(e.message)}</div>`;
    });
  }
  const lnBtn = host.querySelector('#lnStats');
  if (lnBtn) lnBtn.onclick = () => viewLaneStats('lightning');
  const lnBody = host.querySelector('#laneLiveBody');
  if (lnBody) {
    // Fast pass first: policy and channel are already in the panel. The host
    // numbers need a round trip to the box itself, so they land second and
    // never hold the card hostage.
    api('/lanes/lightning/stats?probe=0').then((d) => {
      if (!host.isConnected) return;
      lnBody.innerHTML = laneStatsHTML(d);
      return api('/lanes/lightning/stats');
    }).then((d) => {
      if (!host.isConnected || !d) return;
      lnBody.innerHTML = laneStatsHTML(d);
    }).catch((e) => {
      if (!host.isConnected) return;
      lnBody.innerHTML = `<div class="banner bad">${esc(e.message)}</div>`;
    });
  }
  const dep = host.querySelector('#nDeploy');
  if (dep) dep.onclick = async () => {
    dep.disabled = true;
    try {
      const r = await api('/system/deploy', { method: 'POST', body: {} });
      toast('deploy queued' + (r.deploy && r.deploy.id ? ' · ' + String(r.deploy.id).slice(0, 8) : ''), 'ok');
    } catch (e) { toast(e.message, 'err'); }
    dep.disabled = false;
  };
  host.querySelector('#nPrune').onclick = async () => {
    try { const r = await api('/node/prune', { method: 'POST', body: {} }); toast('kept ' + r.kept + ', removed ' + r.removed, 'ok'); }
    catch (e) { toast(e.message, 'err'); }
  };
  host.querySelector('#nSync').onclick = async () => {
    try { await api('/node/proc', { method: 'POST', body: { action: 'sync' } }); toast('synced', 'ok'); }
    catch (e) { toast(e.message, 'err'); }
  };
  host.querySelector('#nRun').onclick = async () => {
    const cmd = host.querySelector('#nCmd').value.trim();
    if (!cmd) return;
    const out = host.querySelector('#nOut');
    out.textContent = 'running…';
    try {
      let r;
      try {
        r = await api('/node/exec', { method: 'POST', body: { cmd, timeout: 120 } });
      } catch (e) {
        if (!(e.data && e.data.totp)) throw e;
        const code = window.prompt('2FA code for shell access');
        if (!code) throw new Error('shell needs a live 2FA code');
        r = await api('/node/exec', { method: 'POST', body: { cmd, timeout: 120 },
                                      headers: { 'X-2FA-Code': code.trim() } });
      }
      out.textContent = `$ ${cmd}\n[exit ${r.code} · ${r.ms} ms]\n${r.out || ''}`;
    } catch (e) { out.textContent = 'error: ' + e.message; }
  };
}

/* ------------------------------------------------------------------ github */

async function viewGithub(host) {
  const gh = await api('/github');
  const configured = (gh.workflows || []).length > 0;
  host.innerHTML = `
    <div class="banner ${configured ? '' : 'warn'}">
      <div><strong>Fallback compute.</strong> If the Kaggle session dies, a private
        workflow can rebuild the node. Dispatch it from here; cancel when the
        node is back.
        ${configured ? '' : '<div class="hint" style="margin-top:6px">Not configured yet — add <span class="mono">.github/workflows/fallback.yml</span> to the state repo and reload.</div>'}</div>
    </div>
    <div class="card"><div class="card-h"><h3>Budget</h3>
      <span class="hint">private-repo minutes this month</span></div><div class="card-b">
      <div class="stat" style="border:0;background:transparent;padding:0">
        <div class="v">${(gh.budget?.used ?? 0)}<small>/ ${(gh.budget?.cap ?? 1200)} min</small></div>
        <div class="m">${(gh.budget?.left ?? 0)} minutes left · ${(gh.budget?.runs ?? 0)} run(s) this month</div>
        <div class="bar ${(gh.budget?.used ?? 0) > (gh.budget?.cap ?? 1200) * 0.8 ? 'warn' : 'ok'}">
          <i style="width:${Math.min(100, 100 * (gh.budget?.used ?? 0) / Math.max(1, gh.budget?.cap ?? 1200))}%"></i></div>
      </div>
      <p class="sub" style="margin-top:12px">GitHub gives 2000 private minutes a month.
        The panel stops dispatching at ${(gh.budget?.cap ?? 1200)} so a stuck run can
        never eat the allowance. Every run is also bounded by its own timeout.</p>
    </div></div>

    <div class="card"><div class="card-h"><h3>Repository</h3></div><div class="card-b">
      <div class="kv">
        <div class="k">repo</div><div class="v">${esc(gh.repo || '—')}</div>
        <div class="k">workflows</div><div class="v">${(gh.workflows || []).length}</div>
      </div>
      <div style="display:flex;gap:9px;margin-top:14px;flex-wrap:wrap;align-items:center">
        <input id="ghMinutes" type="number" min="15" max="180" value="90" style="max-width:110px">
        <button class="btn sm primary" id="ghRun" ${configured ? '' : 'disabled title="No fallback workflow in the state repo yet"'}>Dispatch fallback</button>
        <button class="btn sm danger" id="ghStop">Cancel runs</button>
        <button class="btn sm ghost" id="ghReload">Reload</button>
      </div>
    </div></div>

    <div class="card"><div class="card-h"><h3>Workflows</h3></div>
      <div class="card-b" style="padding:0"><table><thead><tr><th>name</th><th>path</th><th>state</th></tr></thead><tbody>
        ${(gh.workflows || []).map((w) => `<tr><td>${esc(w.name)}</td>
          <td class="mono">${esc(w.path)}</td><td>${esc(w.state)}</td></tr>`).join('')
          || '<tr><td colspan="3" class="empty">No workflows — add .github/workflows/fallback.yml</td></tr>'}
      </tbody></table></div>
    </div>

    <div class="card"><div class="card-h"><h3>Recent runs</h3></div>
      <div class="card-b" style="padding:0"><table><thead><tr><th>name</th><th>status</th><th>conclusion</th><th>created</th></tr></thead><tbody>
        ${(gh.runs || []).map((r) => `<tr><td>${esc(r.name)}</td>
          <td>${esc(r.status)}</td>
          <td>${r.conclusion ? `<span class="pill ${r.conclusion === 'success' ? 'ok' : 'bad'}">${esc(r.conclusion)}</span>` : '—'}</td>
          <td class="mono">${esc((r.created || '').replace('T', ' ').slice(0, 19))}</td></tr>`).join('')
          || '<tr><td colspan="4" class="empty">No runs</td></tr>'}
      </tbody></table></div>
    </div>`;

  host.querySelector('#ghReload').onclick = () => render();
  host.querySelector('#ghRun').onclick = async () => {
    if (!configured) { toast('Add .github/workflows/fallback.yml first', 'err'); return; }
    try {
      const minutes = Number(host.querySelector('#ghMinutes').value) || 90;
      const r = await api('/github/dispatch', { method: 'POST', body: { workflow: 'fallback.yml', minutes } });
      toast(r.code === 204 ? `Dispatched · ${minutes} min` : ('GitHub said ' + r.code), r.code === 204 ? 'ok' : 'err');
    } catch (e) { toast(e.message, 'err'); }
  };
  host.querySelector('#ghStop').onclick = async () => {
    try { const r = await api('/github/cancel', { method: 'POST', body: {} }); toast('cancelled ' + (r.stopped || []).length, 'ok'); }
    catch (e) { toast(e.message, 'err'); }
  };
}

/* ------------------------------------------------------------- deployments */

async function viewDeployments(host) {
  const d = await api('/deployments');
  const list = d.deployments || [];
  host.innerHTML = `
    <div class="card"><div class="card-h"><h3>Render deploys</h3>
      <span class="hint">${list.length} recent</span></div>
      <div class="card-b" style="padding:0"><table><thead><tr><th>id</th><th>status</th><th>commit</th><th>created</th></tr></thead><tbody>
        ${list.map((x) => `<tr><td class="mono">${esc((x.id || '').slice(0, 12))}</td>
          <td><span class="pill ${x.status === 'live' ? 'ok' : x.status === 'build_failed' ? 'bad' : ''}">${esc(x.status)}</span></td>
          <td class="mono">${esc((x.commit || '').slice(0, 8))}</td>
          <td class="mono">${esc((x.created || '').replace('T', ' ').slice(0, 19))}</td></tr>`).join('')
          || '<tr><td colspan="4" class="empty">No deploys visible</td></tr>'}
      </tbody></table></div>
    </div>`;
}

/* ---------------------------------------------------------------- monitor */

async function viewMonitor(host) {
  const [sys, m, st] = await Promise.all([loadSystem(), api('/metrics'), api('/storage')]);
  const probes = m.probes || [];
  const series = m.series || [];
  host.innerHTML = `
    <div class="grid g4">
      ${statCard('CPU 1m', (sys.load['1'] ?? 0).toFixed(2), '', `${sys.panel.cpus} cores`, null)}
      ${statCard('Memory', bytes(sys.memory.used), '', sys.memory.pct + '% used', sys.memory.pct, sys.memory.pct > 80 ? 'warn' : 'ok')}
      ${statCard('App footprint', bytes(st.app_bytes || 0), '', 'panel code and data', null)}
      ${statCard('Samples', series.length, '', 'rolling window', null)}
    </div>

    <div class="card"><div class="card-h"><h3>Probes</h3><span class="hint">self-check</span></div>
      <div class="card-b" style="padding:0"><table><thead><tr><th>target</th><th>status</th><th>latency</th></tr></thead><tbody>
        ${probes.map((p) => `<tr><td class="mono">${esc(p.name || p.url || '')}</td>
          <td><span class="pill ${p.ok ? 'ok' : 'bad'}">${p.ok ? 'up' : 'down'}</span></td>
          <td class="mono">${p.ms != null ? p.ms + ' ms' : '—'}</td></tr>`).join('')
          || '<tr><td colspan="3" class="empty">No probes</td></tr>'}
      </tbody></table></div>
    </div>

    <div class="card"><div class="card-h"><h3>Uptime</h3>
      <span class="spacer" style="flex:1"></span>
      <span class="hint">panel · edge · node, every 120 s</span></div>
      <div class="card-b" id="uptimeBox"><div class="empty">probing…</div></div>
    </div>

    <div class="card"><div class="card-h"><h3>Series</h3></div><div class="card-b">
      <pre>${esc(JSON.stringify(series.slice(-30), null, 1))}</pre>
    </div></div>`;

  api('/uptime').then((u) => {
    const box = $('#uptimeBox');
    if (!box) return;
    box.innerHTML = (u.targets || []).map((t) => {
      const hist = t.history || [];
      const bars = hist.slice(-48).map((h) => `<i style="display:inline-block;width:3px;margin-right:2px;
        height:${Math.max(4, Math.min(26, Math.round((h.ms || 0) / 30) + 4))}px;border-radius:1px;
        background:${h.ok ? 'var(--mint)' : 'var(--rose)'};opacity:.85"></i>`).join('');
      return `<div style="display:flex;align-items:center;gap:12px;padding:9px 0;
        border-bottom:1px solid var(--line-soft)">
        <span class="dot ${t.ok ? 'RUNNING' : 'ERROR'}"></span>
        <b style="min-width:64px;font-size:12.5px;text-transform:capitalize">${esc(t.name)}</b>
        <span style="flex:1;display:flex;align-items:flex-end;height:26px;overflow:hidden">${bars || '<span class="hint">no samples yet</span>'}</span>
        <span class="mono" style="font-size:11.5px;color:var(--text-3)">${t.uptime_pct != null ? t.uptime_pct + '%' : '—'}${t.ms != null ? ' · ' + t.ms + ' ms' : ''}</span>
      </div>`;
    }).join('') || '<div class="empty">No targets — the node tunnel is down and no edge is configured.</div>';
  }).catch(() => { const b = $('#uptimeBox'); if (b) b.innerHTML = '<div class="empty">Uptime engine not answering.</div>'; });
}

/* ------------------------------------------------------------------- logs */

async function viewLogs(host) {
  const [logs, errs] = await Promise.all([api('/logs'), api('/errors')]);
  S.logs = logs.logs || [];
  host.innerHTML = `
    <div class="grid g2">
      <div class="card"><div class="card-h"><h3>Panel log</h3>
        <span class="spacer" style="flex:1"></span>
        <button class="btn sm" id="logR">Refresh</button></div>
        <div class="card-b" style="max-height:600px;overflow-y:auto">
          ${S.logs.slice().reverse().map((l) => `<div class="logline">
            <span class="t">${esc(l.t || '')}</span>
            <span class="l ${esc(l.level)}">${esc(l.level)}</span>
            <span class="m">${esc(l.msg)}</span></div>`).join('') || '<div class="empty">Empty</div>'}
        </div>
      </div>
      <div class="card"><div class="card-h"><h3>Errors</h3>
        <span class="hint">${errs.count || 0}</span></div>
        <div class="card-b" style="max-height:600px;overflow-y:auto">
          ${(errs.errors || []).slice().reverse().map((l) => `<div class="logline">
            <span class="t">${esc(l.t || '')}</span>
            <span class="l ${esc(l.level)}">${esc(l.level)}</span>
            <span class="m">${esc(l.msg)}</span></div>`).join('') || '<div class="empty">Nothing wrong.</div>'}
        </div>
      </div>
    </div>`;
  host.querySelector('#logR').onclick = () => render();
}

/* --------------------------------------------------------------- settings */

async function viewSettings(host) {
  const [st, notify, clean, two, hooksRes, st2, sess] = await Promise.all([
    api('/settings'), api('/notify'), api('/clean'), api('/2fa'),
    api('/webhooks').catch(() => ({ hooks: [] })), api('/status').catch(() => ({})),
    api('/sessions').catch(() => ({ sessions: [] })),
  ]);
  S.settings = st.settings || {};
  const hs = hooksRes.hooks || [];
  const maint = !!S.settings.maintenance;
  const ann = S.settings.announcement || '';

  host.innerHTML = `
    <div class="grid g2">
      <div class="card"><div class="card-h"><h3>Notifications</h3>
        <span class="spacer" style="flex:1"></span><span class="hint">ntfy</span></div>
        <div class="card-b">
          ${kv('Topic', esc(notify.topic || '—'))}
          ${kv('URL', esc(notify.url || '—'))}
          <p class="sub" style="margin-top:10px;font-size:12px">Subscribe to that topic in ntfy
            to get node boot URLs and crash alerts on your phone.</p>
        </div></div>

      <div class="card"><div class="card-h"><h3>Housekeeping</h3>
        <span class="spacer" style="flex:1"></span><span class="hint">janitor</span></div>
        <div class="card-b">
          ${kv('Tmp', bytes(clean.tmp_bytes ?? 0))}
          ${kv('Store', bytes(clean.store_bytes ?? 0))}
          <div style="display:flex;gap:8px;margin-top:12px;flex-wrap:wrap">
            <button class="btn sm" id="setClean">Clean now</button>
            <a class="btn sm ghost" href="/status" target="_blank" rel="noopener">Status page</a>
          </div>
        </div></div>
    </div>

    <div class="card"><div class="card-h"><h3>Two-factor authentication</h3>
      <span class="spacer" style="flex:1"></span>
      <span class="pill ${two.enabled ? 'ok' : ''}">${two.enabled ? 'enabled' : 'off'}</span></div>
      <div class="card-b">
        <p class="sub" style="margin:0 0 12px">TOTP, 30 second window, any authenticator app.
          ${two.enabled ? 'Sign-in already asks for the six-digit code.'
                        : 'The password alone is enough right now.'}</p>
        <div id="twoBox">
          ${two.enabled
            ? '<div style="display:flex;gap:8px;flex-wrap:wrap"><input id="twoCode" placeholder="123456" inputmode="numeric" style="max-width:140px;font-family:var(--mono)"><button class="btn sm danger" id="twoOff">Disable</button></div>'
            : '<button class="btn sm primary" id="twoStart">Set up</button>'}
        </div>
      </div></div>

    <div class="card"><div class="card-h"><h3>Outgoing webhooks</h3>
      <span class="spacer" style="flex:1"></span>
      <span class="hint">${hs.length} hook${hs.length === 1 ? '' : 's'}</span></div>
      <div class="card-b">
        ${hs.length ? `<table><thead><tr><th>kind</th><th>url</th><th>events</th><th></th></tr></thead><tbody>
          ${hs.map((h) => `<tr><td><span class="chip">${esc(h.kind)}</span></td>
            <td class="mono" style="max-width:280px;overflow:hidden;text-overflow:ellipsis">${esc(h.url)}</td>
            <td>${(h.events || []).length ? esc((h.events || []).join(', ')) : '<span class="hint">all</span>'}</td>
            <td><button class="btn xs ghost" data-whdel="${esc(h.id)}">remove</button></td></tr>`).join('')}
          </tbody></table>` : '<div class="empty">No hooks yet.</div>'}
        <div class="hr"></div>
        <div class="grid g2">
          <div class="field"><label>Kind</label>
            <select id="whKind">
              <option value="generic">generic — raw JSON post</option>
              <option value="discord">discord — webhook url, content field</option>
              <option value="telegram">telegram — token + chat id</option>
            </select></div>
          <div class="field"><label>URL</label>
            <input id="whUrl" placeholder="https://…" autocomplete="off"></div>
        </div>
        <div class="field"><label>Events (comma separated, empty = all)</label>
          <input id="whEvents" placeholder="project.created, edge.publish, deploy.rollback" autocomplete="off"></div>
        <div style="display:flex;gap:8px;margin-top:4px;flex-wrap:wrap">
          <button class="btn sm primary" id="whAdd">Add hook</button>
          <button class="btn sm ghost" id="whTest">Send test</button>
          <span class="hint" id="whMsg"></span>
        </div>
      </div></div>

    <div class="card"><div class="card-h"><h3>Maintenance &amp; announcement</h3></div>
      <div class="card-b">
        ${kv('Public status', `${esc(st2.overall || '—')} · ${(st2.components || []).length} components`)}
        <div class="field" style="margin-top:12px"><label>Announcement shown on /status</label>
          <input id="setAnn" value="${esc(ann)}" placeholder="empty = nothing shown" autocomplete="off"></div>
        <label style="display:flex;gap:9px;align-items:center;font-size:12.5px;color:var(--text-2);margin-top:12px">
          <input type="checkbox" id="setMaint" ${maint ? 'checked' : ''} style="width:auto">
          maintenance mode — closes the panel to everyone but you, projects keep running
        </label>
        <div style="display:flex;gap:8px;margin-top:12px;flex-wrap:wrap">
          <button class="btn sm primary" id="setSave">Save</button>
          <span class="hint" id="setMsg"></span>
        </div>
      </div></div>

    <div class="card"><div class="card-h"><h3>Signed-in devices</h3>
      <span class="spacer" style="flex:1"></span>
      <span class="hint">${(sess.sessions || []).length} active · ${secs(sess.ttl_s || 43200)} ttl</span></div>
      <div class="card-b">
        ${(sess.sessions || []).length ? `<table><thead><tr><th>device</th><th>ip</th><th>last seen</th><th>expires</th><th></th></tr></thead><tbody>
          ${(sess.sessions || []).map((x) => `<tr>
            <td class="mono" style="font-size:11.5px">${esc(x.id)}${x.current ? ' <span class="pill ok">this device</span>' : ''}
              <div class="hint" style="max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(x.ua || 'unknown browser')}</div></td>
            <td class="mono">${esc(x.ip || '—')}</td>
            <td>${x.last ? ago(x.last) : '—'}</td>
            <td>${secs(x.expires_in || 0)}</td>
            <td style="text-align:right">${x.current ? '' : `<button class="btn xs danger" data-revoke="${esc(x.id)}">revoke</button>`}</td>
          </tr>`).join('')}
        </tbody></table>` : '<div class="empty">No sessions.</div>'}
        <div style="display:flex;gap:8px;margin-top:12px;flex-wrap:wrap">
          <button class="btn sm danger" id="revokeOthers">Sign out all other devices</button>
          <span class="hint">revoking drops the cookie immediately, no restart</span>
        </div>
      </div></div>

    <div class="card"><div class="card-h"><h3>Session</h3></div><div class="card-b">
      <p class="sub" style="margin:0">Signing out drops the cookie on this device only.</p>
      <button class="btn danger sm" id="setOut" style="margin-top:10px">Sign out</button>
    </div></div>

    <div class="card"><div class="card-h"><h3>Raw settings</h3></div><div class="card-b">
      <pre>${esc(JSON.stringify(redactSettings(S.settings), null, 2))}</pre>
    </div></div>`;

  const msg = (id, text, kind) => {
    const el = $('#' + id);
    if (el) { el.textContent = text; el.className = 'hint ' + (kind || ''); }
  };

  $('#setClean').onclick = async () => {
    try { const r = await api('/janitor', { method: 'POST', body: {} }); toast(`cleaned ${r.files} files · ${bytes(r.bytes)}`, 'ok'); render(); }
    catch (e) { toast(e.message, 'err'); }
  };
  $('#setOut').onclick = () => logout();

  host.querySelectorAll('[data-revoke]').forEach((b) => b.onclick = async () => {
    try {
      const r = await api('/sessions/revoke', { method: 'POST', body: { id: b.dataset.revoke } });
      toast(`revoked ${r.revoked || 0}`, 'ok'); render();
    } catch (e) { toast(e.message, 'err'); }
  });
  const ro = $('#revokeOthers');
  if (ro) ro.onclick = async () => {
    if (!window.confirm('Sign out every device except this one?')) return;
    try {
      const r = await api('/sessions/revoke', { method: 'POST', body: { others: true } });
      toast(`revoked ${r.revoked || 0}`, 'ok'); render();
    } catch (e) { toast(e.message, 'err'); }
  };

  const saveSet = async (patch) => api('/settings', { method: 'POST', body: patch });

  $('#setSave').onclick = async () => {
    msg('setMsg', 'saving…');
    try {
      await saveSet({ announcement: $('#setAnn').value, maintenance: $('#setMaint').checked });
      msg('setMsg', 'saved', 'ok');
      toast('settings saved', 'ok');
    } catch (e) { msg('setMsg', e.message, 'bad'); }
  };

  // --- 2FA
  const twoStart = $('#twoStart');
  if (twoStart) {
    twoStart.onclick = async () => {
      try {
        const r = await api('/2fa/setup', { method: 'POST', body: {} });
        $('#twoBox').innerHTML = `
          <div class="banner" style="margin-bottom:12px">Scan this in your authenticator, then
            enter the code it shows.</div>
          <div class="mono" style="font-size:12px;word-break:break-all;padding:10px;border:1px solid var(--line);
            border-radius:10px;background:var(--surface-3);margin-bottom:10px">${esc(r.uri)}</div>
          <div class="mono" style="font-size:13px;letter-spacing:.12em;margin-bottom:10px">${esc(r.secret)}</div>
          <div style="display:flex;gap:8px;flex-wrap:wrap">
            <input id="twoCode" placeholder="123456" inputmode="numeric" style="max-width:140px;font-family:var(--mono)">
            <button class="btn sm primary" id="twoOn">Verify &amp; enable</button>
          </div>`;
        $('#twoOn').onclick = async () => {
          try {
            await api('/2fa/enable', { method: 'POST', body: { secret: r.secret, code: $('#twoCode').value } });
            toast('2FA on', 'ok'); render();
          } catch (e) { toast(e.message, 'err'); }
        };
      } catch (e) { toast(e.message, 'err'); }
    };
  }
  const twoOff = $('#twoOff');
  if (twoOff) {
    twoOff.onclick = async () => {
      try {
        await api('/2fa/disable', { method: 'POST', body: { code: $('#twoCode').value } });
        toast('2FA off', 'ok'); render();
      } catch (e) { toast(e.message, 'err'); }
    };
  }

  // --- webhooks
  $('#whAdd').onclick = async () => {
    const kind = $('#whKind').value;
    const url = $('#whUrl').value.trim();
    const events = $('#whEvents').value.split(',').map((x) => x.trim()).filter(Boolean);
    msg('whMsg', 'adding…');
    try {
      await api('/webhooks', { method: 'POST', body: { kind, url, events } });
      msg('whMsg', 'added', 'ok'); toast('hook added', 'ok'); render();
    } catch (e) { msg('whMsg', e.message, 'bad'); }
  };
  $('#whTest').onclick = async () => {
    try { await api('/webhooks/test', { method: 'POST', body: {} }); msg('whMsg', 'test fired', 'ok'); }
    catch (e) { msg('whMsg', e.message, 'bad'); }
  };
  $$('[data-whdel]').forEach((b) => b.onclick = async () => {
    try { await api('/webhooks/' + b.dataset.whdel, { method: 'DELETE' }); toast('removed', 'ok'); render(); }
    catch (e) { toast(e.message, 'err'); }
  });
}

const redactSettings = (s) => {
  const out = { ...s };
  if (out.totp_secret) out.totp_secret = 'stored';
  if (Array.isArray(out.webhooks)) {
    out.webhooks = out.webhooks.map((h) => ({ ...h, token: h.token ? 'stored' : '' }));
  }
  return out;
};

/* ------------------------------------------------------------------- audit */

async function viewAudit(host) {
  const [a, sys] = await Promise.all([api('/audit'), api('/system').catch(() => ({}))]);
  const rows = a.rows || [];
  const kindCls = (action) => action.startsWith('login') ? 'GET'
    : action.startsWith('edge') || action.startsWith('deploy') ? 'POST'
    : action.startsWith('webhook') ? 'PUT' : '';
  host.innerHTML = `
    <div class="grid g4">
      ${statCard('Entries', String(rows.length), '', `ring holds ${a.cap || 600} · newest first`, null)}
      ${statCard('Logins', String(rows.filter((r) => r.action === 'login').length), '', 'in this ring', null)}
      ${statCard('Publishes', String(rows.filter((r) => r.action === 'edge.publish').length), '', 'edge uploads', null)}
      ${statCard('Failed auth', String(rows.filter((r) => r.action.includes('failed')).length), '', 'password or 2FA', null)}
    </div>

    <div class="card">
      <div class="card-h"><h3>Audit trail</h3>
        <span class="spacer" style="flex:1"></span>
        <span class="hint">who did what, when</span></div>
      <div class="card-b" style="padding:0">
        <table><thead><tr><th>time</th><th>action</th><th>detail</th><th>actor</th></tr></thead>
        <tbody>
          ${rows.map((r) => `<tr>
            <td class="mono" style="white-space:nowrap">${clock(r.t)}</td>
            <td><span class="mtag ${kindCls(r.action)}">${esc(r.action)}</span></td>
            <td class="mono" style="max-width:420px;overflow:hidden;text-overflow:ellipsis">${esc(r.detail || '—')}</td>
            <td>${esc(r.who || 'admin')}</td></tr>`).join('')
            || '<tr><td colspan="4" class="empty">Nothing recorded yet. Every sign-in, publish, deploy and cleanup lands here.</td></tr>'}
        </tbody></table>
      </div>
    </div>`;
}

/* --------------------------------------------------------------- templates */

async function templatesModal() {
  const { templates } = await api('/templates');
  const m = modal('Templates', `
    <p class="sub" style="margin:0 0 4px">One click scaffolds a project with working starter
      files. Everything is editable afterwards.</p>
    <div style="display:flex;flex-direction:column;gap:8px;max-height:44vh;overflow-y:auto">
      ${templates.map((t) => `
        <label style="display:flex;gap:11px;align-items:flex-start;padding:11px 12px;border:1px solid var(--line);
          border-radius:10px;cursor:pointer;background:var(--surface-2)">
          <input type="radio" name="tpl" value="${esc(t.name)}" style="width:auto;margin-top:3px"
            ${t.name === 'python-web' ? 'checked' : ''}>
          <span style="flex:1">
            <b style="font-size:12.5px;display:block">${esc(t.label)}</b>
            <span class="hint">${esc(t.note)}</span>
          </span>
          <span class="chip">${esc(t.runtime)}</span>
        </label>`).join('')}
    </div>
    <div class="field" style="margin-top:12px"><label>Project id</label>
      <input id="tplId" placeholder="my-app" autocomplete="off"></div>`,
    `<button class="btn" data-close="1">Cancel</button>
     <button class="btn primary" id="tplGo">Create</button>`);
  m.root.querySelector('#tplGo').onclick = async () => {
    const sel = m.root.querySelector('input[name="tpl"]:checked');
    const id = m.root.querySelector('#tplId').value.trim().toLowerCase();
    if (!sel || !id) return toast('pick a template and an id', 'err');
    try {
      const r = await api('/templates/create', { method: 'POST', body: { template: sel.value, id } });
      m.close();
      toast(`created ${id} · ${r.files} files`, 'ok');
      go('projects');
    } catch (e) { toast(e.message, 'err'); }
  };
}

/* ------------------------------------------------------------------ palette */

const PALETTE_ACTIONS = () => [
  { id: 'go:dashboard', label: 'Dashboard', key: 'view', run: () => go('dashboard') },
  { id: 'go:projects', label: 'Projects', key: 'view', run: () => go('projects') },
  { id: 'go:panel', label: 'Panel stats', key: 'view', run: () => go('panel') },
  { id: 'go:node', label: 'Kaggle node', key: 'view', run: () => go('node') },
  { id: 'go:terminal', label: 'Terminal', key: 'view', run: () => go('terminal') },
  { id: 'go:files', label: 'Files', key: 'view', run: () => go('files') },
  { id: 'go:audit', label: 'Audit log', key: 'view', run: () => go('audit') },
  { id: 'go:monitor', label: 'Monitoring', key: 'view', run: () => go('monitor') },
  { id: 'go:settings', label: 'Settings', key: 'view', run: () => go('settings') },
  { id: 'go:docs', label: 'Manual', key: 'view', run: () => go('docs') },
  { id: 'act:new', label: 'New project', key: 'action', run: () => newProjectModal() },
  { id: 'act:tpl', label: 'Create from template', key: 'action', run: () => templatesModal() },
  { id: 'act:clean', label: 'Run the janitor now', key: 'action', run: async () => {
      try { const r = await api('/janitor', { method: 'POST', body: {} }); toast(`cleaned · ${bytes(r.bytes)}`, 'ok'); }
      catch (e) { toast(e.message, 'err'); } } },
  { id: 'act:publish', label: 'Publish edge worker', key: 'action', run: async () => {
      try { const r = await api('/cloudflare/publish', { method: 'POST', body: {} }); toast('edge published · ' + (r.url || ''), 'ok'); }
      catch (e) { toast(e.message, 'err'); } } },
  { id: 'act:theme', label: 'Toggle light / dark', key: 'action', run: () => toggleTheme() },
  { id: 'act:status', label: 'Open the public status page', key: 'link', run: () => window.open('/status', '_blank') },
  { id: 'act:out', label: 'Sign out', key: 'action', run: () => logout() },
];

let PAL = { items: [], idx: 0, open: false };

function paletteItems() {
  const projects = (S.projects || []).filter((p) => p.managed || p.id === 'demo')
    .map((p) => ({ id: 'p:' + p.id, label: p.name || p.id, key: 'project',
                   run: () => openProject(p.id) }));
  return [...PALETTE_ACTIONS(), ...projects];
}

function paletteRender(q) {
  const all = paletteItems();
  const needle = q.trim().toLowerCase();
  PAL.items = needle
    ? all.filter((x) => (x.label + ' ' + x.key + ' ' + x.id).toLowerCase().includes(needle))
    : all;
  PAL.idx = Math.min(PAL.idx, Math.max(0, PAL.items.length - 1));
  const box = $('#palList');
  if (!box) return;
  box.innerHTML = PAL.items.map((it, i) => `
    <div class="pal-item ${i === PAL.idx ? 'sel' : ''}" data-i="${i}">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
        <path d="M5 12h14M13 6l6 6-6 6"/></svg>
      <span>${esc(it.label)}</span><span class="pk">${esc(it.key)}</span>
    </div>`).join('') || '<div class="empty">No match.</div>';
  $$('#palList .pal-item').forEach((el) => {
    el.onclick = () => runPalette(Number(el.dataset.i));
    el.onmouseenter = () => { PAL.idx = Number(el.dataset.i); };
  });
}

function runPalette(i) {
  const it = PAL.items[i];
  paletteClose();
  if (it) try { it.run(); } catch (e) { toast(e.message, 'err'); }
}

function paletteOpen() {
  PAL.open = true;
  PAL.idx = 0;
  $('#palette').classList.remove('hidden');
  const inp = $('#palInput');
  inp.value = '';
  paletteRender('');
  setTimeout(() => inp.focus(), 30);
}

function paletteClose() {
  PAL.open = false;
  $('#palette').classList.add('hidden');
}

/* -------------------------------------------------------------------- theme */

function applyTheme(mode) {
  document.documentElement.setAttribute('data-theme', mode);
  try { localStorage.setItem('nx-theme', mode); } catch {}
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute('content', mode === 'light' ? '#f5f4f8' : '#08080c');
}

function toggleTheme() {
  const cur = document.documentElement.getAttribute('data-theme') === 'light' ? 'light' : 'dark';
  applyTheme(cur === 'light' ? 'dark' : 'light');
}

applyTheme((() => {
  try { return localStorage.getItem('nx-theme') || 'dark'; } catch { return 'dark'; }
})());

/* ------------------------------------------------------------------ about */

async function viewAbout(host) {
  const [a, sys, eps] = await Promise.all([
    api('/about'),
    loadSystem().catch(() => S.system || {}),
    api('/endpoints').catch(() => ({ count: 0, endpoints: [] })),
  ]);
  host.innerHTML = `
    <div class="grid g2">
      <div class="card"><div class="card-h"><h3>Panel</h3></div><div class="card-b">
        <div class="kv">
          <div class="k">name</div><div class="v">${esc(a.panel.name)}</div>
          <div class="k">version</div><div class="v">${esc(a.panel.version)}</div>
          <div class="k">commit</div><div class="v">${esc(a.panel.commit)}</div>
          <div class="k">uptime</div><div class="v">${secs(a.panel.uptime_s)}</div>
          <div class="k">endpoints</div><div class="v">${eps.count}</div>
          <div class="k">python</div><div class="v">${esc(sys.panel.python)}</div>
        </div>
      </div></div>
      <div class="card"><div class="card-h"><h3>Host</h3></div><div class="card-b">
        <div class="kv">
          <div class="k">platform</div><div class="v">${esc(sys.panel.platform)}</div>
          <div class="k">cpus</div><div class="v">${sys.panel.cpus}</div>
          <div class="k">memory</div><div class="v">${bytes(sys.memory.total)}</div>
          <div class="k">disk</div><div class="v">${bytes(sys.disk.total)}</div>
          <div class="k">pid</div><div class="v">${sys.panel.pid}</div>
        </div>
      </div></div>
    </div>
    <div class="card"><div class="card-h"><h3>Raw</h3></div><div class="card-b">
      <pre>${esc(JSON.stringify({ about: a, system: sys }, null, 2))}</pre>
    </div></div>`;
}


/* ------------------------------------------------------------------ manual */

function mdToHtml(src) {
  const lines = String(src || '').split('\n');
  const out = [];
  let i = 0;
  const inline = (t) => esc(t)
    .replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/\[([^\]]+)\]\(([^)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
  while (i < lines.length) {
    const line = lines[i];
    if (/^```/.test(line)) {
      const lang = line.slice(3).trim();
      const buf = [];
      i++;
      while (i < lines.length && !/^```/.test(lines[i])) buf.push(lines[i++]);
      i++;
      out.push(`<pre data-lang="${esc(lang)}"><code>${esc(buf.join('\n'))}</code></pre>`);
      continue;
    }
    if (/^\s*$/.test(line)) { i++; continue; }
    const h = line.match(/^(#{1,4})\s+(.*)$/);
    if (h) {
      const lvl = Math.min(4, h[1].length + 1);
      out.push(`<h${lvl}>${inline(h[2])}</h${lvl}>`);
      i++; continue;
    }
    if (/^\s*---+\s*$/.test(line)) { out.push('<hr>'); i++; continue; }
    if (/^\s*\|/.test(line) && i + 1 < lines.length && /^\s*\|[\s:|-]+\|?\s*$/.test(lines[i + 1])) {
      const head = line.split('|').slice(1, -1).map((c) => c.trim());
      i += 2;
      const rows = [];
      while (i < lines.length && /^\s*\|/.test(lines[i])) {
        rows.push(lines[i].split('|').slice(1, -1).map((c) => c.trim()));
        i++;
      }
      out.push(`<div class="md-table"><table><thead><tr>${head.map((c) => `<th>${inline(c)}</th>`).join('')}</tr></thead><tbody>${rows.map((r) => `<tr>${r.map((c) => `<td>${inline(c)}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`);
      continue;
    }
    if (/^\s*[-*]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) items.push(lines[i++].replace(/^\s*[-*]\s+/, ''));
      out.push(`<ul>${items.map((t) => `<li>${inline(t)}</li>`).join('')}</ul>`);
      continue;
    }
    if (/^\s*\d+\.\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) items.push(lines[i++].replace(/^\s*\d+\.\s+/, ''));
      out.push(`<ol>${items.map((t) => `<li>${inline(t)}</li>`).join('')}</ol>`);
      continue;
    }
    const buf = [line];
    i++;
    while (i < lines.length && !/^\s*$/.test(lines[i]) && !/^```/.test(lines[i])
           && !/^#{1,4}\s/.test(lines[i]) && !/^\s*\|/.test(lines[i])
           && !/^\s*[-*]\s+/.test(lines[i]) && !/^\s*\d+\.\s+/.test(lines[i])) {
      buf.push(lines[i++]);
    }
    out.push(`<p>${inline(buf.join(' '))}</p>`);
  }
  return out.join('\n');
}

async function copyText(text, what = 'copied') {
  try {
    if (navigator.clipboard && window.isSecureContext) await navigator.clipboard.writeText(text);
    else {
      const ta = document.createElement('textarea');
      ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
      document.body.appendChild(ta); ta.select(); document.execCommand('copy'); ta.remove();
    }
    toast(what, 'ok');
  } catch { toast('clipboard blocked — select and copy manually', 'err'); }
}

async function viewDocs(host) {
  const d = await api('/docs');
  const origin = location.origin;
  host.innerHTML = `
    <div class="card"><div class="card-h">
      <h3>Machine-readable manual</h3>
      <span class="hint">${bytes(d.bytes)} · panel v${esc(d.panel || '')}</span>
      <span class="spacer" style="flex:1"></span>
      <button class="btn sm" id="mdCopy">Copy markdown</button>
      <a class="btn sm ghost" href="/api/v1/docs/raw" download="runway-docs.md">Download</a>
    </div><div class="card-b">
      <p class="sub" style="margin:0">Every route, runtime, limit and failure mode on this
        deployment. It is the same text an agent reads — hand it over and a local model can
        drive the whole platform without guessing.</p>
      <div style="display:flex;gap:9px;margin-top:14px;flex-wrap:wrap">
        <input id="mdFilter" placeholder="filter the manual" style="max-width:260px">
        <span class="chip" id="mdCount">—</span>
      </div>
    </div></div>

    <div class="card"><div class="card-h"><h3>For a local agent</h3>
      <span class="hint">one key, no session</span></div><div class="card-b">
      <pre id="agentSnip" style="margin:0"># 1. mint a master key (once, from API &amp; keys, or here)
curl -s -H "Authorization: Bearer $RUNWAY_KEY" \\
  ${origin}/api/v1/docs/raw -o runway-docs.md

# 2. every call after that is the same header
curl -s -H "Authorization: Bearer $RUNWAY_KEY" \\
  ${origin}/api/v1/projects</pre>
      <button class="btn sm" id="mdSnipCopy" style="margin-top:12px">Copy snippet</button>
    </div></div>

    <div class="card"><div class="card-h"><h3>Manual</h3>
      <span class="spacer" style="flex:1"></span>
      <span class="hint">click any code block to copy</span></div>
      <div class="card-b md" id="mdBody">${mdToHtml(d.markdown)}</div>
    </div>`;

  host.querySelector('#mdCopy').onclick = () => copyText(d.markdown, 'manual copied');
  host.querySelector('#mdSnipCopy').onclick = () =>
    copyText(host.querySelector('#agentSnip').textContent, 'snippet copied');
  host.querySelectorAll('#mdBody pre').forEach((pre) => {
    pre.style.cursor = 'copy';
    pre.onclick = () => copyText(pre.textContent, 'code copied');
  });

  const body = host.querySelector('#mdBody');
  const filter = host.querySelector('#mdFilter');
  const count = host.querySelector('#mdCount');
  const blocks = [...body.children];
  const apply = () => {
    const q = filter.value.trim().toLowerCase();
    let shown = 0;
    blocks.forEach((el) => {
      const hit = !q || el.textContent.toLowerCase().includes(q);
      el.style.display = hit ? '' : 'none';
      if (hit) shown++;
    });
    count.textContent = q ? `${shown} of ${blocks.length} blocks` : `${blocks.length} blocks`;
  };
  filter.oninput = apply;
  apply();
}


/* ---------------------------------------------------------------- terminal */

const TERM = { session: 'ui', cwd: '/root', lines: [], history: [], idx: 0, busy: false };

function termPaint() {
  const box = $('#termBox');
  if (!box) return;
  box.innerHTML = TERM.lines.length
    ? TERM.lines.map((l) => `<div class="${l.k}">${esc(l.t)}</div>`).join('')
    : '<div class="meta">root@kaggle — every command here runs on the node.</div>';
  box.scrollTop = box.scrollHeight;
  const cwd = $('#termCwd');
  if (cwd) cwd.textContent = TERM.cwd;
}

async function termSubmit(cmd) {
  if (!cmd.trim() || TERM.busy) return;
  TERM.busy = true;
  TERM.lines.push({ k: 'cmd', t: `${TERM.cwd} $ ${cmd}` });
  TERM.history.push(cmd);
  TERM.idx = TERM.history.length;
  termPaint();
  const inp = $('#termIn');
  if (inp) { inp.value = ''; inp.disabled = true; }
  try {
    const r = await api('/term', { method: 'POST',
      body: { cmd, session: TERM.session, timeout: 300 } });
    if (r.out) TERM.lines.push({ k: r.code === 0 ? 'out' : 'err', t: r.out });
    TERM.lines.push({ k: 'meta', t: `[exit ${r.code} · ${r.ms} ms]` });
    TERM.cwd = r.cwd || TERM.cwd;
  } catch (e) {
    TERM.lines.push({ k: 'err', t: 'error: ' + e.message });
  }
  TERM.lines = TERM.lines.slice(-600);
  TERM.busy = false;
  if (inp) inp.disabled = false;
  termPaint();
  if (inp) inp.focus();
}

async function viewTerminal(host) {
  host.innerHTML = `
    <div class="card"><div class="card-h">
      <h3>Kaggle terminal</h3>
      <span class="chip mono" id="termCwd">${esc(TERM.cwd)}</span>
      <span class="spacer" style="flex:1"></span>
      <button class="btn sm ghost" id="termClear">Clear</button>
      <button class="btn sm" id="termReset">Reset cwd</button>
    </div><div class="card-b">
      <div class="term" id="termBox"></div>
      <div class="term-line"><span>$</span>
        <input id="termIn" class="mono" placeholder="ls -la /root"
          autocomplete="off" spellcheck="false">
        <button class="btn sm primary" id="termGo">Run</button>
      </div>
      <p class="sub" style="margin-top:10px">Runs as root on the node. The working directory
        survives between commands, so <code>cd</code> sticks. Up and down arrows walk the
        history. Output is capped at 200 KB per command.</p>
    </div></div>`;

  termPaint();
  const inp = host.querySelector('#termIn');
  const run = () => termSubmit(inp.value);
  host.querySelector('#termGo').onclick = run;
  inp.onkeydown = (e) => {
    if (e.key === 'Enter') { e.preventDefault(); run(); }
    else if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (TERM.idx > 0) TERM.idx--;
      inp.value = TERM.history[TERM.idx] || '';
    } else if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (TERM.idx < TERM.history.length - 1) { TERM.idx++; inp.value = TERM.history[TERM.idx] || ''; }
      else { TERM.idx = TERM.history.length; inp.value = ''; }
    }
  };
  host.querySelector('#termClear').onclick = () => { TERM.lines = []; termPaint(); };
  host.querySelector('#termReset').onclick = async () => {
    try {
      await api('/term/reset', { method: 'POST', body: { session: TERM.session } });
      TERM.cwd = '/root';
      TERM.lines.push({ k: 'meta', t: '— cwd reset —' });
      termPaint();
    } catch (e) { toast(e.message, 'err'); }
  };
  setTimeout(() => inp.focus(), 60);
}

/* ---------------------------------------------------------------- transfer */

async function toB64(blob) {
  const buf = new Uint8Array(await blob.arrayBuffer());
  let bin = '';
  for (let i = 0; i < buf.length; i += 0x8000) {
    bin += String.fromCharCode.apply(null, buf.subarray(i, i + 0x8000));
  }
  return btoa(bin);
}

async function uploadBlob(pid, path, file, kind) {
  const small = kind === 'zip' ? 40 * 1024 * 1024 : 12 * 1024 * 1024;
  if (file.size <= small) {
    const body = { path, content: await toB64(file) };
    const route = kind === 'zip' ? '/files/zip' : '/files';
    return api(`/projects/${encodeURIComponent(pid)}${route}`, { method: 'POST', body });
  }
  const init = await api(`/projects/${encodeURIComponent(pid)}/upload/init`, {
    method: 'POST', body: { path, kind, size: file.size },
  });
  const chunk = init.chunk_size || 8 * 1024 * 1024;
  const total = Math.ceil(file.size / chunk);
  for (let i = 0; i < total; i++) {
    const part = file.slice(i * chunk, (i + 1) * chunk);
    await api(`/projects/${encodeURIComponent(pid)}/upload/put/${init.upload_id}`, {
      method: 'POST', body: { index: i, content: await toB64(part) },
    });
    if (total > 8 && (i + 1) % 5 === 0) toast(`${i + 1} of ${total} chunks`, '');
  }
  return api(`/projects/${encodeURIComponent(pid)}/upload/finish/${init.upload_id}`, {
    method: 'POST', body: {},
  });
}

/* ------------------------------------------------------------------- boot */

async function logout() {
  try { await api('/auth/logout', { method: 'POST', body: {} }); } catch {}
  localStorage.removeItem('nx_token');
  showGate();
}

async function deviceLogin() {
  // The cookie is good for a month, but a cleared cookie jar or a new browser
  // tab should not mean the password again. A device token minted at login
  // buys a fresh session silently.
  const saved = localStorage.getItem('nx_device');
  if (!saved) return false;
  try {
    const res = await fetch('/api/v1/auth/device', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      credentials: 'same-origin',
      body: JSON.stringify({ token: saved }),
    });
    if (!res.ok) {
      if (res.status === 401) localStorage.removeItem('nx_device');
      return false;
    }
    try {
      const detail = await res.clone().json();
      if (detail && detail.session) localStorage.setItem('nx_token', detail.session);
    } catch {}
    return true;
  } catch { return false; }
}

let bootRetried = false;

async function boot() {
  try {
    const auth = await api('/auth/status').catch(() => null);
    if (auth && !auth.authed && !(await deviceLogin())) {
      showGate();
      return;
    }
    const st = await api('/state');
    showApp();
    S.projects = st.projects || [];
    const [about, sys] = await Promise.all([
      api('/about').catch(() => null),
      loadSystem().catch(() => null),
    ]);
    if (about) {
      S.about = about;
      $('#sideVersion').textContent = 'v' + about.panel.version;
    }
    if (sys) updateChrome(sys);
    const hash = (location.hash || '').replace('#', '');
    go(VIEWS[hash] ? hash : 'dashboard');
    setInterval(async () => {
      try { const s = await loadSystem(); updateChrome(s); } catch {}
    }, 30000);
  } catch {
    if (!bootRetried) {
      bootRetried = true;
      if (await deviceLogin()) {
        try {
          const st = await api('/state');
          showApp();
          S.projects = st.projects || [];
          await boot();
          return;
        } catch {}
      }
    }
    showGate();
  }
}

function updateChrome(sys) {
  const node = sys.node || {};
  $('#sideLive').className = 'live ' + (node.online ? '' : 'off');
  $('#sideNode').textContent = node.online ? 'node live' : 'node offline';
  $('#sideNodeAge').textContent = node.online ? 'seen ' + secs(node.age_s || 0) + ' ago' : 'no tunnel';
  const p = $('#pillPanel'), n = $('#pillNode');
  p.className = 'pill ok';
  p.textContent = 'panel v' + (S.about?.panel?.version || '');
  n.className = 'pill ' + (node.online ? 'ok' : 'bad');
  n.textContent = node.online ? 'node live' : 'node offline';
  const r = $('#pillReady');
  if (r) {
    const checks = (S.ready && S.ready.checks) || {};
    const bad = Object.keys(checks).filter((k) => !checks[k]);
    r.className = 'pill ' + (bad.length ? 'bad' : 'ok');
    r.textContent = bad.length ? 'degraded: ' + bad.join(' ') : 'ready';
    r.title = S.ready ? JSON.stringify(checks) : 'readiness unknown';
  }
}

$('#gateForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  const btn = $('#gateBtn');
  btn.disabled = true;
  $('#gateMsg').textContent = '';
  try {
    const payload = { password: $('#pw').value };
    const cf = $('#code');
    if (cf && cf.value.trim()) payload.code = cf.value.trim();
    const res = await fetch('/api/v1/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      credentials: 'same-origin',
      body: JSON.stringify(payload),
    });
    if (!res.ok) {
      let detail = null;
      try { detail = await res.json(); } catch {}
      if (detail && detail.totp) {
        $('#codeField').classList.remove('hidden');
        $('#code').focus();
        throw new Error('enter the six-digit code');
      }
      throw new Error((detail && detail.error) || 'wrong password');
    }
    $('#pw').value = '';
    const cf2 = $('#code');
    if (cf2) cf2.value = '';
    try {
      const detail = await res.clone().json();
      if (detail && detail.device) localStorage.setItem('nx_device', detail.device);
      if (detail && detail.session) localStorage.setItem('nx_token', detail.session);
    } catch {}
    await boot();
  } catch (err) {
    $('#gateMsg').textContent = err.message;
  } finally { btn.disabled = false; }
});

$('#btnLogout').onclick = () => logout();
$('#btnRefresh').onclick = () => render();
$('#sideRefresh').onclick = () => render();
$$('.nav').forEach((b) => b.onclick = () => go(b.dataset.view));
window.addEventListener('hashchange', () => {
  const v = (location.hash || '').replace('#', '');
  if (VIEWS[v] && v !== S.view) go(v);
});

$('#btnPalette').onclick = () => paletteOpen();
$('#btnTheme').onclick = () => toggleTheme();
$$('#bottomnav button').forEach((b) => b.onclick = () => go(b.dataset.view));
$('#palette').addEventListener('mousedown', (e) => {
  if (e.target.id === 'palette') paletteClose();
});
$('#palInput').addEventListener('input', (e) => { PAL.idx = 0; paletteRender(e.target.value); });
document.addEventListener('keydown', (e) => {
  const mod = e.metaKey || e.ctrlKey;
  if (mod && e.key.toLowerCase() === 'k') { e.preventDefault(); PAL.open ? paletteClose() : paletteOpen(); return; }
  if (!PAL.open) return;
  if (e.key === 'Escape') { e.preventDefault(); paletteClose(); }
  if (e.key === 'ArrowDown') { e.preventDefault(); PAL.idx = Math.min(PAL.items.length - 1, PAL.idx + 1); paletteRender($('#palInput').value); }
  if (e.key === 'ArrowUp') { e.preventDefault(); PAL.idx = Math.max(0, PAL.idx - 1); paletteRender($('#palInput').value); }
  if (e.key === 'Enter') { e.preventDefault(); runPalette(PAL.idx); }
});

/* ---------------------------------------------------------------- AI models */

async function viewAI(host) {
  const [p, m, st] = await Promise.all([
    api('/ai/providers'),
    api('/ai/models'),
    api('/ai/stats').catch(() => ({})),
  ]);
  const provs = p.providers || [];
  const models = m.models || [];
  const ready = provs.filter((r) => r.ready);
  const keyed = provs.filter((r) => r.needs_key && !r.key_set);
  const usage = st.usage_today || {};
  const tokens = Object.values(usage).reduce((a, r) => a + (r.tokens || 0), 0);
  const reqs = Object.values(usage).reduce((a, r) => a + (r.requests || 0), 0);
  const first = models.find((r) => r.ready) || models[0];

  host.innerHTML = `
    <div class="grid g4">
      ${statCard('Providers', String(provs.length), '', `${ready.length} answering now`, null)}
      ${statCard('Models', String(models.length), '', 'catalogue, keyed + keyless', null)}
      ${statCard('Waiting on keys', String(keyed.length), '', 'add an env var to unlock', null)}
      ${statCard('Today', String(reqs), 'req', `${tokens.toLocaleString()} tokens`, null)}
    </div>

    <div class="card">
      <div class="card-h"><h3>Lanes</h3><span class="spacer" style="flex:1"></span>
        <button class="btn sm ghost" id="aiProxyAllOn" title="lease a proxy for every model on ready lanes">Proxy all on</button>
        <button class="btn sm ghost" id="aiProxyAllOff" title="direct for every model on every lane">Proxy all off</button>
        <button class="btn sm" id="aiSync">Sync models</button>
        <button class="btn sm" id="aiDiscover">Discover</button>
        <button class="btn sm" id="aiScan">Scan local</button>
      </div>
      <div class="card-b" style="padding:0;max-height:420px;overflow:auto">
        <table><thead><tr><th>provider</th><th>limit</th><th>key</th><th>models</th><th>today</th><th></th></tr></thead><tbody>
        ${provs.map((r) => `<tr>
          <td><span class="mtag ${r.ready ? 'GET' : ''}">${esc(r.id)}</span></td>
          <td class="mono">${esc(r.limit)}</td>
          <td class="mono">${r.needs_key ? (r.key_set ? 'set' : `<span style="color:var(--warn)">${esc(r.key_env)}</span>`) : 'none'}</td>
          <td class="mono">${r.models}</td>
          <td class="mono">${r.usage.requests || 0} / ${(r.usage.tokens || 0).toLocaleString()}</td>
          <td>${r.home ? `<a class="btn sm ghost" href="${esc(r.home)}" target="_blank" rel="noopener">keys</a>` : ''}</td>
        </tr>`).join('') || '<tr><td colspan="6" class="empty">No lanes yet — run Sync models.</td></tr>'}
        </tbody></table>
      </div>
    </div>

    <div class="grid g2">
      <div class="card">
        <div class="card-h"><h3>Route a task</h3></div>
        <div class="card-b">
          <div style="display:flex;gap:8px;flex-wrap:wrap">
            <select id="aiTask" style="flex:1;min-width:150px">
              ${['chat', 'code', 'reason', 'fast', 'long', 'vision'].map((t) => `<option>${t}</option>`).join('')}
            </select>
            <button class="btn" id="aiRoute">Pick lane</button>
          </div>
          <pre id="aiRouteOut" class="mono" style="margin-top:12px;white-space:pre-wrap;max-height:240px;overflow:auto"></pre>
        </div>
      </div>

      <div class="card">
        <div class="card-h"><h3>Catalogue</h3><span class="spacer" style="flex:1"></span>
          <input id="aiFilter" placeholder="filter model id" style="max-width:200px"></div>
        <div class="card-b" style="padding:0;max-height:320px;overflow:auto">
          <table><thead><tr><th>model id</th><th>provider</th><th>proxy</th><th>ready</th></tr></thead>
          <tbody id="aiRows">
          ${models.slice(0, 500).map((r) => `<tr data-id="${esc(r.id)}" data-p="${esc(r.provider)}" data-m="${esc(r.model)}" data-mode="${esc(r.proxy || 'auto')}">
            <td class="mono" style="max-width:340px;overflow:hidden;text-overflow:ellipsis">${esc(r.id)}</td>
            <td>${esc(r.provider)}</td>
            <td><button class="btn xs ${r.proxy === 'off' ? 'ghost' : r.proxy === 'on' ? 'primary' : ''}" data-proxy title="click to cycle auto → on → off">${esc(r.proxy || 'auto')}</button></td>
            <td>${r.ready ? '<span class="pill ok">yes</span>' : '<span class="pill">no</span>'}</td></tr>`).join('')}
          </tbody></table>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-h"><h3>Test a lane</h3><span class="spacer" style="flex:1"></span>
        <label class="hint" style="display:flex;gap:6px;align-items:center">
          <input type="checkbox" id="aiStream" checked> stream</label></div>
      <div class="card-b">
        <div style="display:flex;gap:8px;flex-wrap:wrap">
          <input id="aiModel" value="${esc(first ? first.id : 'pollinations:openai-fast')}" style="flex:1;min-width:260px">
          <input id="aiPrompt" value="say ok" style="flex:1;min-width:180px">
          <button class="btn primary" id="aiAsk">Send</button>
        </div>
        <pre id="aiOut" class="mono" style="margin-top:12px;white-space:pre-wrap;max-height:320px;overflow:auto"></pre>
      </div>
    </div>`;

  const filter = $('#aiFilter');
  if (filter) filter.oninput = () => {
    const q = filter.value.toLowerCase();
    $$('#aiRows tr').forEach((tr) => {
      tr.style.display = (tr.dataset.id || '').toLowerCase().includes(q) ? '' : 'none';
    });
  };
  const setMode = async (provider, model, mode) => {
    const r = await api('/ai/proxy', { method: 'POST', body: { provider, model, mode } });
    return r;
  };
  const cycle = (mode) => (mode === 'auto' ? 'on' : mode === 'on' ? 'off' : 'auto');

  $$('#aiRows [data-proxy]').forEach((b) => b.onclick = async (e) => {
    e.stopPropagation();
    const tr = b.closest('tr');
    const next = cycle(tr.dataset.mode || 'auto');
    b.disabled = true;
    try {
      await setMode(tr.dataset.p, tr.dataset.m, next);
      tr.dataset.mode = next;
      b.textContent = next;
      b.className = 'btn xs ' + (next === 'off' ? 'ghost' : next === 'on' ? 'primary' : '');
      toast(`${tr.dataset.m}: proxy ${next}`);
    } catch (err) { toast(err.message, 'bad'); }
    b.disabled = false;
  });

  const bulk = async (mode) => {
    const ready = provs.filter((r) => r.ready);
    let changed = 0;
    for (const p of ready) {
      try {
        const r = await api('/ai/proxy', { method: 'POST', body: { provider: p.id, mode } });
        changed += r.changed || 0;
      } catch {}
    }
    toast(`${mode}: ${changed} models`);
    await viewAI(host);
  };
  if ($('#aiProxyAllOn')) $('#aiProxyAllOn').onclick = (e) => { e.target.disabled = true; bulk('on'); };
  if ($('#aiProxyAllOff')) $('#aiProxyAllOff').onclick = (e) => { e.target.disabled = true; bulk('off'); };

  $('#aiRows').onclick = (e) => {
    const tr = e.target.closest('tr');
    if (tr && tr.dataset.id) $('#aiModel').value = tr.dataset.id;
  };
  $('#aiSync').onclick = async (e) => {
    e.target.disabled = true; e.target.textContent = 'syncing…';
    try { await api('/ai/sync', { method: 'POST', body: {} }); } catch (err) { toast(err.message, 'err'); }
    render();
  };
  $('#aiDiscover').onclick = async (e) => {
    e.target.disabled = true;
    try {
      const r = await api('/ai/discover', { method: 'POST', body: {} });
      toast(`added ${(r.added || []).length} · total ${r.total || 0}`, 'ok');
    } catch (err) { toast(err.message, 'err'); }
    render();
  };
  $('#aiScan').onclick = async (e) => {
    e.target.disabled = true;
    try {
      const r = await api('/ai/scan', { method: 'POST', body: {} });
      toast((r.found || []).length ? `found ${r.found.length} local server(s)` : 'no local OpenAI server found', 'ok');
    } catch (err) { toast(err.message, 'err'); }
    render();
  };
  $('#aiRoute').onclick = async () => {
    const out = $('#aiRouteOut');
    out.textContent = 'picking…';
    try {
      const r = await api('/ai/route?task=' + encodeURIComponent($('#aiTask').value));
      out.textContent = `picked: ${r.picked}\nconsidered: ${r.considered}\n\n`
        + (r.routes || []).map((x) => `${String(x.score).padStart(3)}  ${x.model}`).join('\n');
    } catch (err) { out.textContent = 'failed: ' + err.message; }
  };
  $('#aiAsk').onclick = async () => {
    const out = $('#aiOut');
    out.textContent = '';
    const model = $('#aiModel').value.trim();
    const prompt = $('#aiPrompt').value;
    const stream = $('#aiStream').checked;
    const body = { model, messages: [{ role: 'user', content: prompt }], max_tokens: 512 };
    try {
      if (!stream) {
        const r = await api('/ai/chat', { method: 'POST', body });
        const text = ((r.choices || [])[0] || {}).message || {};
        out.textContent = `[${r.provider} · ${r.model} · ${r.ms}ms · ${r.tokens} tok · via ${r.proxy}]\n\n${text.content || JSON.stringify(r, null, 2)}`;
        return;
      }
      const res = await fetch('/v1/chat/completions', {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...body, stream: true }),
      });
      if (!res.ok) {
        const err = await res.text();
        out.textContent = `HTTP ${res.status}: ${err.slice(0, 300)}`;
        return;
      }
      const reader = res.body.getReader();
      const dec = new TextDecoder();
      let buf = '';
      let text = '';
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        const lines = buf.split('\n');
        buf = lines.pop() || '';
        for (const line of lines) {
          const t = line.trim();
          if (!t.startsWith('data:')) continue;
          const payload = t.slice(5).trim();
          if (!payload || payload === '[DONE]') continue;
          try {
            const j = JSON.parse(payload);
            const delta = ((j.choices || [])[0] || {}).delta || {};
            if (delta.content) {
              text += delta.content;
              out.textContent = text;
              out.scrollTop = out.scrollHeight;
            }
          } catch { /* keep the stream alive on a partial line */ }
        }
      }
      out.textContent = text || '(stream ended with no content)';
    } catch (err) { out.textContent = 'failed: ' + err.message; }
  };
}

/* ----------------------------------------------------------------- proxies */

async function viewProxies(host) {
  const [st, live] = await Promise.all([
    api('/proxies').catch(() => ({})),
    api('/proxies/live?n=80').catch(() => ({ proxies: [] })),
  ]);
  const sum = st.summary || {};
  const lanes = st.lanes || {};
  const rows = live.proxies || [];
  const laneNames = Object.keys(lanes).length ? Object.keys(lanes) : ['pollinations', 'ovh', 'llm7'];

  host.innerHTML = `
    <div class="grid g4">
      ${statCard('In pool', (sum.total || 0).toLocaleString(), '', `filling to ${(sum.target || 0).toLocaleString()} · ceiling ${(sum.cap || 0).toLocaleString()}`, null)}
      ${statCard('Alive', (sum.alive || 0).toLocaleString(), '', `${sum.unchecked || 0} unchecked · ${sum.dead || 0} dead`, null)}
      ${statCard('p50', String(sum.p50_ms || 0), 'ms', `fastest ${sum.fastest_ms || 0} ms`, null)}
      ${statCard('Disk', String(sum.db_mb || 0), 'MB', `${st.sources || 0} sources · every ${Math.round((st.interval || 300) / 60)}m`, null)}
    </div>

    <div class="card">
      <div class="card-h"><h3>Pool</h3><span class="spacer" style="flex:1"></span>
        <button class="btn sm" id="pxFetch">Fetch + check</button>
        <button class="btn sm" id="pxCheck">Check slice</button>
        <button class="btn sm ghost" id="pxDrop">Drop dead</button>
        <button class="btn sm ghost" id="pxPurge" title="remove proxies dead for a day">Purge dead</button>
        <a class="btn sm ghost" href="/api/v1/proxies/export" target="_blank" rel="noopener">Export .txt</a>
      </div>
      <div class="card-b">
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
          <select id="pxLane" style="min-width:130px">${laneNames.map((l) => `<option>${esc(l)}</option>`).join('')}</select>
          <input id="pxLimit" type="number" value="400" min="20" max="4000" style="width:110px" title="lines per source">
          <input id="pxCheckN" type="number" value="400" min="20" max="5000" style="width:110px" title="proxies to check">
          <input id="pxTarget" type="number" value="${sum.target || 200000}" min="1000" max="20000000" style="width:130px" title="fill target">
          <input id="pxCap" type="number" value="${sum.cap || 5000000}" min="1000" max="20000000" style="width:130px" title="hard ceiling">
          <button class="btn sm" id="pxCapSave">Save limits</button>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:10px">
          <input id="pxLines" placeholder="paste host:port lines, one per line" style="flex:1;min-width:260px">
          <button class="btn" id="pxIngest">Ingest</button>
        </div>
        <div style="margin-top:12px">
          <div class="hint" style="display:flex;justify-content:space-between;margin-bottom:6px">
            <span>fill toward ${(sum.target || 0).toLocaleString()}</span>
            <span class="mono">${Math.min(100, Math.round(100 * (sum.total || 0) / Math.max(1, sum.target || 1)))}%</span>
          </div>
          <div class="bar ${(sum.alive || 0) > 0 ? 'ok' : 'warn'}" style="height:6px"><i style="width:${Math.min(100, 100 * (sum.total || 0) / Math.max(1, sum.target || 1))}%"></i></div>
          <div class="hint" style="margin-top:6px">${(sum.alive || 0).toLocaleString()} alive · ${(sum.unchecked || 0).toLocaleString()} waiting a first check · ceiling ${(sum.cap || 0).toLocaleString()}</div>
        </div>
        <div class="hint" style="margin-top:12px">External source (alive only, checked in the last 15 min) —
          point another tool at this with <span class="mono">?key=</span> or a Bearer key:
          <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:6px">
            <select id="pxSrcFmt" style="width:100px"><option value="txt">txt</option><option value="json">json</option></select>
            <span class="mono" id="pxSrcUrl" style="flex:1;min-width:240px;overflow:hidden;text-overflow:ellipsis">${location.origin}/api/v1/proxies/source?format=txt</span>
            <button class="btn xs ghost" id="pxCopy">copy url</button>
          </div>
          <div class="mono" style="margin-top:6px">curl -x "$(curl -s '${location.origin}/api/v1/proxies/source?key=YOUR_KEY' | head -1)" https://api64.ipify.org</div>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-h"><h3>Checker</h3><span class="spacer" style="flex:1"></span>
        <span class="hint" style="margin-right:8px">CONNECT + TLS + fetch · no lane involved</span>
        <button class="btn sm" id="pxListCheck">Check list</button>
        <button class="btn sm ghost" id="pxRecheck">Recheck alive</button>
      </div>
      <div class="card-b">
        <textarea id="pxList" rows="5" placeholder="paste proxies — host:port, host:port:user:pass, or full urls — one per line" style="width:100%;font-family:var(--mono);font-size:12px"></textarea>
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:10px">
          <span class="hint" id="pxListMsg">A proxy is alive when it carries a real HTTPS fetch. Model outages cannot mark it dead.</span>
          <span class="spacer" style="flex:1"></span>
          <button class="btn xs ghost" id="pxListAlive" disabled>Add alive to pool</button>
          <button class="btn xs ghost" id="pxListSave" disabled>Download alive</button>
        </div>
        <div id="pxListOut" style="margin-top:10px;max-height:300px;overflow:auto"></div>
      </div>
    </div>

    <div class="card">
      <div class="card-h"><h3>Sources</h3><span class="spacer" style="flex:1"></span>
        <span class="hint" id="pxSrcMsg">dead lists disable themselves after 3 failed fetches</span>
        <button class="btn sm ghost" id="pxSrcRefresh">Reload</button>
      </div>
      <div class="card-b" style="padding:0;max-height:260px;overflow:auto">
        <table><thead><tr><th>source</th><th>ok</th><th>fail</th><th>lines</th><th></th></tr></thead>
        <tbody id="pxSrcRows"><tr><td colspan="5" class="empty">loading…</td></tr></tbody></table>
      </div>
    </div>

    <div class="card">
      <div class="card-h"><h3>Lane health</h3><span class="spacer" style="flex:1"></span>
        <input id="pxFilter" placeholder="filter live" style="max-width:200px"></div>
      <div class="card-b" style="padding:0">
        <table><thead><tr><th>lane</th><th>ips</th><th>alive</th><th>p50</th><th>requests</th><th>tokens</th></tr></thead><tbody>
        ${Object.entries(lanes).map(([k, v]) => `<tr>
          <td class="mono">${esc(k)}</td><td class="mono">${v.ips}</td>
          <td class="mono">${v.alive}</td><td class="mono">${v.p50_ms} ms</td>
          <td class="mono">${v.requests}</td><td class="mono">${(v.tokens || 0).toLocaleString()}</td></tr>`).join('')
          || '<tr><td colspan="6" class="empty">No lane checked yet. Hit Fetch + check.</td></tr>'}
        </tbody></table>
      </div>
    </div>

    <div class="card">
      <div class="card-h"><h3>Live</h3><span class="spacer" style="flex:1"></span>
        <span class="hint">${rows.length} fastest, masked</span></div>
      <div class="card-b" style="padding:0;max-height:460px;overflow:auto">
        <table><thead><tr><th>proxy</th><th>ms</th><th>requests</th><th>checked</th></tr></thead><tbody id="pxRows">
        ${rows.map((r) => `<tr data-proxy="${esc(r.proxy)}"><td class="mono">${esc(r.proxy)}</td><td class="mono">${r.ms}</td>
          <td class="mono">${r.requests}</td><td class="mono">${r.checked ? clock(r.checked) : '—'}</td></tr>`).join('')
          || '<tr><td colspan="4" class="empty">Pool is empty. Hit Fetch + check to pull the public lists and keep only what answers a real request.</td></tr>'}
        </tbody></table>
      </div>
    </div>`;

  const filter = $('#pxFilter');
  if (filter) filter.oninput = () => {
    const q = filter.value.toLowerCase();
    $$('#pxRows tr').forEach((tr) => {
      tr.style.display = (tr.dataset.proxy || '').toLowerCase().includes(q) ? '' : 'none';
    });
  };

  const run = async (btn, path, body) => {
    const old = btn.textContent;
    btn.disabled = true; btn.textContent = 'working…';
    try {
      const r = await api(path, { method: 'POST', body: body || {} });
      if (path === '/proxies/fetch') toast(`fetched ${r.fetched} · added ${r.added} · checked ${(r.checked || {}).checked || 0} · alive ${(r.checked || {}).alive || 0}`);
      else if (path === '/proxies/validate') toast(`checked ${r.checked} · alive ${r.alive}`);
      else if (path === '/proxies/drop') toast(`dropped ${r.dropped}`);
      else if (path === '/proxies/config') toast(`target ${(r.target || 0).toLocaleString()} · ceiling ${(r.max_rows || 0).toLocaleString()}`);
    } catch (err) { toast(err.message, 'err'); }
    btn.disabled = false; btn.textContent = old;
    render();
  };
  $('#pxFetch').onclick = (e) => run(e.target, '/proxies/fetch', {
    lane: $('#pxLane').value, limit: Number($('#pxLimit').value) || 400,
    check: Number($('#pxCheckN').value) || 400,
  });
  $('#pxCheck').onclick = (e) => run(e.target, '/proxies/validate', {
    lane: $('#pxLane').value, size: Number($('#pxCheckN').value) || 400,
  });
  $('#pxDrop').onclick = (e) => run(e.target, '/proxies/drop', {});
  $('#pxCapSave').onclick = (e) => run(e.target, '/proxies/config', {
    max_rows: Number($('#pxCap').value) || 5000000,
    target_rows: Number($('#pxTarget').value) || 200000,
  });
  const loadSources = async () => {
    const body = $('#pxSrcRows');
    if (!body) return;
    try {
      const r = await api('/proxies/sources');
      const rows = r.sources || [];
      $('#pxSrcMsg').textContent = `${rows.length - (r.disabled || 0)} active · ${r.disabled || 0} disabled`;
      body.innerHTML = rows.map((s) => `<tr>
        <td class="mono" style="max-width:420px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(s.url)}">${esc(s.url)}</td>
        <td class="mono">${s.ok}</td><td class="mono">${s.fail}</td><td class="mono">${s.lines || 0}</td>
        <td><button class="btn xs ghost" data-src="${esc(s.url)}" data-on="${s.disabled ? '1' : '0'}">${s.disabled ? 'enable' : 'disable'}</button></td>
      </tr>`).join('') || '<tr><td colspan="5" class="empty">no sources</td></tr>';
      body.querySelectorAll('[data-src]').forEach((b) => b.onclick = async () => {
        b.disabled = true;
        try {
          await api('/proxies/sources', { method: 'POST', body: { url: b.dataset.src, enabled: b.dataset.on === '1' } });
          await loadSources();
        } catch (err) { toast(err.message, 'bad'); b.disabled = false; }
      });
    } catch (err) { body.innerHTML = `<tr><td colspan="5" class="empty">${esc(err.message)}</td></tr>`; }
  };
  loadSources();
  $('#pxSrcRefresh').onclick = loadSources;

  $('#pxPurge').onclick = async (e) => {
    const btn = e.target;
    btn.disabled = true; btn.textContent = 'purging…';
    try {
      const r = await api('/proxies/purge', { method: 'POST', body: { age: 86400, min_fails: 3 } });
      toast(`purged ${r.purged || 0} dead proxies`);
      await viewProxies(host);
    } catch (err) { toast(err.message, 'bad'); btn.disabled = false; btn.textContent = 'Purge dead'; }
  };

  let checkedRows = [];
  const out = $('#pxListOut');
  const paint = (r) => {
    const rows = r.rows || [];
    checkedRows = rows.filter((x) => x.ok).map((x) => x.url);
    const alive = checkedRows.length;
    $('#pxListMsg').textContent = `${r.checked} checked · ${alive} alive${r.budget_hit ? ' · stopped at budget' : ''}`;
    $('#pxListAlive').disabled = !alive;
    $('#pxListSave').disabled = !alive;
    out.innerHTML = rows.length
      ? `<table><thead><tr><th>proxy</th><th>ok</th><th>ms</th><th>stage</th></tr></thead><tbody>${rows.map((x) => `<tr>
          <td class="mono">${esc(x.url)}</td><td>${x.ok ? '<span class="tag ok">alive</span>' : '<span class="tag bad">dead</span>'}</td>
          <td class="mono">${x.ms || 0}</td><td class="hint">${esc(x.stage || '')}</td></tr>`).join('')}</tbody></table>`
      : '';
  };

  $('#pxListCheck').onclick = async (e) => {
    const btn = e.target;
    const lines = $('#pxList').value.split('\n').map((x) => x.trim()).filter(Boolean);
    if (!lines.length) return toast('paste a list first', 'bad');
    btn.disabled = true; btn.textContent = 'checking…';
    try {
      const r = await api('/proxies/check', { method: 'POST', body: {
        lines, workers: 64, timeout: 10, budget: 150,
      } });
      paint(r);
      toast(`${r.alive} alive of ${r.checked}`);
    } catch (err) { toast(err.message, 'bad'); }
    btn.disabled = false; btn.textContent = 'Check list';
  };

  $('#pxListAlive').onclick = async (e) => {
    if (!checkedRows.length) return;
    const btn = e.target;
    btn.disabled = true;
    try {
      const r = await api('/proxies/ingest', { method: 'POST', body: { lines: checkedRows } });
      toast(`added ${r.added || 0} · dup ${r.dupe || 0}`);
      await viewProxies(host);
    } catch (err) { toast(err.message, 'bad'); btn.disabled = false; }
  };

  $('#pxListSave').onclick = () => {
    const blob = new Blob([checkedRows.join('\n') + '\n'], { type: 'text/plain' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'alive-proxies.txt';
    a.click();
    URL.revokeObjectURL(a.href);
  };

  $('#pxRecheck').onclick = async (e) => {
    const btn = e.target;
    btn.disabled = true; btn.textContent = 'rechecking…';
    try {
      const r = await api('/proxies/recheck', { method: 'POST', body: {
        n: 200, age: 600, workers: 48, budget: 120,
      } });
      toast(`rechecked ${r.rechecked || 0} · still alive ${r.alive || 0}`);
      await viewProxies(host);
    } catch (err) { toast(err.message, 'bad'); btn.disabled = false; btn.textContent = 'Recheck alive'; }
  };

  const copy = $('#pxCopy');
  const fmt = $('#pxSrcFmt');
  if (fmt) fmt.onchange = () => {
    const url = location.origin + '/api/v1/proxies/source?format=' + fmt.value;
    $('#pxSrcUrl').textContent = url;
    copy.dataset.url = url;
  };
  if (copy) copy.onclick = async () => {
    const url = copy.dataset.url || (location.origin + '/api/v1/proxies/source?format=txt');
    try { await navigator.clipboard.writeText(url); toast('export url copied'); }
    catch { toast(url); }
  };
  $('#pxIngest').onclick = (e) => {
    const lines = $('#pxLines').value;
    if (!lines.trim()) return;
    run(e.target, '/proxies/ingest', { lines });
  };
}

/* -------------------------------------------------------------------- bots */

async function viewBots(host) {
  const data = await api('/bots');
  const bots = (data.bots || []).filter((b) => b.runtime !== 'external');
  const running = bots.filter((b) => b.status === 'RUNNING');
  const auto = bots.filter((b) => b.autorestart);
  const restarts = bots.reduce((a, b) => a + (b.restarts_1h || 0), 0);

  host.innerHTML = `
    <div class="grid g4">
      ${statCard('Bots', String(bots.length), '', 'non-static projects', null)}
      ${statCard('Running', String(running.length), '', 'process alive now', null)}
      ${statCard('Autorestart', String(auto.length), '', 'supervised by the panel', null)}
      ${statCard('Restarts 1h', String(restarts), '', 'crash loop guard at 8', null)}
    </div>

    <div class="card">
      <div class="card-h"><h3>Supervised</h3><span class="spacer" style="flex:1"></span>
        <button class="btn sm ghost" id="botRefresh">Refresh</button></div>
      <div class="card-b" style="padding:0">
        <table><thead><tr><th>bot</th><th>runtime</th><th>status</th><th>pid</th><th>uptime</th><th>autorestart</th><th></th></tr></thead><tbody>
        ${bots.map((b) => `<tr data-id="${esc(b.id)}">
          <td><strong>${esc(b.name)}</strong><div class="hint mono">${esc(b.id)}</div></td>
          <td class="mono">${esc(b.runtime)}</td>
          <td><span class="pill ${b.status === 'RUNNING' ? 'ok' : ''}">${esc(b.status)}</span></td>
          <td class="mono">${b.pid || '—'}</td>
          <td class="mono">${b.uptime_s ? secs(b.uptime_s) : '—'}</td>
          <td><input type="checkbox" data-auto="1" ${b.autorestart ? 'checked' : ''}></td>
          <td style="white-space:nowrap">
            <button class="btn xs" data-act="start">start</button>
            <button class="btn xs" data-act="restart">restart</button>
            <button class="btn xs ghost" data-act="stop">stop</button>
            <button class="btn xs ghost" data-act="logs">logs</button>
            <button class="btn xs ghost" data-act="hook">hook</button>
          </td></tr>`).join('')
          || '<tr><td colspan="7" class="empty">No bots yet. Create a python or worker project, then set autorestart here.</td></tr>'}
        </tbody></table>
      </div>
    </div>

    <div class="card">
      <div class="card-h"><h3>How the supervisor behaves</h3></div>
      <div class="card-b">
        <div class="hint" style="line-height:1.7">
          A bot is a project with <span class="mono">autostart</span> on. The supervisor checks every 20 s:
          dead process → restart, three failed health probes → kill and restart, exponential backoff on a crash loop,
          eight restarts inside an hour stops the loop. Webhook tokens are public ingress:
          <span class="mono">POST /api/v1/hooks/&lt;token&gt; {"action":"restart"}</span>.
        </div>
      </div>
    </div>`;

  const act = async (id, action, body) => {
    try {
      await api(`/bots/${encodeURIComponent(id)}/action`, {
        method: 'POST', body: { action, ...(body || {}) },
      });
    } catch (err) { toast(err.message, 'err'); }
    render();
  };

  $('#botRefresh').onclick = () => render();
  $$('#view tbody tr[data-id]').forEach((tr) => {
    const id = tr.dataset.id;
    tr.querySelectorAll('[data-act]').forEach((btn) => {
      btn.onclick = async () => {
        const action = btn.dataset.act;
        if (action === 'logs') {
          try {
            const r = await api(`/bots/${encodeURIComponent(id)}/logs?n=200`);
            modal(`Logs · ${id}`, `<pre class="mono" style="white-space:pre-wrap;max-height:420px;overflow:auto">${
              esc((r.logs || []).map((l) => `${clock(l.t)} ${l.level} ${l.msg}`).join('\n') || 'no lines yet')}</pre>`, '');
          } catch (err) { toast(err.message, 'err'); }
          return;
        }
        if (action === 'hook') {
          try {
            const r = await api('/hooks/mint', { method: 'POST', body: { project: id } });
            modal('Webhook · ' + id, `<div class="hint">POST this URL to start/stop/restart the bot.</div>
              <pre class="mono" style="white-space:pre-wrap;margin-top:10px">${esc(r.url)}</pre>
              <div class="hint">body: <span class="mono">{"action":"restart"}</span></div>`, '');
          } catch (err) { toast(err.message, 'err'); }
          return;
        }
        act(id, action);
      };
    });
    const box = tr.querySelector('[data-auto]');
    if (box) box.onchange = () => act(id, 'autorestart', { value: box.checked });
  });
}

boot();
