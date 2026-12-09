/* Pure client: all operational state comes from the daemon. No localStorage. */
const $ = id => document.getElementById(id);
let token = '', socket, reconnect, selected = null, agents = [], buffers = {}, liveText = {}, workflows = [], online = false, rendering = false;
let editingAgent = null;
let page = 'agent', artifacts = null, openItem = null, artifactTimer = null, artifactRequest = 0, viewerUrl = null;
let editingPermissions = null;
const pickerRequests = {spawn: 0, agent: 0};
function el(tag, text, cls) { const node = document.createElement(tag); if (text !== undefined) node.textContent = text; if(cls) node.className = cls; return node; }
function error(message) { $('error').textContent = message; $('error').hidden = false; setTimeout(() => $('error').hidden = true, 8000); }
async function api(path, body) { const response = await fetch('/api/' + path, {method: body === undefined ? 'GET' : 'POST', headers: {'Content-Type':'application/json', ...(token ? {'Authorization':'Bearer ' + token} : {})}, ...(body === undefined ? {} : {body: JSON.stringify(body)})}); const data = await response.json(); if(!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail)); return data; }
function connection(value, label) { online = value; $('connection').textContent = label; $('connection').className = value ? 'online' : ''; renderAgents(); renderDetails(); }
function remember(id, item) {
  if(['stream_start','stream_retry'].includes(item.event)) liveText[id] = '';
  else if(item.event === 'token') liveText[id] = ((liveText[id] || '') + item.data.text).slice(-262144);
  else if(['history','tool_result','turn_end'].includes(item.event)) {
    (buffers[id] ||= []).push(item); buffers[id] = buffers[id].slice(-1000);
    if(item.event === 'turn_end') delete liveText[id];
  }
}
function scheduleOutput() { if(rendering) return; rendering = true; requestAnimationFrame(() => {rendering = false; renderOutput();}); }
function connect() {
  clearTimeout(reconnect); if(socket) {socket.onclose = null; socket.close();}
  socket = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws');
  socket.onopen = () => socket.send(JSON.stringify({token}));
  socket.onmessage = event => {
    const item = JSON.parse(event.data);
    if(item.event === 'snapshot') { agents = item.agents; buffers = {}; liveText = {}; for(const [id, items] of Object.entries(item.buffers)) for(const entry of items) remember(id, entry); workflows = item.workflows; schedules = item.schedules || []; notifications = item.notifications || []; connection(true, '● Daemon connected'); const linked = new URLSearchParams(location.search).get('agent'); if(linked && agents.some(a => a.id === linked) && !selected) selected = linked; if(!selected && agents.length) selected = (agents.find(a => !a.archived) || agents[0]).id; render(); updateNav(); loadArtifacts(); if(page !== 'agent') showPage(page); return; }
    if(item.event === 'ping') { socket.send('pong'); return; }
    if(item.event === 'workflow') { const index = workflows.findIndex(w => w.id === item.data.id); if(index < 0) workflows.push(item.data); else workflows[index] = item.data; renderWorkflows(); }
    if(item.agent) remember(item.agent, item);
    if(item.event === 'status') { const index = agents.findIndex(a => a.id === item.agent); if(index < 0) agents.push(item.data); else agents[index] = item.data; if(!selected) selected = item.agent; renderAgents(); renderDetails(); if(item.agent === selected) scheduleOutput(); }
    if(item.agent === selected && !item.event.startsWith('compaction_') && item.event !== 'status') scheduleOutput();
    onSectionEvent(item);
    if(item.agent && ['tool_result','turn_end','status'].includes(item.event)) scheduleArtifacts();
  };
  socket.onclose = event => { connection(false, event.code === 1008 ? 'Token required' : 'Disconnected · reconnecting'); if(event.code !== 1008) reconnect = setTimeout(connect, 1800); };
  socket.onerror = () => socket.close();
}
function activity(agent) {
  if(!online) return {tone:'unknown', label:'Offline', hint:'Reconnect to see the current state.'};
  if(agent.archived) return {tone:'inactive', label:'Archived', hint:'Archived · restore it to continue.'};
  if(agent.status === 'Paused') return {tone:'paused', label:'Paused', hint:'Paused · messages wait until you resume.'};
  if(agent.status === 'Running') return {tone:'active', label:'Active', hint:'Working now.'};
  if(agent.status === 'Sleeping') return {tone:'sleeping', label:'Sleeping', hint:agent.wake_at ? 'Wakes ' + new Date(agent.wake_at * 1000).toLocaleString() : 'Wakes automatically on a message.'};
  if(agent.status === 'Blocked') return {tone:'attention', label:'Needs you', hint:agent.hand?.kind === 'uncertain_tool' ? 'Review the interrupted tool and answer below.' : agent.hand?.kind === 'permission' ? 'A tool call needs your approval.' : agent.hand?.kind === 'permission_denied' ? 'An action was blocked by permissions.' : 'Waiting for your answer.'};
  if(['Error','Refused'].includes(agent.status)) return {tone:'error', label:'Needs wake', hint:agent.status + ' · review the details, then wake to retry.'};
  return {tone:'inactive', label:'Inactive', hint:'Finished or stopped. Wake to resume.'};
}
function dot(tone, hint) {const node = el('span', undefined, 'status-dot ' + tone); node.setAttribute('aria-hidden','true'); node.title = hint; return node;}
function updateAgent(agent) {const index = agents.findIndex(a => a.id === agent.id); if(index < 0) agents.push(agent); else if(agents[index].revision <= agent.revision) agents[index] = agent;}
async function agentAction(id, action) {
  if(action === 'answer') {choose(id); $('message').focus(); return;}
  try {updateAgent(await api(`agents/${id}/${action}`, {})); render();} catch(e) {error(e.message);}
}
function choose(id) {selected = id; if(panelHidden) setPanel(false); showPage('agent'); render();}
function renderAgents() {
  const live = agents.filter(a => !a.archived);
  $('count').textContent = live.length; $('agents').replaceChildren(); $('queue').replaceChildren();
  for(const agent of live) {
    const info = activity(agent);
    const row = el('button', undefined, 'agent-row' + (agent.id === selected ? ' active' : ''));
    row.setAttribute('aria-current', String(agent.id === selected));
    row.title = `${agent.id} · ${info.label}${agent.hand ? ' · ' + info.hint : ''}`;
    row.setAttribute('aria-label', `${agent.id}, ${info.label}`);
    row.append(dot(info.tone, info.hint), el('span', agent.id, 'agent-name'));
    row.onclick = () => choose(agent.id);
    $('agents').append(row);
  }
  const queue = live.filter(a => ['Blocked','Error','Done','Refused'].includes(a.status)); $('queue-count').textContent = queue.length;
  for(const agent of queue) { const card = el('div', undefined, 'queue-card ' + agent.status); card.tabIndex = 0; card.setAttribute('role','button'); card.append(el('strong', (agent.status === 'Blocked' ? '🙋 ' : agent.status === 'Error' ? '⚠ ' : '○ ') + agent.id), el('p', agent.hand?.reason || agent.error || (agent.status === 'Done' ? 'Agent stopped or finished.' : 'Model declined this request.'))); card.onclick = () => choose(agent.id); card.onkeydown = e => {if(e.key === 'Enter') choose(agent.id);}; $('queue').append(card); }
  if(!queue.length) $('queue').append(el('p','All quiet. Human decisions and unexpected stops appear here.','muted'));
}
function renderDetails() {
  const agent = agents.find(a => a.id === selected);
  $('send').disabled = $('change-model').disabled = $('change-permissions').disabled = !online || !agent;
  $('agent-settings').hidden = !agent;
  if(!agent) return;
  if(agent.archived) $('send').disabled = true;
  $('attach').disabled = $('send').disabled;
  $('message').placeholder = agent.archived ? 'Archived · restore this agent to send work' : agent.paused ? 'Paused · messages wait until you resume' : 'Send work, context, or an answer…';
  $('message').disabled = agent.archived;
  $('title').textContent = agent.id; $('subtitle').textContent = `${agent.status} · ${agent.kind} agent · ${agent.pending_messages} pending messages`;
  $('change-model').textContent = agent.model + ' ▾'; $('change-model').title = 'Change model for ' + agent.id;
  $('activity-hint').textContent = activity(agent).hint;
  const kind = agent.hand?.kind;
  $('hand').hidden = !agent.hand; $('resolution').hidden = !['uncertain_tool','permission_denied'].includes(kind);
  $('resolution').setAttribute('aria-label', kind === 'permission_denied' ? 'Blocked action resolution' : 'Interrupted tool resolution');
  $('approval-actions').hidden = kind !== 'permission';
  $('approve-tool').disabled = $('deny-tool').disabled = !online;
  if(agent.hand) {
    $('hand-title').textContent = kind === 'uncertain_tool' ? '🙋 Interrupted tool needs review' : kind === 'permission' ? '🙋 Approve this tool call?' : kind === 'permission_denied' ? '🔒 Action blocked' : '🙋 Waiting for your decision';
    const tool = agent.hand.tool;
    $('hand-reason').textContent = agent.hand.reason + (tool ? '\n\n' + tool.name + '\n' + JSON.stringify(tool.args, null, 2) : '');
    const key = agent.id + '/' + kind + '/' + (tool?.request_id || tool?.id || '');
    if($('resolution').dataset.request !== key) {
      $('resolution').dataset.request = key;
      $('resolution').replaceChildren(new Option('Choose how to resolve…', ''), new Option(kind === 'permission_denied' ? 'Retry after changing permissions or sandbox setup' : 'Retry tool — safe to execute again', 'retry'), new Option('Skip this tool call', 'skip'));
    }
  }
}
let renderedCount = {}, openTools = new Set();
function speaker(text) {
  const match = /^\[([^\]]+)\] ([\s\S]*)$/.exec(text || '');
  if(!match) return {who: 'You', text: text || ''};
  const who = match[1] === 'operator' ? 'You' : match[1].startsWith('agent:') ? match[1].slice(6) : match[1].startsWith('schedule:') ? '◷ ' + match[1].slice(9) : match[1];
  return {who, text: match[2]};
}
function renderOutput() {
  if(!selected) return;
  const out = $('output'), nearBottom = out.scrollHeight - out.scrollTop - out.clientHeight < 120;
  for(const node of out.querySelectorAll('details.tool-call[open]')) openTools.add(node.dataset.key);
  const rows = [];
  for(const item of buffers[selected] || []) {
    if(item.event === 'history') rows.push({type: item.data.role, text: item.data.content});
    if(item.event === 'tool_result') rows.push({type: 'tool', name: item.data.name, result: item.data.result});
    if(item.event === 'turn_end' && item.data.text) rows.push({type: 'assistant', text: item.data.text});
  }
  const agent = agents.find(a => a.id === selected);
  if(liveText[selected]) rows.push({type: 'live', text: liveText[selected]});
  const previous = renderedCount[selected] ?? rows.length; renderedCount[selected] = rows.length;
  out.replaceChildren();
  if(!rows.length) { const empty = el('div', undefined, 'empty'); empty.append(el('span', '◈'), el('h2', 'Start the conversation'), el('p', 'Send ' + (agent?.id || 'this agent') + ' a task below. Replies, tool calls and files show up here.')); out.append(empty); return; }
  rows.forEach((row, index) => {
    const entry = el('div', undefined, 'entry ' + row.type + (index >= previous ? ' fresh' : ''));
    if(row.type === 'tool') {
      const key = index + ':' + row.name, ok = !(row.result && typeof row.result === 'object' && (row.result.error || row.result.denied));
      const box = el('details', undefined, 'tool-call'); box.dataset.key = key; box.open = openTools.has(key);
      const sum = el('summary'); sum.append(el('span', '⚙', 'muted'), el('span', row.name, 'tool-badge'), el('span', ok ? 'done' : 'failed', 'pill tool-state ' + (ok ? 'on' : 'bad')));
      box.append(sum, el('pre', JSON.stringify(row.result, null, 2)));
      box.addEventListener('toggle', () => { if(box.open) openTools.add(key); else openTools.delete(key); });
      entry.append(box);
    } else if(row.type === 'user') {
      const msg = speaker(row.text); entry.append(el('div', msg.who, 'entry-label'), el('pre', msg.text));
    } else {
      entry.append(el('div', row.type === 'live' ? (agent?.status === 'Running' ? (agent.id + ' · writing') : (agent?.id || 'Agent') + ' · paused') : (agent?.id || 'Agent'), 'entry-label'), el('pre', row.text));
    }
    out.append(entry);
  });
  if(nearBottom) out.scrollTop = out.scrollHeight;
}
function renderWorkflows() { for(const target of [$('workflows'), $('workflow-page-list')]) renderWorkflowsInto(target); updateNav(); }
function renderWorkflowsInto(target) {
  target.replaceChildren();
  for(const workflow of workflows) { const card = el('div', undefined, 'workflow'); card.append(el('strong', workflow.id + ' · ' + workflow.status));
    for(const step of workflow.steps) {card.append(el('p', step.id + ' · ' + step.status + (step.reason ? '\n' + step.reason : ''))); const decisions = step.status === 'offered' ? ['accept','decline'] : step.status === 'accepted' ? ['done','decline'] : step.status === 'parked' && step.retryable ? ['retry_gate'] : []; for(const decision of decisions) {const button = el('button', decision === 'retry_gate' ? 'Retry gate' : decision); button.onclick = async () => {try {await api(`workflows/${workflow.id}/steps/${step.id}`, {decision});} catch(e) {error(e.message);}}; card.append(button);} }
    target.append(card);
  }
  if(!workflows.length) target.append(el('p', 'No active ledgers.', 'muted'));
}
function render() {renderAgents(); renderDetails(); renderOutput(); renderWorkflows(); syncAside(); if(page === 'archive') renderArchive();}
function customModel(prefix) {
  const custom = $(prefix + '-model').value === '__custom__';
  $(prefix + '-custom-label').hidden = !custom;
  $(prefix + '-custom').required = custom;
  if(custom) $(prefix + '-custom').focus();
}
function pickedModel(prefix) {
  const value = $(prefix + '-model').value;
  if(value !== '__custom__') return value;
  const name = $(prefix + '-custom').value.trim();
  if(!name) throw new Error('Enter a model name.');
  return name;
}
async function loadModels(prefix, id = null, current = '') {
  const request = ++pickerRequests[prefix], select = $(prefix + '-model');
  select.disabled = true; select.replaceChildren(new Option(current || 'Daemon default', current));
  $(prefix + '-custom-label').hidden = true; $(prefix + '-custom').required = false; $(prefix + '-custom').value = '';
  $(prefix + '-model-hint').textContent = 'Loading available models…';
  if(prefix === 'agent') $('save-model').disabled = true;
  let catalog;
  try {catalog = await api('models' + (id ? '?agent_id=' + encodeURIComponent(id) : ''));}
  catch(e) {catalog = {models:[], configured_model:current, error:'Could not load available models. You can enter a model name.'};}
  if(request !== pickerRequests[prefix]) return;
  select.replaceChildren();
  if(prefix === 'spawn') select.add(new Option('Daemon default' + (catalog.configured_model ? ' · ' + catalog.configured_model : ''), ''));
  if(current && !catalog.models.includes(current)) select.add(new Option(current + ' (current)', current));
  for(const model of catalog.models) select.add(new Option(model, model));
  select.add(new Option('Custom model…', '__custom__'));
  select.value = current; select.disabled = !online;
  $(prefix + '-model-hint').textContent = catalog.error || (catalog.provider === 'ollama' ? `${catalog.models.length} local model${catalog.models.length === 1 ? '' : 's'} installed in Ollama.` : `${catalog.models.length} models available from ${catalog.provider}.`);
  if(prefix === 'agent') $('save-model').disabled = !online;
}
function openModel(id) {
  const agent = agents.find(a => a.id === id); if(!agent) return;
  editingAgent = id; $('model-title').textContent = 'Model for ' + id; $('model-dialog').showModal(); loadModels('agent', id, agent.model);
}
$('new-agent').onclick = () => {$('spawn-dialog').showModal(); loadModels('spawn');};
$('cancel-spawn').onclick = () => $('spawn-dialog').close();
for(const prefix of ['spawn','agent']) $(prefix + '-model').onchange = () => customModel(prefix);
$('change-model').onclick = () => openModel(selected);
$('cancel-model').onclick = () => $('model-dialog').close();
$('model-form').onsubmit = async event => {
  event.preventDefault(); const id = editingAgent;
  try {const model = pickedModel('agent'); $('save-model').disabled = true; updateAgent(await api(`agents/${id}/model`, {model})); $('model-dialog').close(); render();}
  catch(e) {error(e.message);} finally {$('save-model').disabled = !online;}
};
$('spawn-form').onsubmit = async event => {event.preventDefault(); const data = Object.fromEntries(new FormData(event.target)); try {const model = pickedModel('spawn'); data.model = model ? {model} : null; data.skill ||= null; const preset = $('spawn-permissions').value; if(preset !== 'default') data.permissions = preset === 'read-only' ? {files:'read-only',shell:'deny',mcp:'deny',spawn:false} : {files:'read-write',shell:'sandbox',mcp:'ask',spawn:true}; const agent = await api('agents', data); selected = agent.id; updateAgent(agent); $('spawn-dialog').close(); event.target.reset(); render();} catch(e) {error(e.message);} };
/* ---------- Composer with attachments ---------- */
let pending = [];  // {file, id}
const MAX_ATTACH = 10 * 1024 * 1024;
function addFiles(list) {
  for(const file of list) {
    if(file.size > MAX_ATTACH) { error(`${file.name} is larger than 10 MB.`); continue; }
    if(pending.length >= 10) { error('Attach up to 10 files per message.'); break; }
    pending.push({file, id: Math.random().toString(36).slice(2)});
  }
  renderAttachments();
}
function renderAttachments() {
  const box = $('attachments'); box.replaceChildren(); box.hidden = !pending.length;
  for(const item of pending) {
    const chip = el('span', undefined, 'attach-chip'); chip.title = item.file.name;
    const rm = el('button', '×', 'chip-remove'); rm.type = 'button'; rm.setAttribute('aria-label', 'Remove ' + item.file.name);
    rm.onclick = () => { pending = pending.filter(p => p.id !== item.id); renderAttachments(); $('message').focus(); };
    chip.append(el('span', item.file.name, 'chip-name'), el('span', size(item.file.size), 'chip-size'), rm); box.append(chip);
  }
}
async function uploadAll(agentId) {
  const saved = [];
  for(const item of pending) {
    const response = await fetch(`/api/agents/${encodeURIComponent(agentId)}/attachments?name=${encodeURIComponent(item.file.name)}`, {method: 'POST', headers: {'Content-Type': 'application/octet-stream', ...(token ? {'Authorization': 'Bearer ' + token} : {})}, body: item.file});
    const data = await response.json().catch(() => ({}));
    if(!response.ok) throw new Error(`${item.file.name}: ${typeof data.detail === 'string' ? data.detail : response.statusText}`);
    saved.push(data);
  }
  return saved;
}
$('attach').onclick = () => $('attach-input').click();
$('attach-input').onchange = () => { addFiles($('attach-input').files); $('attach-input').value = ''; $('message').focus(); };
for(const type of ['dragenter','dragover']) $('message-form').addEventListener(type, e => { if([...e.dataTransfer.types].includes('Files') && !$('attach').disabled) { e.preventDefault(); $('message-form').classList.add('dropping'); } });
for(const type of ['dragleave','drop']) $('message-form').addEventListener(type, e => { if(type === 'dragleave' && $('message-form').contains(e.relatedTarget)) return; $('message-form').classList.remove('dropping'); });
$('message-form').addEventListener('drop', e => { if(e.dataTransfer.files.length && !$('attach').disabled) { e.preventDefault(); addFiles(e.dataTransfer.files); } });
$('message').addEventListener('paste', e => { const files = [...(e.clipboardData?.files || [])]; if(files.length && !$('attach').disabled) { e.preventDefault(); addFiles(files); } });
$('message').addEventListener('input', () => { const m = $('message'); m.style.height = 'auto'; m.style.height = Math.min(m.scrollHeight, 240) + 'px'; });
$('message').addEventListener('keydown', e => { if(e.key === 'Enter' && (e.metaKey || e.ctrlKey)) $('message-form').requestSubmit(); });
$('message-form').onsubmit = async event => {
  event.preventDefault(); if(!selected) return;
  const agent = agents.find(a => a.id === selected), resolving = agent.hand && agent.hand.kind !== 'permission';
  let text = $('message').value;
  if(!text.trim() && !pending.length) { $('message').focus(); return; }
  $('send').disabled = $('attach').disabled = true; $('send').textContent = pending.length ? 'Uploading…' : 'Sending…';
  try {
    if(pending.length) {
      const saved = await uploadAll(agent.id);
      const lines = saved.map(f => `- ${f.path} (${size(f.bytes)})`).join('\n');
      text = (text.trim() ? text.trim() + '\n\n' : 'Please look at the attached file' + (saved.length > 1 ? 's' : '') + '.\n\n') + `[Attached file${saved.length > 1 ? 's' : ''}, saved in your working directory]\n${lines}`;
    }
    await api(`agents/${selected}/${resolving ? 'answer' : 'message'}`, {text, ...(resolving ? {action:$('resolution').hidden ? null : $('resolution').value, request_id:agent.hand.tool?.request_id || null} : {})});
    $('message').value = ''; $('message').style.height = ''; $('resolution').value = ''; pending = []; renderAttachments(); scheduleArtifacts();
  } catch(e) { error(e.message); }
  finally { $('send').textContent = 'Send ↗'; renderDetails(); }
};
for(const action of ['approve','deny']) $(action + '-tool').onclick = async () => {
  const agent = agents.find(a => a.id === selected), request = agent?.hand?.tool;
  if(agent?.hand?.kind !== 'permission' || !request) return;
  $('approve-tool').disabled = $('deny-tool').disabled = true;
  try {updateAgent(await api(`agents/${agent.id}/answer`, {text:action === 'approve' ? 'Operator approved this tool call once.' : 'Operator denied this tool call.', action, request_id:request.request_id})); render();} catch(e) {error(e.message); renderDetails();}
};

