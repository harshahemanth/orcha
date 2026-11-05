/* Pure client: all operational state comes from the daemon. No localStorage. */
const $ = id => document.getElementById(id);
let token = '', socket, reconnect, selected = null, agents = [], buffers = {}, liveText = {}, workflows = [], online = false, rendering = false;
let editingAgent = null;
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
    if(item.event === 'snapshot') { agents = item.agents; buffers = {}; liveText = {}; for(const [id, items] of Object.entries(item.buffers)) for(const entry of items) remember(id, entry); workflows = item.workflows; connection(true, '● Daemon connected'); if(!selected && agents.length) selected = agents[0].id; render(); return; }
    if(item.event === 'ping') { socket.send('pong'); return; }
    if(item.event === 'workflow') { const index = workflows.findIndex(w => w.id === item.data.id); if(index < 0) workflows.push(item.data); else workflows[index] = item.data; renderWorkflows(); }
    if(item.agent) remember(item.agent, item);
    if(item.event === 'status') { const index = agents.findIndex(a => a.id === item.agent); if(index < 0) agents.push(item.data); else agents[index] = item.data; if(!selected) selected = item.agent; renderAgents(); renderDetails(); if(item.agent === selected) scheduleOutput(); }
    if(item.agent === selected && !item.event.startsWith('compaction_') && item.event !== 'status') scheduleOutput();
  };
  socket.onclose = event => { connection(false, event.code === 1008 ? 'Token required' : 'Disconnected · reconnecting'); if(event.code !== 1008) reconnect = setTimeout(connect, 1800); };
  socket.onerror = () => socket.close();
}
function activity(agent) {
  if(!online) return {tone:'unknown', label:'Offline', hint:'Reconnect to see the current state.'};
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
function choose(id) {selected = id; render();}
function renderAgents() {
  $('count').textContent = agents.length; $('agents').replaceChildren(); $('queue').replaceChildren();
  for(const agent of agents) {
    const info = activity(agent);
    const card = el('div', undefined, 'agent' + (agent.id === selected ? ' active' : ''));
    const button = el('button', undefined, 'agent-main'); button.setAttribute('aria-current', String(agent.id === selected));
    const top = el('div', undefined, 'agent-top');
    top.append(el('span', (agent.hand ? '🙋 ' : '') + agent.id, 'agent-name'));
    const status = el('div', undefined, 'agent-status'); status.title = `${agent.status}: ${info.hint}`;
    status.append(dot(info.tone, info.hint), el('span', info.label));
    if(agent.status === 'Sleeping' && agent.wake_at) status.append(el('span','Scheduled','status-note'));
    const model = el('div', agent.model, 'agent-meta'); model.title = agent.model;
    button.append(top, status, model); button.onclick = () => choose(agent.id);
    const controls = el('div', undefined, 'agent-controls');
    const modelButton = el('button', 'Model ▾', 'agent-model-button'); modelButton.setAttribute('aria-label', 'Choose model for ' + agent.id); modelButton.disabled = !online; modelButton.onclick = () => openModel(agent.id); controls.append(modelButton);
    if(agent.status !== 'Running') {
      const action = agent.hand ? 'answer' : 'wake';
      const wakeButton = el('button', action === 'answer' ? 'Answer ↗' : 'Wake ↑', 'agent-wake-button');
      wakeButton.setAttribute('aria-label', (action === 'answer' ? 'Answer ' : 'Wake ') + agent.id); wakeButton.disabled = !online; wakeButton.onclick = () => agentAction(agent.id, action); controls.append(wakeButton);
    }
    card.append(button, controls); $('agents').append(card);
  }
  const queue = agents.filter(a => ['Blocked','Error','Done','Refused'].includes(a.status)); $('queue-count').textContent = queue.length;
  for(const agent of queue) { const card = el('div', undefined, 'queue-card ' + agent.status); card.tabIndex = 0; card.setAttribute('role','button'); card.append(el('strong', (agent.status === 'Blocked' ? '🙋 ' : agent.status === 'Error' ? '⚠ ' : '○ ') + agent.id), el('p', agent.hand?.reason || agent.error || (agent.status === 'Done' ? 'Agent stopped or finished.' : 'Model declined this request.'))); card.onclick = () => choose(agent.id); card.onkeydown = e => {if(e.key === 'Enter') choose(agent.id);}; $('queue').append(card); }
  if(!queue.length) $('queue').append(el('p','All quiet. Human decisions and unexpected stops appear here.','muted'));
}
function renderDetails() {
  const agent = agents.find(a => a.id === selected);
  $('send').disabled = $('change-model').disabled = $('change-permissions').disabled = !online || !agent;
  $('wake').disabled = !online || !agent || agent.status === 'Running';
  $('stop').disabled = !online || !agent || agent.status === 'Done';
  $('agent-settings').hidden = !agent;
  if(!agent) return;
  $('wake').textContent = agent.hand ? 'Answer' : 'Wake';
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
function renderOutput() {
  if(!selected) return;
  const out = $('output'), nearBottom = out.scrollHeight - out.scrollTop - out.clientHeight < 100;
  const rows = [];
  for(const item of buffers[selected] || []) {
    if(item.event === 'history') rows.push({type: item.data.role, text: item.data.content});
    if(item.event === 'tool_result') rows.push({type: 'tool', text: item.data.name + '\n' + JSON.stringify(item.data.result, null, 2)});
    if(item.event === 'turn_end' && item.data.text) rows.push({type:'assistant', text:item.data.text});
  }
  if(liveText[selected]) rows.push({type:'live', text:liveText[selected]});
  out.replaceChildren();
  if(!rows.length) out.append(el('p','Ready for work. Send a message below.','muted'));
  for(const row of rows) { const entry = el('div', undefined, 'entry ' + row.type); const label = row.type === 'live' ? (agents.find(a => a.id === selected)?.status === 'Running' ? 'Agent · streaming' : 'Partial output · paused') : row.type === 'user' ? 'Inbox' : row.type; entry.append(el('div', label, 'entry-label'), el('pre', row.text)); out.append(entry); }
  if(nearBottom) out.scrollTop = out.scrollHeight;
}
function renderWorkflows() {
  $('workflows').replaceChildren();
  for(const workflow of workflows) { const card = el('div', undefined, 'workflow'); card.append(el('strong', workflow.id + ' · ' + workflow.status));
    for(const step of workflow.steps) {card.append(el('p', step.id + ' · ' + step.status + (step.reason ? '\n' + step.reason : ''))); const decisions = step.status === 'offered' ? ['accept','decline'] : step.status === 'accepted' ? ['done','decline'] : step.status === 'parked' && step.retryable ? ['retry_gate'] : []; for(const decision of decisions) {const button = el('button', decision === 'retry_gate' ? 'Retry gate' : decision); button.onclick = async () => {try {await api(`workflows/${workflow.id}/steps/${step.id}`, {decision});} catch(e) {error(e.message);}}; card.append(button);} }
    $('workflows').append(card);
  }
  if(!workflows.length) $('workflows').append(el('p', 'No active ledgers.', 'muted'));
}
function render() {renderAgents(); renderDetails(); renderOutput(); renderWorkflows();}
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
$('message-form').onsubmit = async event => {event.preventDefault(); if(!selected) return; const agent = agents.find(a => a.id === selected); const resolving = agent.hand && agent.hand.kind !== 'permission'; try {await api(`agents/${selected}/${resolving ? 'answer' : 'message'}`, {text:$('message').value, ...(resolving ? {action:$('resolution').hidden ? null : $('resolution').value, request_id:agent.hand.tool?.request_id || null} : {})}); $('message').value = ''; $('resolution').value = '';} catch(e) {error(e.message);} };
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
for(const action of ['wake','stop']) $(action).onclick = () => agentAction(selected, action === 'wake' && agents.find(a => a.id === selected)?.hand ? 'answer' : action);
$('auth').onclick = () => $('auth-dialog').showModal(); $('cancel-auth').onclick = () => $('auth-dialog').close();
$('auth-form').onsubmit = event => {event.preventDefault(); token = $('token').value; $('token').value = ''; $('auth-dialog').close(); connect();};
$('refresh-workflows').onclick = async () => {try {workflows = await api('workflows'); renderWorkflows();} catch(e) {error(e.message);} };
if('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
connect();
