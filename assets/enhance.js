let projectQuery='';
let projectSort='name';
let projectLogLines=[];
let projectLogFilter='';
let projectLogTimer=null;
let projectFilesPath='';
let projectFilesSeq=0;
let filesPagePath='';
let filesPageSeq=0;
let filesPageId='';
let notifPanelOpen=false;
window.zexPanelAt=window.zexPanelAt||0;

function enhAgo(ts){if(!ts)return '—';const s=Math.max(0,Math.floor((Date.now()-Number(ts))/1000));if(s<60)return s+'s ago';if(s<3600)return Math.floor(s/60)+'m ago';if(s<86400)return Math.floor(s/3600)+'h ago';return Math.floor(s/86400)+'d ago'}
function enhActive(){const s=panelStatus||{};return (s.sessions&&s.sessions[s.active||'a'])||{}}
function enhStatusAt(){return window.zexPanelAt||0}
function enhAlerts(){
  if(panelStatus&&Array.isArray(panelStatus.alerts))return panelStatus.alerts;
  const out=[];const a=enhActive();
  if(a.status&&a.status!=='running')out.push({severity:'error',title:'Active session is not running',detail:'Start or rotate the Kaggle session.',page:'runtime'});
  if(a.remainingMs!=null&&a.remainingMs<3600000)out.push({severity:'warn',title:'Session expires soon',detail:fmtDuration(a.remainingMs)+' remaining.',page:'runtime'});
  return out;
}
function renderOverviewAlerts(){
  const el=document.getElementById('overviewAlerts');if(!el)return;
  const alerts=enhAlerts();
  if(!alerts.length){el.innerHTML='<div class="alert-empty"><span class="alert-ok">✓</span><div><b>No active alerts</b><small>Runtime, worker heartbeat and handover are healthy.</small></div></div>';return}
  el.innerHTML=alerts.map(x=>`<div class="alert-row ${zpEsc(x.severity||'info')}"><span class="alert-dot"></span><div><b>${zpEsc(x.title)}</b><small>${zpEsc(x.detail||'')}</small></div>${x.page?`<button class="btn ghost" data-action="goto-page:${zpEsc(x.page)}">Open</button>`:''}</div>`).join('');
}
function renderHandover(){
  const a=enhActive();const started=enhStatusAt();
  let rem=a.remainingMs;
  if(rem!=null&&started)rem=Math.max(0,rem-(Date.now()-started));
  const count=document.getElementById('handoverCountdown');if(count)count.textContent=rem!=null?fmtDuration(rem):'—';
  const slot=document.getElementById('handoverSlot');if(slot)slot.textContent=(panelStatus&&panelStatus.active?String(panelStatus.active).toUpperCase():'—');
  const next=document.getElementById('handoverNext');if(next){
    const h=(panelStatus&&(panelStatus.pending||panelStatus.handover))||null;
    next.textContent=h&&h.startAt?('Next '+String(h.slot||'').toUpperCase()+' · '+new Date(h.startAt).toLocaleString()):'Next session prepared before 12h stop.';
  }
  const up=document.getElementById('overviewUpdated');if(up)up.textContent='Updated '+enhAgo(enhStatusAt());
}
function updateNotifBadge(s){
  const st=s||panelStatus||{};const n=(st.notifications&&st.notifications.unread)||0;
  const b=document.getElementById('notifBadge');if(b){b.textContent=n>99?'99+':String(n);b.hidden=!n}
  const t=document.getElementById('notifBtn');if(t)t.title=n?n+' unread notification(s)':'Notifications';
}
function updateNotifPanel(){
  const panel=document.getElementById('notifPanel');if(!panel)return;
  const list=window.zexNotifs||[];
  panel.innerHTML=`<div class="notif-head"><div><b>Notifications</b><small>${list.filter(x=>!x.read).length} unread</small></div><button class="btn ghost" data-action="notif-read-all">Mark all read</button></div><div class="notif-list">${list.length?list.map(n=>`<div class="notif-item ${n.read?'read':''} ${zpEsc(n.level||'info')}"><span class="notif-dot"></span><div><b>${zpEsc(n.title)}</b><small>${zpEsc(n.message||'')}</small><em>${enhAgo(n.at)}</em></div><button class="notif-x" data-action="notif-read:${zpEsc(n.id)}" title="Mark read">✓</button></div>`).join(''):'<div class="notif-empty">No notifications yet. Runtime and project events appear here.</div>'}</div><div class="notif-foot"><button class="btn ghost" data-action="notif-clear">Clear all</button><button class="btn ghost" data-action="notif-refresh">Refresh</button></div>`;
}
async function loadNotifications(force){
  try{const d=await zexApi('/api/notifications');window.zexNotifs=d.notifications||[];updateNotifPanel();updateNotifBadge({notifications:{unread:d.unread}})}catch(e){const p=document.getElementById('notifPanel');if(p&&force)p.innerHTML='<div class="notif-empty">Could not load notifications: '+zpEsc(e.message)+'</div>'}
}
async function toggleNotifications(){
  const panel=document.getElementById('notifPanel');if(!panel)return;
  notifPanelOpen=!notifPanelOpen;panel.hidden=!notifPanelOpen;panel.classList.toggle('open',notifPanelOpen);
  if(notifPanelOpen){panel.innerHTML='<div class="notif-empty">Loading…</div>';await loadNotifications(true)}
}
function metricSvg(history,key,label,color,unit){
  const pts=(history||[]).filter(x=>x&&x[key]!=null).slice(-60);
  if(pts.length<2)return `<div class="metric-chart"><div class="metric-chart-head"><b>${label}</b><small>collecting history</small></div><div class="chart-empty">Live history appears after a few worker reports.</div></div>`;
  const w=620,h=150,p=10,max=Math.max(1,...pts.map(x=>Number(x[key])||0));const step=(w-p*2)/Math.max(1,pts.length-1);
  const coords=pts.map((x,i)=>`${(p+i*step).toFixed(1)},${(h-p-((Number(x[key])||0)/max)*(h-p*2)).toFixed(1)}`).join(' ');
  const last=pts[pts.length-1][key];
  return `<div class="metric-chart"><div class="metric-chart-head"><b>${label}</b><small>${fmtPct(last)} · ${pts.length} samples</small></div><svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" role="img" aria-label="${label} history"><line x1="${p}" y1="${h-p}" x2="${w-p}" y2="${h-p}" class="chart-axis"/><line x1="${p}" y1="${p}" x2="${w-p}" y2="${p}" class="chart-axis"/><polyline points="${coords}" fill="none" stroke="${color}" stroke-width="3" stroke-linejoin="round" stroke-linecap="round"/></svg><div class="metric-chart-foot"><span>oldest</span><span>now ${fmtPct(last)}</span></div></div>`;
}
function renderMetricCharts(){
  const el=document.getElementById('metricCharts');if(!el)return;
  const history=(lastMetrics&&lastMetrics.history)||[];
  el.innerHTML=metricSvg(history,'cpu','Worker CPU','#2563eb')+metricSvg(history,'ram','Worker RAM','#0891b2')+metricSvg(history,'disk','Worker disk','#d97706');
}
function projectToolbar(){return `<div class="project-toolbar"><div class="search inline-search"><span>⌕</span><input id="projectSearch" placeholder="Search name, ID or command…" value="${zpEsc(projectQuery)}"></div><select id="projectSortSelect" class="select"><option value="name"${projectSort==='name'?' selected':''}>Name A–Z</option><option value="newest"${projectSort==='newest'?' selected':''}>Newest first</option><option value="status"${projectSort==='status'?' selected':''}>Running first</option><option value="type"${projectSort==='type'?' selected':''}>Type</option></select><button class="btn ghost" data-action="project-clear-search">Clear</button></div>`}
function projectListHtml(){
  let items=projectCategory==='all'?liveProjects.slice():liveProjects.filter(p=>p.kind===projectCategory);
  const q=(projectQuery||'').toLowerCase().trim();
  if(q)items=items.filter(p=>[p.name,p.id,p.start_command,p.kind].some(v=>String(v||'').toLowerCase().includes(q)));
  items.sort((a,b)=>{
    if(projectSort==='newest')return String(b.updated_at||b.created_at||'').localeCompare(String(a.updated_at||a.created_at||''));
    if(projectSort==='type')return String(a.kind||'').localeCompare(String(b.kind||''))||String(a.name||'').localeCompare(String(b.name||''));
    if(projectSort==='status'){const ar=(runtimeMap[a.id]||{}).status==='running'?1:0;const br=(runtimeMap[b.id]||{}).status==='running'?1:0;return br-ar||String(a.name||'').localeCompare(String(b.name||''))}
    return String(a.name||a.id||'').localeCompare(String(b.name||b.id||''));
  });
  if(!items.length)return `<section class="card panel empty-projects"><div class="panel-title"><h3>No matching projects</h3><span>${zpEsc(projectQuery?'SEARCH':'CATEGORY')}</span></div><p class="key-note">${projectQuery?'No project matches “'+zpEsc(projectQuery)+'”.':'No projects in this category yet.'}</p><div style="margin-top:12px">${btn('＋ New project','zex-new','btn primary')}</div></section>`;
  return `<div class="grid projects">${items.map(p=>{const r=runtimeMap[p.id]||{status:'stopped',autoStart:p.auto_start!==false};const m=metricsMap[p.id]||{};const live=p.kind!=='website';const url=siteUrl(p);const source=projectSourceOf(p);const status=p.kind==='website'?'<span class="status">Static</span>':runtimeBadge(r);return `<article class="card project project-open" data-action="open-project:${zpEsc(p.id)}" tabindex="0" role="button" aria-label="Open ${zpEsc(p.name||p.id)}"><div class="project-top"><div class="project-icon">${kindMeta(p.kind).icon}</div><div><div class="project-name">${zpEsc(p.name||p.id)}</div><div class="project-type">${zpEsc(kindLabel(p.kind))} · ${zpEsc(p.id)} · ${zpEsc(source)}</div></div>${status}</div><div class="project-meta"><span>${zpEsc(p.kind==='website'?(url||'Static site'):(p.start_command||'auto-detect pending'))}</span><b>${Object.keys(p.files||{}).length} file(s)</b></div><div class="project-metrics"><span><small>CPU</small><b>${live?fmtPct(m.cpuPercent):'—'}</b></span><span><small>RAM</small><b>${live&&m.memoryMb!=null?m.memoryMb+' MB':'—'}</b></span><span><small>Storage</small><b>${fmtBytes(projectStorageBytes(p))}</b></span></div><div class="runtime-actions project-open-actions">${btn('Open project →','open-project:'+p.id,'btn')}${btn('Duplicate','project-duplicate:'+p.id,'btn ghost')}${btn('Rename','project-rename:'+p.id,'btn ghost')}${url?`<a class="btn ghost" href="${zpEsc(url)}" target="_blank" rel="noopener" data-action="noop">Open site</a>`:''}</div></article>`}).join('')}</div>`;
}
function projectsPage(){
  const count=liveProjects.filter(p=>projectCategory==='all'||p.kind===projectCategory).length;
  return `${head('WORKSPACE / PROJECTS','Projects','Search, sort, filter and open any service. Each project has its own console, files, metrics and settings.',btn('＋ New project','zex-new','btn primary'))}<div id="projectStats">${projectStatsHtml()}</div><div class="section-head" style="margin-top:22px"><h2>Categories</h2><small>PROJECT TYPE</small></div><div id="projectTabs">${projectCategoryTabs()}</div><div class="section-head" style="margin-top:18px"><h2 id="projectListTitle">${zpEsc(projectCategoryTitle())}</h2><small id="projectListCount">${count} project(s)</small></div>${projectToolbar()}<div id="projectList">${projectListHtml()}</div>`;
}
function projectConsoleHtml(p){
  const r=runtimeMap[p.id]||{};const m=metricsMap[p.id]||{};
  const status=p.kind==='website'?'static':(r.status||m.status||'stopped');
  const stats=p.kind==='website'?'':`<div class="project-console-stats"><div><small>Status</small><b>${runtimeBadge({status})}</b></div><div><small>PID</small><b>${r.pid||'—'}</b></div><div><small>CPU</small><b>${m.cpuPercent!=null?fmtPct(m.cpuPercent):'—'}</b></div><div><small>RAM</small><b>${m.memoryMb!=null?m.memoryMb+' MB':'—'}</b></div><div><small>Uptime</small><b>${m.uptimeMs?rtUptime(m.uptimeMs):'—'}</b></div><div><small>Restarts</small><b>${m.restarts||0}</b></div></div><div class="runtime-actions project-console-controls">${btn('Start','project-cmd:start:'+p.id,'btn primary')}${btn('Restart','project-cmd:restart:'+p.id,'btn')}${btn('Stop','project-cmd:stop:'+p.id,'btn ghost')}${btn('Kill process','project-cmd:kill:'+p.id,'btn danger')}</div>${r.error?`<div class="alert-row warn" style="margin-top:10px"><span class="alert-dot"></span><div><b>Latest error</b><small>${zpEsc(r.error)}</small></div></div>`:''}`;
  return `<section class="card panel"><div class="panel-title"><h3>Console & logs</h3><span id="projectConsoleStatus">LIVE</span></div>${stats}<div class="project-toolbar log-toolbar"><div class="search inline-search"><span>⌕</span><input id="projectLogSearch" placeholder="Filter log lines…" value="${zpEsc(projectLogFilter)}"></div><select id="projectLogLimit" class="select"><option value="100">100 lines</option><option value="300" selected>300 lines</option><option value="800">800 lines</option></select><label class="check-inline"><input id="projectLogAuto" type="checkbox"> Auto-refresh</label></div><div class="logs project-console" id="projectConsoleLogs" style="max-height:440px;overflow:auto">Loading…</div><div class="runtime-actions" style="margin-top:14px"><input id="projectStdinInput" class="input" style="flex:1;min-width:180px" placeholder="Send a line to this process stdin…" spellcheck="false">${btn('Send','project-console-send','btn primary')}${btn('Clear console','project-console-clear','btn ghost')}${btn('Refresh logs','project-console-refresh','btn')}${btn('Copy logs','project-copy-logs','btn ghost')}${btn('Download logs','project-download-logs','btn ghost')}</div><p class="key-note">Live stdout and stderr with timestamps. Writes to stdin only when the process is running. Start, stop, restart and kill apply to the active Kaggle session immediately.</p></section>`;
}
function renderProjectLogs(){
  const el=document.getElementById('projectConsoleLogs');if(!el)return;
  const stick=el.scrollHeight-el.scrollTop-el.clientHeight<80;
  const q=(projectLogFilter||'').toLowerCase();
  const lines=(projectLogLines||[]).filter(l=>!q||String(l).toLowerCase().includes(q));
  el.innerHTML=lines.map(l=>'<div>'+zpEsc(l)+'</div>').join('')||(projectLogLines.length?'No lines match this filter.':'No logs yet. Output appears here after the worker reports.');
  if(stick)el.scrollTop=el.scrollHeight;
}
function fileBreadcrumbHtml(path){
  const parts=String(path||'').split('/').filter(Boolean);
  let acc='';const bits=[`<button class="btn ghost" data-action="project-file-dir" data-path="">Root</button>`];
  parts.forEach(part=>{acc=acc?acc+'/'+part:part;bits.push(`<span>/</span><button class="btn ghost" data-action="project-file-dir" data-path="${zpEsc(acc)}">${zpEsc(part)}</button>`)});
  return `<div class="runtime-actions" style="align-items:center;gap:4px;flex-wrap:wrap">${bits.join('')}</div>`;
}
function renderProjectFilesView(d){
  const body=document.getElementById('projectFilesBody');if(!body)return;
  const entries=(d&&d.entries)||[];
  const rows=entries.map(f=>{
    const nameBtn=f.dir?`<button class="btn ghost" data-action="project-file-dir" data-path="${zpEsc(f.path)}">📁 ${zpEsc(f.name)}</button>`:`<span>${zpEsc(f.name)}</span>`;
    const actions=f.dir?`<button class="btn ghost" data-action="project-file-dir" data-path="${zpEsc(f.path)}">Open</button>`:`<button class="btn ghost" data-action="project-file-download" data-file="${zpEsc(f.path)}">Download</button>${f.uploaded?`<button class="btn ghost" data-action="project-file-edit" data-file="${zpEsc(f.path)}">Edit</button><button class="btn danger" data-action="project-file-delete" data-file="${zpEsc(f.path)}">Delete</button>`:''}`;
    return `<tr><td>${nameBtn}</td><td>${zpEsc(f.dir?'folder':(f.type||'file'))}</td><td>${f.dir?'—':fmtBytes(f.size||0)}</td><td>${f.mtime?enhAgo(f.mtime):'—'}</td><td><div class="runtime-actions">${actions}</div></td></tr>`;
  }).join('');
  const warning=d&&d.warning?`<div class="alert-row warn" style="margin-bottom:10px"><span class="alert-dot"></span><div><b>Showing registry files</b><small>${zpEsc(d.warning)}</small></div></div>`:'';
  const source=d&&d.source?String(d.source):'kaggle';
  body.innerHTML=`${warning}${rows?`<div class="table-wrap"><table class="table"><thead><tr><th>Name</th><th>Type</th><th>Size</th><th>Modified</th><th>Actions</th></tr></thead><tbody>${rows}</tbody></table></div>`:'<div class="empty">This folder is empty.</div>'}<p class="key-note">Source: ${zpEsc(source)} · files are read from the actual project directory in the active Kaggle session.${d&&d.truncated?' Listing truncated at 2,000 entries.':''}</p>`;
  const crumb=document.getElementById('projectFilesBreadcrumb');if(crumb)crumb.innerHTML=fileBreadcrumbHtml(d&&d.path||'');
  const up=document.getElementById('projectFilesUp');if(up)up.disabled=!(d&&d.path);
}
async function loadProjectFiles(path){
  const id=selectedProjectId;const body=document.getElementById('projectFilesBody');
  if(!id||!body)return;
  const seq=++projectFilesSeq;
  body.innerHTML='Loading files from the active session…';
  try{const d=await zexApi('/api/projects/files?id='+encodeURIComponent(id)+'&path='+encodeURIComponent(path||''));if(seq!==projectFilesSeq)return;projectFilesPath=(d&&d.path)||'';renderProjectFilesView(d)}
  catch(e){if(seq!==projectFilesSeq)return;body.innerHTML='<div class="alert-row warn"><span class="alert-dot"></span><div><b>Could not load files</b><small>'+zpEsc(e.message)+'</small></div></div>'}
}
function projectFilesHtml(p){
  projectFilesPath='';
  setTimeout(()=>loadProjectFiles(''),0);
  return `<section class="card panel"><div class="panel-title"><h3>File manager</h3><span>ACTUAL PROJECT DIRECTORY</span></div><div class="runtime-actions" style="margin-bottom:12px">${btn('Upload files','project-upload','btn primary')}${btn('New file','project-file-new','btn ghost')}<button class="btn ghost" id="projectFilesUp" data-action="project-file-up" disabled>↑ Up</button>${btn('Refresh','project-files-refresh','btn ghost')}<span id="projectFilesBreadcrumb">${fileBreadcrumbHtml('')}</span></div><input type="file" id="projectFileInput" multiple style="display:none"><div id="projectFilesBody">Loading…</div><p class="key-note">Lists every file in the real project folder, including runtime-generated files. Edits and deletes apply only to files uploaded through the panel.</p></section>`;
}
function projectSettingsHtml(p){
  const env=Object.keys(p.env||{});const url=siteUrl(p);
  const envText=Object.entries(p.env||{}).map(([k,v])=>k+'='+v).join('\n');
  return `<div class="grid lower detail-grid"><section class="card panel"><div class="panel-title"><h3>Service settings</h3><span>CONFIGURATION</span></div><div class="field"><label>Service name</label><input id="psName" value="${zpEsc(p.name||p.id)}" placeholder="Service name"></div><div class="field"><label>Start command</label><input id="psCmd" value="${zpEsc(p.start_command||'')}" placeholder="python3 -u main.py"></div><label class="switch" style="margin:8px 0">Auto-start in Kaggle <input id="psAuto" type="checkbox" ${p.auto_start!==false?'checked':''}></label><div class="runtime-actions" style="margin-top:12px">${btn('Save changes','project-save-settings','btn primary')}</div><div class="info-list" style="margin-top:14px">${projectInfoRow('Project ID',zpEsc(p.id))}${projectInfoRow('Service type',zpEsc(kindLabel(p.kind)))}${projectInfoRow('Environment',env.length?env.length+' key(s)':'none')}${url?projectInfoRow('Public URL',`<a href="${zpEsc(url)}" target="_blank" rel="noopener">${zpEsc(url)}</a>`):''}</div></section><section class="card panel"><div class="panel-title"><h3>Environment variables</h3><span>${env.length} KEY(S)</span></div><div class="field"><label>KEY=value, one per line</label><textarea id="psEnv" style="min-height:180px" spellcheck="false" placeholder="BOT_TOKEN=…&#10;OWNER_ID=123">${zpEsc(envText)}</textarea></div><div class="runtime-actions" style="margin-top:12px">${btn('Save environment','project-save-env','btn primary')}${btn('Refresh','project-refresh-env','btn ghost')}</div><p class="key-note">Secrets are stored in the private project registry. Avoid sharing this page or its screenshots.</p><div class="hero-line"></div><h3 style="font:700 13px Manrope">Danger zone</h3><p class="key-note">Deleting a service removes it from the registry and stops it in the active session immediately.</p><div class="runtime-actions" style="margin-top:12px">${btn('Delete service','zex-del:'+p.id,'btn danger')}</div></section></div>`;
}
function deploymentsPage(){
  return `${head('OPERATIONS / DEPLOYMENTS','Deployments','Kaggle handover history plus real Render deploy history. Manual deploys restart the panel — download a project backup first.',btn('⟳ Refresh','dep-refresh','btn'))}<div class="grid lower detail-grid"><section class="card panel"><div class="panel-title"><h3>Handover history</h3><span>LIVE BACKEND</span></div><div id="liveDeployments">Loading…</div><p class="key-note" id="deployBackupInfo"></p></section><section class="card panel"><div class="panel-title"><h3>Render deploys</h3><span>CONTROL PLANE</span></div><div class="runtime-actions" style="margin-bottom:12px">${btn('Deploy latest commit','render-deploy','btn primary')}${btn('Open backups','backups','btn ghost')}</div><div id="renderDeploys">Loading…</div><p class="key-note">Render hosts this panel only. A deploy restarts the panel and can reset the project registry; export a backup before deploying.</p></section></div>`;
}
function backupsPage(){
  return `${head('OPERATIONS','Backups','Kaggle handover snapshots plus portable project registry export/restore.',btn('⟳ Refresh','backup-refresh','btn'))}<div class="grid lower detail-grid"><section class="card panel"><div class="panel-title"><h3>Restore points</h3><span>LIVE BACKEND</span></div><div id="backupsPanel">Loading…</div><p class="key-note">The project bundle is embedded in every Kaggle session; ZEX writes a fresh backup on each session rotation.</p></section><section class="card panel"><div class="panel-title"><h3>Portable backup</h3><span>JSON · PROJECT REGISTRY</span></div><p class="key-note">Download all projects, files and environment variables as a JSON bundle. Restoring replaces the current project registry.</p><div class="runtime-actions" style="margin-top:12px">${btn('Download backup','backup-export','btn primary')}${btn('Restore backup','backup-restore','btn ghost')}</div><input type="file" id="backupRestoreInput" accept="application/json,.json" style="display:none"><div class="alert-row warn" style="margin-top:16px"><span class="alert-dot"></span><div><b>Restore replaces all projects</b><small>Export the current registry first if you want to keep it.</small></div></div></section></div>`;
}
function monitoringPage(){
  return `${head('OPERATIONS','Monitoring','CPU, RAM, storage, uptime and live status for every service.',btn('⟳ Refresh','mon-refresh','btn'))}${kaggleSessionsPanel()}<div class="section-head" style="margin-top:22px"><h2>Worker resources</h2><small>KAGGLE · CPU / RAM / DISK</small></div>${systemHealthPanel()}<div class="section-head" style="margin-top:22px"><h2>Resource history</h2><small>REAL WORKER REPORTS</small></div><section class="card panel"><div id="metricCharts" class="metric-charts">Loading…</div></section><div class="section-head" style="margin-top:22px"><h2>Project resources</h2><small>CPU · RAM · STORAGE · UPTIME</small></div><section class="card panel"><div class="panel-title"><h3>Live project metrics</h3><span id="monAt">LIVE</span></div><div id="monProjectTable">Loading…</div></section><section class="card panel" style="margin-top:16px"><div class="panel-title"><h3>Recent backend activity</h3><span>LIVE</span></div><div class="logs" id="monHistory">Loading…</div></section>`;
}
function webhooksPage(){
  return `${head('DEVELOPER','Webhooks','Send real project events to your tools. Test delivery and inspect recent results.',btn('＋ Add webhook','webhook-new','btn primary'))}<div class="grid lower detail-grid"><section class="card panel"><div class="panel-title"><h3>Configured webhooks</h3><span>LIVE BACKEND</span></div><div id="webhooksPanel">Loading…</div><p class="key-note">Events: project saved, project deleted and delivery tests. JSON POST with a 6s timeout.</p></section><section class="card panel"><div class="panel-title"><h3>Delivery history</h3><span>LAST 40</span></div><div id="webhookDeliveries">Loading…</div></section></div>`;
}
function securityPage(){
  return `${head('ACCOUNT','Security center','Review panel sessions, rotate the password and check active alerts.',btn('⟳ Refresh','security-refresh','btn'))}<div class="grid lower detail-grid"><section class="card panel"><div class="panel-title"><h3>Active sessions</h3><span>12H TOKENS</span></div><div id="securitySessions">Loading…</div><div class="runtime-actions" style="margin-top:12px">${btn('Revoke all other sessions','security-revoke-others','btn danger')}</div><p class="key-note">Session tokens are invalidated when the panel deploys. The master API key still works.</p></section><section class="card panel"><div class="panel-title"><h3>Change panel password</h3><span>HASHED OVERRIDE</span></div><div class="field"><label>Current password</label><input id="secCurrent" type="password" autocomplete="current-password"></div><div class="field"><label>New password</label><input id="secNew" type="password" autocomplete="new-password"></div><div class="field"><label>Confirm new password</label><input id="secConfirm" type="password" autocomplete="new-password"></div><div class="runtime-actions" style="margin-top:12px">${btn('Update password','security-password','btn primary')}</div><p class="key-note">Changing the password revokes all other sessions. Use at least 8 characters.</p><div class="hero-line"></div><h3 style="font:700 13px Manrope">Active alerts</h3><div id="securityAlerts" class="security-alerts">Loading…</div></section></div>`;
}

