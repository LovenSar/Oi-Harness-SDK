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
    --error: #b42318; --ok: #067647;
  }
  * { box-sizing: border-box; }
  body { margin: 0; height: 100vh; display: flex; flex-direction: column;
         font: 14px/1.55 -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif;
         background: var(--bg); color: var(--text); }
  header { display: flex; align-items: center; gap: 12px; padding: 10px 16px;
           background: var(--panel); border-bottom: 1px solid var(--line); }
  header h1 { font-size: 15px; margin: 0; font-weight: 650; }
  header .meta { color: var(--muted); font-size: 12px; }
  header .status { margin-left: auto; font-size: 12px; padding: 2px 8px;
                   border-radius: 10px; background: #eef2f7; }
  header .status.running { background: #e8f1ff; color: var(--accent); }
  main { flex: 1; min-height: 0; display: grid; grid-template-columns: 1fr 460px; }
  #left { display: flex; flex-direction: column; min-height: 0; }
  #chat { flex: 1; overflow: auto; padding: 16px; }
  .msg { margin: 0 0 12px; max-width: 820px; }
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
  .empty { color: var(--muted); font-size: 12px; padding: 8px 2px; }
  @media (max-width: 900px) { main { grid-template-columns: 1fr; }
    aside { display: none; } }
</style>
</head>
<body>
<header>
  <h1>Oi Kernel Console</h1>
  <span class="meta" id="meta">connecting…</span>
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
      <button data-pane="logs">日志</button>
      <button data-pane="state">状态</button>
    </div>
    <div class="pane active" id="pane-events"></div>
    <div class="pane" id="pane-logs"></div>
    <div class="pane" id="pane-state"><pre id="state-json" class="logline"></pre></div>
  </aside>
</main>
<script>
const chat = document.getElementById('chat');
const empty = document.getElementById('chat-empty');
const statusEl = document.getElementById('status');
const metaEl = document.getElementById('meta');
const eventsPane = document.getElementById('pane-events');
const logsPane = document.getElementById('pane-logs');
const stateEl = document.getElementById('state-json');
const input = document.getElementById('input');
const send = document.getElementById('send');
let busy = false;
let toolCards = {};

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
function addThinking(text) {
  clearEmpty();
  const box = el('details', 'think');
  box.open = false;
  box.appendChild(el('summary', '', '思考过程（' + text.length + ' 字符）'));
  box.appendChild(el('div', '', text));
  chat.appendChild(box); scrollChat();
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
function setBusy(value, text) {
  busy = value;
  send.disabled = value;
  statusEl.textContent = text || (value ? 'running' : 'idle');
  statusEl.className = 'status' + (value ? ' running' : '');
}

async function refresh() {
  try {
    const res = await fetch('/api/state');
    const data = await res.json();
    metaEl.textContent = data.model + ' · ' + data.workspace;
    stateEl.textContent = JSON.stringify(
      {busy: data.busy, status: data.status, messages: data.messages.length,
       model: data.model, base_url: data.base_url, workspace: data.workspace}, null, 2);
  } catch (err) { metaEl.textContent = 'state unavailable'; }
}
async function sendMessage() {
  const text = input.value.trim();
  if (!text || busy) return;
  input.value = '';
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
  else if (kind === 'thinking') { addThinking(data.text); }
  else if (kind === 'model_response') {
    addAssistant(data.text);
    addEvent('model_response', data.finish_reason, {
      input_tokens: data.input_tokens, output_tokens: data.output_tokens,
      reasoning_chars: data.reasoning_chars, metrics: data.metrics}, data.ts);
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
    addEvent('run_started', data.run_id, {messages: data.messages, workspace: data.workspace}, data.ts);
  }
  else if (kind === 'run_finished') {
    setBusy(false, data.status || 'idle');
    addEvent('run_finished', data.status, {
      turns: data.turns, input_tokens: data.input_tokens, output_tokens: data.output_tokens,
      seconds: data.seconds, error: data.error}, data.ts);
    refresh();
  }
  else if (kind === 'state') {
    setBusy(!!data.busy, data.status); refresh();
  }
  else if (kind === 'reset') {
    chat.innerHTML = ''; eventsPane.innerHTML = ''; logsPane.innerHTML = '';
    const note = el('div', 'empty', '已清空。');
    chat.appendChild(note);
  }
};
refresh();
</script>
</body>
</html>
"""