function sandboxHint(sandbox) {
  const label = sandbox.image.startsWith('sha256:') ? 'local image ' + sandbox.image.slice(7, 19) : sandbox.image;
  $('sandbox-hint').textContent = sandbox.available ? 'Sandbox ready · ' + label + ' · network disabled' : 'Shell unavailable: ' + sandbox.reason;
  $('sandbox-hint').title = sandbox.image;
}
$('change-permissions').onclick = async () => {
  const agent = agents.find(a => a.id === selected); if(!agent) return;
  editingPermissions = agent.id; const access = agent.permissions, p = access.policy;
  $('permissions-title').textContent = 'Permissions for ' + agent.id;
  $('permissions-parent').textContent = access.parent_id ? 'Also restricted by parent agent: ' + access.parent_id : 'Only the operator can change these permissions.';
  for(const key of ['files','shell','mcp','spawn']) $('permission-' + key).value = String(p[key]);
  $('permission-peers').value = p.peers === null ? '' : p.peers.length ? p.peers.join(', ') : 'none';
  $('permission-tools').replaceChildren();
  for(const name of [...new Set([...Object.keys(access.effective_tools), ...Object.keys(p.tools)])].sort()) {
    const label = el('label', name), select = el('select'); select.dataset.tool = name;
    for(const [value, text] of [['','Default'],['allow','Allow'],['ask','Ask'],['deny','Deny']]) select.add(new Option(text, value));
    select.value = p.tools[name] || ''; label.append(select); $('permission-tools').append(label);
  }
  $('save-permissions').disabled = !online || agent.status === 'Running';
  $('permissions-dialog').showModal(); $('sandbox-hint').textContent = 'Checking sandbox…';
  try {sandboxHint((await api('permissions')).sandbox);} catch(e) {$('sandbox-hint').textContent = e.message;}
};
$('sandbox-refresh').onclick = async () => { $('sandbox-refresh').disabled = true; try {sandboxHint(await api('sandbox/refresh', {}));} catch(e) {error(e.message);} finally {$('sandbox-refresh').disabled = false;} };
$('cancel-permissions').onclick = () => $('permissions-dialog').close();
$('permissions-form').onsubmit = async event => {
  event.preventDefault(); const id = editingPermissions, p = {tools:{}};
  for(const key of ['files','shell','mcp']) p[key] = $('permission-' + key).value;
  p.spawn = $('permission-spawn').value === 'true';
  const peers = $('permission-peers').value.trim(); p.peers = !peers ? null : peers === 'none' ? [] : peers.split(',').map(s => s.trim()).filter(Boolean);
  for(const select of $('permission-tools').querySelectorAll('select')) if(select.value) p.tools[select.dataset.tool] = select.value;
  $('save-permissions').disabled = true;
  try {updateAgent(await api(`agents/${id}/permissions`, {permissions:p})); $('permissions-dialog').close(); render();} catch(e) {error(e.message);} finally {$('save-permissions').disabled = !online;}
};
$('auth').onclick = () => $('auth-dialog').showModal(); $('cancel-auth').onclick = () => $('auth-dialog').close();
$('auth-form').onsubmit = event => {event.preventDefault(); token = $('token').value; $('token').value = ''; $('auth-dialog').close(); connect();};
$('refresh-workflows').onclick = async () => {try {workflows = await api('workflows'); renderWorkflows();} catch(e) {error(e.message);} };
/* ---------- Page router: agent workspace + sidebar sections ---------- */
const PAGES = ['agent','artifacts','schedules','notifications','approvals','models','search','workflows','archive'];
let schedules = [], notifications = [], approvals = null, modelOverview = null, noteFilter = '', editingSchedule = null, approvalTimer = null, previewTimer = null;
function pageFromHash() { const name = location.hash.slice(1); return PAGES.includes(name) && name !== 'agent' ? name : 'agent'; }
function showPage(name) {
  if(name !== 'artifacts') closeViewer();
  page = name;
  for(const p of PAGES) $(p + '-page').hidden = p !== name;
  for(const link of document.querySelectorAll('.side-nav a')) { if(link.dataset.page === name) link.setAttribute('aria-current', 'page'); else link.removeAttribute('aria-current'); }
  if(name !== 'agent' && location.hash !== '#' + name) history.pushState(null, '', '#' + name);
  if(name === 'agent' && location.hash) history.pushState(null, '', location.pathname);
  if(name === 'agent') scheduleOutput();
  if(name === 'artifacts') { renderArtifacts(); loadArtifacts(); }
  if(name === 'schedules') renderSchedules();
  if(name === 'notifications') renderNotifications();
  if(name === 'approvals') loadApprovals();
  if(name === 'models') loadModels2();
  if(name === 'search') { fillAgentSelect($('search-agent'), 'All agents'); $('search-input').focus(); }
  if(name === 'workflows') renderWorkflows();
  if(name === 'archive') renderArchive();
  syncAside();
}
for(const link of document.querySelectorAll('.side-nav a')) link.onclick = event => { event.preventDefault(); showPage(link.dataset.page); };
window.addEventListener('popstate', () => { const want = pageFromHash(); if(want !== page) showPage(want); });
function when(ts) { return ts ? new Date(ts * 1000).toLocaleString([], {weekday:'short', month:'short', day:'numeric', hour:'numeric', minute:'2-digit'}) : '—'; }
function ago(ts) { const s = Date.now() / 1000 - ts; return s < 60 ? 'just now' : s < 3600 ? Math.floor(s / 60) + ' min ago' : s < 86400 ? Math.floor(s / 3600) + ' h ago' : when(ts); }
function fillAgentSelect(select, blank) { const current = select.value; select.replaceChildren(...(blank ? [new Option(blank, '')] : []), ...agents.map(a => new Option(a.id, a.id))); if([...select.options].some(o => o.value === current)) select.value = current; }
function badge(id, value, alert) { $(id).textContent = value ? String(value) : ''; $(id).classList.toggle('alert', !!alert && !!value); }
function updateNav() {
  badge('schedule-count', schedules.filter(s => s.enabled).length);
  badge('notification-count', notifications.filter(n => !n.read).length, true);
  badge('workflow-count', workflows.filter(w => w.status !== 'done' && w.status !== 'killed').length);
  badge('archive-count', agents.filter(a => a.archived).length);
  badge('approval-count', agents.filter(a => a.status === 'Blocked' && ['permission','permission_denied','uncertain_tool'].includes(a.hand?.kind)).length, true);
}
function onSectionEvent(item) {
  if(item.event === 'schedule') { const i = schedules.findIndex(s => s.id === item.data.id); if(item.data.deleted) { if(i >= 0) schedules.splice(i, 1); } else if(i < 0) schedules.push(item.data); else schedules[i] = item.data; updateNav(); if(page === 'schedules') renderSchedules(); }
  if(item.event === 'notification') { notifications.push(item.data); notifications = notifications.slice(-200); updateNav(); if(page === 'notifications') renderNotifications(); desktopAlert(item.data); }
  if(item.event === 'notifications_read') { if(item.data.cleared) notifications = []; else for(const n of notifications) if(!item.data.ids || item.data.ids.includes(n.id)) n.read = true; updateNav(); if(page === 'notifications') renderNotifications(); }
  if(item.agent === selected && page === 'agent' && ['status','turn_end','tool_result'].includes(item.event)) { if(item.event === 'status') renderInspector(); scheduleDetails(); }
  if(item.event === 'status' && page === 'archive') renderArchive();
  if(item.event === 'status') { updateNav(); if(page === 'approvals') { clearTimeout(approvalTimer); approvalTimer = setTimeout(loadApprovals, 300); } }
}