function renderDeploys(d){
  const el=document.getElementById('renderDeploys');if(!el)return;
  if(!d||!d.ok){el.innerHTML=`<div class="alert-row warn"><span class="alert-dot"></span><div><b>Render deploy history unavailable</b><small>${zpEsc((d&&d.error)||'Render API key may be missing.')}</small></div></div>`;return}
  const list=d.deploys||[];
  el.innerHTML=list.length?list.map(x=>`<div class="switch"><div><b>${zpEsc((x.commitId||'').slice(0,10)||'deploy')} ${zpEsc(x.status||'')}</b><div class="key-note" style="margin:4px 0 0">${zpEsc(x.commitMessage||'No commit message')} · ${x.createdAt?new Date(x.createdAt).toLocaleString():'—'}</div></div><div class="runtime-actions">${x.status==='live'?btn('Rollback','render-rollback:'+x.id,'btn ghost'):''}</div></div>`).join(''):'<div class="empty">No Render deploys found.</div>';
}
async function loadRenderDeploys(){try{const d=await zexApi('/api/render/deploys');renderDeploys(d)}catch(e){renderDeploys({ok:false,error:e.message})}}
async function loadSecurity(){
  const list=document.getElementById('securitySessions');const alerts=document.getElementById('securityAlerts');
  try{const d=await zexApi('/api/security/sessions');const rows=(d.sessions||[]).map(s=>`<div class="switch"><div><b>${s.current?'This session':'Panel session'} <span class="tag">${zpEsc((s.ip||'unknown IP'))}</span></b><div class="key-note" style="margin:4px 0 0">created ${enhAgo(s.createdAt)} · seen ${enhAgo(s.lastSeen)} · expires ${s.expiresAt?new Date(s.expiresAt).toLocaleTimeString():'—'}</div></div>${s.current?'<span class="tag">ACTIVE</span>':btn('Revoke','security-revoke:'+s.id,'btn ghost')}</div>`).join('');
    if(list)list.innerHTML=rows||'<div class="empty">No active sessions.</div>';
  }catch(e){if(list)list.innerHTML='<div class="alert-row warn"><span class="alert-dot"></span><div><b>Could not load sessions</b><small>'+zpEsc(e.message)+'</small></div></div>'}
  try{const s=await zexApi('/api/status');panelStatus=s;const listAlerts=s.alerts||[];if(alerts)alerts.innerHTML=listAlerts.length?listAlerts.map(x=>`<div class="alert-row ${zpEsc(x.severity||'info')}"><span class="alert-dot"></span><div><b>${zpEsc(x.title)}</b><small>${zpEsc(x.detail||'')}</small></div></div>`).join(''):'<div class="alert-empty"><span class="alert-ok">✓</span><div><b>No active alerts</b><small>Runtime and security checks are healthy.</small></div></div>'}catch(e){}
}
async function loadWebhooksEnhanced(){
  const el=document.getElementById('webhooksPanel');const dl=document.getElementById('webhookDeliveries');if(!el)return;
  try{const d=await zexApi('/api/webhooks');const list=d.webhooks||[];const deliveries=d.deliveries||[];window.zexHooks=list;
    el.innerHTML=list.length?list.map(w=>`<div class="switch"><div><b>${zpEsc(w.event||'project.saved')} <span class="tag">${w.enabled===false?'PAUSED':'ENABLED'}</span></b><div class="key-note" style="margin:4px 0 0">${zpEsc(w.url)}</div></div><div class="runtime-actions">${btn('Test','webhook-test:'+w.id,'btn ghost')}${btn(w.enabled===false?'Enable':'Pause','webhook-toggle:'+w.id,'btn ghost')}${btn('Delete','webhook-del:'+w.id,'btn ghost')}</div></div>`).join(''):'<div class="empty">No webhooks configured yet.</div>';
    if(dl)dl.innerHTML=deliveries.length?deliveries.map(x=>`<div class="switch"><div><b>${x.ok?'Delivered':'Failed'} · ${zpEsc(x.event||'event')}</b><div class="key-note" style="margin:4px 0 0">${zpEsc(x.url)} · HTTP ${zpEsc(String(x.status||0))} · ${enhAgo(x.at)}${x.error?' · '+zpEsc(x.error):''}</div></div><span class="tag">${x.test?'TEST':'LIVE'}</span></div>`).join(''):'<div class="empty">No deliveries recorded yet.</div>';
  }catch(e){el.innerHTML='<div class="alert-row warn"><span class="alert-dot"></span><div><b>Could not load webhooks</b><small>'+zpEsc(e.message)+'</small></div></div>'}
}

