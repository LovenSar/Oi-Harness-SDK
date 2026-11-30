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
  main { flex: 1; min-height: 0; display: grid;
         grid-template-columns: 210px 1fr 440px; }
  #sessions { border-right: 1px solid var(--line); background: var(--panel);
              display: flex; flex-direction: column; min-height: 0; }
  #new-session { margin: 10px; padding: 8px; border-radius: 8px;
                 border: 1px dashed var(--line); background: #fff; cursor: pointer; }
  #new-session:hover { background: #f2f5f9; }
  #session-list { flex: 1; overflow: auto; padding: 0 8px 8px; }
  .session-item { padding: 8px 10px; border-radius: 8px; cursor: pointer;
                  border: 1px solid transparent; margin-bottom: 4px; }
  .session-item:hover { background: #f2f5f9; }
  .session-item.active { background: #e8f1ff; border-color: #cfe0ff; }
  .session-item b { display: block; font-size: 12.5px; font-weight: 600;
                    white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .session-item span { color: var(--muted); font-size: 11px; }
  .session-head { display: flex; align-items: center; gap: 6px; }
  .session-head b { flex: 1; }
  .session-item .copy { border: 0; background: transparent; cursor: pointer;
                        color: var(--muted); font-size: 13px; padding: 0 2px; }
  .session-item .copy:hover { color: var(--accent); }
  .session-path { font: 11px/1.4 ui-monospace, Consolas, monospace;
                  color: var(--muted); cursor: pointer; max-width: 430px;
                  overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .session-path:hover { color: var(--accent); }
  .last-run { font: 11px/1.4 ui-monospace, Consolas, monospace;
              color: var(--muted); white-space: nowrap; }
  #left { display: flex; flex-direction: column; min-height: 0; }
  #chat { flex: 1; overflow: auto; padding: 16px 16px 74px; }
  .msg { margin: 0 0 12px; max-width: 860px; }
  .msg .role { font-size: 11px; color: var(--muted); margin-bottom: 3px;
               text-transform: uppercase; letter-spacing: .04em; }
  .bubble { padding: 9px 12px; border-radius: 10px; background: var(--panel);
            border: 1px solid var(--line); white-space: pre-wrap; word-break: break-word; }
  .msg.user .bubble { background: #e8f1ff; border-color: #cfe0ff; }
  .bubble.clamped { max-height: 420px; overflow: hidden; position: relative; }
  .bubble.clamped::after { content: ''; position: absolute; left: 0; right: 0;
                           bottom: 0; height: 56px; pointer-events: none;
                           background: linear-gradient(rgba(255,255,255,0), #fff); }
  .msg.user .bubble.clamped::after {
    background: linear-gradient(rgba(232,241,255,0), #e8f1ff); }
  button.expand { margin-top: 4px; padding: 2px 0; border: 0; background: transparent;
                  color: var(--accent); cursor: pointer; font-size: 12px; }
  .think { background: var(--think); border: 1px solid #f2e3b3; border-radius: 10px;
           padding: 8px 11px; margin: 0 0 10px; white-space: pre-wrap;
           color: #6b5310; font-size: 13px; }
  .think summary { cursor: pointer; font-size: 11px; color: #8a6d1a; list-style: none; }
  .think summary::-webkit-details-marker { display: none; }
  .think summary::before { content: '▸ '; }
  .think[open] summary::before { content: '▾ '; }
  .activity { background: #fbfcfe; border: 1px solid var(--line); border-radius: 10px;
              padding: 6px 10px; margin: 0 0 10px; }
  .activity > summary { cursor: pointer; font-size: 11.5px; color: var(--muted);
                        list-style: none; }
  .activity > summary::-webkit-details-marker { display: none; }
  .activity > summary::before { content: '▸ '; }
  .activity[open] > summary::before { content: '▾ '; }
  .activity-body { margin-top: 6px; }
  .tool { background: var(--tool); border: 1px solid #d5e6fb; border-radius: 10px;
          padding: 8px 11px; margin: 0 0 10px; font-size: 12.5px; }
  .tool .name { font-weight: 650; color: #1e40af; }
  .tool pre { margin: 6px 0 0; padding: 7px 9px; background: #fff; border-radius: 7px;
              border: 1px solid #dbe7f6; overflow: auto; max-height: 220px;
              font: 12px/1.45 ui-monospace, Consolas, monospace; white-space: pre-wrap; }
  .traj-head { display: flex; align-items: baseline; gap: 8px; margin: 2px 0 8px; }
  .traj-head b { font-size: 13px; }
  .traj-muted { color: var(--muted); font-size: 11.5px; }
  .traj-run { margin: 0 0 12px; }
  .traj-run-head { display: flex; align-items: center; gap: 6px; padding: 4px 0;
                   border-bottom: 1px solid var(--line); margin-bottom: 6px; }
  .traj-run-id { font: 11px/1.4 ui-monospace, Consolas, monospace; color: var(--muted); }
  .traj-turn { border: 1px solid var(--line); border-radius: 9px; background: #fbfcfe;
               margin: 0 0 7px; padding: 5px 8px; }
  .traj-turn > summary { cursor: pointer; font-size: 12px; color: var(--muted);
                         list-style: none; display: flex; align-items: center; gap: 6px; }
  .traj-turn > summary::-webkit-details-marker { display: none; }
  .traj-turn > summary::before { content: '▸ '; }
  .traj-turn[open] > summary::before { content: '▾ '; }
  .traj-turn-body { margin-top: 5px; }
  .traj-model { font-size: 12px; color: var(--muted); padding: 3px 0 6px;
                border-bottom: 1px dashed var(--line); margin-bottom: 6px; }
  .traj-tool { background: var(--tool); border: 1px solid #d5e6fb; border-radius: 8px;
               padding: 5px 8px; margin: 0 0 6px; font-size: 12px; }
  .traj-tool.bad { background: #fff5f4; border-color: #f0c7c2; }
  .traj-tool.warn { background: #fff8eb; border-color: #f5d9a8; }
  .traj-tool-head { display: flex; align-items: center; gap: 6px; }
  .traj-tool-name { font-weight: 650; color: #1e40af; }
  .traj-tool.bad .traj-tool-name { color: var(--error); }
  .traj-call { margin-left: auto; font: 10.5px/1.3 ui-monospace, Consolas, monospace;
               color: var(--muted); }
  .traj-tool details { margin-top: 4px; }
  .traj-tool summary { cursor: pointer; font-size: 11px; color: var(--muted); }
  .traj-tool pre { margin: 4px 0 0; padding: 6px 8px; background: #fff; border-radius: 6px;
                   border: 1px solid #dbe7f6; overflow: auto; max-height: 180px;
                   font: 11.5px/1.45 ui-monospace, Consolas, monospace; white-space: pre-wrap; }
  .traj-badge { font-size: 10px; padding: 1px 6px; border-radius: 999px;
                background: #eef2f7; color: var(--muted); }
  .traj-badge.ok { background: #e8f5ee; color: var(--ok); }
  .traj-badge.bad { background: #fdecea; color: var(--error); }
  .traj-badge.warn { background: #fff4e5; color: var(--warn); }
  .traj-badge.live { background: #e8f1ff; color: var(--accent); }
  .traj-diag { margin-top: 10px; font-size: 11.5px; }
  .traj-diag summary { cursor: pointer; color: var(--muted); }
  .traj-diag-row { padding: 2px 0; border-bottom: 1px solid #f0f2f5; }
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
  #send.stop { background: #b91c1c; }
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
  .note { color: var(--muted); font-size: 11.5px; padding: 2px 2px 6px; }
  #stats { position: fixed; right: 14px; bottom: 14px; z-index: 10;
           background: rgba(32,36,42,.92); color: #fff; border-radius: 10px;
           padding: 8px 12px; font: 12px/1.5 ui-monospace, Consolas, monospace;
           box-shadow: 0 4px 14px rgba(0,0,0,.18); min-width: 190px; }
  #stats .row { display: flex; justify-content: space-between; gap: 12px; }
  #stats b { color: #93c5fd; font-weight: 650; }
  @media (max-width: 1100px) { main { grid-template-columns: 170px 1fr; }
    aside { display: none; } }
  @media (max-width: 760px) { main { grid-template-columns: 1fr; }
    #sessions { display: none; } }
  button.icon { border: 1px solid var(--line); background: #fff; border-radius: 8px;
                width: 30px; height: 26px; cursor: pointer; font-size: 14px; }
  .modal { position: fixed; inset: 0; background: rgba(15,23,42,.45); z-index: 50;
           display: flex; align-items: center; justify-content: center; }
  .modal.hidden { display: none; }
  .modal-box { width: min(980px, 94vw); height: min(720px, 88vh); background: var(--panel);
               border-radius: 14px; display: flex; flex-direction: column;
               box-shadow: 0 18px 50px rgba(0,0,0,.25); overflow: hidden; }
  .modal-head { display: flex; align-items: center; padding: 12px 16px;
                border-bottom: 1px solid var(--line); }
  .modal-head h2 { font-size: 16px; margin: 0; }
  .modal-head .icon { margin-left: auto; }
  .modal-body { flex: 1; min-height: 0; display: grid; grid-template-columns: 230px 1fr; }
  .provider-list { border-right: 1px solid var(--line); padding: 10px;
                   display: flex; flex-direction: column; gap: 6px; overflow: auto; }
  .provider-item { padding: 8px 10px; border-radius: 8px; cursor: pointer;
                   border: 1px solid transparent; }
  .provider-item:hover { background: #f2f5f9; }
  .provider-item.active { background: #e8f1ff; border-color: #cfe0ff; }
  .provider-item b { display: block; font-size: 13px; }
  .provider-item span { color: var(--muted); font-size: 11px; word-break: break-all; }
  .provider-list > button { margin-top: auto; padding: 7px; border-radius: 8px;
                            border: 1px dashed var(--line); background: #fff; cursor: pointer; }
  .provider-panel { padding: 14px 16px; overflow: auto; }
  #provider-form { display: flex; flex-direction: column; gap: 10px; max-width: 520px; }
  #provider-form label { display: flex; flex-direction: column; gap: 4px; font-size: 12px;
                         color: var(--muted); }
  #provider-form input { padding: 8px 10px; border: 1px solid var(--line); border-radius: 8px;
                         font: inherit; }
  .form-actions { display: flex; gap: 8px; }
  .form-actions button, .provider-actions button { padding: 6px 12px; border-radius: 8px;
                         border: 1px solid var(--line); background: #fff; cursor: pointer; }
  .form-actions .primary { background: var(--accent); color: #fff; border-color: var(--accent); }
  .provider-actions .danger { color: var(--error); border-color: #f0c7c2; }
  .provider-head { display: flex; align-items: flex-start; gap: 12px; }
  .provider-actions { margin-left: auto; display: flex; gap: 6px; }
  .provider-head .muted { display: block; color: var(--muted); font-size: 12px; }
  #pv-status { margin: 8px 0; font-size: 12px; }
  #model-search { width: 100%; padding: 8px 10px; border: 1px solid var(--line);
                  border-radius: 8px; font: inherit; margin-bottom: 10px; }
  .model-group { margin-bottom: 12px; }
  .model-group h3 { font-size: 12px; color: var(--muted); margin: 0 0 4px;
                    text-transform: uppercase; letter-spacing: .04em; }
  .model-row { display: flex; align-items: center; gap: 8px; padding: 6px 8px;
               border-radius: 7px; cursor: pointer; }
  .model-row:hover { background: #f2f5f9; }
  .model-row.active { background: #e8f1ff; }
  .model-row .name { font-size: 13px; }
  .model-row .meta { color: var(--muted); font-size: 11px; margin-left: auto; }
  .model-row .tag { font-size: 10px; padding: 1px 5px; border-radius: 6px;
                    background: #eef2f7; color: #475569; }
</style>
</head>
<body>
<header>
  <h1>Oi Kernel Console</h1>
  <span class="meta" id="meta">connecting…</span>
  <span class="session-path" id="session-path" title="点击复制 session 信息"></span>
  <span class="last-run" id="last-run" title="上次运行耗时与 token"></span>
  <span class="spacer"></span>
  <select id="effort" title="思考强度">
    <option value="auto">思考: 自动</option>
    <option value="low">思考: 低</option>
    <option value="medium">思考: 中</option>
    <option value="high">思考: 高</option>
  </select>
  <button id="settings-btn" class="icon" title="供应商与模型">⚙</button>
  <span class="status" id="status">idle</span>
</header>
<div id="settings-modal" class="modal hidden">
  <div class="modal-box">
    <div class="modal-head">
      <h2>供应商与模型</h2>
      <button id="settings-close" class="icon">×</button>
    </div>
    <div class="modal-body">
      <aside class="provider-list">
        <div id="provider-items"></div>
        <button id="provider-add-toggle">+ 添加供应商</button>
      </aside>
      <section class="provider-panel">
        <div id="provider-form" class="hidden">
          <label>名称<input id="pf-name" placeholder="我的网关"></label>
          <label>API 地址<input id="pf-base" placeholder="http://127.0.0.1:3425/v1"></label>
          <label>API 格式<select id="pf-format">
            <option value="openai">OpenAI 兼容</option>
            <option value="anthropic">Anthropic Messages</option>
          </select></label>
          <label>API Key<input id="pf-key" type="password" placeholder="留空沿用当前内存中的 Key"></label>
          <label>默认模型<input id="pf-model" placeholder="group/auto-balance"></label>
          <div class="form-actions">
            <button id="pf-save" class="primary">保存并切换</button>
            <button id="pf-cancel">取消</button>
          </div>
        </div>
        <div id="provider-view">
          <div class="provider-head">
            <div>
              <b id="pv-name">-</b>
              <span id="pv-base" class="muted"></span>
            </div>
            <div class="provider-actions">
              <button id="pv-test">检测连接</button>
              <button id="pv-refresh">同步模型</button>
              <button id="pv-remove" class="danger">删除</button>
            </div>
          </div>
          <div id="pv-status" class="muted"></div>
          <input id="model-search" placeholder="搜索模型…">
          <div id="model-groups"></div>
        </div>
      </section>
    </div>
  </div>
</div>
<main>
  <nav id="sessions">
    <button id="new-session">+ 新会话</button>
    <div id="session-list"></div>
  </nav>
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
      <button data-pane="trajectory">轨迹</button>
      <button data-pane="subagents">子代理</button>
      <button data-pane="logs">日志</button>
      <button data-pane="state">状态</button>
    </div>
    <div class="pane active" id="pane-events"></div>
    <div class="pane" id="pane-trajectory"><div id="trajectory"></div></div>
    <div class="pane" id="pane-subagents"></div>
    <div class="pane" id="pane-logs"></div>
    <div class="pane" id="pane-state"><pre id="state-json" class="logline"></pre></div>
  </aside>
</main>
<div id="stats">
  <div class="row"><span>速度</span><b id="tps">0.0</b><span>tok/s</span></div>
  <div class="row"><span>本任务</span><b id="tasktok">0</b><span>est tok</span></div>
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
const lastRunEl = document.getElementById('last-run');
let busy = false;
let stopping = false;
let toolCards = {};
let agentRecords = {};
let runStartedAt = 0;
let runTimer = null;
const sessionList = document.getElementById('session-list');
const sessionPath = document.getElementById('session-path');
let sessionsData = {active: '', sessions: []};
let currentThink = null;
let currentAnswer = null;
let currentAnswerWrap = null;
let currentActivity = null;
let activityChars = 0;
let activityTools = 0;
let taskChars = 0;

function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}
function clearEmpty() {
  if (empty && empty.parentNode) empty.remove();
  // resetView() rebuilds the placeholder, so drop every empty-state node,
  // not just the one captured at load time.
  chat.querySelectorAll('.empty').forEach((node) => node.remove());
}
function scrollChat() { chat.scrollTop = chat.scrollHeight; }
function scrollPane(pane) { pane.scrollTop = pane.scrollHeight; }

function clampBubble(wrap, bubble) {
  if (!wrap || !bubble || wrap.querySelector('.expand')) return;
  if (bubble.scrollHeight <= 430) return;
  bubble.classList.add('clamped');
  const button = el('button', 'expand', '展开全部');
  button.onclick = () => {
    const clamped = bubble.classList.toggle('clamped');
    button.textContent = clamped ? '展开全部' : '收起';
    scrollChat();
  };
  wrap.appendChild(button);
}
function addUser(text) {
  clearEmpty();
  const wrap = el('div', 'msg user');
  wrap.appendChild(el('div', 'role', 'you'));
  const bubble = el('div', 'bubble', text);
  wrap.appendChild(bubble);
  chat.appendChild(wrap);
  clampBubble(wrap, bubble);
  scrollChat();
}
function addAssistant(text) {
  if (!text) return;
  clearEmpty();
  const wrap = el('div', 'msg assistant');
  wrap.appendChild(el('div', 'role', 'assistant'));
  const bubble = el('div', 'bubble', text);
  wrap.appendChild(bubble);
  chat.appendChild(wrap);
  clampBubble(wrap, bubble);
  scrollChat();
}
function updateActivitySummary() {
  if (!currentActivity) return;
  const parts = [];
  if (activityChars) parts.push('思考 ' + activityChars + ' 字');
  if (activityTools) parts.push('工具 ' + activityTools + ' 次');
  currentActivity.summary.textContent =
    '工作过程' + (parts.length ? ' · ' + parts.join(' · ') : '');
}
function ensureActivity() {
  if (currentActivity) return currentActivity;
  clearEmpty();
  const box = el('details', 'activity');
  box.open = true;
  const summary = el('summary', '', '工作过程');
  const body = el('div', 'activity-body');
  box.appendChild(summary); box.appendChild(body);
  chat.appendChild(box); scrollChat();
  currentActivity = {box: box, summary: summary, body: body};
  updateActivitySummary();
  return currentActivity;
}
function finishActivity(status) {
  // Keep the trail expanded when the run did not produce a formal answer
  // (cancelled/failed); collapse it only after a completed answer.
  if (currentActivity && status === 'completed') currentActivity.box.open = false;
  currentActivity = null;
  activityChars = 0;
  activityTools = 0;
}
function addActivityText(text) {
  const activity = ensureActivity();
  const wrap = el('div', 'msg assistant');
  wrap.appendChild(el('div', 'role', 'assistant'));
  const bubble = el('div', 'bubble', text);
  wrap.appendChild(bubble);
  activity.body.appendChild(wrap);
  clampBubble(wrap, bubble);
  scrollChat();
}
function ensureThink() {
  if (currentThink) return currentThink;
  const activity = ensureActivity();
  const box = el('details', 'think');
  box.open = true;
  const summary = el('summary', '', '思考过程');
  const body = el('div');
  box.appendChild(summary); box.appendChild(body);
  activity.body.appendChild(box); scrollChat();
  currentThink = {box: box, body: body, chars: 0};
  return currentThink;
}
function thinkLabel(chars) {
  return chars ? '已深度思考（' + chars + ' 字）' : '思考过程';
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
    activityChars += text.length;
    target.box.querySelector('summary').textContent = thinkLabel(target.chars);
    updateActivitySummary();
  } else {
    const target = ensureAnswerWrap();
    target.bubble.textContent += text;
    target.chars += text.length;
  }
  scrollChat();
}
function addToolCall(call) {
  const activity = ensureActivity();
  const box = el('div', 'tool');
  box.appendChild(el('span', 'name', '⚙ ' + call.name));
  box.appendChild(el('span', '', '  ' + call.call_id));
  const pre = el('pre');
  const args = call.arguments;
  pre.textContent = typeof args === 'string'
    ? args : JSON.stringify(args || {}, null, 2);
  box.appendChild(pre);
  activity.body.appendChild(box); scrollChat();
  toolCards[call.call_id] = box;
  activityTools += 1;
  updateActivitySummary();
}
function finishTool(payload) {
  const callId = payload.call_id || payload.call || '';
  const box = toolCards[callId] || el('div', 'tool');
  if (!toolCards[callId]) ensureActivity().body.appendChild(box);
  box.appendChild(el('div', '', '结果 · ' + (payload.status || '')));
  const pre = el('pre');
  // Kernel events carry output_preview (bounded); journal still has the rest.
  pre.textContent = String(payload.output || payload.output_preview ||
                           payload.error || '').slice(0, 4000);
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

function formatSeconds(value) {
  const seconds = Number(value);
  if (!Number.isFinite(seconds) || seconds <= 0) return '';
  return seconds >= 10 ? seconds.toFixed(1) + 's' : seconds.toFixed(2) + 's';
}
function renderLastRun(info) {
  const time = info && formatSeconds(info.seconds);
  if (!time) { lastRunEl.textContent = ''; return; }
  const tokens = (info.input_tokens != null || info.output_tokens != null)
    ? ' · in ' + (info.input_tokens ?? '-') + ' / out ' + (info.output_tokens ?? '-')
    : '';
  lastRunEl.textContent = '上次运行 ' + time + tokens;
  lastRunEl.title = '状态 ' + (info.status || '-') + tokens;
}
function tickRunningStatus() {
  if (!busy || stopping || !runStartedAt) return;
  statusEl.textContent = 'running · ' +
    ((Date.now() - runStartedAt) / 1000).toFixed(1) + 's';
}
function startRunClock() {
  runStartedAt = Date.now();
  tickRunningStatus();
  if (!runTimer) runTimer = setInterval(tickRunningStatus, 500);
}
function stopRunClock() {
  if (runTimer) { clearInterval(runTimer); runTimer = null; }
  runStartedAt = 0;
}
function setBusy(value, text) {
  busy = value;
  if (!value) stopping = false;
  send.disabled = false;
  send.textContent = value ? (stopping ? '结束中…' : '结束') : '发送';
  send.classList.toggle('stop', value);
  send.title = value ? '中断当前运行' : '发送消息';
  statusEl.className = 'status' + (value ? ' running' : '');
  if (value) {
    statusEl.textContent = stopping ? 'cancelling' : (text || 'running');
    startRunClock();
  } else {
    stopRunClock();
    statusEl.textContent = text || 'idle';
  }
}
async function stopRun() {
  if (!busy) return;
  stopping = true;
  send.disabled = true;
  send.textContent = '结束中…';
  statusEl.textContent = 'cancelling';
  try {
    const res = await fetch('/api/stop', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'
    });
    const data = await res.json().catch(() => ({}));
    if (!data.ok) {
      stopping = false;
      send.disabled = false;
      send.textContent = '结束';
      statusEl.textContent = 'running';
    }
  } catch (err) {
    stopping = false;
    send.disabled = false;
    send.textContent = '结束';
    statusEl.textContent = 'running';
  }
}
function shortId(id) {
  const parts = String(id || '').split('-');
  return '#' + (parts[parts.length - 1] || id);
}
function sessionCopyText(session) {
  return [
    'session: ' + session.id,
    'name: ' + session.name,
    'workspace: ' + (session.workspace || ''),
    'journal: ' + (session.journal || ''),
    'status: ' + (session.status || ''),
    'messages: ' + (session.messages || 0),
  ].join('\\n');
}
function copyText(text) {
  // Try the synchronous path first: it still runs inside the click gesture,
  // where execCommand('copy') is accepted. The async Clipboard API needs a
  // permission and may reject in embedded or automation browsers.
  const area = document.createElement('textarea');
  area.value = text;
  area.style.position = 'fixed';
  area.style.opacity = '0';
  document.body.appendChild(area);
  area.focus();
  area.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
  area.remove();
  if (ok) return Promise.resolve(true);
  if (navigator.clipboard && navigator.clipboard.writeText) {
    return navigator.clipboard.writeText(text).then(() => true).catch(() => false);
  }
  return Promise.resolve(false);
}
async function copySessionInfo(session, button) {
  const ok = await copyText(sessionCopyText(session));
  if (button) {
    const old = button.textContent;
    button.textContent = ok ? '✓' : '!';
    setTimeout(() => { button.textContent = old; }, 1200);
  }
}
function renderSessions() {
  sessionList.innerHTML = '';
  (sessionsData.sessions || []).forEach((session) => {
    const item = el('div', 'session-item' +
      (session.id === sessionsData.active ? ' active' : ''));
    const head = el('div', 'session-head');
    head.appendChild(el('b', '', session.name));
    const copy = el('button', 'copy', '⧉');
    copy.title = '复制 session id / workspace / journal';
    copy.onclick = (event) => {
      event.stopPropagation();
      copySessionInfo(session, copy);
    };
    head.appendChild(copy);
    item.appendChild(head);
    item.appendChild(el('span', '',
      shortId(session.id) + ' · ' +
      (session.busy ? 'running · ' : '') + (session.messages || 0) + ' 条消息'));
    item.title = session.workspace || '';
    item.onclick = () => selectSession(session.id);
    item.ondblclick = () => renameSession(session);
    sessionList.appendChild(item);
  });
}
function renderHistory(messages, total) {
  const list = messages || [];
  // Drop the reset placeholder before painting; otherwise it sits above the
  // restored conversation forever.
  chat.querySelectorAll('.empty').forEach((node) => node.remove());
  let toolResults = 0;
  const toolCalls = {};
  list.forEach((message) => {
    const role = message.role;
    if (role === 'system') return;
    if (role === 'user') {
      addUser(String(message.content || ''));
      return;
    }
    if (role === 'assistant') {
      const content = String(message.content || '');
      if (content) addAssistant(content);
      (message.tool_calls || []).forEach((call) => {
        const name = (call.function || {}).name;
        if (name) toolCalls[name] = (toolCalls[name] || 0) + 1;
      });
      return;
    }
    if (role === 'tool') toolResults += 1;
  });
  if (total && total > list.length) {
    chat.insertBefore(el('div', 'note',
      '仅显示最近 ' + list.length + ' 条，共 ' + total + ' 条；完整记录在 journal。'),
      chat.firstChild);
  }
  const names = Object.keys(toolCalls);
  if (names.length || toolResults) {
    const summary = names.map(
      (name) => (toolCalls[name] > 1 ? name + ' ×' + toolCalls[name] : name)).join(' · ');
    chat.appendChild(el('div', 'note',
      '本段历史含 ' + summary + ' 共 ' + toolResults +
      ' 次工具输出，已在预览中折叠；完整内容见 journal 与事件流。'));
  }
  if (!chat.childElementCount) {
    chat.appendChild(el('div', 'empty', '这个会话还没有消息。'));
  }
  scrollChat();
}
function resetView() {
  chat.innerHTML = '';
  eventsPane.innerHTML = '';
  logsPane.innerHTML = '';
  agentRecords = {};
  toolCards = {};
  currentThink = null;
  currentAnswer = null;
  currentAnswerWrap = null;
  currentActivity = null;
  activityChars = 0;
  activityTools = 0;
  document.querySelectorAll('.approval').forEach((node) => node.remove());
  renderSubagents();
  if (typeof trajectoryReset === 'function') trajectoryReset();
  resetLive();
  chat.appendChild(el('div', 'empty', '新会话。发一条消息开始。'));
}
async function switchSession(request) {
  const response = await fetch(request.path, {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(request.body)
  });
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    addLog('error', data.error || ('HTTP ' + response.status));
    return false;
  }
  resetView();
  const data = await refresh();
  renderHistory(data && data.messages, data && data.message_count);
  connectEvents();
  if (typeof trajectorySchedule === 'function') trajectorySchedule(0);
  return true;
}
function selectSession(sessionId) {
  return switchSession({path: '/api/sessions/select', body: {session_id: sessionId}});
}
function newSession() {
  return switchSession({path: '/api/sessions', body: {name: ''}});
}
async function renameSession(session) {
  const name = prompt('会话名称', session.name);
  if (!name || name === session.name) return;
  await fetch('/api/sessions/rename', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({session_id: session.id, name: name})
  });
  refresh();
}

function resetLive() {
  currentThink = null;
  currentAnswer = null;
  currentAnswerWrap = null;
  currentActivity = null;
  activityChars = 0;
  activityTools = 0;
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
    sessionsData = data.sessions || sessionsData;
    renderSessions();
    const activeRecord = (sessionsData.sessions || []).find(
      (session) => session.id === sessionsData.active);
    if (activeRecord) {
      const tail = String(activeRecord.workspace || '')
        .split(/[\\/]/).slice(-2).join('/');
      sessionPath.textContent = activeRecord.id + ' · ' + tail;
      sessionPath.title = sessionCopyText(activeRecord);
      sessionPath.onclick = () => copySessionInfo(activeRecord, null);
    }
    metaEl.textContent = data.model + (data.stream ? ' · stream' : ' · blocking');
    renderLastRun(data.last_run);
    syncEffortOptions(data.capabilities, data.reasoning_effort);
    stateEl.textContent = JSON.stringify({
      busy: data.busy, status: data.status,
      messages: data.message_count ?? data.messages.length,
      model: data.model, base_url: data.base_url, stream: data.stream,
      reasoning_effort: data.reasoning_effort, journal: data.journal,
      usage: data.usage, live: data.live,
      last_run: data.last_run,
      pending_approvals: data.pending_approvals
    }, null, 2);
    if (data.pending_approvals && data.pending_approvals.length) {
      if (!document.querySelector('.approval')) {
        data.pending_approvals.forEach(addApproval);
      }
    }
    (data.subagents || []).forEach(mergeSubagent);
    return data;
  } catch (err) {
    metaEl.textContent = 'state unavailable';
    return null;
  }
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

send.addEventListener('click', () => { if (busy) stopRun(); else sendMessage(); });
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

let source = null;
function connectEvents() {
  if (source) source.close();
  // History is painted from /api/state; start the stream at the tail so the
  // same events are not rendered twice.
  source = new EventSource('/api/events?cursor=latest');
  source.onopen = () => { metaEl.textContent = 'connected'; refresh(); };
  source.onerror = () => { metaEl.textContent = 'reconnecting…'; };
  source.onmessage = onEvent;
}
function onEvent(event) {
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
    const piece = String(data.text || '').length;
    target.body.textContent += data.text;
    target.chars += piece;
    activityChars += piece;
    target.box.querySelector('summary').textContent = thinkLabel(target.chars);
    updateActivitySummary();
  }
  else if (kind === 'model_response') {
    const hasTools = Number(data.tool_calls || 0) > 0;
    if (!currentAnswerWrap && data.text) {
      if (hasTools) addActivityText(data.text);
      else addAssistant(data.text);
    }
    if (currentAnswerWrap) {
      if (hasTools) ensureActivity().body.appendChild(currentAnswerWrap.wrap);
      else clampBubble(currentAnswerWrap.wrap, currentAnswerWrap.bubble);
    }
    addEvent('model_response',
      data.finish_reason + (data.citation_count ? ' · ' + data.citation_count + ' citations' : ''),
      {input_tokens: data.input_tokens, output_tokens: data.output_tokens,
       reasoning_chars: data.reasoning_chars, citations: data.citations,
       metrics: data.metrics}, data.ts);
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
    if (typeof trajectoryOnKernelEvent === 'function') {
      trajectoryOnKernelEvent(data.event_kind);
    }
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
    finishActivity(data.status || '');
    if (typeof trajectorySchedule === 'function') trajectorySchedule(0);
    renderLastRun({status: data.status, seconds: data.seconds,
                   input_tokens: data.input_tokens,
                   output_tokens: data.output_tokens});
    setBusy(false, data.status || 'idle');
    addEvent('run_finished', data.status, {
      turns: data.turns, input_tokens: data.input_tokens, output_tokens: data.output_tokens,
      estimated_output_tokens: data.estimated_output_tokens,
      seconds: data.seconds, error: data.error}, data.ts);
    refresh();
  }
  else if (kind === 'stop_requested') {
    stopping = true;
    send.textContent = '结束中…';
    send.disabled = true;
    statusEl.textContent = 'cancelling';
    addEvent('stop_requested', data.run_id || '', {}, data.ts);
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
    if (!data.busy) finishActivity(data.status || '');
    setBusy(!!data.busy, data.status); refresh();
  }
  else if (kind === 'reset') {
    chat.innerHTML = ''; eventsPane.innerHTML = ''; logsPane.innerHTML = '';
    const note = el('div', 'empty', '已清空。');
    chat.appendChild(note);
    currentActivity = null;
    activityChars = 0;
    activityTools = 0;
    if (typeof trajectoryReset === 'function') trajectoryReset();
    resetLive();
  }
}
// -- provider / model settings -------------------------------------
const settingsBtn = document.getElementById('settings-btn');
const settingsModal = document.getElementById('settings-modal');
const settingsClose = document.getElementById('settings-close');
const providerItems = document.getElementById('provider-items');
const providerView = document.getElementById('provider-view');
const providerForm = document.getElementById('provider-form');
const modelGroups = document.getElementById('model-groups');
const modelSearch = document.getElementById('model-search');
const pvStatus = document.getElementById('pv-status');
let providerData = {active: '', providers: []};

function openSettings() {
  settingsModal.classList.remove('hidden');
  loadProviders();
}
function closeSettings() { settingsModal.classList.add('hidden'); }

async function loadProviders() {
  const res = await fetch('/api/providers');
  providerData = await res.json();
  renderProviders();
  const active = providerData.providers.find((p) => p.id === providerData.active);
  if (active && (!active.models || !active.models.length)) {
    await refreshProvider(active.id, false);
  } else {
    renderProviderView();
  }
}
function renderProviders() {
  providerItems.innerHTML = '';
  providerData.providers.forEach((provider) => {
    const item = el('div', 'provider-item' + (provider.id === providerData.active ? ' active' : ''));
    item.appendChild(el('b', '', provider.name));
    item.appendChild(el('span', '', (provider.api_format === 'anthropic'
      ? 'Anthropic · ' : 'OpenAI · ') + provider.base_url));
    item.onclick = async () => {
      await fetch('/api/providers', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({action: 'select', provider_id: provider.id})
      });
      loadProviders(); refresh();
    };
    providerItems.appendChild(item);
  });
}
function currentProvider() {
  return providerData.providers.find((p) => p.id === providerData.active);
}
function renderProviderView() {
  const provider = currentProvider();
  if (!provider) return;
  document.getElementById('pv-name').textContent = provider.name;
  document.getElementById('pv-base').textContent = provider.base_url +
    ' · ' + (provider.api_format === 'anthropic' ? 'Anthropic Messages' : 'OpenAI 兼容') +
    (provider.api_key_hint ? ' · key ' + provider.api_key_hint : ' · 无 key');
  document.getElementById('pv-remove').style.display =
    provider.id === 'default' ? 'none' : '';
  const status = provider.last_test;
  pvStatus.textContent = status
    ? (status.ok ? '检测通过：' + status.models + ' 个模型，' + status.seconds + 's'
                 : '检测失败：' + status.error)
    : '尚未检测';
  renderModels(provider);
}
function renderModels(provider) {
  const query = modelSearch.value.trim().toLowerCase();
  const groups = {};
  (provider.models || []).forEach((model) => {
    if (query && !(model.id + ' ' + model.display_name).toLowerCase().includes(query)) return;
    (groups[model.provider] = groups[model.provider] || []).push(model);
  });
  modelGroups.innerHTML = '';
  const names = Object.keys(groups).sort();
  if (!names.length) {
    modelGroups.appendChild(el('div', 'empty', '没有模型。点「同步模型」拉取目录。'));
    return;
  }
  names.forEach((name) => {
    const group = el('div', 'model-group');
    group.appendChild(el('h3', '', name));
    groups[name].sort((a, b) => a.id.localeCompare(b.id)).forEach((model) => {
      const row = el('div', 'model-row' + (model.id === provider.model ? ' active' : ''));
      const tags = [];
      if (model.vision) tags.push('👁');
      if (model.reasoning) tags.push('🧠');
      if (model.tools) tags.push('🔧');
      row.appendChild(el('span', 'name', model.display_name));
      tags.forEach((tag) => row.appendChild(el('span', 'tag', tag)));
      row.appendChild(el('span', 'meta',
        'ctx ' + (model.context_window || '-') + ' · out ' + (model.max_output_tokens || '-')));
      row.onclick = () => selectModel(model.id);
      group.appendChild(row);
    });
    modelGroups.appendChild(group);
  });
}
async function selectModel(modelId) {
  await fetch('/api/models/select', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({model_id: modelId})
  });
  closeSettings();
  refresh();
}
async function refreshProvider(providerId, announce) {
  pvStatus.textContent = '正在同步…';
  const res = await fetch('/api/providers', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({action: 'refresh', provider_id: providerId})
  });
  const data = await res.json();
  if (!data.ok) { pvStatus.textContent = '同步失败：' + (data.error || ''); return; }
  const provider = currentProvider();
  if (provider) { provider.models = data.provider.models; provider.last_test = data.provider.last_test; }
  renderProviderView();
  if (announce) refresh();
}
async function testProvider() {
  const provider = currentProvider();
  if (!provider) return;
  const res = await fetch('/api/providers', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({action: 'test', provider_id: provider.id})
  });
  const data = await res.json();
  if (data.ok) {
    provider.models = data.provider.models;
    provider.last_test = data.provider.last_test;
    renderProviderView();
  } else {
    pvStatus.textContent = '检测失败：' + (data.error || '');
  }
}
async function removeProvider() {
  const provider = currentProvider();
  if (!provider || provider.id === 'default') return;
  await fetch('/api/providers', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({action: 'remove', provider_id: provider.id})
  });
  loadProviders(); refresh();
}
async function saveProvider() {
  const name = document.getElementById('pf-name').value.trim();
  const baseUrl = document.getElementById('pf-base').value.trim();
  const apiKey = document.getElementById('pf-key').value;
  const model = document.getElementById('pf-model').value.trim();
  const apiFormat = document.getElementById('pf-format').value;
  if (!baseUrl) { pvStatus.textContent = 'API 地址不能为空'; return; }
  const res = await fetch('/api/providers', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({action: 'add', name: name || baseUrl, base_url: baseUrl,
                          api_key: apiKey, model: model, api_format: apiFormat})
  });
  const data = await res.json();
  if (data.error) { pvStatus.textContent = data.error; return; }
  providerForm.classList.add('hidden');
  providerView.classList.remove('hidden');
  document.getElementById('pf-key').value = '';
  loadProviders(); refresh();
}

settingsBtn.onclick = openSettings;
settingsClose.onclick = closeSettings;
settingsModal.onclick = (event) => { if (event.target === settingsModal) closeSettings(); };
modelSearch.oninput = () => { const provider = currentProvider(); if (provider) renderModels(provider); };
document.getElementById('pv-test').onclick = testProvider;
document.getElementById('pv-refresh').onclick = () => {
  const provider = currentProvider(); if (provider) refreshProvider(provider.id, true);
};
document.getElementById('pv-remove').onclick = removeProvider;
document.getElementById('provider-add-toggle').onclick = () => {
  providerForm.classList.remove('hidden');
  providerView.classList.add('hidden');
};
document.getElementById('pf-cancel').onclick = () => {
  providerForm.classList.add('hidden');
  providerView.classList.remove('hidden');
};
document.getElementById('pf-save').onclick = saveProvider;
document.getElementById('new-session').onclick = newSession;

async function init() {
  const data = await refresh();
  renderHistory(data && data.messages, data && data.message_count);
  connectEvents();
}
// __WEB_CHAT_TRAJECTORY_MODULE__
renderSubagents();
init();
</script>
</body>
</html>
"""

from .page_traj import TRAJECTORY_JS

PAGE = PAGE.replace("// __WEB_CHAT_TRAJECTORY_MODULE__", TRAJECTORY_JS)