/* ---------- Schedules ---------- */
const DAYS = ['Sun','Mon','Tue','Wed','Thu','Fri','Sat'];
function pad(n) { return String(n).padStart(2, '0'); }
function clock(h, m) { const d = new Date(); d.setHours(+h, +m, 0, 0); return d.toLocaleTimeString([], {hour:'numeric', minute:'2-digit'}); }
function cronForm(cron) {
  let m;
  if((m = cron.match(/^\*\/(\d+) \* \* \* \*$/))) return {kind:'minutes', every:+m[1]};
  if((m = cron.match(/^(\d+) \* \* \* \*$/))) return {kind:'hourly', minute:+m[1]};
  if((m = cron.match(/^(\d+) (\d+) \* \* \*$/))) return {kind:'daily', time:pad(m[2]) + ':' + pad(m[1])};
  if((m = cron.match(/^(\d+) (\d+) \* \* 1-5$/))) return {kind:'weekdays', time:pad(m[2]) + ':' + pad(m[1])};
  if((m = cron.match(/^(\d+) (\d+) \* \* ([0-7](?:,[0-7])*)$/))) return {kind:'weekly', time:pad(m[2]) + ':' + pad(m[1]), days:m[3].split(',').map(d => +d % 7)};
  if((m = cron.match(/^(\d+) (\d+) (\d+) \* \*$/))) return {kind:'monthly', time:pad(m[2]) + ':' + pad(m[1]), dom:+m[3]};
  return {kind:'custom', cron};
}
function describe(s) {
  if(s.at) return 'Once · ' + when(s.at);
  const f = cronForm(s.cron), t = f.time ? clock(...f.time.split(':')) : '';
  return f.kind === 'minutes' ? `Every ${f.every} minute${f.every === 1 ? '' : 's'}` : f.kind === 'hourly' ? `Every hour at :${pad(f.minute)}` : f.kind === 'daily' ? 'Every day at ' + t
    : f.kind === 'weekdays' ? 'Weekdays at ' + t : f.kind === 'weekly' ? `Every ${f.days.map(d => DAYS[d]).join(', ')} at ${t}` : f.kind === 'monthly' ? `Monthly on day ${f.dom} at ${t}` : 'Cron · ' + s.cron;
}
function renderSchedules() {
  const list = $('schedule-list'); list.replaceChildren();
  const active = schedules.filter(s => s.enabled).length;
  $('schedules-subtitle').textContent = schedules.length ? `${schedules.length} schedule${schedules.length === 1 ? '' : 's'} · ${active} active · times use this computer’s clock` : 'Send a task to an agent on a timetable, like cron.';
  if(!schedules.length) { const empty = el('div', undefined, 'empty-card'); empty.append(el('h2', 'No schedules yet'), el('p', 'Create one to have an agent run a task every morning, every hour, on weekdays, or once at a set time.', 'muted')); const b = el('button', '＋ New schedule'); b.onclick = () => openSchedule(); empty.append(b); list.append(empty); return; }
  const sorted = [...schedules].sort((a, b) => (b.enabled - a.enabled) || ((a.next_run || Infinity) - (b.next_run || Infinity)));
  for(const s of sorted) {
    const card = el('div', undefined, 'card schedule' + (s.enabled ? '' : ' paused'));
    const head = el('div', undefined, 'card-head');
    head.append(el('strong', s.name), el('span', s.enabled ? 'Active' : (s.at && s.last_run ? 'Done' : 'Paused'), 'pill ' + (s.enabled ? 'on' : 'off')));
    const last = s.runs[s.runs.length - 1];
    card.append(head, el('p', describe(s), 'schedule-when'), el('p', '→ ' + s.agent + ' · “' + s.message.slice(0, 140) + (s.message.length > 140 ? '…' : '') + '”', 'muted'),
      el('p', (s.next_run ? 'Next: ' + when(s.next_run) : 'Not scheduled') + (last ? ' · Last: ' + ago(last.at) + (last.status === 'failed' ? ' (failed: ' + last.error + ')' : '') : ''), 'card-meta' + (last?.status === 'failed' ? ' failed' : '')));
    const actions = el('div', undefined, 'card-actions');
    const run = el('button', 'Run now'), toggle = el('button', s.enabled ? 'Pause' : 'Resume'), edit = el('button', 'Edit'), del = el('button', 'Delete', 'danger');
    run.onclick = () => scheduleAction(() => api(`schedules/${s.id}/run`, {}), 'Sent to ' + s.agent);
    toggle.onclick = () => scheduleAction(() => api(`schedules/${s.id}`, {enabled: !s.enabled}));
    toggle.disabled = !s.enabled && s.at && s.at * 1000 < Date.now();
    if(toggle.disabled) toggle.title = 'Edit the time to run this again';
    edit.onclick = () => openSchedule(s);
    del.onclick = () => { if(confirm(`Delete schedule “${s.name}”?`)) scheduleAction(() => api(`schedules/${s.id}/delete`, {})); };
    actions.append(run, toggle, edit, del); card.append(actions); list.append(card);
  }
}
async function scheduleAction(call, done) { try { const r = await call(); if(r && r.id && !r.deleted) onSectionEvent({event:'schedule', data:r}); if(done) toast(done); } catch(e) { error(e.message); } }
function toast(text) { $('error').textContent = text; $('error').hidden = false; $('error').classList.add('ok'); setTimeout(() => { $('error').hidden = true; $('error').classList.remove('ok'); }, 2500); }
function syncKind() {
  const kind = $('sch-kind').value;
  for(const node of $('schedule-form').querySelectorAll('[data-for]')) node.hidden = !node.dataset.for.split(' ').includes(kind);
  $('sch-at').required = kind === 'once'; $('sch-cron').required = kind === 'custom';
  previewSchedule();
}
function buildTiming() {
  const kind = $('sch-kind').value, [h, m] = ($('sch-time').value || '09:00').split(':').map(Number);
  if(kind === 'once') { if(!$('sch-at').value) throw new Error('Pick a date and time.'); return {at: new Date($('sch-at').value).getTime() / 1000}; }
  if(kind === 'minutes') { const n = Math.min(59, Math.max(1, +$('sch-every').value || 15)); return {cron: `*/${n} * * * *`}; }
  if(kind === 'hourly') return {cron: `${Math.min(59, Math.max(0, +$('sch-minute').value || 0))} * * * *`};
  if(kind === 'daily') return {cron: `${m} ${h} * * *`};
  if(kind === 'weekdays') return {cron: `${m} ${h} * * 1-5`};
  if(kind === 'weekly') { const days = [...$('schedule-form').querySelectorAll('.days input:checked')].map(i => i.value); if(!days.length) throw new Error('Pick at least one day.'); return {cron: `${m} ${h} * * ${days.join(',')}`}; }
  if(kind === 'monthly') return {cron: `${m} ${h} ${Math.min(31, Math.max(1, +$('sch-dom').value || 1))} * *`};
  const cron = $('sch-cron').value.trim(); if(!cron) throw new Error('Enter a cron expression.'); return {cron};
}
function previewSchedule() {
  clearTimeout(previewTimer);
  previewTimer = setTimeout(async () => {
    let timing; try { timing = buildTiming(); } catch(e) { $('sch-preview').textContent = e.message; return; }
    if(timing.at) { $('sch-preview').textContent = timing.at * 1000 < Date.now() ? 'That time has already passed.' : 'Runs once: ' + when(timing.at); return; }
    try { const r = await api('schedules/preview?cron=' + encodeURIComponent(timing.cron)); $('sch-preview').textContent = describe({cron: timing.cron}) + ' · next: ' + r.next.map(when).join(' · '); }
    catch(e) { $('sch-preview').textContent = e.message; }
  }, 250);
}
function openSchedule(s = null) {
  if(!agents.length) { error('Create an agent first, then schedule work for it.'); return; }
  editingSchedule = s; fillAgentSelect($('sch-agent'));
  $('schedule-title').textContent = s ? 'Edit schedule' : 'New schedule'; $('save-schedule').textContent = s ? 'Save changes' : 'Create schedule';
  $('sch-name').value = s?.name || ''; $('sch-message').value = s?.message || ''; $('sch-enabled').checked = s ? s.enabled || !!s.at : true;
  $('sch-agent').value = s?.agent || selected || agents[0].id;
  const soon = new Date(Date.now() + 3600e3); soon.setMinutes(0, 0, 0);
  const local = d => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
  $('sch-at').value = local(s?.at ? new Date(s.at * 1000) : soon); $('sch-time').value = '09:00'; $('sch-every').value = 15; $('sch-minute').value = 0; $('sch-dom').value = 1; $('sch-cron').value = '';
  for(const box of $('schedule-form').querySelectorAll('.days input')) box.checked = box.value === '1';
  let kind = 'daily';
  if(s?.at) kind = 'once';
  else if(s?.cron) { const f = cronForm(s.cron); kind = f.kind; if(f.time) $('sch-time').value = f.time; if(f.every) $('sch-every').value = f.every; if(f.minute !== undefined) $('sch-minute').value = f.minute; if(f.dom) $('sch-dom').value = f.dom; if(f.cron) $('sch-cron').value = f.cron; if(f.days) for(const box of $('schedule-form').querySelectorAll('.days input')) box.checked = f.days.includes(+box.value); }
  $('sch-kind').value = kind; syncKind(); $('schedule-dialog').showModal(); $('sch-name').focus();
}
$('new-schedule').onclick = () => openSchedule();
$('cancel-schedule').onclick = () => $('schedule-dialog').close();
$('sch-kind').onchange = syncKind;
$('schedule-form').oninput = event => { if(event.target.id !== 'sch-name' && event.target.id !== 'sch-message') previewSchedule(); };
$('schedule-form').onsubmit = async event => {
  event.preventDefault();
  try {
    const timing = buildTiming(), body = {name: $('sch-name').value.trim(), agent: $('sch-agent').value, message: $('sch-message').value, enabled: $('sch-enabled').checked, cron: timing.cron || null, at: timing.at || null};
    $('save-schedule').disabled = true;
    const saved = editingSchedule ? await api(`schedules/${editingSchedule.id}`, body) : await api('schedules', body);
    onSectionEvent({event:'schedule', data:saved}); $('schedule-dialog').close(); toast(editingSchedule ? 'Schedule updated' : 'Schedule created');
  } catch(e) { error(e.message); } finally { $('save-schedule').disabled = false; }
};

