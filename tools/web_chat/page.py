"""Single-page UI for the web console (no build step, no dependencies)."""
from __future__ import annotations

PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="data:,">
<title>Oi Kernel Console</title>
<style>
  :root {
    --bg: #f6f7f9; --panel: #fff; --line: #e3e6ea; --text: #20242a;
    --muted: #6b7280; --accent: #2563eb; --think: #fef7e0; --tool: #eef6ff;
    --error: #b42318; --ok: #067647; --warn: #b54708;
  }
  * { box-sizing: border-box; }
  body { margin: 0; height: 100vh; display: flex; flex-direction: column;
         font: 14px/1.55 -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif;
         background: var(--bg); color: var(--text); }
  header { display: flex; align-items: center; gap: 10px; padding: 10px 16px;
           background: var(--panel); border-bottom: 1px solid var(--line); }
  header h1 { font-size: 15px; margin: 0; font-weight: 650; }
  header .meta { color: var(--muted); font-size: 12px; }
  header .spacer { flex: 1; }
  header select, header .status { font-size: 12px; padding: 3px 7px;
           border-radius: 8px; border: 1px solid var(--line); background: #fff; }
  header .status { background: #eef2f7; }
  header .status.running { background: #e8f1ff; color: var(--accent); }
  main { flex: 1; min-height: 0; display: grid; grid-template-columns: 1fr 460px; }
  #left { display: flex; flex-direction: column; min-height: 0; }
  #chat { flex: 1; overflow: auto; padding: 16px 16px 74px; }
  .msg { margin: 0 0 12px; max-width: 860px; }
  .msg .role { font-size: 11px; color: var(--muted); margin-bottom: 3px;
               text-transform: uppercase; letter-spacing: .04em; }
  .bubble { padding: 9px 12px; border-radius: 10px; background: var(--panel);
            border: 1px solid var(--line); white-space: pre-wrap; word-break: break-word; }
  .msg.user .bubble { background: #e8f1ff; border-color: #cfe0ff; }
  .think { background: var(--think); border: 1px solid #f2e3b3; border-radius: 10px;
           padding: 8px 11px; margin: 0 0 10px; white-space: pre-wrap;
           color: #6b5310; font-size: 13px; }
  .think summary { cursor: pointer; font-size: 11px; color: #8a6d1a; }
  .tool { background: var(--tool); border: 1px solid #d5e6fb; border-radius: 10px;
          padding: 8px 11px; margin: 0 0 10px; font-size: 12.5px; }
  .tool .name { font-weight: 650; color: #1e40af; }
  .tool pre { margin: 6px 0 0; padding: 7px 9px; background: #fff; border-radius: 7px;
              border: 1px solid #dbe7f6; overflow: auto; max-height: 220px;
              font: 12px/1.45 ui-monospace, Consolas, monospace; white-space: pre-wrap; }
  .approval { background: #fff8eb; border: 1px solid #f5d9a8; border-radius: 10px;
              padding: 10px 12px; margin: 0 0 10px; font-size: 13px; }
  .approval .title { font-weight: 650; color: var(--warn); }
  .approval .args { font: 12px/1.45 ui-monospace, Consolas, monospace;
                    color: #6b5310; word-break: break-all; margin: 4px 0 8px; }
  .approval button { margin-right: 6px; padding: 4px 10px; border-radius: 7px;
                     border: 1px solid var(--line); background: #fff; cursor: pointer; }
  .approval button.primary { background: var(--accent); color: #fff; border-color: var(--accent); }
  .approval button.danger { color: var(--error); border-color: #f0c7c2; }
  #compose { display: flex; gap: 8px; padding: 10px 16px; background: var(--panel);
             border-top: 1px solid var(--line); }
  #input { flex: 1; resize: none; height: 62px; padding: 8px 10px; border-radius: 9px;
           border: 1px solid var(--line); font: inherit; }
  #send { padding: 0 20px; border: 0; border-radius: 9px; background: var(--accent);
          color: #fff; font: inherit; cursor: pointer; }
  #send:disabled { background: #9db4e8; cursor: default; }
  aside { border-left: 1px solid var(--line); background: var(--panel);
          display: flex; flex-direction: column; min-height: 0; }
  .tabs { display: flex; border-bottom: 1px solid var(--line); }
  .tabs button { flex: 1; padding: 9px; border: 0; background: transparent;
                 font: inherit; color: var(--muted); cursor: pointer; }
  .tabs button.active { color: var(--text); box-shadow: inset 0 -2px 0 var(--accent); }
  .pane { display: none; flex: 1; overflow: auto; padding: 8px 10px; }
  .pane.active { display: block; }
  .evt { border-bottom: 1px solid #f0f2f5; padding: 5px 2px; font-size: 12px; }
  .evt .k { font-weight: 600; color: #334155; }
  .evt .t { color: var(--muted); float: right; font-variant-numeric: tabular-nums; }
  .evt pre { margin: 3px 0 0; color: #475569; font: 11.5px/1.4 ui-monospace, Consolas, monospace;
             white-space: pre-wrap; word-break: break-word; }
  .evt.error .k { color: var(--error); }
  .logline { font: 12px/1.5 ui-monospace, Consolas, monospace; padding: 2px 0;
             border-bottom: 1px solid #f4f5f7; white-space: pre-wrap; }
  .logline.error { color: var(--error); }
  .agent { border: 1px solid #dbe7f6; border-radius: 9px; padding: 8px 10px;
           margin: 0 0 8px; background: #f8fbff; font-size: 12.5px; }
  .agent .head { display: flex; align-items: center; gap: 8px; }
  .agent .name { font-weight: 650; color: #1e40af; }
  .agent .status { margin-left: auto; font-size: 11px; padding: 1px 7px;
                   border-radius: 8px; background: #e8f1ff; color: var(--accent); }
  .agent .status.completed, .agent .status.answered { background: #e7f6ec; color: var(--ok); }
  .agent .status.cancelled, .agent .status.budget_exceeded { background: #fdecea; color: var(--error); }
  .agent .task { color: #475569; margin: 4px 0; }
  .agent .meta { color: var(--muted); font: 11.5px/1.4 ui-monospace, Consolas, monospace; }
  .agent .summary { color: #334155; margin-top: 4px; white-space: pre-wrap; }
  .agent button { margin-top: 6px; padding: 3px 9px; border-radius: 6px;
                  border: 1px solid #f0c7c2; color: var(--error); background: #fff;
                  cursor: pointer; }
  .empty { color: var(--muted); font-size: 12px; padding: 8px 2px; }
  #stats { position: fixed; right: 14px; bottom: 14px; z-index: 10;
           background: rgba(32,36,42,.92); color: #fff; border-radius: 10px;
           padding: 8px 12px; font: 12px/1.5 ui-monospace, Consolas, monospace;
           box-shadow: 0 4px 14px rgba(0,0,0,.18); min-width: 190px; }
  #stats .row { display: flex; justify-content: space-between; gap: 12px; }
  #stats b { color: #93c5fd; font-weight: 650; }
  @media (max-width: 900px) { main { grid-template-columns: 1fr; }
    aside { display: none; } }
</style>
</head>
<body>
<header>
  <h1>Oi Kernel Console</h1>
  <span class="meta" id="meta">connecting…</span>
  <span class="spacer"></span>
  <select id="effort" title="思考强度">
    <option value="auto">思考: 自动</option>
    <option value="low">思考: 低</option>
    <option value="medium">思考: 中</option>
    <option value="high">思考: 高</option>
  </select>
  <span class="status" id="status">idle</span>
</header>
<main>
  <section id="left">
    <div id="chat"><div class="empty" id="chat-empty">发一条消息开始。思考、工具调用与内核事件在右侧。</div></div>
    <div id="compose">
      <textarea id="input" placeholder="输入消息，Enter 发送，Shift+Enter 换行"></textarea>
      <button id="send">发送</button>
    </div>
  </section>
  <aside>
    <div class="tabs">
      <button data-pane="events" class="active">事件</button>
      <button data-pane="subagents">子代理</button>
      <button data-pane="logs">日志</button>
      <button data-pane="state">状态</button>
    </div>
    <div class="pane active" id="pane-events"></div>
    <div class="pane" id="pane-subagents"></div>
    <div class="pane" id="pane-logs"></div>
    <div class="pane" id="pane-state"><pre id="state-json" class="logline"></pre></div>
  </aside>
</main>
<div id="stats">
  <div class="row"><span>速度</span><b id="tps">0.0</b><span>tok/s</span></div>
  <div class="row"><span>本任务</span><b id="tasktok">0</b><span>est tok</span></div>
  <div class="row"><span>上次运行</span><b id="runtok">-</b><span>in/out</span></div>
</div>
<script>
const chat = document.getElementById('chat');
const empty = document.getElementById('chat-empty');
const statusEl = document.getElementById('status');
const metaEl = document.getElementById('meta');
const eventsPane = document.getElementById('pane-events');
const logsPane = document.getElementById('pane-logs');
const stateEl = document.getElementById('state-json');
const subagentsPane = document.getElementById('pane-subagents');
const input = document.getElementById('input');
const send = document.getElementById('send');
const effort = document.getElementById('effort');
const tpsEl = document.getElementById('tps');
const taskTokEl = document.getElementById('tasktok');
const runTokEl = document.getElementById('runtok');
let busy = false;
let toolCards = {};
let agentRecords = {};
let currentThink = null;
let currentAnswer = null;
let currentAnswerWrap = null;
let taskChars = 0;

function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}
function clearEmpty() { if (empty && empty.parentNode) empty.remove(); }
function scrollChat() { chat.scrollTop = chat.scrollHeight; }
function scrollPane(pane) { pane.scrollTop = pane.scrollHeight; }

function addUser(text) {
  clearEmpty();
  const wrap = el('div', 'msg user');
  wrap.appendChild(el('div', 'role', 'you'));
  wrap.appendChild(el('div', 'bubble', text));
  chat.appendChild(wrap); scrollChat();
}
function addAssistant(text) {
  if (!text) return;
  clearEmpty();
  const wrap = el('div', 'msg assistant');
  wrap.appendChild(el('div', 'role', 'assistant'));
  wrap.appendChild(el('div', 'bubble', text));
  chat.appendChild(wrap); scrollChat();
}
function ensureThink() {
  if (currentThink) return currentThink;
  clearEmpty();
  const box = el('details', 'think');
  box.open = false;
  const summary = el('summary', '', '思考过程');
  const body = el('div');
  box.appendChild(summary); box.appendChild(body);
  chat.appendChild(box); scrollChat();
  currentThink = {box: box, body: body, chars: 0};
  return currentThink;
}
function ensureAnswerWrap() {
  if (currentAnswerWrap) return currentAnswerWrap;
  clearEmpty();
  const wrap = el('div', 'msg assistant');
  wrap.appendChild(el('div', 'role', 'assistant'));
  const bubble = el('div', 'bubble');
  wrap.appendChild(bubble);
  chat.appendChild(wrap); scrollChat();
  currentAnswerWrap = {wrap: wrap, bubble: bubble, chars: 0};
  return currentAnswerWrap;
}
function appendDelta(stream, text) {
  if (stream === 'reasoning') {
    const target = ensureThink();
    target.body.textContent += text;
    target.chars += text.length;
    target.box.querySelector('summary').textContent = '思考过程（' + target.chars + ' 字符）';
  } else {
    const target = ensureAnswerWrap();
    target.bubble.textContent += text;
    target.chars += text.length;
  }
  scrollChat();
}
function addToolCall(call) {
  clearEmpty();
  const box = el('div', 'tool');
  box.appendChild(el('span', 'name', '⚙ ' + call.name));
  box.appendChild(el('span', '', '  ' + call.call_id));
  const pre = el('pre');
  pre.textContent = JSON.stringify(call.arguments || {}, null, 2);
  box.appendChild(pre);
  chat.appendChild(box); scrollChat();
  toolCards[call.call_id] = box;
}
function finishTool(payload) {
  const callId = payload.call_id || payload.call || '';
  const box = toolCards[callId] || el('div', 'tool');
  if (!toolCards[callId]) chat.appendChild(box);
  box.appendChild(el('div', '', '结果 · ' + (payload.status || '')));
  const pre = el('pre');
  pre.textContent = String(payload.output || payload.error || '').slice(0, 4000);
  box.appendChild(pre); scrollChat();
}
function addApproval(item) {
  clearEmpty();
  const box = el('div', 'approval');
  box.appendChild(el('div', 'title', '需要审批 · ' + (item.tool_name || '')));
  box.appendChild(el('div', 'args', (item.call_id || '') + '  ' +
    String(item.arguments_sha256 || '').slice(0, 32)));
  const allow = el('button', 'primary', '允许一次');
  const always = el('button', '', '一直允许');
  const deny = el('button', 'danger', '拒绝');
  allow.onclick = () => resolveApproval(item, false);
  always.onclick = () => resolveApproval(item, true);
  deny.onclick = () => rejectApproval(item);
  box.appendChild(allow); box.appendChild(always); box.appendChild(deny);
  chat.appendChild(box); scrollChat();
}
async function resolveApproval(item, remember) {
  await fetch('/api/approve', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({run_id: item.run_id, call_id: item.call_id, remember: remember})
  });
  refresh();
}
async function rejectApproval(item) {
  await fetch('/api/reject', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({run_id: item.run_id, call_id: item.call_id})
  });
  refresh();
}
function addEvent(kind, extra, payload, ts) {
  const row = el('div', 'evt' + (String(kind).includes('error') ? ' error' : ''));
  const head = el('div');
  head.appendChild(el('span', 'k', kind + (extra ? ' · ' + extra : '')));
  head.appendChild(el('span', 't', ts ? new Date(ts * 1000).toLocaleTimeString() : ''));
  row.appendChild(head);
  if (payload && Object.keys(payload).length) {
    const pre = el('pre');
    pre.textContent = JSON.stringify(payload).slice(0, 900);
    row.appendChild(pre);
  }
  eventsPane.appendChild(row);
  while (eventsPane.childElementCount > 500) eventsPane.firstChild.remove();
  scrollPane(eventsPane);
}
function addLog(level, message) {
  const line = el('div', 'logline' + (level === 'error' ? ' error' : ''),
                  '[' + level + '] ' + message);
  logsPane.appendChild(line);
  while (logsPane.childElementCount > 500) logsPane.firstChild.remove();
  scrollPane(logsPane);
}
function mergeSubagent(record) {
  if (!record || !record.child_id) return;
  agentRecords[record.child_id] = Object.assign(
    agentRecords[record.child_id] || {child_id: record.child_id}, record);
  renderSubagents();
}
function renderSubagents() {
  subagentsPane.innerHTML = '';
  const records = Object.values(agentRecords);
  if (!records.length) {
    subagentsPane.appendChild(el('div', 'empty', '还没有子代理。让模型调用 subagent 工具。'));
    return;
  }
  records.forEach((record) => {
    const card = el('div', 'agent');
    const head = el('div', 'head');
    head.appendChild(el('span', 'name', '🤖 ' + record.child_id));
    head.appendChild(el('span', 'status ' + (record.status || ''),
                         record.status || 'running'));
    card.appendChild(head);
    card.appendChild(el('div', 'task', String(record.task || '').slice(0, 200)));
    card.appendChild(el('div', 'meta',
      'turns=' + (record.turns || 0) + ' · events=' + (record.events || 0) +
      ' · usage=' + JSON.stringify(record.usage || {})));
    if (record.summary) {
      card.appendChild(el('div', 'summary', String(record.summary).slice(0, 240)));
    }
    if (record.status === 'running' || record.status === 'cancelling') {
      const stop = el('button', '', '停止');
      stop.onclick = () => cancelSubagent(record.child_id);
      card.appendChild(stop);
    }
    subagentsPane.appendChild(card);
  });
}
async function cancelSubagent(childId) {
  await fetch('/api/subagent/cancel', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({child_id: childId})
  });
  mergeSubagent({child_id: childId, status: 'cancelling'});
}

function setBusy(value, text) {
  busy = value;
  send.disabled = value;
  statusEl.textContent = text || (value ? 'running' : 'idle');
  statusEl.className = 'status' + (value ? ' running' : '');
}
function resetLive() {
  currentThink = null;
  currentAnswer = null;
  currentAnswerWrap = null;
  taskChars = 0;
  tpsEl.textContent = '0.0';
  taskTokEl.textContent = '0';
}

function syncEffortOptions(capabilities, current) {
  const levels = (capabilities && capabilities.reasoning_levels) || [];
  const wanted = ['auto', ...levels];
  const existing = Array.from(effort.options).map((option) => option.value);
  if (wanted.join(',') !== existing.join(',')) {
    effort.innerHTML = '';
    wanted.forEach((value) => {
      const option = document.createElement('option');
      option.value = value;
      option.textContent = value === 'auto' ? '思考: 自动' : '思考: ' + value;
      effort.appendChild(option);
    });
  }
  effort.value = current && wanted.includes(current) ? current : 'auto';
}

async function refresh() {
  try {
    const res = await fetch('/api/state');
    const data = await res.json();
    metaEl.textContent = data.model + (data.stream ? ' · stream' : ' · blocking');
    syncEffortOptions(data.capabilities, data.reasoning_effort);
    stateEl.textContent = JSON.stringify({
      busy: data.busy, status: data.status, messages: data.messages.length,
      model: data.model, base_url: data.base_url, stream: data.stream,
      reasoning_effort: data.reasoning_effort, journal: data.journal,
      usage: data.usage, live: data.live,
      pending_approvals: data.pending_approvals
    }, null, 2);
    if (data.pending_approvals && data.pending_approvals.length) {
      if (!document.querySelector('.approval')) {
        data.pending_approvals.forEach(addApproval);
      }
    }
    (data.subagents || []).forEach(mergeSubagent);
  } catch (err) { metaEl.textContent = 'state unavailable'; }
}
async function sendMessage() {
  const text = input.value.trim();
  if (!text || busy) return;
  input.value = '';
  resetLive();
  const res = await fetch('/api/chat', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({message: text})
  });
  if (!res.ok) {
    const data = await res.json().catch(() => ({}));
    addLog('error', data.error || ('HTTP ' + res.status));
  }
}

send.addEventListener('click', sendMessage);
input.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendMessage(); }
});
effort.addEventListener('change', async () => {
  await fetch('/api/settings', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({reasoning_effort: effort.value})
  });
  refresh();
});
document.querySelectorAll('.tabs button').forEach((button) => {
  button.addEventListener('click', () => {
    document.querySelectorAll('.tabs button').forEach((b) => b.classList.remove('active'));
    document.querySelectorAll('.pane').forEach((p) => p.classList.remove('active'));
    button.classList.add('active');
    document.getElementById('pane-' + button.dataset.pane).classList.add('active');
  });
});

const source = new EventSource('/api/events');
source.onopen = () => { metaEl.textContent = 'connected'; refresh(); };
source.onerror = () => { metaEl.textContent = 'reconnecting…'; };
source.onmessage = (event) => {
  let data;
  try { data = JSON.parse(event.data); } catch (err) { return; }
  const kind = data.kind || '';
  if (kind === 'user_message') { addUser(data.text); }
  else if (kind === 'token') {
    appendDelta(data.stream, data.text);
    taskChars += String(data.text || '').length;
    tpsEl.textContent = Number(data.tok_per_s || 0).toFixed(1);
    taskTokEl.textContent = Math.round(taskChars / 4);
  }
  else if (kind === 'thinking') {
    // Non-streaming adapters deliver the whole reasoning at once.
    const target = ensureThink();
    target.body.textContent += data.text;
    target.chars += String(data.text || '').length;
    target.box.querySelector('summary').textContent =
      '思考过程（' + target.chars + ' 字符）';
  }
  else if (kind === 'model_response') {
    if (!currentAnswerWrap && data.text) addAssistant(data.text);
    addEvent('model_response', data.finish_reason, {
      input_tokens: data.input_tokens, output_tokens: data.output_tokens,
      reasoning_chars: data.reasoning_chars, metrics: data.metrics}, data.ts);
    currentThink = null;
    currentAnswerWrap = null;
  }
  else if (kind === 'tool_call') { addToolCall(data); }
  else if (kind === 'model_request') {
    addEvent('model_request', data.count + ' messages', {messages: data.messages}, data.ts);
  }
  else if (kind === 'compaction') {
    addEvent('compaction', data.phase + ' · ' + data.trigger,
             {messages: data.messages, estimated_tokens: data.estimated_tokens,
              summary: data.summary}, data.ts);
  }
  else if (kind === 'kernel_event') {
    const payload = data.payload || {};
    if (data.event_kind === 'tool_finished' || data.event_kind === 'tool_completed'
        || data.event_kind === 'tool_result') { finishTool(payload); }
    addEvent(data.event_kind, data.turn_id ? 'turn ' + data.turn_id : '',
             payload, data.ts);
  }
  else if (kind === 'log') { addLog(data.level || 'info', data.message || ''); }
  else if (kind === 'run_started') {
    setBusy(true, 'running');
    addEvent('run_started', data.run_id, {messages: data.messages,
             workspace: data.workspace, journal: data.journal}, data.ts);
  }
  else if (kind === 'run_finished') {
    setBusy(false, data.status || 'idle');
    if (data.input_tokens !== null || data.output_tokens !== null) {
      runTokEl.textContent = (data.input_tokens ?? '-') + '/' + (data.output_tokens ?? '-');
    }
    addEvent('run_finished', data.status, {
      turns: data.turns, input_tokens: data.input_tokens, output_tokens: data.output_tokens,
      estimated_output_tokens: data.estimated_output_tokens,
      seconds: data.seconds, error: data.error}, data.ts);
    refresh();
  }
  else if (kind === 'subagent_started') {
    mergeSubagent({child_id: data.child_id, task: data.task, status: 'running',
                   events: 0, turns: 0, usage: {}});
    addEvent('subagent_started', data.child_id, {task: data.task}, data.ts);
  }
  else if (kind === 'subagent_event') {
    const record = agentRecords[data.child_id] || {child_id: data.child_id};
    const payload = data.payload || {};
    if (data.event_kind === 'answer') {
      record.status = 'answered';
      record.summary = payload.text || record.summary;
    } else if (['runtime_error', 'budget_exceeded', 'run_stopped'].includes(data.event_kind)) {
      record.status = data.event_kind;
      record.summary = payload.error || record.summary;
    }
    record.events = (record.events || 0) + 1;
    mergeSubagent(record);
    addEvent('subagent:' + data.event_kind, data.child_id, payload, data.ts);
  }
  else if (kind === 'subagent_receipt') {
    mergeSubagent({child_id: data.child_id, status: data.status,
                   turns: data.turns, usage: data.usage, summary: data.summary});
    addEvent('subagent_receipt', data.child_id, {
      status: data.status, turns: data.turns, usage: data.usage}, data.ts);
  }
  else if (kind === 'approval_resolved') {
    addEvent('approval_resolved', data.status, data, data.ts);
    document.querySelectorAll('.approval').forEach((node) => node.remove());
    refresh();
  }
  else if (kind === 'state') {
    setBusy(!!data.busy, data.status); refresh();
  }
  else if (kind === 'reset') {
    chat.innerHTML = ''; eventsPane.innerHTML = ''; logsPane.innerHTML = '';
    const note = el('div', 'empty', '已清空。');
    chat.appendChild(note);
    resetLive();
  }
};
renderSubagents();
refresh();
</script>
</body>
</html>
"""