const enhBaseLoadOverview=loadOverview;
loadOverview=async function(){await enhBaseLoadOverview();renderOverviewAlerts();renderHandover();updateNotifBadge(panelStatus)};
const enhBaseLoadMonitoring=loadMonitoring;
loadMonitoring=async function(){await enhBaseLoadMonitoring();renderMetricCharts()};
const enhBaseLoadDeployments=loadDeployments;
loadDeployments=async function(){await enhBaseLoadDeployments();await loadRenderDeploys()};
const enhBaseLoadWebhooks=loadWebhooks;
loadWebhooks=async function(){await enhBaseLoadWebhooks();await loadWebhooksEnhanced()};
const enhBaseRefreshSidebar=refreshSidebar;
refreshSidebar=function(s){enhBaseRefreshSidebar(s);window.zexPanelAt=Date.now();updateNotifBadge(s);renderOverviewAlerts();renderHandover()};
const enhBaseLoadProjectConsole=loadProjectConsole;
loadProjectConsole=async function(){
  const el=document.getElementById('projectConsoleLogs');if(!el||!selectedProjectId)return;
  const st=document.getElementById('projectConsoleStatus');if(st)st.textContent='LOADING…';
  try{const d=await zexApi('/api/runtime/logs?id='+encodeURIComponent(selectedProjectId));const limit=Number((document.getElementById('projectLogLimit')||{}).value||300);projectLogLines=(d.log||[]).slice(-limit);renderProjectLogs();if(st)st.textContent='LIVE · '+projectLogLines.length+' LINES'}
  catch(e){el.innerHTML='<div style="color:var(--amber)">'+zpEsc(e.message)+'</div>';if(st)st.textContent='ERROR'}
};
const enhBaseLoadProjects=loadProjects;
loadProjects=async function(){await enhBaseLoadProjects();updateNotifBadge(panelStatus)};
function filesPageBreadcrumb(path){
  const parts=String(path||'').split('/').filter(Boolean);let acc='';const bits=[`<button class="btn ghost" data-action="fm-page-dir" data-path="">Root</button>`];
  parts.forEach(part=>{acc=acc?acc+'/'+part:part;bits.push(`<span>/</span><button class="btn ghost" data-action="fm-page-dir" data-path="${zpEsc(acc)}">${zpEsc(part)}</button>`)});
  return bits.join('');
}
async function renderFilesPage(p){
  const table=document.getElementById('fmTable');if(!table)return;
  const seq=++filesPageSeq;filesPageId=p.id;
  table.innerHTML='Loading files from the active session…';
  try{const d=await zexApi('/api/projects/files?id='+encodeURIComponent(p.id)+'&path='+encodeURIComponent(filesPagePath||''));if(seq!==filesPageSeq)return;filesPagePath=(d&&d.path)||'';
    const rows=((d&&d.entries)||[]).map(f=>`<tr><td>${f.dir?`<button class="btn ghost" data-action="fm-page-dir" data-path="${zpEsc(f.path)}">📁 ${zpEsc(f.name)}</button>`:zpEsc(f.name)}</td><td>${zpEsc(f.dir?'folder':(f.type||'file'))}</td><td>${f.dir?'—':fmtBytes(f.size||0)}</td><td>${f.mtime?enhAgo(f.mtime):'—'}</td><td>${f.dir?'':`<button class="btn ghost" data-action="fm-page-download" data-path="${zpEsc(f.path)}">Download</button>`}</td></tr>`).join('');
    const warn=d&&d.warning?`<div class="alert-row warn" style="margin-bottom:10px"><span class="alert-dot"></span><div><b>Showing registry files</b><small>${zpEsc(d.warning)}</small></div></div>`:'';
    table.innerHTML=`${warn}<div class="runtime-actions" style="margin-bottom:10px;align-items:center;gap:4px;flex-wrap:wrap">${filesPageBreadcrumb(filesPagePath)}<button class="btn ghost" data-action="fm-page-up">↑ Up</button><button class="btn ghost" data-action="fm-page-refresh">Refresh</button></div>${rows?`<div class="table-wrap"><table class="table"><thead><tr><th>Name</th><th>Kind</th><th>Size</th><th>Modified</th><th>Action</th></tr></thead><tbody>${rows}</tbody></table></div>`:'<div class="empty">This folder is empty.</div>'}<p class="key-note">Actual project directory · source: ${zpEsc((d&&d.source)||'kaggle')}</p>`;
  }catch(e){if(seq!==filesPageSeq)return;table.innerHTML='<div class="alert-row warn"><span class="alert-dot"></span><div><b>Could not load files</b><small>'+zpEsc(e.message)+'</small></div></div>'}
}
loadFiles=async function(){
  if(!liveProjects.length){try{const d=await zexApi('/api/projects');liveProjects=d.projects||[];liveProjects.forEach(p=>zexProjectsMap[p.id]=p)}catch(e){toast(e.message)}}
  fillFileSelect();const sel=document.getElementById('fmSelect');if(!sel)return;
  const p=liveProjects.find(x=>x.id===sel.value)||liveProjects[0];
  const title=document.getElementById('fmProjectName');const note=document.getElementById('fmNote');
  if(!p){if(title)title.textContent='Project files';return}
  if(filesPageId && filesPageId!==p.id) filesPagePath='';
  sel.value=p.id;fmTargetId=p.id;
  if(title)title.textContent='▱　/'+p.id;
  if(note)note.textContent=p.kind==='website'?('Public URL: '+siteUrl(p)+' · uploads are live within 60 seconds.'):('Live in the active Kaggle session · actual project folder · '+(p.start_command||'auto-detect pending'));
  await renderFilesPage(p);
};