/* ---------- Notifications ---------- */
const NOTE_ICONS = {approval:'✓', attention:'🙋', error:'⚠', done:'○', reply:'↩', schedule:'◷'};
function renderNotifications() {
  const list = $('notification-list'); list.replaceChildren();
  const unread = notifications.filter(n => !n.read).length;
  $('notifications-subtitle').textContent = notifications.length ? `${unread} unread · ${notifications.length} total` : 'Approvals, questions, errors, replies and schedule runs appear here.';
  for(const b of document.querySelectorAll('#notifications-page .filters button')) b.setAttribute('aria-pressed', String(b.dataset.filter === noteFilter));
  updateDesktopButton();
  const shown = [...notifications].reverse().filter(n => !noteFilter || (noteFilter === 'unread' ? !n.read : n.kind === noteFilter));
  if(!shown.length) { list.append(el('p', notifications.length ? 'Nothing matches this filter.' : 'All caught up.', 'muted')); return; }
  for(const n of shown) {
    const row = el('button', undefined, 'note ' + n.kind + (n.read ? '' : ' unread'));
    const icon = el('span', NOTE_ICONS[n.kind] || '•', 'note-icon'); icon.setAttribute('aria-hidden', 'true');
    const text = el('span', undefined, 'note-text'); text.append(el('strong', n.title), el('span', n.body, 'note-body'));
    row.append(icon, text, el('span', ago(n.time), 'note-time'));
    row.onclick = async () => {
      if(!n.read) { n.read = true; updateNav(); api('notifications/read', {ids:[n.id]}).catch(() => {}); }
      if(n.kind === 'approval') showPage('approvals'); else if(n.kind === 'schedule' || (n.kind === 'error' && n.ref?.startsWith('s-'))) showPage('schedules'); else if(n.agent && agents.some(a => a.id === n.agent)) choose(n.agent); else renderNotifications();
    };
    list.append(row);
  }
}
for(const b of document.querySelectorAll('#notifications-page .filters button')) b.onclick = () => { noteFilter = b.dataset.filter; renderNotifications(); };
$('read-all').onclick = async () => { try { await api('notifications/read', {}); for(const n of notifications) n.read = true; updateNav(); renderNotifications(); } catch(e) { error(e.message); } };
$('clear-notifications').onclick = async () => { if(!notifications.length || !confirm('Clear all notifications?')) return; try { await api('notifications/clear', {}); notifications = []; updateNav(); renderNotifications(); } catch(e) { error(e.message); } };
function updateDesktopButton() { const b = $('desktop-alerts'); if(!('Notification' in window)) { b.hidden = true; return; } b.textContent = Notification.permission === 'granted' ? 'Desktop alerts on' : Notification.permission === 'denied' ? 'Desktop alerts blocked' : 'Enable desktop alerts'; b.disabled = Notification.permission !== 'default'; }
$('desktop-alerts').onclick = async () => { try { await Notification.requestPermission(); } catch(_) {} updateDesktopButton(); };
function desktopAlert(n) { try { if('Notification' in window && Notification.permission === 'granted' && (document.hidden || page !== 'notifications') && ['approval','attention','error','schedule','done'].includes(n.kind)) new Notification('Orcha · ' + n.title, {body: n.body, tag: n.id}); } catch(_) {} }

