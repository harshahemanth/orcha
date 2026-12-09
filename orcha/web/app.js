/* Pure client: all operational state comes from the daemon. Browser storage holds only display choices: theme and the details panel. */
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
  if(agent.status === 'Blocked') return {tone:'attention', label:'Needs you', hint:agent.hand?.kind === 'uncertain_tool' ? 'Review the interrupted tool and answer below.' : agent.hand?.kind === 'permission' ? 'A decision is waiting in Needs you.' : agent.hand?.kind === 'permission_denied' ? 'An action was blocked by permissions.' : 'Waiting for your answer.'};
  if(['Error','Refused'].includes(agent.status)) return {tone:'error', label:'Needs wake', hint:agent.status + ' · review the details, then wake to retry.'};
  return {tone:'inactive', label:'Inactive', hint:'Finished or stopped. Wake to resume.'};
}
function dot(tone, hint) {const node = el('span', undefined, 'status-dot ' + tone); node.setAttribute('aria-hidden','true'); node.title = hint; return node;}
function updateAgent(agent) {const index = agents.findIndex(a => a.id === agent.id); if(index < 0) agents.push(agent); else if(agents[index].revision <= agent.revision) agents[index] = agent;}
async function agentAction(id, action) {
  if(action === 'answer') {choose(id); $('message').focus(); return;}
  try {updateAgent(await api(`agents/${id}/${action}`, {})); render();} catch(e) {error(e.message);}
}
function choose(id) {selected = id; showPage('agent'); render();}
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
    if(ENGINE_TAGS[agent.engine]) { const [label, title] = ENGINE_TAGS[agent.engine]; const tag = el('span', label, 'engine-tag ' + agent.engine); tag.title = title + ' agent'; row.append(tag); }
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
  $('agent-settings').hidden = true; $('subtitle').hidden = !!agent;
  if(!agent) return;
  if(agent.archived) $('send').disabled = true;
  $('attach').disabled = $('send').disabled;
  $('message').placeholder = agent.archived ? 'Archived · restore this agent to send work' : agent.paused ? 'Paused · messages wait until you resume' : 'Send work, context, or an answer…';
  $('message').disabled = agent.archived;
  $('title').textContent = agent.id; $('subtitle').hidden = true;
  const where = agent.workdir || {}; $('workdir').hidden = !where.full;
  if(where.full) { $('workdir').replaceChildren(folderIcon(), el('span', where.short)); $('workdir').title = (agent.engine === 'builtin' ? 'Working folder' : 'Runs in') + ': ' + where.full + '\nClick to copy'; $('workdir').dataset.path = where.full; }
  $('change-model').textContent = agent.model + ' ▾'; $('change-model').title = 'Change model for ' + agent.id;

  const kind = agent.hand?.kind;
  $('hand').hidden = !agent.hand; $('resolution').hidden = !['uncertain_tool','permission_denied'].includes(kind);
  $('resolution').setAttribute('aria-label', kind === 'permission_denied' ? 'Blocked action resolution' : 'Interrupted tool resolution');
  $('approval-actions').hidden = kind !== 'permission';
  $('approve-tool').disabled = $('deny-tool').disabled = !online;
  if(agent.hand) {
    $('hand-title').textContent = kind === 'budget' ? 'Budget reached' : kind === 'uncertain_tool' ? '🙋 Interrupted tool needs review' : kind === 'permission' ? '🙋 Approve this tool call?' : kind === 'permission_denied' ? '🔒 Action blocked' : '🙋 Waiting for your decision';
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
    for(const step of workflow.steps) {card.append(el('p', step.id + ' · ' + step.status + (step.reason ? '\n' + step.reason : ''))); const decisions = step.status === 'offered' ? ['accept','decline'] : step.status === 'accepted' ? ['done','decline'] : step.status === 'parked' && step.retryable ? ['retry_gate'] : []; for(const decision of decisions) {const button = el('button', decision === 'retry_gate' ? 'Retry' : decision); button.onclick = async () => {try {await api(`workflows/${workflow.id}/steps/${step.id}`, {decision});} catch(e) {error(e.message);}}; card.append(button);} }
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
  select.disabled = true; select.replaceChildren(new Option(current || 'Default', current));
  $(prefix + '-custom-label').hidden = true; $(prefix + '-custom').required = false; $(prefix + '-custom').value = '';
  $(prefix + '-model-hint').textContent = 'Loading available models…';
  if(prefix === 'agent') $('save-model').disabled = true;
  let catalog;
  try {catalog = await api('models' + (id ? '?agent_id=' + encodeURIComponent(id) : ''));}
  catch(e) {catalog = {models:[], configured_model:current, error:'Could not load available models. You can enter a model name.'};}
  if(request !== pickerRequests[prefix]) return;
  select.replaceChildren();
  if(prefix === 'spawn') select.add(new Option('Default' + (catalog.configured_model ? ' · ' + catalog.configured_model : ''), ''));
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
let engines = null, nameTouched = false;
async function loadEngines() { try { engines = await api('engines'); } catch(_) { engines = []; } return engines; }
const BOUNDARY = {
  builtin: {auto: 'Runs with your configured model. Its shell is an isolated container with no network; file tools stay in its own folder.',
            ask: 'Runs with your configured model in its own folder. Writing files, shell commands and new agents wait for your approval.',
            'read-only': 'Runs with your configured model. It can read and search its folder only — no writes, shell or MCP.'},
  'claude-code': {auto: 'Runs on this Mac as you, using your Claude Code login, in its own folder. Edits and simple file commands there run on their own; other commands and web requests ask you first.',
                  ask: 'Runs on this Mac as you, using your Claude Code login, in its own folder. Every edit and command waits for your approval.',
                  'read-only': 'Runs on this Mac as you, using your Claude Code login. It can read and search its folder only.'},
  codex: {auto: 'Runs inside Codex’s sandbox using your Codex login: it edits files and runs commands only in its own folder, with no network.',
          ask: 'Codex can’t pause for approval here, so it runs read-only in its sandbox: it reads and plans but makes no changes.',
          'read-only': 'Runs inside Codex’s sandbox using your Codex login. It can read its folder only.'},
};
function updateBoundary() {
  const engine = $('spawn-engine').value, access = $('spawn-access').value;
  $('spawn-boundary').textContent = BOUNDARY[engine][access];
  $('spawn-boundary').dataset.engine = engine;
}
function setSpawnEngine(engine) {
  $('spawn-engine').value = engine;
  const external = engine !== 'builtin', info = (engines || []).find(e => e.id === engine);
  $('spawn-skill-label').hidden = external;
  const select = $('spawn-model'); select.replaceChildren();
  if(external) {
    for(const m of info?.models || []) select.add(new Option(m.id === '' && info.default_model ? `Default · ${info.default_model}` : m.label, m.id));
    select.add(new Option('Custom model…', '__custom__'));
    $('spawn-model-hint').textContent = `Uses your ${info?.name || 'CLI'} login. You can switch models any time from the agent’s details.`;
  } else loadModels('spawn');
  updateBoundary();
}
function suggestName(text) {
  const words = (text || '').toLowerCase().replace(/[^a-z0-9\s-]/g, ' ').split(/\s+/).filter(w => w && !['a','an','the','to','of','in','on','for','and','my','please','me','it','this','that','with','from','last','into'].includes(w));
  let base = words.slice(0, 3).join('-').slice(0, 40).replace(/^-+|-+$/g, '') || 'agent';
  if(!/^[a-z0-9]/.test(base)) base = 'agent-' + base;
  let name = base, n = 2; while(agents.some(a => a.id === name)) name = `${base}-${n++}`;
  return name;
}
$('spawn-task').oninput = () => { if(!nameTouched) $('spawn-name').value = $('spawn-task').value.trim() ? suggestName($('spawn-task').value) : ''; };
$('spawn-name').oninput = () => { nameTouched = !!$('spawn-name').value; };
$('spawn-engine').onchange = () => setSpawnEngine($('spawn-engine').value);
$('spawn-access').onchange = updateBoundary;
$('new-agent').onclick = async () => {
  $('spawn-form').reset(); nameTouched = false; $('spawn-form').querySelector('.customize').open = false;
  $('spawn-dialog').showModal(); setSpawnEngine('builtin'); $('spawn-task').focus();
  const list = await loadEngines();
  for(const info of list) {
    const option = $('spawn-engine').querySelector(`option[value="${info.id}"]`); if(!option) continue;
    option.disabled = !info.installed; option.textContent = info.name + (info.installed ? '' : ' (not installed)');
  }
  if($('spawn-engine').value !== 'builtin') setSpawnEngine($('spawn-engine').value);
};
$('cancel-spawn').onclick = () => $('spawn-dialog').close();
for(const prefix of ['spawn','agent']) $(prefix + '-model').onchange = () => customModel(prefix);
$('change-model').onclick = () => openModel(selected);
$('cancel-model').onclick = () => $('model-dialog').close();
$('model-form').onsubmit = async event => {
  event.preventDefault(); const id = editingAgent;
  try {const model = pickedModel('agent'); $('save-model').disabled = true; updateAgent(await api(`agents/${id}/model`, {model})); $('model-dialog').close(); render();}
  catch(e) {error(e.message);} finally {$('save-model').disabled = !online;}
};
$('spawn-form').onsubmit = async event => {
  event.preventDefault();
  const data = Object.fromEntries(new FormData(event.target)), button = $('create-agent');
  if(!data.name) data.name = suggestName(data.message);
  if(!/^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(data.name)) { error('Names use letters, numbers, - and _ (up to 64), starting with a letter or number.'); $('spawn-name').focus(); return; }
  try {
    const model = pickedModel('spawn'); data.model = model ? {model} : null;
    data.skill = data.engine === 'builtin' ? (data.skill || null) : null;
    data.mode = $('spawn-access').value;
    button.disabled = true; button.textContent = 'Creating…';
    const agent = await api('agents', data);
    selected = agent.id; updateAgent(agent); $('spawn-dialog').close(); event.target.reset(); render(); showPage('agent');
    toast(`Created ${agent.id}` + (data.message ? ' · working on it' : ''));
  } catch(e) { error(e.message); }
  finally { button.disabled = false; button.textContent = 'Create agent'; }
};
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
  badge('notification-count', notifications.filter(n => !n.read).length);
  badge('workflow-count', workflows.filter(w => w.status !== 'done' && w.status !== 'killed').length);
  badge('archive-count', agents.filter(a => a.archived).length);
  badge('approval-count', agents.filter(a => a.status === 'Blocked' && a.hand && !a.archived).length, true);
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
  $('notifications-subtitle').textContent = notifications.length ? `${unread} unread · ${notifications.length} total` : 'Only things that need you appear here: approvals, questions and errors.';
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
function desktopAlert(n) { try { if('Notification' in window && Notification.permission === 'granted' && (document.hidden || page !== 'notifications') && ['approval','attention','error'].includes(n.kind)) new Notification('Orcha · ' + n.title, {body: n.body, tag: n.id}); } catch(_) {} }

/* ---------- Needs you: one card per decision; finished work lives in Recent work ---------- */
let needsData = null, recentData = null;
async function loadApprovals() {
  try { [needsData, recentData, approvals] = await Promise.all([api('needs'), api('recent'), api('approvals')]); renderApprovals(); }
  catch(e) { if(page === 'approvals') error(e.message); }
}
function previewNode(p) {
  if(!p) return null;
  const box = el('div', undefined, 'decision-preview');
  if(p.type === 'file') {
    box.append(el('div', p.path + (p.replaces != null ? ` · replaces the current ${size(p.replaces)} file` : ' · new file') + ` · ${size(p.bytes)}`, 'preview-label'), el('pre', p.content || '(empty file)'));
    if(p.truncated) box.append(el('p', 'Showing the first 4,000 characters.', 'muted small'));
  } else if(p.type === 'edit') {
    box.append(el('div', p.path + (p.all ? ' · every occurrence' : ''), 'preview-label'));
    const diff = el('pre', undefined, 'diff');
    for(const line of (p.old || '').split('\n')) diff.append(el('span', '− ' + line + '\n', 'del'));
    for(const line of (p.new || '').split('\n')) diff.append(el('span', '+ ' + line + '\n', 'add'));
    box.append(diff);
  } else if(p.type === 'command') {
    box.append(el('pre', '$ ' + p.command, 'command')); if(p.note) box.append(el('p', p.note, 'muted small'));
  } else if(p.type === 'budget') {
    const usd = p.unit === 'usd', fmt = v => usd ? money(v) : kfmt(Math.round(v)) + ' tokens';
    box.append(el('p', `${fmt(p.spent)} of ${fmt(p.limit)} ${PERIOD_TEXT[p.period]}`, 'budget-line over'));
  } else if(p.type === 'text') { if(p.text) box.append(el('pre', p.text)); else return null; }
  else box.append(el('pre', JSON.stringify(p.value, null, 2)));
  return box;
}
async function decide(item, action, extra = {}) {
  const texts = {approve: 'Operator approved this tool call once.', deny: 'Operator denied this tool call.', retry: 'Operator chose to run it again.', skip: 'Operator chose to skip it.'};
  try {
    if(action === 'raise') await api(`agents/${item.agent}/budget`, {limit: extra.limit, period: item.preview.period});
    else if(action === 'keep') await api(`agents/${item.agent}/pause`, {});
    else if(action === 'reply') await api(`agents/${item.agent}/answer`, {text: extra.text});
    else await api(`agents/${item.agent}/answer`, {text: texts[action], action, request_id: item.request_id || null});
    toast({approve: 'Allowed', deny: 'Denied', retry: 'Running it again', skip: 'Skipped', raise: 'Limit raised', keep: 'Kept paused', reply: 'Answer sent'}[action]);
  } catch(e) { error(e.message); }
  loadApprovals();
}
function decisionCard(item) {
  const card = el('article', undefined, 'decision');
  const meta = el('div', undefined, 'decision-meta');
  const who = el('button', item.agent, 'link agent-link'); who.onclick = () => choose(item.agent);
  meta.append(who); if(item.since) meta.append(el('span', ago(item.since), 'note-time'));
  card.append(meta, el('h3', item.question, 'decision-question'));
  const preview = previewNode(item.preview); if(preview) card.append(preview);
  const actions = el('div', undefined, 'decision-actions');
  if(item.choices[0]?.action === 'reply') {
    const answer = el('textarea'); answer.rows = 2; answer.placeholder = 'Your answer…'; answer.setAttribute('aria-label', 'Answer for ' + item.agent);
    const send = el('button', 'Send answer', 'primary'); send.onclick = () => { if(answer.value.trim()) { send.disabled = true; decide(item, 'reply', {text: answer.value.trim()}); } else answer.focus(); };
    answer.onkeydown = e => { if(e.key === 'Enter' && (e.metaKey || e.ctrlKey)) send.click(); };
    actions.append(answer, send);
  } else if(item.kind === 'budget') {
    const p = item.preview, input = el('input'); input.type = 'number'; input.step = p.unit === 'usd' ? '0.5' : '10000'; input.value = String(p.limit ? +(p.limit * 2).toFixed(2) : 5); input.setAttribute('aria-label', 'New limit');
    const raise = el('button', 'Raise limit', 'primary'); raise.onclick = () => { const v = parseFloat(input.value); if(v > 0) decide(item, 'raise', {limit: v}); };
    const keep = el('button', 'Keep paused'); keep.onclick = () => decide(item, 'keep');
    const field = el('span', undefined, 'budget-amount'); if(p.unit === 'usd') field.append(el('span', '$', 'budget-prefix')); field.append(input); if(p.unit !== 'usd') field.append(el('span', 'tokens', 'budget-suffix'));
    actions.append(field, raise, keep);
  } else {
    item.choices.forEach((c, n) => { const b = el('button', c.label, n === 0 ? 'primary' : (c.action === 'deny' ? 'danger' : '')); b.onclick = () => { for(const x of actions.querySelectorAll('button')) x.disabled = true; decide(item, c.action); }; actions.append(b); });
  }
  card.append(actions);
  return card;
}
function renderApprovals() {
  const pending = $('approval-pending'), recent = $('recent-work'), history = $('approval-history');
  pending.replaceChildren(); recent.replaceChildren(); history.replaceChildren();
  if(!needsData) { pending.append(el('p', 'Loading…', 'muted')); return; }
  $('approvals-subtitle').textContent = needsData.length ? `${needsData.length} decision${needsData.length === 1 ? '' : 's'} waiting for you` : 'Nothing needs you right now.';
  if(!needsData.length) pending.append(el('p', 'All clear. When an agent needs a decision — like permission to write a file — it appears here with exactly what it wants to do.', 'muted all-clear'));
  for(const item of needsData) pending.append(decisionCard(item));
  if(!recentData?.length) recent.append(el('p', 'Finished and failed runs appear here.', 'muted'));
  for(const r of recentData || []) {
    const row = el('button', undefined, 'recent-row'); row.onclick = () => choose(r.agent);
    const label = {replied: r.finished ? 'Finished' : 'Replied', error: 'Failed', refused: 'Refused', stopped: 'Stopped', paused: 'Paused', 'waiting for approval': 'Waited', 'asked you': 'Asked'}[r.outcome] || r.outcome;
    const tone = r.outcome === 'error' || r.outcome === 'refused' ? 'bad' : r.outcome === 'replied' ? 'on' : 'off';
    const text = el('span', undefined, 'recent-text');
    text.append(el('strong', r.agent), el('span', (r.input ? '“' + r.input.slice(0, 80) + (r.input.length > 80 ? '…' : '') + '” → ' : '') + (r.reply || '').slice(0, 160), 'recent-reply'));
    row.append(el('span', label, 'pill ' + tone), text, el('span', r.time ? ago(r.time) : '', 'note-time'));
    recent.append(row);
  }
  if(!approvals?.history?.length) history.append(el('p', 'No decisions recorded yet.', 'muted'));
  for(const h of approvals?.history || []) {
    const row = el('div', undefined, 'history-row');
    const label = {approve: 'Allowed', deny: 'Denied', retry: 'Retried', skip: 'Skipped', blocked: 'Blocked by policy'}[h.decision] || h.decision;
    row.append(el('span', label, 'pill ' + (h.decision === 'approve' ? 'on' : h.decision === 'deny' || h.decision === 'blocked' ? 'bad' : 'off')), el('span', h.agent + (h.tool ? ' → ' + h.tool : ''), 'history-what'), el('span', h.time ? when(h.time) : 'earlier', 'note-time'));
    if(h.note) row.title = h.note;
    history.append(row);
  }
}
$('refresh-approvals').onclick = loadApprovals;

/* ---------- Models: catalog with a default check mark, per-agent switching ---------- */
let catalogCache = null, catalogAt = 0;
async function loadCatalog(force) {
  if(!force && catalogCache && Date.now() - catalogAt < 60000) return catalogCache;
  try { catalogCache = await api('models'); catalogAt = Date.now(); } catch(e) { catalogCache = catalogCache || {models: [], configured_model: '', error: e.message}; catalogAt = Date.now(); }
  return catalogCache;
}
async function loadModels2() {
  $('models-subtitle').textContent = 'Loading…';
  if(!engines) await loadEngines();
  try { modelOverview = await api('models/overview'); catalogCache = {...modelOverview.catalog, configured_model: modelOverview.default.model}; catalogAt = Date.now(); renderModels(); }
  catch(e) { $('models-subtitle').textContent = e.message; }
}
function gb(bytes) { return bytes >= 1e9 ? (bytes / 1e9).toFixed(1) + ' GB' : bytes >= 1e6 ? Math.round(bytes / 1e6) + ' MB' : ''; }
async function setDefaultModel(name) {
  const followers = modelOverview.agents.filter(a => a.follows_default && !a.archived).map(a => a.id);
  if(followers.length && !confirm(`Make ${name} the default?\n\n${followers.join(', ')} ${followers.length === 1 ? 'follows' : 'follow'} the default and will switch at the next step. Agents with their own model stay as they are.`)) return;
  try { await api('models/default', {model: name}); toast(name + ' is now the default'); await loadModels2(); scheduleDetails(0); } catch(e) { error(e.message); }
}
async function setAgentModel(id, model) {
  try { updateAgent(await api(`agents/${id}/model`, {model: model || null})); render(); toast(`${id} → ${model || 'default model'} · from the next step`); scheduleDetails(0); if(page === 'models') loadModels2(); }
  catch(e) { error(e.message); }
}
function modelSelect(current, followsDefault, defaultModel, models, onPick) {
  const select = el('select', undefined, 'model-select');
  select.add(new Option('Default · ' + defaultModel, ''));
  const names = [...new Set([...models, ...(followsDefault || models.includes(current) ? [] : [current])])];
  for(const name of names) select.add(new Option(name + (models.includes(name) ? '' : ' (not installed)'), name));
  select.add(new Option('Custom model…', '__custom__'));
  select.value = followsDefault ? '' : current;
  select.onchange = () => { if(select.value === '__custom__') { select.value = followsDefault ? '' : current; onPick('__custom__'); } else onPick(select.value); };
  return select;
}
function renderModels() {
  const o = modelOverview; if(!o) return;
  const details = o.catalog.details || {}, models = o.catalog.models;
  $('models-subtitle').textContent = `${o.default.provider} · ${o.default.base_url}`;
  const warn = $('model-warning'); warn.replaceChildren();
  if(o.catalog.error) warn.append(el('p', o.catalog.error, 'banner warn'));
  else if(!models.includes(o.default.model)) warn.append(el('p', `The default model “${o.default.model}” isn’t available from ${o.default.provider}. Pick one below.`, 'banner warn'));
  $('provider-heading').textContent = (o.default.provider === 'ollama' ? 'Ollama · local models' : o.default.provider + ' models');
  renderCatalog();
  renderEngineCatalogs();
  const rows = $('model-agents'); rows.replaceChildren();
  const live = o.agents.filter(a => !a.archived);
  if(!live.length) rows.append(el('p', 'No agents yet.', 'muted'));
  for(const a of live) {
    const row = el('div', undefined, 'history-row');
    const name = el('strong', a.id, 'history-what'); name.style.cursor = 'pointer'; name.onclick = () => choose(a.id);
    const onPick = v => v === '__custom__' ? openModel(a.id) : setAgentModel(a.id, v);
    const ext = (engines || []).find(e => e.id === a.provider);
    row.append(name, ...(ext ? [el('span', ext.name, 'engine-tag ' + ext.id), engineModelSelect({models: ext.models}, {model: a.model, model_follows_default: a.follows_default}, onPick)] : [modelSelect(a.model, a.follows_default, o.default.model, models, onPick)]));
    rows.append(row);
  }
  const grid = $('model-default'); grid.replaceChildren();
  for(const [label, value] of [['Provider', o.default.provider], ['Endpoint', o.default.base_url], ['Context window', o.default.context_tokens.toLocaleString() + ' tokens'], ['Max output', o.default.max_tokens.toLocaleString() + ' tokens']]) { const cell = el('div', undefined, 'info'); cell.append(el('span', label, 'info-label'), el('span', value, 'info-value')); grid.append(cell); }
  grid.append(el('p', 'Provider, endpoint and limits come from config.json. The default model you pick here is saved in Orcha’s data folder.', 'muted info-note'));
}
function renderCatalog() {
  const o = modelOverview; if(!o) return;
  const details = o.catalog.details || {}, q = $('catalog-filter').value.trim().toLowerCase(), list = $('model-catalog'); list.replaceChildren();
  const models = o.catalog.models.filter(m => !q || m.toLowerCase().includes(q));
  $('catalog-count').textContent = o.catalog.models.length ? `${models.length} of ${o.catalog.models.length}` : '';
  if(!models.length) { list.append(el('p', o.catalog.models.length ? 'No models match.' : 'No models available from the provider.', 'muted')); return; }
  const users = {}; for(const a of o.agents.filter(a => !a.archived && !['claude-code', 'codex'].includes(a.provider))) (users[a.model] ||= []).push(a.id);
  for(const name of [...models].sort((a, b) => (b === o.default.model) - (a === o.default.model) || a.localeCompare(b))) {
    const info = details[name] || {}, isDefault = name === o.default.model;
    const card = el('div', undefined, 'model-card' + (isDefault ? ' is-default' : '')); card.setAttribute('role', 'listitem');
    const check = el('span', isDefault ? '✓' : '', 'model-check'); check.setAttribute('aria-hidden', 'true');
    const head = el('div', undefined, 'model-head'); head.append(check, el('strong', name, 'model-title'));
    const chips = el('div', undefined, 'model-chips');
    for(const chip of [info.parameters, info.quantization, info.size ? gb(info.size) : null, info.family, info.context ? 'max ' + kfmt(info.context) + ' ctx' : null].filter(Boolean)) chips.append(el('span', chip, 'chip'));
    if(info.loaded_context) { const c = el('span', 'running at ' + kfmt(info.loaded_context) + ' ctx', 'chip' + (info.context && info.loaded_context < info.context ? ' warn-chip' : ' used')); c.title = info.context && info.loaded_context < info.context ? 'Ollama loaded this model with a smaller context than it supports. Set OLLAMA_CONTEXT_LENGTH and restart Ollama to raise it.' : 'Context Ollama is running this model with'; chips.append(c); }
    const used = users[name] || [];
    const foot = el('div', undefined, 'model-foot');
    foot.append(el('span', used.length ? 'Used by ' + used.join(', ') : 'Not used by any agent', 'muted small'));
    if(isDefault) foot.append(el('span', 'Default', 'pill on'));
    else { const b = el('button', 'Set as default'); b.onclick = () => setDefaultModel(name); foot.append(b); }
    card.append(head, ...(chips.children.length ? [chips] : []), foot);
    list.append(card);
  }
}
function renderEngineCatalogs() {
  const box = $('engine-catalogs'); box.replaceChildren();
  const o = modelOverview, q = $('catalog-filter').value.trim().toLowerCase();
  for(const eng of o.engines || []) {
    const head = el('h2', undefined, 'page-section engine-heading');
    head.append(el('span', eng.name), el('span', eng.installed ? (eng.version || '').replace(/ \(Claude Code\)$/, '').replace(/^codex-cli /, 'v') : 'not installed', 'engine-version' + (eng.installed ? '' : ' missing')));
    box.append(head);
    if(!eng.installed) { box.append(el('p', `Install ${eng.name} on this computer to use these models. Orcha finds it automatically.`, 'muted')); continue; }
    const users = {}; for(const a of o.agents.filter(a => !a.archived && a.provider === eng.id)) (users[a.follows_default ? '' : a.model] ||= []).push(a.id);
    const known = eng.models.map(m => m.id), custom = Object.keys(users).filter(m => m && !known.includes(m));
    if(eng.default_model && !known.includes(eng.default_model) && !custom.includes(eng.default_model)) custom.push(eng.default_model);
    const cards = [...eng.models, ...custom.map(id => ({id, label: id}))].filter(m => !q || (m.label + ' ' + m.id).toLowerCase().includes(q));
    const grid = el('div', undefined, 'model-grid'); grid.setAttribute('role', 'list');
    const current = eng.default_model || '';
    for(const m of cards) {
      const isDefault = m.id === current, card = el('div', undefined, 'model-card' + (isDefault ? ' is-default' : '')); card.setAttribute('role', 'listitem');
      const check = el('span', isDefault ? '✓' : '', 'model-check'); check.setAttribute('aria-hidden', 'true');
      const head2 = el('div', undefined, 'model-head'); head2.append(check, el('strong', m.label, 'model-title'));
      const chips = el('div', undefined, 'model-chips');
      if(m.id) chips.append(el('span', m.id, 'chip'));
      else chips.append(el('span', eng.id === 'codex' ? 'from your Codex account' : 'chosen by Claude Code', 'chip'));
      const resolved = eng.resolved.filter(r => m.id && r.includes(m.id)); for(const r of resolved) chips.append(el('span', r, 'chip used'));
      chips.append(el('span', 'effort ' + eng.efforts[0] + '–' + eng.efforts[eng.efforts.length - 1], 'chip'));
      const used = users[m.id] || [];
      const foot = el('div', undefined, 'model-foot');
      foot.append(el('span', used.length ? 'Used by ' + used.join(', ') + (m.id === '' ? ' (default)' : '') : 'Not used by any agent', 'muted small'));
      if(isDefault) foot.append(el('span', 'Default', 'pill on'));
      else { const b = el('button', 'Set as default'); b.onclick = () => setEngineDefault(eng, m.id); foot.append(b); }
      card.append(head2, chips, foot); grid.append(card);
    }
    box.append(grid);
    if(eng.id === 'codex') {
      const form = el('form', undefined, 'engine-add'); const input = el('input'); input.placeholder = 'Add a Codex model name for new agents'; input.setAttribute('aria-label', 'Codex model name');
      const add = el('button', 'Set as default'); add.type = 'submit'; form.append(input, add);
      form.onsubmit = e => { e.preventDefault(); if(input.value.trim()) setEngineDefault(eng, input.value.trim()); };
      box.append(form, el('p', 'Codex doesn’t publish a model list, so type the name you use in Codex. Agents can also pick a model in their panel.', 'muted small'));
    }
  }
}
async function setEngineDefault(eng, model) {
  const followers = modelOverview.agents.filter(a => a.provider === eng.id && a.follows_default && !a.archived).map(a => a.id);
  const label = model || `${eng.name}’s own default`;
  if(followers.length && !confirm(`Use ${label} for ${eng.name} agents that follow the default?\n\n${followers.join(', ')} will switch from the next run. Agents with their own model stay as they are.`)) return;
  try { await api(`engines/${eng.id}/default`, {model: model || null}); toast(`${eng.name} default: ${label}`); await loadModels2(); scheduleDetails(0); } catch(e) { error(e.message); }
}
$('catalog-filter').oninput = () => { renderCatalog(); renderEngineCatalogs(); };
$('refresh-models').onclick = loadModels2;
$('model-form').addEventListener('submit', () => setTimeout(() => { if(page === 'models') loadModels2(); scheduleDetails(0); }, 400));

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
  // The right column is only the agent details panel; other pages use the full width.
  $('inspector').hidden = !show; $('overview').hidden = true;
  document.querySelector('main').classList.toggle('panel-hidden', !show || panelHidden);
  $('toggle-panel').hidden = !show;
  $('toggle-panel').setAttribute('aria-expanded', String(!panelHidden)); $('toggle-panel').setAttribute('aria-pressed', String(!panelHidden));
  $('toggle-panel').title = panelHidden ? 'Show details' : 'Hide details';
  if(show && detailsFor !== selected) { details = null; detailsFor = selected; renderInspector(); scheduleDetails(0); }
}
async function loadDetails() {
  const id = selected, request = ++detailsRequest;
  if(!id || !online || page !== 'agent') return;
  try { const d = await api(`agents/${encodeURIComponent(id)}/details`); if(request === detailsRequest && id === selected) { details = d; detailsFor = id; renderInspector(); } }
  catch(e) { if(request === detailsRequest && id === selected) { details = {error: e.message}; renderInspector(); } }
}
function kfmt(n) { return n >= 1e6 ? +(n / 1e6).toFixed(1) + 'M' : n >= 1000 ? (n / 1000).toFixed(n >= 10000 ? 0 : 1) + 'k' : String(n); }
const collapsed = new Set(['Tools']);  // In-memory only, per the pure-client rule.
// The details panel is the user's choice: closed by default, remembered across agents and reloads.
let panelHidden = (() => { try { return localStorage.getItem('orcha-details') !== 'open'; } catch(_) { return true; } })();
function section(title, extra) {
  const box = el('section', undefined, 'insp-section'); const head = el('div', undefined, 'insp-head'); head.append(el('h3', title)); if(extra) head.append(extra); box.append(head); return box;
}
let inspTab = 'general';
function setPanel(hidden) {
  panelHidden = hidden;
  try { localStorage.setItem('orcha-details', hidden ? 'closed' : 'open'); } catch(_) {}
  syncAside();
  if(!hidden) $('inspector').querySelector('.insp-tabs button[aria-selected="true"]')?.focus({preventScroll: true});
}
$('toggle-panel').onclick = () => setPanel(!panelHidden);
const PANEL_ICON = '<svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true"><rect x="1.5" y="2.5" width="13" height="11" rx="2" fill="none" stroke="currentColor" stroke-width="1.3"/><line x1="10" y1="2.5" x2="10" y2="13.5" stroke="currentColor" stroke-width="1.3"/></svg>';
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
  head.append(name, status, el('p', `${ENGINE_TAGS[agent.engine] ? ENGINE_TAGS[agent.engine][1] + ' · ' : ''}${agent.kind === 'task' ? 'One-shot task' : 'Persistent agent'}${agent.skill ? ' · skill ' + agent.skill : ''}${agent.permissions?.parent_id ? ' · child of ' + agent.permissions.parent_id : ''}`, 'muted'));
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
  const hide = el('button', undefined, 'icon-button panel-close'); hide.innerHTML = PANEL_ICON; hide.title = 'Hide details panel'; hide.setAttribute('aria-label', 'Hide details panel'); hide.onclick = () => setPanel(true); head.prepend(hide);
  head.append(controls); box.append(head);
  if(!details) { box.append(el('p', 'Loading details…', 'muted')); return; }
  if(details.error) { box.append(el('p', details.error, 'muted')); return; }
  const panes = {general: [], tools: [], advanced: [], activity: []}, put = (tab, node) => panes[tab].push(node);
  const d = details, locked = agent.status === 'Running';

  // Activity
  const act = section('Activity'), grid = el('div', undefined, 'insp-grid');
  grid.append(stat('Status', agent.archived ? 'Archived' : agent.paused ? 'Paused' : agent.status === 'Running' ? 'Working' : agent.status === 'Sleeping' ? 'Idle' : info.label),
    stat('Created', d.activity.created_at ? ago(d.activity.created_at) : '—'), stat('Last active', d.activity.last_active ? ago(d.activity.last_active) : 'never'),
    stat('Runs', String(d.activity.turns)), stat('Model steps', String(d.activity.steps)), stat('Queued', String(d.activity.pending_messages)));
  act.append(grid); put('activity', act);

  // Model + context
  const model = section('Model');
  const picker = el('div', undefined, 'model-picker');
  const cat = catalogCache || {models: [], configured_model: ''};
  const pick = d.engine ? engineModelSelect(d.engine, agent, v => v === '__custom__' ? openModel(agent.id) : setAgentModel(agent.id, v))
    : modelSelect(agent.model, agent.model_follows_default, cat.configured_model || agent.model, cat.models || [], v => v === '__custom__' ? openModel(agent.id) : setAgentModel(agent.id, v));
  pick.disabled = !online || agent.archived; pick.setAttribute('aria-label', 'Model for ' + agent.id);
  picker.append(pick);
  if(d.engine) {
    const effort = el('select', undefined, 'model-select'); effort.setAttribute('aria-label', 'Reasoning effort');
    effort.add(new Option(`Default effort`, '')); for(const e of d.engine.efforts) effort.add(new Option(e === 'xhigh' ? 'Extra high' : e[0].toUpperCase() + e.slice(1), e));
    effort.value = d.engine.effort || ''; effort.disabled = !online || agent.archived;
    effort.onchange = () => inspectorCall(`agents/${agent.id}/effort`, {effort: effort.value || null}, `Effort: ${effort.selectedOptions[0].text.toLowerCase()} · from the next run`);
    const row = el('label', undefined, 'effort-row'); row.append(el('span', 'Effort', 'info-label'), effort); picker.append(row);
  }
  model.append(picker, el('p', (d.engine ? d.engine.name + (d.engine.resolved_model ? ' · running ' + d.engine.resolved_model : '') + ' · applies from the next run' : agent.model_provider + (agent.status === 'Running' ? ' · switching applies from the next step' : ' · switch anytime, even mid-task')), 'muted small'));
  if(!d.engine && (!catalogCache || Date.now() - catalogAt > 60000)) loadCatalog().then(() => { if(page === 'agent') renderInspector(); });
  const ctx = d.context, pct = ctx.limit_tokens ? Math.min(100, Math.round(ctx.used_tokens / ctx.limit_tokens * 100)) : 0;
  const bar = el('div', undefined, 'meter'); const fill = el('span'); fill.style.width = pct + '%'; if(pct > 75) fill.className = 'high'; bar.append(fill); bar.setAttribute('role', 'meter'); bar.setAttribute('aria-valuenow', String(pct)); bar.setAttribute('aria-label', 'Context window used');
  model.append(el('div', 'Context window', 'info-label spaced'), ...(ctx.limit_tokens ? [bar] : []), el('p', ctx.limit_tokens ? `≈ ${(ctx.limit_tokens < 100000 ? ctx.used_tokens.toLocaleString() : kfmt(ctx.used_tokens))} of ${(ctx.limit_tokens < 100000 ? ctx.limit_tokens.toLocaleString() : kfmt(ctx.limit_tokens))} tokens (${pct}%)` : `≈ ${kfmt(ctx.used_tokens)} tokens in the last request`, 'small'),
    el('p', d.engine ? `Managed by ${d.engine.name} · ${d.engine.runs} run${d.engine.runs === 1 ? '' : 's'}` : `${ctx.turns_in_memory} step${ctx.turns_in_memory === 1 ? '' : 's'} in memory · ${ctx.summarized ? 'older work summarized' : 'nothing summarized yet'}${ctx.compactions ? ' · ' + ctx.compactions + ' compaction' + (ctx.compactions === 1 ? '' : 's') : ''}`, 'muted small'));
  if(!d.engine) { const note = contextNote(ctx, agent); if(note) model.append(el('p', note, 'muted small context-note')); }
  put('general', model);

  // Budget (Claude Code: dollars, Codex: tokens)
  if(d.engine) put('general', budgetSection(agent, d.engine));

  // Permission mode
  const adv = el('button', 'Advanced', 'link'); adv.onclick = () => $('change-permissions').click();
  const perm = section('Permission mode', adv);
  const modes = el('div', undefined, 'modes'); modes.setAttribute('role', 'radiogroup');
  for(const [key, mode] of Object.entries(d.permissions.modes)) {
    const option = el('button', undefined, 'mode' + (d.permissions.mode === key ? ' selected' : '')); option.setAttribute('role', 'radio'); option.setAttribute('aria-checked', String(d.permissions.mode === key));
    option.append(el('strong', mode.label), el('span', d.engine ? (ENGINE_MODES[d.engine.id] || {})[key] || mode.description : mode.description)); option.disabled = locked || !online || agent.archived;
    option.onclick = () => { if(d.permissions.mode !== key) inspectorCall(`agents/${agent.id}/permission-mode`, {mode: key}, 'Permission mode: ' + mode.label); };
    modes.append(option);
  }
  perm.append(modes);
  if(d.permissions.mode === 'custom') perm.append(el('p', 'Custom rules are set. Choose a mode to replace them, or use Advanced.', 'muted small'));
  if(d.permissions.parent_id) perm.append(el('p', 'Also limited by parent agent ' + d.permissions.parent_id + '.', 'muted small'));
  if(locked) perm.append(lockHint(agent));
  put('general', perm);

  // Tools
  if(d.engine) {
    const tools = section('Tools'), chips = el('div', undefined, 'tool-chips');
    for(const tool of d.tools) chips.append(el('span', tool.name, 'chip' + (tool.effective === 'allow' ? ' used' : ' off-chip')));
    tools.append(chips, el('p', `${d.engine.name}’s built-in tools, set by the permission mode above. Crossed-out tools are not available to it.`, 'muted small'));
    put('tools', tools);
    const cc = section('Runs on your Mac');
    if(d.engine.id === 'codex') cc.append(el('p', 'Codex runs as you with your Codex login, inside Codex’s own sandbox: in Auto it can edit files and run commands only within this agent’s folder, with no network. Headless Codex can’t pause for approval, so Ask before changes runs it read-only.', 'muted small'));
    else cc.append(el('p', 'Claude Code runs as you, in this agent’s folder, with your Claude Code login. Its shell commands run on this computer (not in Orcha’s sandbox), so in Auto only simple file commands and read-only ones (like ls) skip approval; use Ask before changes to approve every command.', 'muted small'));
    put('advanced', cc);
  }
  const tools = section('Tools'), list = el('div', undefined, 'tool-list');
  let group = null;
  for(const tool of d.tools) {
    const g = tool.server ? 'MCP · ' + tool.server : 'Built-in';
    if(g !== group) { group = g; list.append(el('div', g, 'info-label spaced')); }
    const block = tool.blocked_by, own = block && ['files','shell','spawn','mcp'].includes(block.reason);
    const row = el('div', undefined, 'tool-row' + (tool.effective === 'deny' ? ' off' : ''));
    const label = el('span', undefined, 'tool-label'); label.title = tool.description;
    label.append(el('span', tool.name.replace(/^mcp_[^_]+_/, ''), 'tool-name'));
    const why = !block || block.reason === 'rule' ? '' : own ? BLOCK_TEXT[block.reason] : block.reason === 'parent' ? 'Limited by parent agent ' + block.agent : block.reason === 'skill' ? 'Not allowed by this agent’s skill' : 'MCP server not attached';
    const select = el('select'); select.setAttribute('aria-label', 'Rule for ' + tool.name);
    const defaultText = tool.effective === 'deny' && !tool.override ? 'Off' : 'Default · ' + (tool.effective === 'ask' ? 'ask' : tool.effective === 'deny' ? 'off' : 'allow');
    for(const [value, text] of [['', defaultText], ['allow','Allow'], ['ask','Ask first'], ['deny','Off']]) select.add(new Option(text, value));
    select.value = tool.override || '';
    const fixedElsewhere = block && !own && block.reason !== 'rule';
    select.disabled = locked || !online || agent.archived || fixedElsewhere;
    if(fixedElsewhere) select.title = why;
    select.onchange = () => {
      const p = structuredClone(d.permissions.policy), value = select.value;
      if(value) p.tools[tool.name] = value; else delete p.tools[tool.name];
      // Allow/Ask must actually enable the tool: switch its category back on.
      if(value === 'allow' || value === 'ask') enableCategory(p, tool);
      inspectorCall(`agents/${agent.id}/permissions`, {permissions: p}, tool.name.replace(/^mcp_[^_]+_/, '') + ': ' + ({allow:'allowed', ask:'asks first', deny:'off', '':'default'}[value]));
    };
    const controls = el('span', undefined, 'tool-controls');
    if(own && !locked && online && !agent.archived) { const on = el('button', 'Turn on', 'link'); on.onclick = () => { const p = structuredClone(d.permissions.policy); enableCategory(p, tool); if(p.tools[tool.name] === 'deny') delete p.tools[tool.name]; inspectorCall(`agents/${agent.id}/permissions`, {permissions: p}, BLOCK_ON[block.reason]); }; controls.append(on); }
    controls.append(select);
    row.append(label, controls); if(why) row.append(el('span', why, 'tool-why')); list.append(row);
  }
  tools.append(list);
  if(locked) tools.append(lockHint(agent));
  if(!d.engine) put('tools', tools);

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
  if(!d.engine) put('tools', mcp);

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
  put('activity', runs);

  // Advanced: where it runs, its role, identity, full permissions
  const where = section('Where it runs');
  const path = el('button', undefined, 'workdir wide'); path.append(folderIcon(), el('span', agent.workdir?.short || '')); path.title = (agent.workdir?.full || '') + '\nClick to copy';
  path.onclick = async () => { try { await navigator.clipboard.writeText(agent.workdir.full); toast('Folder path copied'); } catch(_) { toast(agent.workdir.full); } };
  where.append(path, el('p', d.engine ? `${d.engine.name} runs in this folder on your Mac. Files it creates here show up in Artifacts.` : 'File tools and the isolated shell are confined to this folder. Files created here show up in Artifacts.', 'muted small'));
  put('advanced', where);
  const role = section('Role'); role.append(el('p', d.prompt || 'No role prompt set.', d.prompt ? 'role-text' : 'muted small')); put('advanced', role);
  const ident = section('Details'), grid2 = el('div', undefined, 'insp-grid');
  grid2.append(stat('Engine', d.engine ? d.engine.name : 'Orcha'), stat('Lifecycle', agent.kind === 'task' ? 'One-shot' : 'Persistent'), stat('Skill', d.skill || '—'));
  if(agent.permissions?.parent_id) grid2.append(stat('Parent', agent.permissions.parent_id));
  if(d.engine?.session) grid2.append(stat('Session', d.engine.session.slice(0, 8) + ' · continuous'));
  ident.append(grid2); put('advanced', ident);
  const fullPerm = section('Permissions'); const openPerm = el('button', 'Open full permissions editor'); openPerm.onclick = () => $('change-permissions').click(); openPerm.disabled = !online;
  fullPerm.append(el('p', 'Files, shell, MCP, child agents, permitted peers and per-tool overrides.', 'muted small'), openPerm); put('advanced', fullPerm);

  // Tabs
  const tabs = el('div', undefined, 'insp-tabs'); tabs.setAttribute('role', 'tablist');
  for(const [key, label] of [['general', 'General'], ['tools', 'Tools'], ['advanced', 'Advanced'], ['activity', 'Activity']]) {
    const t = el('button', label); t.type = 'button'; t.setAttribute('role', 'tab'); t.setAttribute('aria-selected', String(inspTab === key));
    t.onclick = () => { inspTab = key; renderInspector(); }; tabs.append(t);
  }
  const order = ['Where it runs', 'Runs on your Mac', 'Role', 'Details', 'Permissions'];
  panes.advanced.sort((x, y) => order.indexOf(x.querySelector('h3').textContent) - order.indexOf(y.querySelector('h3').textContent));
  const pane = el('div', undefined, 'insp-pane'); pane.setAttribute('role', 'tabpanel'); pane.append(...panes[inspTab]);
  box.append(tabs, pane);
}
const BLOCK_TEXT = {files: 'Off · workspace is read only', shell: 'Off · shell commands are disabled', spawn: 'Off · child agents are disabled', mcp: 'Off · MCP tools are disabled'};
const BLOCK_ON = {files: 'File writing turned on', shell: 'Shell commands turned on', spawn: 'Child agents turned on', mcp: 'MCP tools turned on (ask first)'};
function enableCategory(p, tool) {
  if(tool.name === 'write_file') p.files = 'read-write';
  if(tool.name === 'run_shell') p.shell = 'sandbox';
  if(tool.name === 'spawn_agent') p.spawn = true;
  if(tool.server) p.mcp = 'ask';
}
const ENGINE_TAGS = {'claude-code': ['CC', 'Claude Code'], codex: ['CX', 'Codex']};
const SPAWN_NOTES_UNUSED = {
  'claude-code': 'Claude Code runs on this Mac as you, inside the agent’s own folder, using your Claude Code login. Edits and simple file commands in that folder are automatic; other commands and web requests come to Needs you. Change this any time in the agent panel.',
  codex: 'Codex runs on this Mac as you with your Codex login, inside Codex’s own sandbox: it can change files and run commands only in the agent’s folder, with no network. It can’t pause for approval, so Ask before changes runs it read-only.',
};
const CC_MODES = {
  auto: 'Edits files and runs simple file commands (like mkdir or touch) in its folder on its own. Other commands and web requests ask you first.',
  ask: 'Asks you before every edit and every command.',
  'read-only': 'Reads and searches only. No edits or commands.',
};
const ENGINE_MODES = {
  'claude-code': CC_MODES,
  codex: {auto: 'Edits files and runs commands inside its folder, in Codex’s sandbox with no network.', ask: 'Codex can’t pause for approval when run by Orcha, so this runs it read-only.', 'read-only': 'Reads and searches only. No edits or commands.'},
};
function engineModelSelect(engine, agent, onPick) {
  const select = el('select', undefined, 'model-select'), current = agent.model_follows_default ? '' : agent.model;
  for(const m of engine.models) select.add(new Option(m.id === '' && engine.default_model ? `Default · ${engine.default_model}` : m.label, m.id));
  if(current && !engine.models.some(m => m.id === current)) select.add(new Option(current, current));
  select.add(new Option('Custom model…', '__custom__'));
  select.value = current;
  select.onchange = () => { if(select.value === '__custom__') { select.value = current; onPick('__custom__'); } else onPick(select.value); };
  return select;
}
const PERIOD_TEXT = {month: 'this month', day: 'today', total: 'in total'};
function money(v) { return v >= 1000 ? '$' + Math.round(v).toLocaleString() : v === 0 || v >= 0.01 ? '$' + v.toFixed(2) : '$' + v.toFixed(4); }
function budgetSection(agent, engine) {
  const b = engine.budget, usd = b.unit === 'usd', fmt = v => usd ? money(v) : kfmt(Math.round(v)) + ' tokens';
  const sec = section('Budget');
  if(b.limit != null) {
    const bar = el('div', undefined, 'meter'); const fill = el('span'); fill.style.width = (b.percent || 0) + '%'; if(b.percent >= 80) fill.className = 'high'; bar.append(fill);
    bar.setAttribute('role', 'meter'); bar.setAttribute('aria-valuenow', String(b.percent || 0)); bar.setAttribute('aria-label', 'Budget used');
    sec.append(el('p', `${fmt(b.spent)} of ${fmt(b.limit)} ${PERIOD_TEXT[b.period]}`, 'budget-line' + (b.exceeded ? ' over' : '')), bar,
      el('p', b.exceeded ? 'Limit reached — the agent won’t start new runs until you raise it or the period resets.' : `${fmt(b.remaining)} left ${PERIOD_TEXT[b.period]}`, 'muted small'));
  } else {
    sec.append(el('p', 'No limit', 'budget-line'), el('p', `${fmt(engine.spend.day)} today · ${fmt(engine.spend.month)} this month · ${fmt(engine.spend.total)} in total`, 'muted small'));
  }
  const form = el('form', undefined, 'budget-form'); form.noValidate = true;
  const amount = el('input'); amount.type = 'number'; amount.min = usd ? '0.01' : '1000'; amount.step = usd ? '0.5' : '10000'; amount.placeholder = usd ? '5.00' : '500000';
  amount.value = b.limit != null ? String(b.limit) : ''; amount.setAttribute('aria-label', usd ? 'Maximum dollars' : 'Maximum tokens');
  const field = el('span', undefined, 'budget-amount'); if(usd) field.append(el('span', '$', 'budget-prefix')); field.append(amount); if(!usd) field.append(el('span', 'tokens', 'budget-suffix'));
  const period = el('select'); period.setAttribute('aria-label', 'Budget period');
  for(const [v, t] of [['month', 'per month'], ['day', 'per day'], ['total', 'in total']]) period.add(new Option(t, v));
  period.value = b.period || 'month';
  const save = el('button', b.limit != null ? 'Update' : 'Set limit', 'primary'); save.type = 'submit';
  form.append(field, period, save);
  form.onsubmit = e => { e.preventDefault(); const v = parseFloat(amount.value); if(!(v > 0)) { error('Enter a budget above zero.'); amount.focus(); return; } inspectorCall(`agents/${agent.id}/budget`, {limit: v, period: period.value}, `Budget set: ${fmt(v)} ${period.selectedOptions[0].text}`); };
  for(const c of [amount, period, save]) c.disabled = !online || agent.archived;
  sec.append(form);
  if(b.limit != null) { const rm = el('button', 'Remove limit', 'link'); rm.onclick = () => inspectorCall(`agents/${agent.id}/budget`, {limit: null, period: period.value}, 'Budget limit removed'); sec.append(rm); }
  sec.append(el('p', usd ? 'Based on Claude Code’s reported cost. Each run is also capped to what’s left, so one run can’t overshoot.' : 'Codex reports tokens, not dollars. The limit is checked between runs; a run in progress isn’t cut off.', 'muted small'));
  return sec;
}
function folderIcon() { const i = el('span', undefined, 'workdir-icon'); i.setAttribute('aria-hidden', 'true'); i.innerHTML = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"><path d="M2 4.5A1.5 1.5 0 0 1 3.5 3h3l1.5 1.5h4.5A1.5 1.5 0 0 1 14 6v5.5a1.5 1.5 0 0 1-1.5 1.5h-9A1.5 1.5 0 0 1 2 11.5z"/></svg>'; return i; }
$('workdir').onclick = async () => { try { await navigator.clipboard.writeText($('workdir').dataset.path); toast('Folder path copied'); } catch(_) { toast($('workdir').dataset.path); } };
function contextNote(ctx, agent) {
  const k = n => n >= 1000 ? Math.round(n / 1000) + 'k' : String(n), parts = [];
  if(ctx.source === 'loaded' && ctx.model_max && ctx.model_max > ctx.limit_tokens && ctx.limit_tokens === ctx.loaded)
    parts.push(`Ollama is running ${agent.model} with ${ctx.loaded.toLocaleString()} tokens; the model supports ${k(ctx.model_max)}. Raise it with OLLAMA_CONTEXT_LENGTH and restart Ollama.`);
  else if(ctx.source === 'last-loaded') parts.push(`Not loaded right now — using the ${ctx.limit_tokens.toLocaleString()} tokens Ollama last ran it with.`);
  else if(ctx.source === 'ollama-default') parts.push(`Ollama hasn’t loaded ${agent.model} yet, so this assumes its default ${ctx.limit_tokens.toLocaleString()} tokens.`);
  if(ctx.configured_tokens && ctx.limit_tokens === ctx.configured_tokens && ctx.source !== 'config' && (ctx.loaded || ctx.model_max || 0) > ctx.configured_tokens)
    parts.push(`Capped at ${ctx.configured_tokens.toLocaleString()} by context_tokens in config.json.`);
  if(ctx.reply_reserve) parts.push(`${ctx.reply_reserve.toLocaleString()} tokens are kept free for each reply; older history is summarized before it would be cut off.`);
  return parts.join(' ');
}
function lockHint(agent) { const p = el('p', undefined, 'lock-hint'); p.append('Working now. Pause to change access. '); const b = el('button', 'Pause', 'link'); b.onclick = () => inspectorCall(`agents/${agent.id}/pause`, {}, 'Paused'); p.append(b); return p; }

/* ---------- MCP dialog: quick add, paste config, manual ---------- */
let mcpFor = null, mcpTab = 'quick', mcpPresets = [], mcpPreset = null, pasteTimer = null;
function setMcpTab(tab) {
  mcpTab = tab;
  for(const b of document.querySelectorAll('[data-mcp-tab]')) b.setAttribute('aria-selected', String(b.dataset.mcpTab === tab));
  for(const panel of document.querySelectorAll('[data-mcp-panel]')) panel.hidden = panel.dataset.mcpPanel !== tab;
  $('save-mcp').textContent = tab === 'paste' ? 'Add servers' : 'Add server';
  $('mcp-results').replaceChildren();
}
for(const b of document.querySelectorAll('[data-mcp-tab]')) b.onclick = () => setMcpTab(b.dataset.mcpTab);
async function openMcp(agentId) {
  mcpFor = agentId; $('mcp-form').reset(); $('mcp-timeout').value = 30; $('mcp-attach-agent').textContent = agentId; $('mcp-attach').checked = true;
  mcpPreset = null; $('mcp-preset-inputs').replaceChildren(); $('mcp-paste-preview').textContent = '';
  setMcpTab('quick'); $('mcp-dialog').showModal();
  $('mcp-presets').replaceChildren(el('p', 'Checking what’s installed…', 'muted'));
  try { mcpPresets = await api('mcp/presets'); } catch(e) { mcpPresets = []; }
  renderPresets();
}
function renderPresets() {
  const grid = $('mcp-presets'); grid.replaceChildren();
  const existing = new Set((details?.mcp || []).map(s => s.name));
  for(const preset of mcpPresets) {
    const card = el('button', undefined, 'preset' + (mcpPreset === preset.id ? ' selected' : '')); card.type = 'button';
    card.setAttribute('role', 'radio'); card.setAttribute('aria-checked', String(mcpPreset === preset.id)); card.disabled = !preset.ready;
    const top = el('span', undefined, 'preset-top'); top.append(el('strong', preset.name));
    if(existing.has(preset.id)) top.append(el('span', 'Added', 'pill on')); else if(!preset.ready) top.append(el('span', 'Needs setup', 'pill warn'));
    card.append(top, el('span', preset.description, 'preset-desc'), el('code', [preset.command, ...preset.args].join(' '), 'preset-cmd'));
    if(!preset.ready && preset.install_hint) card.append(el('span', preset.install_hint, 'preset-hint'));
    card.onclick = () => { mcpPreset = preset.id; renderPresets(); renderPresetInputs(); };
    grid.append(card);
  }
}
function renderPresetInputs() {
  const box = $('mcp-preset-inputs'); box.replaceChildren();
  const preset = mcpPresets.find(p => p.id === mcpPreset); if(!preset) return;
  for(const spec of preset.inputs) { const label = el('label', spec.label); const input = el('input'); input.dataset.key = spec.key; input.placeholder = spec.placeholder || ''; input.spellcheck = false; label.append(input); box.append(label); }
  box.querySelector('input')?.focus();
}
$('mcp-paste').oninput = () => { clearTimeout(pasteTimer); pasteTimer = setTimeout(previewPaste, 250); };
function previewPaste() {
  const text = $('mcp-paste').value.trim(), out = $('mcp-paste-preview'); if(!text) { out.textContent = ''; return; }
  try {
    if(!'{['.includes(text[0])) { out.textContent = 'Will add 1 server from this command.'; return; }
    let v = JSON.parse(text); v = v.mcpServers || v.servers || v;
    const names = v.command || v.url ? ['1 server'] : Object.keys(v);
    out.textContent = names.length ? 'Will add: ' + names.join(', ') : 'No servers found in this JSON.';
  } catch(e) { out.textContent = 'Not valid JSON yet: ' + e.message; }
}
$('cancel-mcp').onclick = () => $('mcp-dialog').close();
$('mcp-form').onsubmit = async event => {
  event.preventDefault();
  if(!$('mcp-trusted').checked) { error('Tick “I trust this server” to continue.'); $('mcp-trusted').focus(); return; }
  const save = $('save-mcp'), label = save.textContent; save.disabled = true; save.textContent = 'Connecting…';
  const results = $('mcp-results'); results.replaceChildren();
  let added = [];
  try {
    if(mcpTab === 'quick') {
      if(!mcpPreset) throw new Error('Pick a server first.');
      const inputs = {}; for(const input of $('mcp-preset-inputs').querySelectorAll('input')) inputs[input.dataset.key] = input.value;
      const server = await api('mcp/preset', {preset: mcpPreset, inputs, trusted: true});
      added = [{name: server.name, ok: !server.error, error: server.error, tools: server.tools}];
    } else if(mcpTab === 'paste') {
      if(!$('mcp-paste').value.trim()) throw new Error('Paste a config or a command first.');
      added = await api('mcp/import', {config: $('mcp-paste').value, trusted: true});
    } else {
      const lines = id => $(id).value.split('\n').map(x => x.trim()).filter(Boolean), env = {};
      for(const line of lines('mcp-env')) { const i = line.indexOf('='); if(i < 1) throw new Error('Environment lines must look like KEY=value'); env[line.slice(0, i).trim()] = line.slice(i + 1); }
      if(!$('mcp-name').value.trim() || !$('mcp-command').value.trim()) throw new Error('Name and command are required.');
      const server = await api('mcp', {name: $('mcp-name').value.trim(), command: $('mcp-command').value.trim(), args: lines('mcp-args'), env, cwd: $('mcp-cwd').value.trim() || null, timeout: +$('mcp-timeout').value || 30, trusted: true});
      added = [{name: server.name, ok: !server.error, error: server.error, tools: server.tools}];
    }
    const connected = added.filter(r => r.ok);
    if($('mcp-attach').checked && mcpFor && connected.length) {
      const current = (details?.mcp || []).filter(s => s.attached && !s.from_skill).map(s => s.name);
      try { updateAgent(await api(`agents/${mcpFor}/mcp`, {servers: [...new Set([...current, ...connected.map(r => r.name)])]})); } catch(e) { error('Added, but could not attach: ' + e.message); }
    }
    if(added.every(r => r.ok)) { $('mcp-dialog').close(); toast(added.length === 1 ? `${added[0].name} connected · ${added[0].tools.length} tool${added[0].tools.length === 1 ? '' : 's'}` : `${added.length} servers connected`); }
    else for(const r of added) { const row = el('p', undefined, 'mcp-result ' + (r.ok ? 'ok' : 'bad')); row.append(el('strong', r.name + ' '), r.ok ? `connected · ${r.tools.length} tools` : r.error); results.append(row); }
  } catch(e) { error(e.message); }
  finally { save.disabled = false; save.textContent = label; scheduleDetails(0); }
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
const FILE_KINDS = {
  image: ['png','jpg','jpeg','gif','webp','svg','bmp','ico','heic','tif','tiff'],
  pdf: ['pdf'],
  sheet: ['csv','tsv','xls','xlsx','ods','numbers'],
  doc: ['doc','docx','rtf','odt','pages'],
  slides: ['ppt','pptx','key','odp'],
  code: ['py','js','ts','tsx','jsx','json','html','htm','css','scss','sh','bash','zsh','go','rs','java','kt','c','h','cpp','hpp','cs','rb','php','swift','yaml','yml','toml','xml','sql','ipynb','r','lua','pl','ini','cfg'],
  text: ['md','markdown','txt','log','rst','tex','org'],
  archive: ['zip','tar','gz','tgz','bz2','xz','7z','rar'],
  audio: ['mp3','wav','m4a','flac','ogg','aac'],
  video: ['mp4','mov','webm','mkv','avi','m4v'],
};
const PAGE = '<path d="M6 2.75h7.5L18.25 7.5v12.25a1.5 1.5 0 0 1-1.5 1.5H6a1.5 1.5 0 0 1-1.5-1.5V4.25A1.5 1.5 0 0 1 6 2.75z"/><path d="M13.25 2.75V7.5h5"/>';
const FILE_ICONS = {
  image: '<rect x="3.25" y="4.25" width="17.5" height="15.5" rx="2.25"/><circle cx="9" cy="9.5" r="1.75"/><path d="m4 17.5 4.75-4.75 3.25 3.25 2.75-2.75 5 5"/>',
  pdf: PAGE + '<text x="11.4" y="17.4" text-anchor="middle" font-size="5.6" font-weight="700" font-family="-apple-system,Segoe UI,sans-serif" fill="currentColor" stroke="none">PDF</text>',
  sheet: PAGE + '<path d="M7.5 11.25h8.25M7.5 14.5h8.25M7.5 17.75h8.25M11.6 11.25v6.5"/>',
  doc: PAGE + '<path d="M7.75 11.5h7M7.75 14.5h7M7.75 17.5h4.5"/>',
  slides: '<rect x="3.25" y="4.25" width="17.5" height="12" rx="1.75"/><path d="M12 16.25v3.5M8.5 19.75h7"/><path d="M8 12.5l2.5-2.75 2 2 3.5-3.75"/>',
  code: PAGE + '<path d="m9.5 12.5-2 2.25 2 2.25M13.5 12.5l2 2.25-2 2.25"/>',
  text: PAGE + '<path d="M7.75 11.5h7.5M7.75 14.25h7.5M7.75 17h5"/>',
  archive: PAGE + '<path d="M11 3v2h1.5v2H11v2h1.5v2H11"/><rect x="10" y="13" width="3.5" height="4" rx="1"/>',
  audio: '<path d="M9.5 17.5V6.25l9-2v11"/><circle cx="7.25" cy="17.5" r="2.25"/><circle cx="16.25" cy="15.25" r="2.25"/>',
  video: '<rect x="3.25" y="6" width="12.5" height="12" rx="2"/><path d="m15.75 10.25 5-3v9.5l-5-3"/>',
  file: PAGE,
};
function fileKind(item) { const ext = fileType(item).toLowerCase(); return Object.keys(FILE_KINDS).find(kind => FILE_KINDS[kind].includes(ext)) || 'file'; }
function fileIcon(item) {
  const kind = fileKind(item), tile = el('span', undefined, 'file-icon ' + kind); tile.setAttribute('aria-hidden', 'true');
  tile.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">' + FILE_ICONS[kind] + '</svg>';
  return tile;
}
function fileType(item) { const name = item.path.split('/').pop(); return name.includes('.') && !name.startsWith('.') ? name.split('.').pop().slice(0, 6).toUpperCase() : 'FILE'; }
function startOfDay(d) { const x = new Date(d); x.setHours(0, 0, 0, 0); return x.getTime(); }
function timeGroup(ts) {
  const t = ts * 1000, today = startOfDay(Date.now()), day = 86400000, d = new Date(t), now = new Date();
  if(t >= today) return 'Today';
  if(t >= today - day) return 'Yesterday';
  if(t >= today - 7 * day) return 'Previous 7 days';
  if(t >= today - 30 * day) return 'Previous 30 days';
  return d.toLocaleDateString([], d.getFullYear() === now.getFullYear() ? {month: 'long'} : {month: 'long', year: 'numeric'});
}
function fileTime(ts) {
  const t = ts * 1000, d = new Date(t);
  if(t >= startOfDay(Date.now()) - 86400000) return d.toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'});
  if(t >= startOfDay(Date.now()) - 7 * 86400000) return d.toLocaleDateString([], {weekday: 'short'}) + ' ' + d.toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'});
  return d.toLocaleDateString([], {month: 'short', day: 'numeric', year: d.getFullYear() === new Date().getFullYear() ? undefined : 'numeric'});
}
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
  const typeSelect = $('artifact-type'), currentType = typeSelect.value, types = [...new Set(all.map(fileType))].sort();
  typeSelect.replaceChildren(new Option('All types', ''), ...(all.some(a => a.uploaded) ? [new Option('Uploaded by you', '@uploaded')] : []), ...types.map(t => new Option(t, t)));
  typeSelect.value = [...typeSelect.options].some(o => o.value === currentType) ? currentType : '';
  const query = $('artifact-search').value.trim().toLowerCase();
  const shown = all.filter(a => (!filter.value || a.agent === filter.value)
    && (!typeSelect.value || (typeSelect.value === '@uploaded' ? a.uploaded : fileType(a) === typeSelect.value))
    && (!query || a.path.toLowerCase().includes(query) || a.agent.toLowerCase().includes(query)));
  const filtering = !!(filter.value || typeSelect.value || query);
  $('artifact-clear').hidden = !filtering;
  $('artifacts-subtitle').textContent = !artifacts ? 'Loading…' : !all.length ? 'Files your agents create appear here.'
    : filtering ? `${shown.length} of ${all.length} file${all.length === 1 ? '' : 's'}`
    : `${all.length} file${all.length === 1 ? '' : 's'} from ${new Set(all.map(a => a.agent)).size} agent${new Set(all.map(a => a.agent)).size === 1 ? '' : 's'}`;
  const grid = $('artifact-grid'); grid.replaceChildren();
  if(!artifacts) { grid.append(el('p', 'Loading artifacts…', 'muted')); return; }
  if(!shown.length) { grid.append(el('p', all.length ? 'No files match these filters.' : 'No artifacts yet. When an agent saves a file in its workspace (with write_file or the shell), it shows up here.', 'muted')); return; }
  const groups = new Map();
  for(const item of [...shown].sort((a, b) => b.modified - a.modified)) { const label = timeGroup(item.modified); if(!groups.has(label)) groups.set(label, []); groups.get(label).push(item); }
  for(const [label, items] of groups) {
    const head = el('h2', undefined, 'time-group'); head.append(el('span', label), el('span', String(items.length), 'time-count')); grid.append(head);
    for(const item of items) {
    const card = el('button', undefined, 'artifact-card'); card.setAttribute('role', 'listitem'); card.title = 'Open ' + item.agent + ' / ' + item.path;
    const ext = fileType(item);
    const body = el('span', undefined, 'artifact-text');
    const meta = el('span', undefined, 'artifact-meta'); meta.append(el('span', ext, 'artifact-ext'), ' · ' + item.agent + ' · ' + size(item.bytes) + ' · ' + fileTime(item.modified));
    body.append(el('span', item.path.split('/').pop(), 'artifact-path'), ...(item.path.includes('/') ? [el('span', item.path.slice(0, item.path.lastIndexOf('/') + 1), 'artifact-dir')] : []), meta);
    card.append(fileIcon(item), body);
    if(item.uploaded) card.append(el('span', 'Uploaded', 'pill off artifact-badge'));
    card.onclick = () => openArtifact(item); grid.append(card);
    }
  }
  if(artifacts.truncated) grid.append(el('p', 'Some workspaces have more files than shown.', 'muted'));
}
function closeViewer() {
  if(viewerUrl) URL.revokeObjectURL(viewerUrl); viewerUrl = null; openItem = null;
  $('artifact-viewer').hidden = true; $('artifact-grid').hidden = false; document.querySelector('.artifact-filters').hidden = false; $('artifact-body').replaceChildren();
}
async function openArtifact(item) {
  closeViewer(); openItem = item;
  $('artifact-grid').hidden = true; document.querySelector('.artifact-filters').hidden = true; $('artifact-viewer').hidden = false;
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
$('artifact-type').onchange = renderArtifacts;
$('artifact-search').oninput = renderArtifacts;
$('artifact-search').onkeydown = e => { if(e.key === 'Escape') { $('artifact-search').value = ''; renderArtifacts(); } };
$('artifact-clear').onclick = () => { $('artifact-search').value = ''; $('artifact-filter').value = ''; $('artifact-type').value = ''; renderArtifacts(); $('artifact-search').focus(); };
if(pageFromHash() !== 'agent') showPage(pageFromHash());
/* ---------- Theme ---------- */
function currentTheme() { return document.documentElement.getAttribute('data-theme') || 'system'; }
function applyTheme(choice) {
  if(choice === 'system') document.documentElement.removeAttribute('data-theme'); else document.documentElement.setAttribute('data-theme', choice);
  try { if(choice === 'system') localStorage.removeItem('orcha-theme'); else localStorage.setItem('orcha-theme', choice); } catch(_) {}
  for(const b of document.querySelectorAll('[data-theme-choice]')) b.setAttribute('aria-pressed', String(b.dataset.themeChoice === choice));
  const meta = document.querySelector('meta[name="theme-color"]'); if(meta) meta.content = getComputedStyle(document.body).backgroundColor;
}
for(const b of document.querySelectorAll('[data-theme-choice]')) b.onclick = () => applyTheme(b.dataset.themeChoice);
applyTheme(currentTheme());
if('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
connect();