overview=function(){
  return `${head('WORKSPACE / OVERVIEW','Automation overview','Live Kaggle runtime, handover countdown, alerts and worker health. Monitoring only — project controls live in Projects.',btn('⟳ Refresh','overview-refresh','btn ghost')+btn('View projects','projects','btn'))}
<div class="section-head"><h2>Handover</h2><small id="overviewUpdated">LIVE</small></div>
<section class="grid lower overview-top"><div class="card panel handover-card"><div class="panel-title"><h3>Active session</h3><span id="handoverSlot">—</span></div><div class="handover-big" id="handoverCountdown">—</div><p class="key-note" id="handoverNext">Next session prepared before the 12h stop.</p><div class="runtime-actions" style="margin-top:12px">${btn('Infrastructure','runtime','btn ghost')}${btn('Rotate now','rt-rotate','btn ghost')}</div></div><div class="card panel"><div class="panel-title"><h3>Alerts</h3><span>REAL STATUS</span></div><div id="overviewAlerts" class="alert-list">Loading…</div></div></section>
<section class="grid stats"><div class="card stat" style="--accent:#059669;--glow:#34d399"><div class="stat-head">Active session <span class="stat-icon">▶</span></div><strong id="statUptime">—</strong><div class="stat-foot" id="statUptimeFoot">checking runtime</div></div><div class="card stat" style="--accent:#2563eb;--glow:#60a5fa"><div class="stat-head">Running services <span class="stat-icon">●</span></div><strong id="statRunning">0</strong><div class="stat-foot" id="statRunningFoot">live processes</div></div><div class="card stat" style="--accent:#0891b2;--glow:#22d3ee"><div class="stat-head">Kaggle RAM <span class="stat-icon">▤</span></div><strong id="statRam">—</strong><div class="stat-foot" id="statRamFoot">worker memory</div></div><div class="card stat" style="--accent:#d97706;--glow:#fbbf24"><div class="stat-head">Kaggle disk <span class="stat-icon">◴</span></div><strong id="statStorage">—</strong><div class="stat-foot" id="statStorageFoot">worker storage</div></div></section>
<div class="section-head"><h2>Kaggle runtime</h2><small>SESSION A / B · HEARTBEAT · 12H HANDOVER</small></div>${kaggleSessionsPanel()}
<div class="section-head"><h2>Infrastructure health</h2><small>KAGGLE WORKER VS RENDER CONTROL PLANE</small></div>
<div class="grid lower detail-grid">${systemHealthPanel()}${renderInfraPanel()}</div>
<div class="section-head"><h2>Recent activity</h2><small>LIVE BACKEND</small></div>
<div class="grid lower overview-bottom"><section class="card panel"><div class="panel-title"><h3>Backend activity</h3><span>LAST EVENTS</span></div><div class="logs" id="activityLog">Loading…</div></section><section class="card panel overview-policy"><div class="panel-title"><h3>Automation policy</h3><span>STRICT ROTATION</span></div><div class="policy-item"><span class="policy-dot"></span><div><b>One active worker</b><p>Only the active Kaggle session runs services. The other session is stopped and never runs projects at the same time.</p></div></div><div class="policy-item"><span class="policy-dot"></span><div><b>Safe 12-hour rotation</b><p>The current session stops first; only then does the next session start. Render remains the control-plane fallback.</p></div></div><div class="policy-item"><span class="policy-dot"></span><div><b>Projects stay on Projects</b><p>Service controls, logs, files and settings live on dedicated project pages.</p></div></div></section></div>`;
};