/* ---------- Approvals ---------- */
async function loadApprovals() { try { approvals = await api('approvals'); renderApprovals(); } catch(e) { if(page === 'approvals') error(e.message); } }
function renderApprovals() {
  const pending = $('approval-pending'), history = $('approval-history'); pending.replaceChildren(); history.replaceChildren();
  if(!approvals) { pending.append(el('p', 'Loading…', 'muted')); return; }
  $('approvals-subtitle').textContent = `${approvals.pending.length} waiting · ${approvals.history.length} recent decision${approvals.history.length === 1 ? '' : 's'}`;
  if(!approvals.pending.length) pending.append(el('p', 'Nothing is waiting for approval.', 'muted'));
  for(const item of approvals.pending) {
    const card = el('div', undefined, 'card approval');
    const head = el('div', undefined, 'card-head');
    head.append(el('strong', item.agent + ' → ' + (item.tool?.name || 'tool')), el('span', item.kind === 'permission' ? 'Needs approval' : item.kind === 'permission_denied' ? 'Blocked' : 'Interrupted', 'pill ' + (item.kind === 'permission' ? 'warn' : 'off')));
    card.append(head, el('p', item.reason || '', 'muted'));
    if(item.tool?.args) card.append(el('pre', JSON.stringify(item.tool.args, null, 2), 'code'));
    const actions = el('div', undefined, 'card-actions');
    const decide = (action, text) => async () => { for(const b of actions.querySelectorAll('button')) b.disabled = true; try { updateAgent(await api(`agents/${item.agent}/answer`, {text, action, request_id: item.tool?.request_id || null})); render(); toast(action === 'approve' ? 'Approved once' : action === 'deny' ? 'Denied' : 'Resolved'); } catch(e) { error(e.message); } loadApprovals(); };
    if(item.kind === 'permission') { const ok = el('button', 'Approve once', 'primary'), no = el('button', 'Deny', 'danger'); ok.onclick = decide('approve', 'Operator approved this tool call once.'); no.onclick = decide('deny', 'Operator denied this tool call.'); actions.append(ok, no); }
    else { const retry = el('button', item.kind === 'permission_denied' ? 'Retry' : 'Retry tool'), skip = el('button', 'Skip'); retry.onclick = decide('retry', 'Operator chose retry from Approvals.'); skip.onclick = decide('skip', 'Operator chose to skip this tool call from Approvals.'); actions.append(retry, skip); }
    const open = el('button', 'Open agent'); open.onclick = () => choose(item.agent); actions.append(open);
    card.append(actions); pending.append(card);
  }
  if(!approvals.history.length) history.append(el('p', 'No decisions recorded yet.', 'muted'));
  for(const h of approvals.history) {
    const row = el('div', undefined, 'history-row');
    const label = {approve:'Approved', deny:'Denied', retry:'Retried', skip:'Skipped', blocked:'Blocked by policy'}[h.decision] || h.decision;
    row.append(el('span', label, 'pill ' + (h.decision === 'approve' ? 'on' : h.decision === 'deny' || h.decision === 'blocked' ? 'bad' : 'off')), el('span', h.agent + (h.tool ? ' → ' + h.tool : ''), 'history-what'), el('span', h.time ? when(h.time) : 'earlier', 'note-time'));
    if(h.note) row.title = h.note;
    history.append(row);
  }
}
$('refresh-approvals').onclick = loadApprovals;

/* ---------- Models ---------- */
async function loadModels2() {
  $('models-subtitle').textContent = 'Loading…';
  try { modelOverview = await api('models/overview'); renderModels(); } catch(e) { $('models-subtitle').textContent = e.message; }
}
function renderModels() {
  const o = modelOverview; if(!o) return;
  $('models-subtitle').textContent = `${o.default.provider} · default ${o.default.model}` + (o.catalog.error ? ' · ' + o.catalog.error : ` · ${o.catalog.models.length} available`);
  badge('model-count', '');
  const grid = $('model-default'); grid.replaceChildren();
  for(const [label, value] of [['Provider', o.default.provider], ['Default model', o.default.model], ['Endpoint', o.default.base_url], ['Context', o.default.context_tokens.toLocaleString() + ' tokens'], ['Max output', o.default.max_tokens.toLocaleString() + ' tokens']]) { const cell = el('div', undefined, 'info'); cell.append(el('span', label, 'info-label'), el('span', value, 'info-value')); grid.append(cell); }
  grid.append(el('p', 'The default model and provider come from config.json. Change an agent’s model below; it applies from the agent’s next turn.', 'muted info-note'));
  const rows = $('model-agents'); rows.replaceChildren();
  if(!o.agents.length) rows.append(el('p', 'No agents yet.', 'muted'));
  for(const a of o.agents) { const row = el('div', undefined, 'history-row'); const change = el('button', 'Change model'); change.onclick = () => openModel(a.id); row.append(el('strong', a.id, 'history-what'), el('span', a.model + (a.model === o.default.model ? ' · default' : ''), 'model-name'), change); rows.append(row); }
  renderCatalog();
}
function renderCatalog() {
  const o = modelOverview, q = $('catalog-filter').value.trim().toLowerCase(), list = $('model-catalog'); list.replaceChildren();
  const models = o.catalog.models.filter(m => !q || m.toLowerCase().includes(q));
  $('catalog-count').textContent = o.catalog.models.length ? `(${o.catalog.models.length})` : '';
  if(o.catalog.error) list.append(el('p', o.catalog.error, 'muted'));
  else if(!models.length) list.append(el('p', 'No models match.', 'muted'));
  const used = new Set(o.agents.map(a => a.model));
  for(const m of models.slice(0, 500)) list.append(el('span', m, 'chip' + (m === o.default.model ? ' default' : used.has(m) ? ' used' : '')));
}
$('catalog-filter').oninput = renderCatalog;
$('refresh-models').onclick = loadModels2;
$('model-form').addEventListener('submit', () => setTimeout(() => { if(page === 'models') loadModels2(); }, 400));

/* ---------- Search ---------- */
function highlight(text, query) {
  const out = el('span'), lower = text.toLowerCase(), q = query.toLowerCase(); let at = 0, i;
  while(q && (i = lower.indexOf(q, at)) >= 0) { out.append(text.slice(at, i), el('mark', text.slice(i, i + q.length))); at = i + q.length; }
  out.append(text.slice(at)); return out;
}
$('search-form').onsubmit = async event => {
  event.preventDefault();
  const q = $('search-input').value.trim(), agent = $('search-agent').value, files = $('search-files').checked, box = $('search-results');
  box.replaceChildren(el('p', 'Searching…', 'muted'));
  try {
    const r = await api(`search?q=${encodeURIComponent(q)}&files=${files}` + (agent ? '&agent=' + encodeURIComponent(agent) : ''));
    box.replaceChildren();
    $('search-subtitle').textContent = `${r.results.length}${r.truncated ? '+' : ''} result${r.results.length === 1 ? '' : 's'} for “${r.query}”` + (agent ? ' in ' + agent : ' across all agents');
    if(!r.results.length) { box.append(el('p', 'No matches. Try a shorter or different phrase.', 'muted')); return; }
    for(const hit of r.results) {
      const card = el('div', undefined, 'card hit');
      const head = el('div', undefined, 'card-head');
      const kind = hit.type === 'artifact' ? 'File' : hit.role === 'tool' ? 'Tool · ' + (hit.tool || 'result') : hit.role === 'user' ? 'Message' : 'Reply';
      head.append(el('span', kind, 'pill off'), el('strong', hit.type === 'artifact' ? hit.agent + ' / ' + hit.path + (hit.line ? ':' + hit.line : '') : hit.agent), el('span', hit.time ? when(hit.time) : hit.type === 'message' && !hit.turn ? 'in inbox' : 'earlier', 'note-time'));
      const snip = el('p', undefined, 'snippet'); snip.append(highlight(hit.snippet, r.query));
      const actions = el('div', undefined, 'card-actions');
      if(hit.type === 'artifact') { const open = el('button', 'Open file'); open.onclick = () => { showPage('artifacts'); openArtifact({agent: hit.agent, path: hit.path, bytes: hit.bytes}); }; actions.append(open); }
      else { const more = el('button', 'Show full message'), full = el('pre', undefined, 'code'); full.hidden = true; full.append(highlight(hit.content, r.query)); more.onclick = () => { full.hidden = !full.hidden; more.textContent = full.hidden ? 'Show full message' : 'Hide'; }; const open = el('button', 'Open agent'); open.onclick = () => choose(hit.agent); actions.append(more, open); card.append(head, snip, actions, full); box.append(card); continue; }
      card.append(head, snip, actions); box.append(card);
    }
  } catch(e) { box.replaceChildren(el('p', e.message, 'muted')); }
};