document.addEventListener('click',async e=>{
  const actEl=e.target.closest('[data-action]');
  if(!actEl)return;
  const act=actEl.dataset.action;
  if(act==='overview-refresh'){e.preventDefault();e.stopImmediatePropagation();await loadOverview();toast('Overview refreshed');return}
  if(act==='goto-page:runtime'||act==='goto-page:monitoring'||act==='goto-page:console'||act==='goto-page:deployments'){e.preventDefault();e.stopImmediatePropagation();current=act.slice(10);render();return}
  if(act==='project-clear-search'){e.preventDefault();e.stopImmediatePropagation();projectQuery='';const s=document.getElementById('projectSearch');if(s)s.value='';refreshProjectPage();return}
  if(act.startsWith('project-duplicate:')){e.preventDefault();e.stopImmediatePropagation();const id=act.slice(18);const p=liveProjects.find(x=>x.id===id);if(!p)return;const base=slugify((p.name||p.id)+'-copy');let nid=base;let n=2;while(liveProjects.some(x=>x.id===nid))nid=base+'-'+(n++);const copy=Object.assign({},p,{id:nid,name:(p.name||p.id)+' copy',created_at:undefined,updated_at:undefined});try{await zexApi('/api/projects','POST',{project:copy});toast('Duplicated as '+nid);await loadProjects();refreshProjectPage()}catch(err){toast('Duplicate failed: '+err.message)}return}
  if(act.startsWith('project-rename:')){e.preventDefault();e.stopImmediatePropagation();const id=act.slice(15);const p=liveProjects.find(x=>x.id===id);if(!p)return;openModal('Rename project','Only the display name changes; the project ID stays the same.',`<div class="field"><label>Project name</label><input id="renameName" value="${zpEsc(p.name||p.id)}"></div>`,'Save name',async()=>{const name=((document.getElementById('renameName')||{}).value||'').trim();if(!name){toast('Enter a name');return false}const project=Object.assign({},p,{name});await zexApi('/api/projects','POST',{project});toast('Project renamed');await loadProjects();if(current==='project')loadProjectDetail();else refreshProjectPage()});return}
  if(act.startsWith('project-cmd:')){e.preventDefault();e.stopImmediatePropagation();const parts=act.split(':');const cmd=parts[1];const id=parts.slice(2).join(':');const labels={start:'Starting',restart:'Restarting',stop:'Stopping',kill:'Killing'};if(!['start','restart','stop','kill'].includes(cmd))return;const buttons=[...document.querySelectorAll('.project-console-controls button')];buttons.forEach(b=>{b.disabled=true});actEl.textContent=(labels[cmd]||'Updating')+'…';toast((labels[cmd]||'Updating')+' '+(id)+'…');try{await zexApi('/api/worker/command','POST',{id,action:cmd,slot:(panelStatus&&panelStatus.active)||'a'});setTimeout(()=>{loadProjectDetail();loadLiveRuntime()},1800);setTimeout(()=>{loadProjectDetail();loadLiveRuntime()},6500)}catch(err){buttons.forEach(b=>{b.disabled=false});toast('Action failed: '+err.message)}return}
  if(act==='fm-page-dir'){e.preventDefault();e.stopImmediatePropagation();filesPagePath=actEl.dataset.path||'';const p=liveProjects.find(x=>x.id===filesPageId);if(p)await renderFilesPage(p);return}
  if(act==='fm-page-up'){e.preventDefault();e.stopImmediatePropagation();const parts=String(filesPagePath||'').split('/').filter(Boolean);parts.pop();filesPagePath=parts.join('/');const p=liveProjects.find(x=>x.id===filesPageId);if(p)await renderFilesPage(p);return}
  if(act==='fm-page-refresh'){e.preventDefault();e.stopImmediatePropagation();const p=liveProjects.find(x=>x.id===filesPageId);if(p)await renderFilesPage(p);toast('Files refreshed');return}
  if(act==='fm-page-download'){e.preventDefault();e.stopImmediatePropagation();const path=actEl.dataset.path||'';toast('Downloading '+path+'…');try{const d=await zexApi('/api/projects/file?id='+encodeURIComponent(filesPageId)+'&path='+encodeURIComponent(path));const bin=atob(d.data||'');const bytes=new Uint8Array(bin.length);for(let i=0;i<bin.length;i++)bytes[i]=bin.charCodeAt(i);const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([bytes]));a.download=d.name||path.split('/').pop()||'file';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000)}catch(err){toast('Download failed: '+err.message)}return}
  if(act==='project-console-clear'){e.preventDefault();e.stopImmediatePropagation();try{await zexApi('/api/projects/logs/clear','POST',{id:selectedProjectId});projectLogLines=[];renderProjectLogs();toast('Console cleared')}catch(err){toast('Clear failed: '+err.message)}return}
  if(act==='project-console-send'){e.preventDefault();e.stopImmediatePropagation();const input=document.getElementById('projectStdinInput');const data=((input&&input.value)||'').trim();if(!data){toast('Enter a command to send');return}try{await zexApi('/api/projects/stdin','POST',{id:selectedProjectId,data});if(input)input.value='';toast('Sent to process stdin');setTimeout(()=>loadProjectConsole(),700)}catch(err){toast('Send failed: '+err.message)}return}
  if(act==='project-file-dir'){e.preventDefault();e.stopImmediatePropagation();await loadProjectFiles(actEl.dataset.path||'');return}
  if(act==='project-file-up'){e.preventDefault();e.stopImmediatePropagation();const parts=String(projectFilesPath||'').split('/').filter(Boolean);parts.pop();await loadProjectFiles(parts.join('/'));return}
  if(act==='project-files-refresh'){e.preventDefault();e.stopImmediatePropagation();await loadProjectFiles(projectFilesPath);toast('Files refreshed');return}
  if(act==='project-file-new'){e.preventDefault();e.stopImmediatePropagation();const p=liveProjects.find(x=>x.id===selectedProjectId);if(!p)return;openModal('New file','Create a text file in this service.',`<div class="field"><label>File name</label><input id="newFileName" placeholder="src/main.py"></div><div class="field"><label>Content</label><textarea id="newFileContent" style="min-height:160px" spellcheck="false"></textarea></div>`,'Create file',async()=>{const name=((document.getElementById('newFileName')||{}).value||'').trim().replace(/^\/+/,'');if(!name){toast('Enter a file name');return false}const content=(document.getElementById('newFileContent')||{}).value||'';const project=Object.assign({},p,{files:Object.assign({},p.files||{},{[name]:content})});await zexApi('/api/projects','POST',{project});toast('File created');await loadProjectDetail()});return}
  if(act==='project-file-edit'){e.preventDefault();e.stopImmediatePropagation();const name=actEl.dataset.file;const p=liveProjects.find(x=>x.id===selectedProjectId);const content=p&&p.files?p.files[name]:null;if(content==null||typeof content==='object'){toast('Binary files cannot be edited');return}openModal('Edit file',name,`<div class="field"><label>Content</label><textarea id="editFileContent" style="min-height:320px;font-family:'DM Mono',monospace;font-size:12px" spellcheck="false">${zpEsc(content)}</textarea></div>`,'Save file',async()=>{const next=(document.getElementById('editFileContent')||{}).value||'';const project=Object.assign({},p,{files:Object.assign({},p.files||{},{[name]:next})});await zexApi('/api/projects','POST',{project});toast('File saved');await loadProjectDetail()});return}
  if(act==='project-save-env'){e.preventDefault();e.stopImmediatePropagation();const p=liveProjects.find(x=>x.id===selectedProjectId);if(!p)return;const txt=((document.getElementById('psEnv')||{}).value||'');const env={};txt.split(/\r?\n/).forEach(line=>{const m=line.match(/^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$/);if(m)env[m[1]]=m[2]});const project=Object.assign({},p,{env});try{await zexApi('/api/projects','POST',{project});toast('Environment saved');await loadProjectDetail()}catch(err){toast('Save failed: '+err.message)}return}
  if(act==='project-refresh-env'){e.preventDefault();e.stopImmediatePropagation();loadProjectDetail();toast('Environment reloaded');return}
  if(act==='notif-refresh'){e.preventDefault();e.stopImmediatePropagation();await loadNotifications(true);return}
  if(act==='notif-read-all'){e.preventDefault();e.stopImmediatePropagation();await zexApi('/api/notifications/read','POST',{all:true});toast('Notifications marked read');await loadNotifications(true);updateNotifBadge({notifications:{unread:0}});return}
  if(act==='notif-clear'){e.preventDefault();e.stopImmediatePropagation();await zexApi('/api/notifications/clear','POST',{});toast('Notifications cleared');await loadNotifications(true);updateNotifBadge({notifications:{unread:0}});return}
  if(act.startsWith('notif-read:')){e.preventDefault();e.stopImmediatePropagation();await zexApi('/api/notifications/read','POST',{id:act.slice(11)});await loadNotifications(true);return}
  if(act==='dep-refresh'){e.preventDefault();e.stopImmediatePropagation();await loadDeployments();toast('Deployments refreshed');return}
  if(act==='backup-refresh'){e.preventDefault();e.stopImmediatePropagation();await loadBackups();toast('Backups refreshed');return}
  if(act==='backup-export'){e.preventDefault();e.stopImmediatePropagation();try{const d=await zexApi('/api/backup/export');const blob=new Blob([JSON.stringify(d,null,2)],{type:'application/json'});const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download='zex-backup-'+new Date().toISOString().slice(0,10)+'.json';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1200);toast('Backup downloaded')}catch(err){toast('Export failed: '+err.message)}return}
  if(act==='backup-restore'){e.preventDefault();e.stopImmediatePropagation();document.getElementById('backupRestoreInput')?.click();return}
  if(act==='render-deploy'){e.preventDefault();e.stopImmediatePropagation();openModal('Deploy latest commit?','Render will restart the panel. Download a project backup first — deploys can reset the project registry.',`<div class="alert-row warn"><span class="alert-dot"></span><div><b>This restarts production</b><small>The panel will be unavailable briefly. Project state may need to be restored from backup.</small></div></div>`,'Deploy',async()=>{const r=await zexApi('/api/render/deploy','POST',{clearCache:false});toast(r.ok?'Deploy started':'Deploy failed: '+(r.error||'unknown'));await loadDeployments()});return}
  if(act.startsWith('render-rollback:')){e.preventDefault();e.stopImmediatePropagation();const id=act.slice(16);openModal('Rollback Render deploy?','Render will redeploy this previous build.',`<div class="alert-row warn"><span class="alert-dot"></span><div><b>Rollback '+zpEsc(id.slice(0,12))+'</b><small>The panel restarts and the project registry may reset.</small></div></div>`,'Rollback',async()=>{const r=await zexApi('/api/render/rollback','POST',{deployId:id});toast(r.ok?'Rollback started':'Rollback failed: '+(r.error||'unknown'));await loadDeployments()});return}
  if(act==='security-refresh'){e.preventDefault();e.stopImmediatePropagation();await loadSecurity();toast('Security refreshed');return}
  if(act.startsWith('security-revoke:')){e.preventDefault();e.stopImmediatePropagation();const id=act.slice(17);openModal('Revoke session?','This browser session will be signed out immediately.','<p class="key-note">Other sessions are not affected.</p>','Revoke',async()=>{await zexApi('/api/security/sessions/revoke','POST',{id});toast('Session revoked');await loadSecurity()});return}
  if(act==='security-revoke-others'){e.preventDefault();e.stopImmediatePropagation();openModal('Revoke other sessions?','Keep this session and sign out every other panel session.',`<p class="key-note">This cannot be undone.</p>`,'Revoke others',async()=>{const r=await zexApi('/api/security/sessions/revoke','POST',{all:true,keepCurrent:true});toast('Revoked '+(r.removed||0)+' session(s)');await loadSecurity()});return}
  if(act==='security-password'){e.preventDefault();e.stopImmediatePropagation();const cur=((document.getElementById('secCurrent')||{}).value||'');const next=((document.getElementById('secNew')||{}).value||'');const conf=((document.getElementById('secConfirm')||{}).value||'');if(next.length<8){toast('New password must be at least 8 characters');return}if(next!==conf){toast('New passwords do not match');return}try{await zexApi('/api/security/password','POST',{currentPassword:cur,newPassword:next});toast('Password updated · other sessions revoked');document.getElementById('secCurrent').value='';document.getElementById('secNew').value='';document.getElementById('secConfirm').value='';await loadSecurity()}catch(err){toast('Password update failed: '+err.message)}return}
  if(act.startsWith('webhook-test:')){e.preventDefault();e.stopImmediatePropagation();const id=act.slice(13);toast('Sending test event…');await zexApi('/api/webhooks/test','POST',{id});await loadWebhooks();toast('Test sent · check delivery history');return}
  if(act.startsWith('webhook-toggle:')){e.preventDefault();e.stopImmediatePropagation();const id=act.slice(15);const w=(window.zexHooks||[]).find(x=>x.id===id);try{const d=await zexApi('/api/webhooks/toggle','POST',{id,enabled:!w||w.enabled===false});toast('Webhook '+(d.webhook&&d.webhook.enabled?'enabled':'paused'));await loadWebhooks()}catch(err){toast(err.message)}return}
},true);