/* ---------- Agent inspector (right panel) ---------- */
let details = null, detailsFor = null, detailsTimer = null, detailsRequest = 0;
function scheduleDetails(delay = 300) { clearTimeout(detailsTimer); detailsTimer = setTimeout(loadDetails, delay); }
function syncAside() {
  const show = page === 'agent' && !!agents.find(a => a.id === selected);
  $('inspector').hidden = !show; $('overview').hidden = show;
  document.querySelector('main').classList.toggle('panel-hidden', panelHidden && page === 'agent');
  if(show && detailsFor !== selected) { details = null; detailsFor = selected; renderInspector(); scheduleDetails(0); }
}
async function loadDetails() {
  const id = selected, request = ++detailsRequest;
  if(!id || !online || page !== 'agent') return;
  try { const d = await api(`agents/${encodeURIComponent(id)}/details`); if(request === detailsRequest && id === selected) { details = d; detailsFor = id; renderInspector(); } }
  catch(e) { if(request === detailsRequest && id === selected) { details = {error: e.message}; renderInspector(); } }
}
function kfmt(n) { return n >= 1000 ? (n / 1000).toFixed(n >= 10000 ? 0 : 1) + 'k' : String(n); }
const collapsed = new Set(['Tools']);  // In-memory only, per the pure-client rule.
let panelHidden = false;
function section(title, extra) {
  const box = el('details', undefined, 'insp-section'); box.open = !collapsed.has(title);
  const head = el('summary', undefined, 'insp-head'); const label = el('h3'); label.append(el('span', '▸', 'chevron'), ' ' + title); head.append(label);
  if(extra) { extra.addEventListener('click', e => e.preventDefault()); head.append(extra); }
  box.append(head);
  box.addEventListener('toggle', () => { if(box.open) collapsed.delete(title); else collapsed.add(title); });
  return box;
}
function setPanel(hidden) {
  panelHidden = hidden; document.querySelector('main').classList.toggle('panel-hidden', hidden && page === 'agent');
  const label = hidden ? 'Show details panel' : 'Hide details panel';
  $('toggle-panel').hidden = !hidden;
  $('toggle-panel').setAttribute('aria-expanded', String(!hidden)); $('toggle-panel').setAttribute('aria-label', label); $('toggle-panel').title = label;
}
function stat(label, value) { const cell = el('div', undefined, 'insp-stat'); cell.append(el('span', label, 'info-label'), el('span', value, 'insp-value')); return cell; }
async function inspectorCall(path, body, done) {
  try { const result = await api(path, body); if(result && result.id && result.revision !== undefined) updateAgent(result); render(); if(done) toast(done); }
  catch(e) { error(e.message); }
  scheduleDetails(0);
}
function renderInspector() {
  const box = $('inspector'), scroll = box.parentElement.scrollTop, open = new Set([...box.querySelectorAll('details.run[open]')].map(d => d.dataset.key)); box.replaceChildren();
  requestAnimationFrame(() => { box.parentElement.scrollTop = scroll; });
  const agent = agents.find(a => a.id === selected); if(!agent) return;
  const info = activity(agent);
  // Header + controls
  const head = el('div', undefined, 'insp-title');
  const name = el('h2', agent.id); const status = el('div', undefined, 'agent-status'); status.append(dot(info.tone, info.hint), el('span', info.label));
  head.append(name, status, el('p', `${agent.kind === 'task' ? 'One-shot task' : 'Persistent agent'}${agent.skill ? ' · skill ' + agent.skill : ''}${agent.permissions?.parent_id ? ' · child of ' + agent.permissions.parent_id : ''}`, 'muted'));
  const controls = el('div', undefined, 'insp-controls');
  if(agent.archived) { const restore = el('button', 'Restore', 'primary'); restore.onclick = () => inspectorCall(`agents/${agent.id}/unarchive`, {}, 'Restored'); controls.append(restore); }
  else {
    const pause = el('button', agent.paused ? '▶ Resume' : '❚❚ Pause'); pause.onclick = () => inspectorCall(`agents/${agent.id}/${agent.paused ? 'resume' : 'pause'}`, {}, agent.paused ? 'Resumed' : 'Paused · new messages will wait');
    pause.title = agent.paused ? 'Start working again, including queued messages' : 'Stop working now; incoming messages wait until you resume';
    const end = el('button', '■ End session'); end.title = 'Stop current work. The agent keeps its memory and can be woken later.'; end.disabled = agent.status === 'Done'; end.onclick = () => inspectorCall(`agents/${agent.id}/stop`, {}, 'Session ended');
    const archive = el('button', 'Archive', 'danger'); archive.title = 'Stop the agent, pause its schedules and move it to the Archive'; archive.onclick = () => { if(confirm(`Archive ${agent.id}? It stops, its schedules pause, and it moves to the Archive. You can restore it later.`)) inspectorCall(`agents/${agent.id}/archive`, {}, 'Archived'); };
    if(['Done','Error','Refused'].includes(agent.status) && !agent.paused && !agent.hand) { const wake = el('button', '↑ Wake', 'primary'); wake.title = agent.status === 'Done' ? 'Start again with its memory intact' : 'Retry after the error'; wake.onclick = () => inspectorCall(`agents/${agent.id}/wake`, {}, 'Woken'); controls.append(wake); }
    controls.append(pause, end, archive);
  }
  for(const b of controls.querySelectorAll('button')) b.disabled ||= !online;
  const hide = el('button', undefined, 'icon-button panel-close'); hide.innerHTML = $('toggle-panel').innerHTML; hide.title = 'Hide details panel'; hide.setAttribute('aria-label', 'Hide details panel'); hide.onclick = () => setPanel(true); head.prepend(hide);
  head.append(controls); box.append(head);
  if(!details) { box.append(el('p', 'Loading details…', 'muted')); return; }
  if(details.error) { box.append(el('p', details.error, 'muted')); return; }
  const d = details, locked = agent.status === 'Running';

  // Activity
  const act = section('Activity'), grid = el('div', undefined, 'insp-grid');
  grid.append(stat('Status', agent.archived ? 'Archived' : agent.paused ? 'Paused' : agent.status === 'Running' ? 'Working' : agent.status === 'Sleeping' ? 'Idle' : info.label),
    stat('Created', d.activity.created_at ? ago(d.activity.created_at) : '—'), stat('Last active', d.activity.last_active ? ago(d.activity.last_active) : 'never'),
    stat('Runs', String(d.activity.turns)), stat('Model steps', String(d.activity.steps)), stat('Queued', String(d.activity.pending_messages)));
  act.append(grid); box.append(act);

  // Model + context
  const modelBtn = el('button', 'Change', 'link'); modelBtn.onclick = () => openModel(agent.id);
  const model = section('Model', modelBtn); model.append(el('p', agent.model, 'model-name'), el('p', agent.model_provider, 'muted small'));
  const ctx = d.context, pct = Math.min(100, Math.round(ctx.used_tokens / ctx.limit_tokens * 100));
  const bar = el('div', undefined, 'meter'); const fill = el('span'); fill.style.width = pct + '%'; if(pct > 75) fill.className = 'high'; bar.append(fill); bar.setAttribute('role', 'meter'); bar.setAttribute('aria-valuenow', String(pct)); bar.setAttribute('aria-label', 'Context window used');
  model.append(el('div', 'Context window', 'info-label spaced'), bar, el('p', `≈ ${kfmt(ctx.used_tokens)} of ${kfmt(ctx.limit_tokens)} tokens (${pct}%)`, 'small'),
    el('p', `${ctx.turns_in_memory} step${ctx.turns_in_memory === 1 ? '' : 's'} in memory · ${ctx.summarized ? 'older work summarized' : 'nothing summarized yet'}${ctx.compactions ? ' · ' + ctx.compactions + ' compaction' + (ctx.compactions === 1 ? '' : 's') : ''}`, 'muted small'));
  box.append(model);

  // Permission mode
  const adv = el('button', 'Advanced', 'link'); adv.onclick = () => $('change-permissions').click();
  const perm = section('Permission mode', adv);
  const modes = el('div', undefined, 'modes'); modes.setAttribute('role', 'radiogroup');
  for(const [key, mode] of Object.entries(d.permissions.modes)) {
    const option = el('button', undefined, 'mode' + (d.permissions.mode === key ? ' selected' : '')); option.setAttribute('role', 'radio'); option.setAttribute('aria-checked', String(d.permissions.mode === key));
    option.append(el('strong', mode.label), el('span', mode.description)); option.disabled = locked || !online || agent.archived;
    option.onclick = () => { if(d.permissions.mode !== key) inspectorCall(`agents/${agent.id}/permission-mode`, {mode: key}, 'Permission mode: ' + mode.label); };
    modes.append(option);
  }
  perm.append(modes);
  if(d.permissions.mode === 'custom') perm.append(el('p', 'Custom rules are set. Choose a mode to replace them, or use Advanced.', 'muted small'));
  if(d.permissions.parent_id) perm.append(el('p', 'Also limited by parent agent ' + d.permissions.parent_id + '.', 'muted small'));
  if(locked) perm.append(lockHint(agent));
  box.append(perm);

  // Tools
  const tools = section('Tools'), list = el('div', undefined, 'tool-list');
  let group = null;
  for(const tool of d.tools) {
    const g = tool.server ? 'MCP · ' + tool.server : 'Built-in';
    if(g !== group) { group = g; list.append(el('div', g, 'info-label spaced')); }
    const row = el('div', undefined, 'tool-row' + (tool.effective === 'deny' ? ' off' : ''));
    const label = el('span', tool.name.replace(/^mcp_[^_]+_/, ''), 'tool-name'); label.title = tool.description;
    const select = el('select'); select.setAttribute('aria-label', 'Rule for ' + tool.name);
    for(const [value, text] of [['', 'Default · ' + (tool.override ? '' : tool.effective)], ['allow','Allow'], ['ask','Ask first'], ['deny','Off']]) select.add(new Option(text.replace(' · ', tool.override ? '' : ' · ').replace(/ · $/, ''), value));
    select.value = tool.override || ''; select.disabled = locked || !online || agent.archived;
    if(tool.override && tool.effective !== tool.override) select.title = 'Effective: ' + tool.effective + ' (a stricter setting applies)';
    select.onchange = () => { const p = structuredClone(d.permissions.policy); if(select.value) p.tools[tool.name] = select.value; else delete p.tools[tool.name]; inspectorCall(`agents/${agent.id}/permissions`, {permissions: p}, tool.name + ': ' + (select.value || 'default')); };
    row.append(label, select); list.append(row);
  }
  tools.append(list);
  if(locked) tools.append(lockHint(agent));
  box.append(tools);

  // MCP servers
  const add = el('button', '+ Add', 'link'); add.onclick = () => openMcp(agent.id);
  const mcp = section('MCP servers', add);
  if(!d.mcp.length) mcp.append(el('p', 'No MCP servers yet. Add one to give agents extra tools, like a filesystem, browser or database.', 'muted small'));
  for(const server of d.mcp) {
    const row = el('label', undefined, 'mcp-row');
    const box2 = el('input'); box2.type = 'checkbox'; box2.checked = server.attached; box2.disabled = server.from_skill || locked || !online || agent.archived;
    box2.onchange = () => { const next = d.mcp.filter(s => s.attached && !s.from_skill && s.name !== server.name).map(s => s.name); if(box2.checked) next.push(server.name); inspectorCall(`agents/${agent.id}/mcp`, {servers: next}, (box2.checked ? 'Attached ' : 'Detached ') + server.name); };
    const text = el('span', undefined, 'mcp-text'); text.append(el('strong', server.name), el('span', server.error ? 'Error: ' + server.error : `${server.tools.length} tool${server.tools.length === 1 ? '' : 's'} · ${server.source === 'config' ? 'config.json' : 'added here'}${server.from_skill ? ' · from skill' : ''}`, 'muted small'));
    const state = dot(server.connected ? 'active' : 'error', server.connected ? 'Connected' : server.error || 'Not connected');
    row.append(box2, text, state);
    if(server.source === 'added') { const rm = el('button', '×', 'icon-button'); rm.title = 'Remove ' + server.name; rm.onclick = async e => { e.preventDefault(); if(confirm(`Remove MCP server ${server.name}? Its tools disappear for every agent.`)) { try { await api(`mcp/${server.name}/delete`, {}); toast('Removed ' + server.name); } catch(err) { error(err.message); } scheduleDetails(0); } }; row.append(rm); }
    mcp.append(row);
  }
  if(d.mcp.length) mcp.append(el('p', 'Attached servers add tools to this agent. MCP calls ask for approval unless you allow the tool above.', 'muted small'));
  box.append(mcp);

  // Run history
  const runs = section('Run history');
  if(!d.runs.length) runs.append(el('p', 'No runs yet.', 'muted small'));
  for(const run of d.runs.slice(0, 30)) {
    const item = el('details', undefined, 'run'); item.dataset.key = (run.started || '') + '|' + run.input; item.open = open.has(item.dataset.key);
    const sum = el('summary');
    const top = el('span', undefined, 'run-top'); top.append(el('span', run.started ? ago(run.started) : 'earlier', 'run-time'), el('span', run.outcome, 'pill ' + ({replied:'on', running:'warn', working:'warn', error:'bad', stopped:'off', paused:'off'}[run.outcome] || 'off')));
    sum.append(top, el('span', (run.trigger ? run.trigger + ': ' : '') + (run.input || '(continued)'), 'run-input'));
    item.append(sum);
    const meta = [`${run.steps} step${run.steps === 1 ? '' : 's'}`]; if(run.tool_calls) meta.push(`${run.tool_calls} tool call${run.tool_calls === 1 ? '' : 's'}: ${run.tools_used.join(', ')}`); if(run.started && run.ended) meta.push(Math.max(0, Math.round(run.ended - run.started)) + 's');
    item.append(el('p', meta.join(' · '), 'muted small'));
    if(run.reply) item.append(el('p', run.reply, 'run-reply'));
    if(run.error) item.append(el('p', run.error, 'run-error'));
    runs.append(item);
  }
  box.append(runs);
}
function lockHint(agent) { const p = el('p', undefined, 'lock-hint'); p.append('Working now. Pause to change access. '); const b = el('button', 'Pause', 'link'); b.onclick = () => inspectorCall(`agents/${agent.id}/pause`, {}, 'Paused'); p.append(b); return p; }