document.addEventListener('input',e=>{
  if(e.target.id==='projectSearch'){projectQuery=e.target.value||'';const list=document.getElementById('projectList');if(list)list.innerHTML=projectListHtml();const c=document.getElementById('projectListCount');if(c)c.textContent=liveProjects.filter(p=>projectCategory==='all'||p.kind===projectCategory).length+' project(s)';return}
  if(e.target.id==='projectLogSearch'){projectLogFilter=e.target.value||'';renderProjectLogs();return}
});
document.addEventListener('keydown',e=>{
  if(e.target&&e.target.id==='projectStdinInput'&&e.key==='Enter'){e.preventDefault();const b=document.querySelector('[data-action="project-console-send"]');if(b)b.click()}
},true);
document.addEventListener('change',e=>{
  if(e.target.id==='projectSortSelect'){projectSort=e.target.value||'name';const list=document.getElementById('projectList');if(list)list.innerHTML=projectListHtml();return}
  if(e.target.id==='backupRestoreInput'&&e.target.files&&e.target.files[0]){const f=e.target.files[0];const reader=new FileReader();reader.onload=async()=>{let bundle;try{bundle=JSON.parse(String(reader.result||''))}catch(err){toast('Invalid JSON backup');return}if(!bundle||!Array.isArray(bundle.projects)){toast('This is not a ZEX project backup');return}openModal('Restore backup?','Replace all current projects with '+bundle.projects.length+' project(s) from this file.',`<div class="alert-row warn"><span class="alert-dot"></span><div><b>Current projects will be replaced</b><small>Download a backup first if you need to keep them.</small></div></div>`,'Restore',async()=>{try{const r=await zexApi('/api/backup/restore','POST',{bundle});toast('Restored '+(r.restored||0)+' project(s)');await loadProjects();await loadBackups()}catch(err){toast('Restore failed: '+err.message)}})};reader.readAsText(f);e.target.value='';return}
  if(e.target.id==='projectLogAuto'){if(projectLogTimer){clearInterval(projectLogTimer);projectLogTimer=null}if(e.target.checked){projectLogTimer=setInterval(()=>{if(!document.hidden&&current==='project'&&projectTab==='console')loadProjectConsole()},8000);toast('Auto-refresh enabled')}else toast('Auto-refresh disabled');return}
  if(e.target.id==='projectLogLimit'){loadProjectConsole();return}
});