/* ---------- MCP dialog ---------- */
let mcpFor = null;
function openMcp(agentId) { mcpFor = agentId; $('mcp-form').reset(); $('mcp-timeout').value = 30; $('mcp-attach-agent').textContent = agentId; $('mcp-attach').checked = true; $('mcp-dialog').showModal(); $('mcp-name').focus(); }
$('toggle-panel').onclick = () => setPanel(!panelHidden);
$('title').onclick = () => { if(selected && panelHidden) setPanel(false); };
$('cancel-mcp').onclick = () => $('mcp-dialog').close();
$('mcp-form').onsubmit = async event => {
  event.preventDefault();
  const lines = id => $(id).value.split('\n').map(x => x.trim()).filter(Boolean), env = {};
  for(const line of lines('mcp-env')) { const i = line.indexOf('='); if(i < 1) { error('Environment lines must look like KEY=value'); return; } env[line.slice(0, i).trim()] = line.slice(i + 1); }
  const body = {name: $('mcp-name').value.trim(), command: $('mcp-command').value.trim(), args: lines('mcp-args'), env, cwd: $('mcp-cwd').value.trim() || null, timeout: +$('mcp-timeout').value || 30, trusted: $('mcp-trusted').checked};
  $('save-mcp').disabled = true; $('save-mcp').textContent = 'Connecting…';
  try {
    const server = await api('mcp', body);
    if(server.error) error(`${server.name} was added but did not connect: ${server.error}`); else toast(`${server.name} connected · ${server.tools.length} tools`);
    if($('mcp-attach').checked && mcpFor) {
      const current = (details?.mcp || []).filter(s => s.attached && !s.from_skill).map(s => s.name);
      try { updateAgent(await api(`agents/${mcpFor}/mcp`, {servers: [...current, server.name]})); } catch(e) { error('Added, but could not attach: ' + e.message); }
    }
    $('mcp-dialog').close();
  } catch(e) { error(e.message); }
  finally { $('save-mcp').disabled = false; $('save-mcp').textContent = 'Add server'; scheduleDetails(0); }
};

/* ---------- Archive page ---------- */
function renderArchive() {
  const list = $('archive-list'); list.replaceChildren();
  const archived = agents.filter(a => a.archived).sort((a, b) => (b.archived_at || 0) - (a.archived_at || 0));
  if(!archived.length) { list.append(el('p', 'No archived agents. Archive an agent from its details panel to store it here.', 'muted')); return; }
  for(const a of archived) {
    const card = el('div', undefined, 'card');
    const head = el('div', undefined, 'card-head'); head.append(el('strong', a.id), el('span', 'Archived', 'pill off'), el('span', a.archived_at ? ago(a.archived_at) : '', 'note-time'));
    card.append(head, el('p', `${a.kind === 'task' ? 'One-shot task' : 'Persistent agent'} · ${a.model} · ${a.turn_count} step${a.turn_count === 1 ? '' : 's'} in memory`, 'muted'));
    const actions = el('div', undefined, 'card-actions');
    const restore = el('button', 'Restore', 'primary'); restore.onclick = () => inspectorCall(`agents/${a.id}/unarchive`, {}, 'Restored ' + a.id);
    const view = el('button', 'View history'); view.onclick = () => choose(a.id);
    actions.append(restore, view); card.append(actions); list.append(card);
  }
}
$('refresh-workflows-page').onclick = () => $('refresh-workflows').click();

/* ---------- Artifacts page: every regular file any agent produced in its workspace ---------- */
function size(bytes) { return bytes < 1024 ? bytes + ' B' : bytes < 1048576 ? (bytes / 1024).toFixed(1) + ' KB' : (bytes / 1048576).toFixed(1) + ' MB'; }
function scheduleArtifacts() { clearTimeout(artifactTimer); artifactTimer = setTimeout(loadArtifacts, 500); }
async function loadArtifacts() {
  const request = ++artifactRequest;
  if(!online) return;
  try { const result = await api('artifacts'); if(request === artifactRequest) { artifacts = result; renderArtifacts(); } }
  catch(e) { if(request === artifactRequest && page === 'artifacts') error(e.message); }
}
function renderArtifacts() {
  const all = artifacts?.artifacts || [];
  $('artifact-count').textContent = all.length + (artifacts?.truncated ? '+' : '');
  const filter = $('artifact-filter'), current = filter.value, names = [...new Set([...agents.map(a => a.id), ...all.map(a => a.agent)])].sort();
  filter.replaceChildren(new Option('All agents', ''), ...names.map(n => new Option(n, n))); filter.value = names.includes(current) ? current : '';
  const shown = all.filter(a => !filter.value || a.agent === filter.value);
  $('artifacts-subtitle').textContent = !artifacts ? 'Loading…' : all.length ? `${shown.length} file${shown.length === 1 ? '' : 's'}${filter.value ? ' from ' + filter.value : ' from ' + new Set(all.map(a => a.agent)).size + ' agent' + (new Set(all.map(a => a.agent)).size === 1 ? '' : 's')} · newest first` : 'Files your agents create appear here.';
  const grid = $('artifact-grid'); grid.replaceChildren();
  if(!artifacts) { grid.append(el('p', 'Loading artifacts…', 'muted')); return; }
  if(!shown.length) { grid.append(el('p', all.length ? 'No artifacts from this agent yet.' : 'No artifacts yet. When an agent saves a file in its workspace (with write_file or the shell), it shows up here.', 'muted')); return; }
  for(const item of shown) {
    const card = el('button', undefined, 'artifact-card'); card.setAttribute('role', 'listitem'); card.title = 'Open ' + item.agent + ' / ' + item.path;
    const ext = item.path.includes('.') ? item.path.split('.').pop().slice(0, 6).toUpperCase() : 'FILE';
    card.append(el('span', ext + (item.uploaded ? ' · UPLOADED' : ''), 'artifact-type'), el('span', item.path, 'artifact-path'), el('span', item.agent + ' · ' + size(item.bytes) + ' · ' + new Date(item.modified * 1000).toLocaleString([], {month:'short', day:'numeric', hour:'numeric', minute:'2-digit'}), 'artifact-meta'));
    card.onclick = () => openArtifact(item); grid.append(card);
  }
  if(artifacts.truncated) grid.append(el('p', 'Some workspaces have more files than shown.', 'muted'));
}
function closeViewer() {
  if(viewerUrl) URL.revokeObjectURL(viewerUrl); viewerUrl = null; openItem = null;
  $('artifact-viewer').hidden = true; $('artifact-grid').hidden = false; $('artifact-body').replaceChildren();
}
async function openArtifact(item) {
  closeViewer(); openItem = item;
  $('artifact-grid').hidden = true; $('artifact-viewer').hidden = false;
  $('artifact-name').textContent = item.agent + ' / ' + item.path; $('artifact-download').removeAttribute('href');
  $('artifact-body').replaceChildren(el('p', 'Loading…', 'muted'));
  try {
    const response = await fetch(`/api/agents/${encodeURIComponent(item.agent)}/artifacts/content?path=${encodeURIComponent(item.path)}`, {headers: token ? {'Authorization':'Bearer ' + token} : {}});
    if(!response.ok) { let detail = response.statusText; try { detail = (await response.json()).detail; } catch(_) {} throw new Error(detail); }
    const blob = await response.blob();
    if(openItem !== item) return;
    viewerUrl = URL.createObjectURL(blob);
    const download = $('artifact-download'); download.href = viewerUrl; download.download = item.path.split('/').pop();
    const body = $('artifact-body'); body.replaceChildren();
    if(blob.type.startsWith('image/')) { const img = el('img'); img.alt = item.path; img.src = viewerUrl; body.append(img); return; }
    const bytes = new Uint8Array(await blob.slice(0, 1048576).arrayBuffer());
    if(bytes.includes(0)) { body.append(el('p', 'Binary file · ' + size(item.bytes) + '. Use Download to open it.', 'muted')); return; }
    body.append(el('pre', new TextDecoder().decode(bytes)));
    if(blob.size > bytes.length) body.append(el('p', 'Preview shows the first 1 MB. Download for the full file.', 'muted'));
  } catch(e) { if(openItem === item) $('artifact-body').replaceChildren(el('p', 'Could not open artifact: ' + e.message, 'muted')); }
}
$('artifact-back').onclick = () => { closeViewer(); renderArtifacts(); };
$('refresh-artifacts').onclick = loadArtifacts;
$('artifact-filter').onchange = renderArtifacts;
if(pageFromHash() !== 'agent') showPage(pageFromHash());
if('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
connect();