document.addEventListener('click',e=>{
  const b=e.target.closest('#notifBtn');if(b){e.preventDefault();e.stopImmediatePropagation();toggleNotifications();return}
  const r=e.target.closest('#refreshBtn');if(r){e.preventDefault();e.stopImmediatePropagation();r.classList.add('spin');setTimeout(()=>r.classList.remove('spin'),700);try{reloadCurrentPage()}catch(err){toast('Refresh failed: '+err.message)}toast('Refreshing live data…');return}
  const p=e.target.closest('#notifPanel');if(p)return;
  const panel=document.getElementById('notifPanel');if(panel&&notifPanelOpen&&!e.target.closest('#notifBtn')){panel.hidden=true;panel.classList.remove('open');notifPanelOpen=false}
},true);

function updateRefreshState(){
  const el=document.getElementById('refreshState');if(!el)return;
  const ts=window.zexLastRefresh||0;el.textContent=ts?('Updated '+enhAgo(ts)):'Live';
  const b=document.getElementById('notifBadge');if(b&&panelStatus&&panelStatus.notifications)updateNotifBadge(panelStatus);
}
setInterval(renderHandover,1000);
setInterval(updateRefreshState,5000);
setInterval(()=>{if(!document.hidden)loadNotifications(false)},45000);
setTimeout(()=>{updateNotifBadge(panelStatus);loadNotifications(false);updateRefreshState();if(navigator.serviceWorker){navigator.serviceWorker.register('/sw.js').catch(()=>{})}},1200);
