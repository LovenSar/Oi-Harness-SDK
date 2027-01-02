"""Single-page UI for the web console (no build step, no dependencies)."""
from __future__ import annotations

PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="data:,">
<title>Oi Kernel Console</title>
<style>__THEME_CSS__
__WEB_CHAT_WORKER_VIEW_CSS__</style>
<link rel="stylesheet" href="/console.css">
</head>
<body>
<header>
  <div class="brand">
    <span class="brand-mark">Oi</span>
    <div class="brand-text">
      <b>Oi Kernel Console</b>
      <span id="meta">connecting…</span>
    </div>
  </div>
  <div class="header-meta">
    <span class="chip path" id="session-path" title="点击复制 session 信息"></span>
  </div>
  <div class="header-actions">
    <button id="target-btn" class="target-btn" type="button" aria-haspopup="true" aria-expanded="false" aria-controls="target-popover" title="选择主会话或 worker">
      <i id="target-dot" class="target-dot"></i><span id="target-label" class="label">主会话</span><span class="caret">▾</span>
    </button>
    <button id="settings-btn" class="icon" title="供应商与模型" aria-label="供应商与模型">⚙</button>
    <span class="status" id="status">idle</span>
    <span class="status goal-status" id="goal-status" hidden></span>
  </div>
</header>
<div id="target-popover" class="popover" hidden aria-label="进程与 worker">
  <div class="popover-head"><b>进程与 worker</b><span>点选后整页切到该目标</span></div>
  <div id="target-list"></div>
</div>
<div id="reconcile-modal" class="modal hidden">
  <div class="modal-box reconcile-box">
    <div class="modal-head">
      <h2>工具调用对账</h2>
      <button id="reconcile-close" class="icon">×</button>
    </div>
    <div class="reconcile-body" id="reconcile-list"></div>
  </div>
</div>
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
          <b id="pf-title">添加供应商</b>
          <label>名称<input id="pf-name" placeholder="我的网关"></label>
          <label>API 地址<input id="pf-base" placeholder="https://opencode.ai/inference/go/openai/v1"></label>
          <label>API 格式<select id="pf-format">
            <option value="openai">OpenAI 兼容</option>
            <option value="anthropic">Anthropic Messages</option>
          </select></label>
          <label>API Key<input id="pf-key" type="password" placeholder="仅保存在本次服务内存中"></label>
          <label>默认模型<input id="pf-model" placeholder="deepseek-v4.1-flash"></label>
          <div class="form-actions">
            <span id="pf-error" role="alert"></span>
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
              <button id="pv-edit">修改</button>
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
    <button id="clear-history">清空历史</button>
    <div id="session-list"></div>
    <button id="sessions-toggle" class="edge-toggle" type="button" aria-expanded="true" title="折叠会话栏" aria-label="折叠会话栏">‹</button>
  </nav>
  <div class="splitter" id="split-sessions" title="拖动调整会话栏宽度"></div>
  <section id="left">
    <div id="recovery" class="recovery hidden">
      <b id="recovery-title">会话需要处理</b>
      <span id="recovery-message" class="recovery-message"></span>
      <button id="recovery-action" class="recovery-action">恢复会话</button>
    </div>
    <div id="view-tabs" class="view-tabs" role="tablist" aria-label="视图">
      <button data-view="chat" class="active" role="tab" aria-selected="true">对话</button>
      <button data-view="trajectory" role="tab" aria-selected="false">轨迹</button>
      <button data-view="logs" role="tab" aria-selected="false">日志</button>
      <button data-view="state" role="tab" aria-selected="false">状态</button>
      <button data-view="files" role="tab" aria-selected="false">文件</button>
      <button id="target-stop" class="target-stop" type="button" hidden>停止</button>
    </div>
    <div class="view" id="view-chat">
      <div id="chat"><div class="empty" id="chat-empty">发送消息开始对话</div></div>
      <div id="worker-chat" hidden></div>
      <button id="scroll-bottom" class="scroll-bottom hidden" title="回到底部" aria-label="回到底部">↓</button>
    </div>
    <div class="view" id="view-trajectory" hidden><div class="pane-body" id="trajectory"></div></div>
    <div class="view" id="view-logs" hidden>
      <div class="pane-toolbar" id="root-log-toolbar">
        <input id="event-filter" placeholder="过滤日志与事件…">
        <button id="event-clear" title="清空日志与事件">清空</button>
      </div>
      <div class="pane-body" id="event-list"></div>
      <div class="pane-body" id="view-logs-body" hidden></div>
    </div>
    <div class="view" id="view-state" hidden><div class="pane-body"><pre id="state-json"></pre><div id="view-state-body" hidden></div></div></div>
    <div class="view" id="view-files" hidden>
      <div class="files-toolbar">
        <button id="file-refresh" type="button">刷新</button>
        <span id="file-path" class="muted">未选择文件</span>
        <span id="file-sha" class="file-sha muted">sha256: —</span>
        <button id="file-save" class="primary" type="button" disabled>保存</button>
        <button id="file-reload" type="button" disabled>重新加载</button>
      </div>
      <div id="file-conflict" class="file-conflict" role="alert" hidden></div>
      <div class="files-layout">
        <div id="file-tree" class="file-tree" aria-label="文件树"></div>
        <textarea id="file-editor" class="file-editor" spellcheck="false" aria-label="文件正文" disabled></textarea>
      </div>
    </div>
    <div id="statusbar">
      <div class="speed-wrap">
        <button class="stat stat-button" id="metric-speed" type="button" title="点击查看性能趋势">
          <i>实时速度</i><b id="tps">0.0</b><em>tok/s</em>
        </button>
        <div id="trend" class="trend" hidden aria-label="性能趋势">
          <div class="trend-head"><b>性能趋势</b>
            <div class="switch" id="trend-mode"><button data-mode="rate" class="active">速度</button><button data-mode="ttft">TTFT</button></div>
          </div>
          <div class="trend-plot" id="trend-plot"></div>
          <div class="trend-note"><span id="trend-note-left">暂无采样</span><span id="trend-note-right">tok/s</span></div>
        </div>
      </div>
      <span class="stat"><i>本任务</i><b id="tasktok">0</b><em>est tok</em></span>
      <div class="stats-wrap" id="stats-wrap">
        <button id="stats-trigger" class="stats-trigger" type="button" aria-label="查看性能与用量" aria-expanded="false" aria-describedby="stats-popover" title="性能与用量">
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 18V10M10 18V5M15 18v-6M20 18V3"/></svg>
        </button>
        <div class="stats-popover" id="stats-popover" role="tooltip">
          <div class="stats-popover-head"><b>性能与用量</b><span id="stats-rounds">0 轮</span></div>
          <div class="metric-strip" id="metric-strip">
            <span class="metric"><i>平均速度</i><b id="m-speed">—</b><em>tok/s</em></span>
            <span class="metric"><i>首字延迟</i><b id="m-ttft">—</b><em>ms</em></span>
            <span class="metric"><i>输出 Token</i><b id="m-out">—</b></span>
            <span class="metric"><i>工具调用</i><b id="m-tools">—</b><em>次</em></span>
          </div>
          <div class="stats-popover-group">用量明细</div>
          <div class="usage-strip" id="usage-strip">
            <span><i>输入 Token</i><b id="u-in">—</b></span>
            <span><i>缓存读取</i><b id="u-cache">—</b></span>
            <span><i>请求重试</i><b id="u-retry">—</b></span>
          </div>
        </div>
      </div>
      <span class="stat last-run" id="last-run"></span>
      <span class="stat model-roles" id="model-roles" title="顾问与工程师模型及Prompt profile">顾问：— · 工程师：—</span>
    </div>
    <div id="queue-dock" class="queue-dock hidden">
      <div class="queue-head"><span>待发送</span><span id="queue-count" class="queue-count"></span><button id="queue-start" class="queue-start hidden">继续</button></div>
      <div id="queue-list"></div>
    </div>
    <div id="compose">
      <div class="compose-box">
        <textarea id="input" aria-label="输入消息" rows="1" placeholder="输入消息，Enter 发送，Shift+Enter 换行"></textarea>
        <div class="compose-actions">
          <label class="picker-icon" id="effort-picker" title="思考强度：自动">
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9.5 4.5a3 3 0 0 0-3 3 3 3 0 0 0-1.5 5.5 3 3 0 0 0 2.7 4.8A3 3 0 0 0 12 18V7a2.5 2.5 0 0 0-2.5-2.5Z"/><path d="M14.5 4.5a3 3 0 0 1 3 3 3 3 0 0 1 1.5 5.5 3 3 0 0 1-2.7 4.8A3 3 0 0 1 12 18V7a2.5 2.5 0 0 1 2.5-2.5Z"/><path d="M8.5 9.5h2M6.5 13h2M15.5 9.5h-2M17.5 13h-2M9.5 16.5H11M13 16.5h1.5"/></svg>
            <select id="effort" aria-label="思考强度">
              <option value="auto">思考: 自动</option>
              <option value="low">思考: 低</option>
              <option value="medium">思考: 中</option>
              <option value="high">思考: 高</option>
            </select>
          </label>
          <label class="picker-icon" id="model-picker-wrap" title="模型">
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="m12 3 8 4.5-8 4.5-8-4.5L12 3Z"/><path d="m4 12 8 4.5 8-4.5"/><path d="m4 16.5 8 4.5 8-4.5"/></svg>
            <select id="model-picker" aria-label="模型"></select>
          </label>
          <button id="send">发送</button>
        </div>
      </div>
      <div class="compose-hint" id="compose-hint">Enter 发送/排队 · Ctrl+Enter Steer · Shift+Enter 换行</div>
    </div>
  </section>
</main>

<script>
const chat = document.getElementById('chat');
const empty = document.getElementById('chat-empty');
const statusEl = document.getElementById('status');
const goalStatusEl = document.getElementById('goal-status');
const metaEl = document.getElementById('meta');
const eventsPane = document.getElementById('event-list');
const stateEl = document.getElementById('state-json');
const input = document.getElementById('input');
const send = document.getElementById('send');
const effort = document.getElementById('effort');
const modelPicker = document.getElementById('model-picker');
const tpsEl = document.getElementById('tps');
const taskTokEl = document.getElementById('tasktok');
const lastRunEl = document.getElementById('last-run');
const modelRolesEl = document.getElementById('model-roles');
const scrollBottom = document.getElementById('scroll-bottom');
const eventFilter = document.getElementById('event-filter');
const eventClear = document.getElementById('event-clear');
const queueDock = document.getElementById('queue-dock');
const queueList = document.getElementById('queue-list');
const queueCount = document.getElementById('queue-count');
const queueStart = document.getElementById('queue-start');
const recoveryEl = document.getElementById('recovery');
const recoveryTitle = document.getElementById('recovery-title');
const recoveryMessage = document.getElementById('recovery-message');
const recoveryAction = document.getElementById('recovery-action');
const reconcileModal = document.getElementById('reconcile-modal');
const reconcileList = document.getElementById('reconcile-list');
const reconcileClose = document.getElementById('reconcile-close');
let queueData = {queue: [], steers: []};
let queueState = {code: 'empty', reason: '', detail: '', can_start: false};
let recoveryData = {kind: 'none', operations: []};
let goalState = null;
let busy = false;
let stopping = false;
let toolCards = {};
let agentRecords = {};
let modelWaiting = false;
let modelWaitStartedAt = null;
let runStartedAt = 0;
let runTimer = null;
const sessionList = document.getElementById('session-list');
const sessionPath = document.getElementById('session-path');
let sessionsData = {active: '', sessions: []};
let currentThink = null;
let currentAnswer = null;
let currentAnswerWrap = null;
let draftId = null;
let currentActivity = null;
let activityChars = 0;
let activityTools = 0;
let taskChars = 0;
let stateRequestSeq = 0;
let stateAbortController = null;
let historyRequestSeq = 0;
let historyAbortController = null;
let switchRequestSeq = 0;
let switchAbortController = null;
let fileRequestSeq = 0;
let fileAbortController = null;
let activeHistorySession = '';
let draftOwner = '';
let currentFilePath = '';
let currentFileSha = '';
let fileTreePath = '.';
const drafts = new Map();
function rememberDraft() {
  if (draftOwner) drafts.set(draftOwner, input.value);
}
function applyDraft(sessionId) {
  const id = String(sessionId || '');
  if (id === draftOwner) return;
  draftOwner = id;
  input.value = drafts.get(id) || '';
  input.style.height = 'auto';
  input.style.height = Math.min(160, input.scrollHeight) + 'px';
}

function currentFileSession() {
  return String(activeHistorySession || (sessionsData && sessionsData.active) || '');
}
function fileResponseCurrent(seq, expected, data) {
  return seq === fileRequestSeq && expected === currentFileSession()
    && String(data && data.session_id || '') === expected;
}
function setFileMessage(text, visible) {
  const box = document.getElementById('file-conflict');
  if (!box) return;
  box.textContent = text || '';
  box.hidden = !visible;
}
function updateFileMeta(path, sha) {
  currentFilePath = String(path || '');
  currentFileSha = String(sha || '');
  const pathEl = document.getElementById('file-path');
  const shaEl = document.getElementById('file-sha');
  if (pathEl) pathEl.textContent = currentFilePath || '未选择文件';
  if (shaEl) shaEl.textContent = 'sha256: ' + (currentFileSha || '—');
}
function renderFileTree(items) {
  const tree = document.getElementById('file-tree');
  if (!tree) return;
  tree.textContent = '';
  (Array.isArray(items) ? items : []).forEach((item) => {
    if (!item || !item.path) return;
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'file-tree-item ' + (item.type === 'directory' ? 'directory' : 'file');
    button.dataset.path = String(item.path);
    button.dataset.type = String(item.type || 'file');
    button.textContent = String(item.path);
    if (item.type === 'directory') {
      button.onclick = () => loadFileTree(item.path, 1);
    } else {
      button.onclick = () => loadFile(item.path);
    }
    tree.appendChild(button);
  });
  if (!tree.childElementCount) tree.appendChild(el('div', 'empty', '没有可显示的文件。'));
}
async function loadFileTree(path, depth) {
  const expected = currentFileSession();
  if (!expected) return;
  const seq = ++fileRequestSeq;
  if (fileAbortController) fileAbortController.abort();
  const controller = typeof AbortController === 'function' ? new AbortController() : null;
  fileAbortController = controller;
  fileTreePath = String(path || '.');
  try {
    const query = new URLSearchParams({path: fileTreePath, depth: String(depth === undefined ? 1 : depth), session_id: expected});
    const response = await fetch('/api/files?' + query.toString(), {
      cache: 'no-store', signal: controller ? controller.signal : undefined
    });
    const data = await response.json().catch(() => ({}));
    if (!fileResponseCurrent(seq, expected, data)) return;
    if (!response.ok) throw new Error(data.error || ('HTTP ' + response.status));
    renderFileTree(data.items);
  } catch (error) {
    if (seq !== fileRequestSeq || (error && error.name === 'AbortError')) return;
    setFileMessage('文件树加载失败：' + (error.message || String(error)), true);
  } finally {
    if (fileAbortController === controller) fileAbortController = null;
  }
}
async function loadFile(path) {
  const expected = currentFileSession();
  if (!expected) return;
  const seq = ++fileRequestSeq;
  if (fileAbortController) fileAbortController.abort();
  const controller = typeof AbortController === 'function' ? new AbortController() : null;
  fileAbortController = controller;
  setFileMessage('', false);
  try {
    const query = new URLSearchParams({path: String(path || ''), session_id: expected});
    const response = await fetch('/api/file?' + query.toString(), {
      cache: 'no-store', signal: controller ? controller.signal : undefined
    });
    const data = await response.json().catch(() => ({}));
    if (!fileResponseCurrent(seq, expected, data)) return;
    if (!response.ok) throw new Error(data.error || ('HTTP ' + response.status));
    const editor = document.getElementById('file-editor');
    if (editor) { editor.value = String(data.content || ''); editor.disabled = false; }
    updateFileMeta(data.path, data.sha256);
    const save = document.getElementById('file-save');
    const reload = document.getElementById('file-reload');
    if (save) save.disabled = false;
    if (reload) reload.disabled = false;
  } catch (error) {
    if (seq !== fileRequestSeq || (error && error.name === 'AbortError')) return;
    setFileMessage('文件读取失败：' + (error.message || String(error)), true);
  } finally {
    if (fileAbortController === controller) fileAbortController = null;
  }
}
async function saveFile() {
  const expected = currentFileSession();
  const editor = document.getElementById('file-editor');
  if (!expected || !currentFilePath || !editor) return;
  const seq = ++fileRequestSeq;
  if (fileAbortController) fileAbortController.abort();
  const controller = typeof AbortController === 'function' ? new AbortController() : null;
  fileAbortController = controller;
  try {
    const response = await fetch('/api/file', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({path: currentFilePath, content: editor.value,
        expected_sha256: currentFileSha, session_id: expected}),
      signal: controller ? controller.signal : undefined
    });
    const data = await response.json().catch(() => ({}));
    if (seq !== fileRequestSeq || String(data.session_id || '') !== expected
        || expected !== currentFileSession()) return;
    if (response.status === 409 && data.code === 'file_conflict') {
      setFileMessage('文件已被外部修改，请重新加载后再保存。', true);
      return;
    }
    if (!response.ok) { setFileMessage('保存失败：' + (data.error || ('HTTP ' + response.status)), true); return; }
    updateFileMeta(data.path || currentFilePath, data.sha256);
    setFileMessage('已保存。', true);
  } catch (error) {
    if (seq !== fileRequestSeq || (error && error.name === 'AbortError')) return;
    setFileMessage('保存失败：' + (error.message || String(error)), true);
  } finally {
    if (fileAbortController === controller) fileAbortController = null;
  }
}
function resetFileView() {
  fileRequestSeq += 1;
  if (fileAbortController) { fileAbortController.abort(); fileAbortController = null; }
  currentFilePath = ''; currentFileSha = ''; fileTreePath = '.';
  const editor = document.getElementById('file-editor');
  if (editor) { editor.value = ''; editor.disabled = true; }
  updateFileMeta('', '');
  setFileMessage('', false);
  const save = document.getElementById('file-save');
  const reload = document.getElementById('file-reload');
  if (save) save.disabled = true;
  if (reload) reload.disabled = true;
  const tree = document.getElementById('file-tree');
  if (tree) tree.textContent = '';
}
let streamCursor = '';
let gapRecoveryInProgress = false;
let lastHistoryFingerprint = '';
let sseGeneration = '';
let lastSseSeq = 0;
let currentRunId = '';
let runFinished = false;
const RUN_SCOPED_EVENT_KINDS = new Set([
  'run_finished', 'model_request_started', 'model_request', 'model_response',
  'model_refusal', 'provider_content_filter', 'incomplete_reasoning', 'model_error',
  'token', 'thinking', 'tool_call', 'compaction', 'kernel_event', 'log',
  'stop_requested', 'approval_resolved', 'subagent_started',
  'subagent_event', 'subagent_receipt', 'engineer_tool_projection', 'state'
]);

function parseStreamCursor(value) {
  const text = String(value || '').trim();
  if (!text || text === 'latest') return null;
  const separator = text.lastIndexOf(':');
  const generation = separator > 0 ? text.slice(0, separator) : '';
  const sequenceText = separator > 0 ? text.slice(separator + 1) : text;
  if (!/^[0-9]+$/.test(sequenceText)) return null;
  const sequence = Number(sequenceText);
  if (!Number.isSafeInteger(sequence)) return null;
  return {generation: generation, seq: sequence};
}
function formatStreamCursor(generation, sequence) {
  return generation ? generation + ':' + sequence : String(sequence);
}
function establishStreamCursor(value) {
  const parsed = parseStreamCursor(value);
  if (!parsed) return false;
  sseGeneration = parsed.generation;
  lastSseSeq = parsed.seq;
  streamCursor = formatStreamCursor(sseGeneration, lastSseSeq);
  return true;
}
function advanceStreamCursor(value) {
  const parsed = parseStreamCursor(value);
  if (!parsed) return false;
  if (sseGeneration && parsed.generation && parsed.generation !== sseGeneration) {
    return false;
  }
  if (!sseGeneration && parsed.generation) sseGeneration = parsed.generation;
  if (parsed.seq < lastSseSeq) return false;
  lastSseSeq = parsed.seq;
  streamCursor = formatStreamCursor(sseGeneration || parsed.generation, lastSseSeq);
  return true;
}
function acceptEventSequence(event, data) {
  const eventCursor = parseStreamCursor(event && event.lastEventId);
  const dataSeq = parseStreamCursor(data && data.seq);
  const parsed = eventCursor || dataSeq;
  if (!parsed) return true;
  const generation = parsed.generation || sseGeneration;
  if (sseGeneration && generation && generation !== sseGeneration) return false;
  if (!sseGeneration && generation) sseGeneration = generation;
  if (parsed.seq <= lastSseSeq) return false;
  lastSseSeq = parsed.seq;
  streamCursor = formatStreamCursor(sseGeneration || generation, lastSseSeq);
  return true;
}
function shouldDropRunEvent(kind, data) {
  const eventRunId = String(data && data.run_id || '');
  if (kind === 'state' && !eventRunId && currentRunId && !runFinished) {
    return true;
  }
  if (kind === 'state' && runFinished && data && data.busy && !eventRunId) {
    return true;
  }
  if (kind === 'run_started') {
    if (!eventRunId || !currentRunId) return false;
    return !runFinished || eventRunId === currentRunId;
  }
  if (!RUN_SCOPED_EVENT_KINDS.has(kind) || !eventRunId || !currentRunId) {
    return false;
  }
  return runFinished || eventRunId !== currentRunId;
}

// __WEB_CHAT_MARKDOWN_MODULE__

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
function nearBottom(threshold) {
  return chat.scrollHeight - chat.scrollTop - chat.clientHeight < (threshold || 96);
}
function updateScrollButtonPosition() {
  if (!scrollBottom) return;
  const compose = document.getElementById('compose');
  const statusbar = document.getElementById('statusbar');
  const dock = document.getElementById('queue-dock');
  const offset = (compose ? compose.offsetHeight : 0)
    + (statusbar ? statusbar.offsetHeight : 0)
    + (dock && !dock.classList.contains('hidden') ? dock.offsetHeight : 0);
  scrollBottom.style.bottom = (offset + 14) + 'px';
}
function updateScrollButton() {
  if (scrollBottom) scrollBottom.classList.toggle('hidden', nearBottom());
  updateScrollButtonPosition();
}
function scrollChat(force) {
  if (force || nearBottom(200)) chat.scrollTop = chat.scrollHeight;
  updateScrollButton();
}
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
function addUser(text, steer, shouldScroll) {
  clearEmpty();
  const wrap = el('div', 'msg user' + (steer ? ' steer' : ''));
  wrap.appendChild(el('div', 'role', steer ? 'steer' : 'you'));
  const bubble = el('div', 'bubble', text);
  wrap.appendChild(bubble);
  chat.appendChild(wrap);
  clampBubble(wrap, bubble);
  if (shouldScroll !== false) scrollChat(true);
  return wrap;
}
function appendAssistantBubble(parent, text) {
  const bubble = el('div', 'bubble md');
  bubble.__mdRaw = String(text);
  bubble.innerHTML = renderMarkdown(bubble.__mdRaw);
  parent.appendChild(bubble);
  return bubble;
}
function addAssistant(text) {
  if (!text) return;
  clearEmpty();
  const wrap = el('div', 'msg assistant');
  wrap.appendChild(el('div', 'role', 'assistant'));
  const bubble = appendAssistantBubble(wrap, text);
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
  const bubble = el('div', 'bubble md');
  bubble.__mdRaw = String(text);
  bubble.innerHTML = renderMarkdown(bubble.__mdRaw);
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
  const body = el('div', 'md');
  body.__mdRaw = '';
  box.appendChild(summary); box.appendChild(body);
  activity.body.appendChild(box); scrollChat();
  currentThink = {box: box, body: body, chars: 0, raw: ''};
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
  const bubble = el('div', 'bubble md');
  bubble.__mdRaw = '';
  wrap.appendChild(bubble);
  chat.appendChild(wrap); scrollChat();
  currentAnswerWrap = {wrap: wrap, bubble: bubble, chars: 0, raw: ''};
  return currentAnswerWrap;
}
function retractDraft(id) {
  if (!id || id !== draftId) return;
  if (currentAnswerWrap) {
    taskChars -= currentAnswerWrap.chars;
    clearTimeout(currentAnswerWrap.bubble.__mdTimer);
    currentAnswerWrap.wrap.remove();
    currentAnswerWrap = null;
  }
  if (currentThink) {
    taskChars -= currentThink.chars;
    activityChars = Math.max(0, activityChars - currentThink.chars);
    clearTimeout(currentThink.body.__mdTimer);
    currentThink.box.remove();
    currentThink = null;
    updateActivitySummary();
  }
  taskChars = Math.max(0, taskChars);
  taskTokEl.textContent = Math.round(taskChars / 4);
  draftId = null;
}
function showToolBatch(payload) {
  if (!Array.isArray(payload.items) || !payload.summary) return;
  const group = el('details', 'tool-batch');
  group.appendChild(el('summary', '', payload.summary));
  for (const item of payload.items) {
    if (!item || typeof item.call_id !== "string") continue;
    const card = Object.hasOwn(toolCards, item.call_id) && toolCards[item.call_id];
    if (card && card.parentNode === currentActivity?.body) group.appendChild(card);
  }
  ensureActivity().body.appendChild(group);
}
function appendDelta(stream, text) {
  if (stream === 'reasoning') {
    const target = ensureThink();
    target.raw += text;
    target.chars += text.length;
    activityChars += text.length;
    scheduleMarkdown(target.body, target.raw);
    target.box.querySelector('summary').textContent = thinkLabel(target.chars);
    updateActivitySummary();
  } else {
    const target = ensureAnswerWrap();
    target.raw += text;
    target.chars += text.length;
    scheduleMarkdown(target.bubble, target.raw);
  }
  scrollChat();
}
function toolStatusClass(status) {
  const text = String(status || '').toLowerCase();
  if (/(fail|error|cancel|reject|block)/.test(text)) return 'bad';
  if (/running|started/.test(text)) return 'live';
  if (/(unknown|pending|approval|prepare)/.test(text)) return 'warn';
  return 'ok';
}
function shortCallId(id) {
  const text = String(id || '');
  return text.length > 14 ? text.slice(0, 12) + '…' : text;
}
function addToolCall(call) {
  const activity = ensureActivity();
  const box = el('details', 'tool');
  box.open = true;
  const summary = el('summary');
  summary.appendChild(el('span', 'tool-name', '⚙ ' + (call.name || 'tool')));
  summary.appendChild(el('span', 'tool-call-id', shortCallId(call.call_id)));
  summary.appendChild(el('span', 'tool-status', 'running'));
  box.appendChild(summary);
  const body = el('div', 'tool-body');
  body.appendChild(el('div', 'tool-label', '参数'));
  const pre = el('pre');
  pre.textContent = typeof call.arguments === 'string'
    ? call.arguments : JSON.stringify(call.arguments || {}, null, 2);
  body.appendChild(pre);
  box.appendChild(body);
  activity.body.appendChild(box);
  toolCards[call.call_id] = box;
  activityTools += 1;
  updateActivitySummary();
  scrollChat();
}
function finishTool(payload) {
  const callId = payload.call_id || payload.call || '';
  let box = toolCards[callId];
  if (!box) {
    box = el('details', 'tool');
    const summary = el('summary');
    summary.appendChild(el('span', 'tool-name', '⚙ ' + (payload.name || 'tool')));
    summary.appendChild(el('span', 'tool-call-id', shortCallId(callId)));
    summary.appendChild(el('span', 'tool-status', ''));
    box.appendChild(summary);
    box.appendChild(el('div', 'tool-body'));
    ensureActivity().body.appendChild(box);
    toolCards[callId] = box;
  }
  if (box.dataset.done === '1') return;
  box.dataset.done = '1';
  const status = String(payload.status || 'completed');
  const cls = toolStatusClass(status);
  box.classList.toggle('bad', cls === 'bad');
  box.classList.toggle('warn', cls === 'warn');
  const badge = box.querySelector('.tool-status');
  if (badge) { badge.textContent = status; badge.className = 'tool-status ' + cls; }
  const body = box.querySelector('.tool-body');
  if (!body) return;
  const duration = payload.duration_seconds;
  body.appendChild(el('div', 'tool-label', '结果 · ' + status
    + (duration != null ? ' · ' + Number(duration).toFixed(2) + 's' : '')
    + (payload.output_chars != null ? ' · ' + payload.output_chars + ' chars' : '')));
  const output = String(payload.output || payload.output_preview || payload.error || '');
  if (output) {
    const pre = el('pre');
    pre.textContent = output.slice(0, 4000);
    body.appendChild(pre);
  }
  if (status === 'completed' || status === 'failed' || status === 'cancelled') box.open = false;
  scrollChat();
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
function eventCategory(kind) {
  const text = String(kind || '').toLowerCase();
  if (['model_refusal', 'provider_content_filter', 'incomplete_reasoning',
       'model_error'].includes(text) || text.includes('error')) return 'error';
  if (text.startsWith('model') || text.includes('token')) return 'model';
  if (text.startsWith('tool')) return 'tool';
  if (/^(run|session|approval|stop)/.test(text)) return 'run';
  return '';
}
function clearPaneEmpty(pane) {
  if (pane) pane.querySelectorAll('.empty').forEach((node) => node.remove());
}
function addEvent(kind, extra, payload, ts) {
  clearPaneEmpty(eventsPane);
  const row = document.createElement('details');
  row.className = 'evt ' + eventCategory(kind);
  const head = el('summary');
  head.appendChild(el('span', 'k', String(kind)));
  if (extra) head.appendChild(el('span', '', extra));
  head.appendChild(el('span', 't', ts ? new Date(ts * 1000).toLocaleTimeString() : ''));
  row.appendChild(head);
  if (payload && Object.keys(payload).length) {
    const pre = el('pre');
    pre.textContent = JSON.stringify(payload, null, 2).slice(0, 4000);
    row.appendChild(pre);
    row.open = String(kind).includes('error');
  }
  row.dataset.search = (String(kind) + ' ' + (extra || '') + ' '
    + JSON.stringify(payload || {})).toLowerCase().slice(0, 3000);
  eventsPane.appendChild(row);
  while (eventsPane.childElementCount > 500) eventsPane.firstChild.remove();
  scrollPane(eventsPane);
}
function addLog(level, message) {
  addEvent('log', level || 'info', {message: message || ''}, Date.now() / 1000);
}
function mergeSubagent(record) {
  if (!record || !record.child_id) return;
  agentRecords[record.child_id] = Object.assign(
    agentRecords[record.child_id] || {child_id: record.child_id}, record);
  // worker 列表现在只有一个入口：header 里的目标选择器。
  window.oiSubagentTasks = window.oiSubagentTasks || {};
  window.oiSubagentTasks[record.child_id] = String(record.task || '');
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
  if (!time) { lastRunEl.textContent = '上次运行 —'; return; }
  const tokens = (info.input_tokens != null || info.output_tokens != null)
    ? ' · in ' + (info.input_tokens ?? '-') + ' / out ' + (info.output_tokens ?? '-')
    : '';
  lastRunEl.textContent = '上次运行 ' + time + tokens;
  lastRunEl.title = '状态 ' + (info.status || '-') + tokens;
}
function tickRunningStatus() {
  if (!busy || stopping || !runStartedAt) return;
  if (modelWaiting) {
    statusEl.textContent = 'waiting for model';
    return;
  }
  statusEl.textContent = 'running · ' +
    ((Date.now() - runStartedAt) / 1000).toFixed(1) + 's';
}
function clearModelWait() {
  modelWaiting = false;
  modelWaitStartedAt = null;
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
function syncComposeAction() {
  const viewingWorker = window.oiTarget?.role && window.oiTarget.role !== 'root';
  send.disabled = busy && stopping;
  send.textContent = busy ? (stopping ? '结束中…' : '结束') : '发送';
  if (viewingWorker) send.textContent = busy ? (stopping ? '主会话结束中…' : '结束主会话') : '发送至主会话';
  send.classList.toggle('stop', busy);
  send.title = busy ? '中断主会话运行' : '发送消息至主会话';
}
function setBusy(value, text) {
  busy = value;
  if (!value) stopping = false;
  syncComposeAction();
  statusEl.className = 'status' + (value ? ' running' : '');
  if (value) {
    statusEl.textContent = stopping ? 'cancelling' : (text || 'running');
    startRunClock();
  } else {
    stopRunClock();
    statusEl.textContent = text || 'idle';
  }
  updateQueueStartButton();
}
function applySnapshotStatus(value, text) {
  // The snapshot is authoritative on load and after session switches, where no
  // run event has fired in the new view yet.
  if (value) {
    if (!busy) setBusy(true, text || 'running');
    return;
  }
  setBusy(false, text || 'idle');
}
async function stopRun() {
  if (!busy) return;
  const pending = ((queueData && queueData.queue) || []).length
    + ((queueData && queueData.steers) || []).length;
  if (pending && !confirm(`还有 ${pending} 条排队或插入消息，结束当前运行后会自动继续发送。仍要结束当前任务？`)) return;
  stopping = true;
  syncComposeAction();
  statusEl.textContent = 'cancelling';
  try {
    const res = await fetch('/api/stop', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'
    });
    const data = await res.json().catch(() => ({}));
    if (!data.ok) {
      stopping = false;
      syncComposeAction();
      statusEl.textContent = 'running';
    } else if (pending) {
      addLog('info', `已请求结束当前运行，剩余 ${pending} 条排队或插入消息将在结束后继续`);
    }
  } catch (err) {
    stopping = false;
    syncComposeAction();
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
    const remove = el('button', 'copy delete', '×');
    remove.title = '删除会话（目录移到 trash）';
    remove.onclick = (event) => {
      event.stopPropagation();
      deleteSession(session);
    };
    head.appendChild(copy);
    head.appendChild(remove);
    item.appendChild(head);
    item.appendChild(el('span', '',
      shortId(session.id) + ' · ' +
      (session.busy ? 'running · ' : '')
      + (session.conversation_messages ?? session.messages ?? 0) + ' 条消息'));
    item.title = session.workspace || '';
    item.onclick = () => selectSession(session.id);
    item.ondblclick = () => renameSession(session);
    sessionList.appendChild(item);
  });
}
function historyText(value) {
  if (value === undefined || value === null) return '';
  if (typeof value === 'string') return value;
  try { return JSON.stringify(value, null, 2); } catch (err) { return String(value); }
}
function formatToolArguments(raw) {
  if (typeof raw === 'string') {
    return raw;
  }
  if (raw === undefined) return '';
  try { return JSON.stringify(raw, null, 2); } catch (err) { return String(raw); }
}
function reportSessionMismatch(scope, expected, actual) {
  const wanted = String(expected || '(未知)');
  const got = String(actual || '(未知)');
  addLog('warning', '会话响应不一致（' + scope + '）：期望 ' + wanted
    + '，实际 ' + got + '；已忽略该响应。');
  metaEl.textContent = 'session mismatch';
  sessionPath.textContent = '会话不一致，等待同步';
}
function historyThinking(raw) {
  const box = el('details', 'think history-think');
  box.appendChild(el('summary', '', thinkLabel(raw.length)));
  box.appendChild(el('pre', 'history-raw', raw));
  return box;
}
function historyToolCall(call) {
  const fn = call.function || {};
  const name = String(fn.name || call.name || 'tool');
  const callId = String(call.id || call.call_id || '');
  const args = fn.arguments !== undefined ? fn.arguments : call.arguments;
  const box = el('details', 'tool history-tool-call');
  const summary = el('summary');
  summary.appendChild(el('span', 'tool-name', '⚙ ' + name));
  summary.appendChild(el('span', 'tool-call-id', shortCallId(callId)));
  summary.appendChild(el('span', 'tool-status', 'call'));
  box.appendChild(summary);
  const body = el('div', 'tool-body');
  body.appendChild(el('div', 'tool-label', '调用 ID'));
  body.appendChild(el('pre', '', callId || '(无)'));
  body.appendChild(el('div', 'tool-label', '参数原文'));
  body.appendChild(el('pre', 'history-raw', formatToolArguments(args)));
  box.appendChild(body);
  return box;
}
function historyToolResult(message) {
  const callId = String(message.tool_call_id || message.call_id || '');
  const output = historyText(message.content);
  const isError = message.is_error === true;
  const errorValue = message.is_error === undefined
    ? '(未提供)' : historyText(message.is_error);
  const box = el('details', 'tool history-tool-result'
    + (isError ? ' bad is-error' : ''));
  box.dataset.isError = isError ? 'true' : 'false';
  const summary = el('summary');
  summary.appendChild(el('span', 'tool-name', '⚙ 工具结果'));
  summary.appendChild(el('span', 'tool-call-id', shortCallId(callId)));
  summary.appendChild(el('span', 'tool-status ' + (isError ? 'bad' : 'ok'),
    isError ? '错误' : output.length + ' 字'));
  box.appendChild(summary);
  const body = el('div', 'tool-body');
  body.appendChild(el('div', 'tool-label', '工具调用 ID'));
  body.appendChild(el('pre', '', callId || '(无)'));
  body.appendChild(el('div', 'tool-label', 'is_error'));
  body.appendChild(el('pre', '', errorValue));
  body.appendChild(el('div', 'tool-label', '输出原文'));
  body.appendChild(el('pre', 'history-raw', output));
  box.appendChild(body);
  return box;
}
function historyFingerprint(messages, total, options, sessionId) {
  let serialized;
  try {
    serialized = JSON.stringify({
      session_id: String(sessionId || ''),
      total: total,
      full: options.full === true,
      persistent: options.persistent === true,
      source: String(options.source || ''),
      messages: messages
    });
  } catch (err) {
    return '';
  }
  let first = 2166136261;
  let second = 2246822519;
  for (let index = 0; index < serialized.length; index += 1) {
    const code = serialized.charCodeAt(index);
    first = Math.imul(first ^ code, 16777619);
    second = Math.imul(second ^ code, 3266489917);
  }
  return serialized.length + ':' + (first >>> 0).toString(16)
    + ':' + (second >>> 0).toString(16);
}
function renderHistory(messages, total, options) {
  const list = Array.isArray(messages) ? messages : [];
  const opts = options || {};
  const normalizedTotal = total === undefined || total === null
    ? list.length : Number(total);
  const fingerprint = historyFingerprint(
    list, normalizedTotal, opts,
    String(opts.sessionId || activeHistorySession || ''));
  if (fingerprint && fingerprint === lastHistoryFingerprint) return false;
  const existingApprovals = Array.from(chat.querySelectorAll('.approval'));
  chat.innerHTML = '';
  currentThink = null;
  currentAnswer = null;
  currentAnswerWrap = null;
  currentActivity = null;
  activityChars = 0;
  activityTools = 0;
  toolCards = {};
  if (opts.full !== true) {
    const count = normalizedTotal || list.length;
    chat.appendChild(el('div', 'note',
      '完整历史加载失败，当前仅显示 ' + list.length + ' 条预览，共 ' + count + ' 条。'));
  }
  list.forEach((message) => {
    if (!message || typeof message !== 'object') return;
    const role = String(message.role || '');
    if (role === 'system') {
      const content = historyText(message.content);
      const box = el('details', 'activity history-system');
      box.dataset.history = '1';
      box.appendChild(el('summary', '', '系统提示词 · ' + content.length + ' 字'));
      const body = el('div', 'activity-body');
      body.appendChild(el('pre', 'history-raw', content));
      box.appendChild(body);
      chat.appendChild(box);
      return;
    }
    if (role === 'user') {
      const node = addUser(historyText(message.content), false, false);
      node.dataset.history = '1';
      return;
    }
    if (role === 'assistant') {
      const reasoning = historyText(
        message.reasoning_content !== undefined
          ? message.reasoning_content : message.reasoning);
      const content = historyText(message.content);
      const calls = Array.isArray(message.tool_calls) ? message.tool_calls : [];
      if (!reasoning && !content && !calls.length) return;
      const wrap = el('div', 'msg assistant');
      wrap.dataset.history = '1';
      wrap.appendChild(el('div', 'role', 'assistant'));
      if (reasoning) wrap.appendChild(historyThinking(reasoning));
      if (content) {
        const bubble = appendAssistantBubble(wrap, content);
        clampBubble(wrap, bubble);
      }
      calls.forEach((call) => wrap.appendChild(historyToolCall(call || {})));
      chat.appendChild(wrap);
      return;
    }
    if (role === 'tool') {
      const box = historyToolResult(message);
      box.dataset.history = '1';
      chat.appendChild(box);
    }
  });
  existingApprovals.forEach((node) => chat.appendChild(node));
  if (!chat.childElementCount) {
    chat.appendChild(el('div', 'empty', '这个会话还没有消息。'));
  }
  lastHistoryFingerprint = fingerprint;
  scrollChat(true);
  return true;
}
async function loadFullHistory(fallbackMessages, fallbackTotal, expectedSession) {
  const requestSeq = ++historyRequestSeq;
  if (historyAbortController) historyAbortController.abort();
  const controller = typeof AbortController === 'function'
    ? new AbortController() : null;
  historyAbortController = controller;
  const expected = String(expectedSession || activeHistorySession
    || (sessionsData && sessionsData.active) || '');
  try {
    if (!expected) {
      reportSessionMismatch('history', '', activeHistorySession);
      return null;
    }
    const url = '/api/history?session_id=' + encodeURIComponent(expected);
    const response = await fetch(url, {
      cache: 'no-store',
      signal: controller ? controller.signal : undefined
    });
    const data = await response.json().catch(() => ({}));
    if (requestSeq !== historyRequestSeq) return null;
    if (!response.ok) {
      if (response.status === 409 || data.code === 'session_mismatch') {
        reportSessionMismatch('history', expected, data.session_id);
        return null;
      }
      throw new Error(data.error || ('HTTP ' + response.status));
    }
    const actual = String(data.session_id || '');
    if (actual !== expected || actual !== activeHistorySession) {
      reportSessionMismatch('history', expected, actual || activeHistorySession);
      return null;
    }
    if (data.event_cursor) advanceStreamCursor(data.event_cursor);
    renderHistory(data.messages, data.message_count, {
      full: true, persistent: data.persistent === true,
      source: data.source, sessionId: actual
    });
    return data;
  } catch (err) {
    if (requestSeq !== historyRequestSeq || (err && err.name === 'AbortError')) {
      return null;
    }
    if (Array.isArray(fallbackMessages) && expected === activeHistorySession) {
      renderHistory(fallbackMessages, fallbackTotal, {
        full: false, sessionId: expected
      });
      return {fallback: true, event_cursor: streamCursor};
    }
    addLog('error', '加载完整历史失败：' + (err && err.message ? err.message : String(err)));
    return null;
  } finally {
    if (historyAbortController === controller) historyAbortController = null;
  }
}
function cancelPendingViewRequests() {
  stateRequestSeq += 1;
  historyRequestSeq += 1;
  fileRequestSeq += 1;
  if (stateAbortController) {
    stateAbortController.abort();
    stateAbortController = null;
  }
  if (historyAbortController) {
    historyAbortController.abort();
    historyAbortController = null;
  }
  if (fileAbortController) {
    fileAbortController.abort();
    fileAbortController = null;
  }
}
function resetView() {
  closeEvents();
  resetFileView();
  chat.innerHTML = '';
  eventsPane.innerHTML = '';
  delete eventsPane.dataset.seeded;
  lastHistoryFingerprint = '';
  streamCursor = '';
  sseGeneration = '';
  lastSseSeq = 0;
  currentRunId = '';
  runFinished = false;
  agentRecords = {};
  toolCards = {};
  currentThink = null;
  currentAnswer = null;
  currentAnswerWrap = null;
  currentActivity = null;
  activityChars = 0;
  activityTools = 0;
  clearModelWait();
  document.querySelectorAll('.approval').forEach((node) => node.remove());
  if (typeof renderSubagents === 'function') renderSubagents();
  if (typeof window.oiResetWorkerView === 'function') window.oiResetWorkerView();
  if (typeof trajectoryReset === 'function') trajectoryReset();
  applyQueue({queue: [], steers: []});
  applyRecovery({kind: 'none', operations: []});
  setBusy(false, 'idle');
  resetLive();
  chat.appendChild(el('div', 'empty', '新会话。发一条消息开始。'));
}
async function switchSession(request) {
  const requestSeq = ++switchRequestSeq;
  if (switchAbortController) switchAbortController.abort();
  const controller = typeof AbortController === 'function'
    ? new AbortController() : null;
  switchAbortController = controller;
  cancelPendingViewRequests();
  let completed = false;
  try {
    const response = await fetch(request.path, {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(request.body),
      signal: controller ? controller.signal : undefined
    });
    const result = await response.json().catch(() => ({}));
    if (requestSeq !== switchRequestSeq) return false;
    if (!response.ok || result.error) {
      addLog('error', result.error || ('HTTP ' + response.status));
      return false;
    }
    const requested = String(
      (request.body && request.body.session_id) || '');
    const confirmed = String(result.session_id || '');
    if (requested && confirmed && requested !== confirmed) {
      reportSessionMismatch('switch', requested, confirmed);
      return false;
    }
    const expected = requested || confirmed;
    closeEvents();
    resetView();
    if (expected) activeHistorySession = expected;
    const data = await refresh({expectedSession: expected});
    if (requestSeq !== switchRequestSeq || !data) return false;
    const history = await loadFullHistory(
      data.messages, data.message_count, data.session_id);
    if (requestSeq !== switchRequestSeq || !history) return false;
    connectEvents((history && history.event_cursor) || streamCursor);
    refreshQueue();
    if (typeof trajectorySchedule === 'function') trajectorySchedule(0);
    completed = true;
    return true;
  } catch (err) {
    if (requestSeq === switchRequestSeq && !(err && err.name === 'AbortError')) {
      addLog('error', '切换会话失败：' + (err && err.message ? err.message : String(err)));
    }
    return false;
  } finally {
    if (switchAbortController === controller) switchAbortController = null;
    if (!completed && requestSeq === switchRequestSeq && !source) {
      connectEvents(streamCursor);
    }
  }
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
async function deleteSession(session) {
  if (session.busy) {
    addLog('warning', '运行中的会话不能删除');
    return;
  }
  if (!confirm('删除会话「' + session.name + '」？会话目录会移到 trash。')) return;
  return deleteSessions([session]);
}

async function clearHistory() {
  const button = document.getElementById('clear-history');
  if (button.disabled) return;
  const targets = sessionsData.sessions.filter(session => !session.busy);
  if (!targets.length) return alert('没有可清空的会话。运行中的会话会保留。');
  if (!confirm(`将 ${targets.length} 个会话及其工作目录移到 trash？运行中的会话会保留。`)) return;
  // Keep the current view valid until the last request.
  targets.sort((a, b) => Number(a.id === sessionsData.active) - Number(b.id === sessionsData.active));
  button.disabled = true;
  button.textContent = '正在清空…';
  try {
    await deleteSessions(targets);
  } finally {
    button.disabled = false;
    button.textContent = '清空历史';
  }
}

async function deleteSessions(targets) {
  const requestSeq = ++switchRequestSeq;
  if (switchAbortController) switchAbortController.abort();
  const controller = typeof AbortController === 'function'
    ? new AbortController() : null;
  switchAbortController = controller;
  cancelPendingViewRequests();
  let completed = false;
  try {
    let expected = '';
    const failures = [];
    for (const session of targets) {
      const response = await fetch('/api/sessions/delete', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({session_id: session.id, name: session.name}),
        signal: controller ? controller.signal : undefined
      });
      // A non-JSON reply (proxy page, empty body) must count as a failure for
      // this session instead of throwing away the rest of the batch.
      const data = await response.json().catch(() => ({}));
      if (requestSeq !== switchRequestSeq) return;
      if (!response.ok || !data.ok) {
        failures.push(data.error || ('HTTP ' + response.status));
        continue;
      }
      expected = String(data.active || '');
    }
    if (failures.length) alert(`${failures.length} 个会话未移除。${failures[0]}`);
    if (!expected) {
      // Every delete failed (or reported no active session): resync the sidebar
      // with the server so a partially emptied list is never left behind.
      await refresh();
      return;
    }
    closeEvents();
    resetView();
    if (expected) activeHistorySession = expected;
    const state = await refresh({expectedSession: expected});
    if (requestSeq !== switchRequestSeq || !state) return;
    const history = await loadFullHistory(
      state.messages, state.message_count, state.session_id);
    if (requestSeq !== switchRequestSeq || !history) return;
    connectEvents((history && history.event_cursor) || streamCursor);
    if (typeof trajectoryReset === 'function') trajectoryReset();
    if (typeof trajectorySchedule === 'function') trajectorySchedule(0);
    completed = true;
  } catch (err) {
    if (requestSeq === switchRequestSeq && !(err && err.name === 'AbortError')) {
      if (targets.length > 1) alert('清空中断，部分会话可能已移到 trash。请刷新查看。');
      addLog('error', '删除会话失败：' + (err && err.message ? err.message : String(err)));
    }
  } finally {
    if (switchAbortController === controller) switchAbortController = null;
    if (!completed && requestSeq === switchRequestSeq && !source) {
      connectEvents(streamCursor);
    }
  }
}

function resetLive() {
  currentThink = null;
  currentAnswer = null;
  currentAnswerWrap = null;
  currentActivity = null;
  activityChars = 0;
  activityTools = 0;
  taskChars = 0;
  toolCards = {};
  tpsEl.textContent = '0.0';
  taskTokEl.textContent = '0';
}

function syncEffortOptions(capabilities, current) {
  const levels = (capabilities && capabilities.reasoning_levels) || [];
  const wanted = ['auto', ...levels];
  const labels = {
    auto: '自动', low: '低', medium: '中', high: '高', xhigh: '超高', max: '最大'
  };
  const existing = Array.from(effort.options).map((option) => option.value);
  if (wanted.join(',') !== existing.join(',')) {
    effort.innerHTML = '';
    wanted.forEach((value) => {
      const option = document.createElement('option');
      option.value = value;
      option.textContent = '思考: ' + (labels[value] || value);
      effort.appendChild(option);
    });
  }
  effort.value = current && wanted.includes(current) ? current : 'auto';
  const chosen = effort.selectedOptions[0];
  const text = chosen ? chosen.textContent : '思考: 自动';
  const wrap = effort.closest('.picker-icon');
  if (wrap) wrap.title = text;
  effort.setAttribute('aria-label', text);
}
function syncModelPicker(current) {
  if (!modelPicker) return;
  const provider = providerData.providers.find((item) => item.id === providerData.active);
  const models = (provider && provider.models) || [];
  const wanted = models.map((model) => model.id);
  const options = wanted.includes(current) ? wanted : (current ? [current] : wanted);
  modelPicker.innerHTML = '';
  if (!options.length) {
    const option = el('option', '', current || '未选择模型');
    option.value = current || '';
    modelPicker.appendChild(option);
    modelPicker.disabled = true;
    const wrap = modelPicker.closest('.picker-icon');
    if (wrap) wrap.title = '模型：未选择';
    modelPicker.setAttribute('aria-label', '模型：未选择');
    return;
  }
  modelPicker.disabled = false;
  options.forEach((id) => {
    const model = models.find((item) => item.id === id);
    const option = el('option', '', (model && model.display_name) || id);
    option.value = id;
    modelPicker.appendChild(option);
  });
  modelPicker.value = current || options[0];
  const chosen = modelPicker.selectedOptions[0];
  const text = chosen ? chosen.textContent : (current || '未选择');
  const wrap = modelPicker.closest('.picker-icon');
  if (wrap) wrap.title = '模型：' + text;
  modelPicker.setAttribute('aria-label', '模型：' + text);
}

function syncModelRoles(data) {
  if (!modelRolesEl) return;
  const profileText = (profile) => {
    if (!profile || typeof profile !== 'object') return '未配置';
    const id = String(profile.prompt_id || '未命名');
    const version = profile.prompt_version ? '@' + String(profile.prompt_version) : '';
    return id + version;
  };
  const advisorModel = String(data.advisor_model || '未配置');
  const engineerModel = String(data.engineer_model || '未配置');
  const advisorProfile = profileText(data.advisor_profile);
  const engineerProfile = profileText(data.engineer_profile);
  modelRolesEl.textContent = '顾问：' + advisorModel + ' · ' + advisorProfile
    + ' ｜ 工程师：' + engineerModel + ' · ' + engineerProfile;
  modelRolesEl.title = '顾问模型 ' + advisorModel + ' / Prompt ' + advisorProfile
    + '；工程师模型 ' + engineerModel + ' / Prompt ' + engineerProfile;
}

async function refresh(options) {
  const opts = options || {};
  const expected = String(opts.expectedSession || '');
  const requestSeq = ++stateRequestSeq;
  if (stateAbortController) stateAbortController.abort();
  const controller = typeof AbortController === 'function'
    ? new AbortController() : null;
  stateAbortController = controller;
  try {
    const res = await fetch('/api/state', {
      cache: 'no-store',
      signal: controller ? controller.signal : undefined
    });
    const data = await res.json().catch(() => ({}));
    if (requestSeq !== stateRequestSeq) return null;
    if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
    const sessions = data.sessions && typeof data.sessions === 'object'
      ? data.sessions : {active: '', sessions: []};
    const snapshotSession = String(data.session_id || '');
    const activeSession = String(sessions.active || '');
    if (!snapshotSession || snapshotSession !== activeSession) {
      reportSessionMismatch(
        'state', expected || snapshotSession, activeSession || snapshotSession);
      return null;
    }
    if (expected && snapshotSession !== expected) {
      reportSessionMismatch('state', expected, snapshotSession);
      return null;
    }
    const sessionRecords = Array.isArray(sessions.sessions)
      ? sessions.sessions : [];
    const activeRecord = sessionRecords.find(
      (session) => session.id === sessions.active);
    if (!activeRecord) {
      reportSessionMismatch(
        'state active record', snapshotSession, activeSession || '');
      return null;
    }
    if (data.message_count !== undefined
        && Number(activeRecord.messages) !== Number(data.message_count)) {
      reportSessionMismatch(
        'state messages',
        snapshotSession + ':' + data.message_count,
        snapshotSession + ':' + activeRecord.messages);
      return null;
    }
    sessionsData = sessions;
    activeHistorySession = snapshotSession;
    applyDraft(snapshotSession);
    if (data.event_cursor && !opts.skipEventCursor) {
      advanceStreamCursor(data.event_cursor);
    }
    renderSessions();
    const tail = String(activeRecord.workspace || '')
      .split(/[\\/]/).slice(-2).join('/');
    sessionPath.textContent = activeRecord.id + ' · ' + tail;
    sessionPath.title = sessionCopyText(activeRecord);
    sessionPath.onclick = () => copySessionInfo(activeRecord, null);
    const windowTokens = data.context_window_tokens;
    const declared = data.capabilities?.catalog_window_tokens;
    metaEl.textContent = data.model + (data.stream ? ' · stream' : ' · blocking')
      + (windowTokens ? ' · ctx ' + windowTokens.toLocaleString() : '');
    metaEl.title = '生效窗口 ' + (windowTokens ?? '未知')
      + ' · 目录上报 ' + (declared ?? '未知')
      + ' · 压缩预算 ' + (data.compact_budget_tokens ?? '未知');
    renderLastRun(data.last_run);
    applySnapshotStatus(data.busy, data.status);
    renderGoalState(data.goal);
    if (data.busy && data.live && typeof data.live === 'object') {
      const liveSpeed = Number(data.live.tok_per_s);
      const liveTokens = Number(data.live.est_tokens);
      if (Number.isFinite(liveSpeed)) tpsEl.textContent = liveSpeed.toFixed(1);
      if (Number.isFinite(liveTokens)) taskTokEl.textContent = Math.round(liveTokens);
    }
    syncEffortOptions(data.capabilities, data.reasoning_effort);
    syncModelRoles(data);
    currentModel = data.model || currentModel;
    syncModelPicker(currentModel);
    stateEl.innerHTML = highlightJson(JSON.stringify({
      busy: data.busy, status: data.status,
      messages: data.message_count
        ?? (Array.isArray(data.messages) ? data.messages.length : 0),
      model: data.model, base_url: data.base_url, stream: data.stream,
      advisor_model: data.advisor_model, engineer_model: data.engineer_model,
      advisor_profile: data.advisor_profile, engineer_profile: data.engineer_profile,
      context_window_tokens: windowTokens, context_window_source: data.context_window_source,
      compact_budget_tokens: data.compact_budget_tokens,
      reasoning_effort: data.reasoning_effort, journal: data.journal,
      default_model: data.default_model, store_status: data.store_status,
      queue_state: data.queue_state, recovery: data.recovery,
      goal: data.goal,
      usage: data.usage, live: data.live,
      last_run: data.last_run,
      pending_approvals: data.pending_approvals
    }, null, 2));
    if (!eventsPane.dataset.seeded) {
      const recent = Array.isArray(data.events) ? data.events : [];
      recent.forEach((event) => {
        if (!event || !event.kind) return;
        const { seq, ts, kind, ...payload } = event;
        addEvent(kind, kind === 'log' ? (payload.level || 'info') : '', payload, ts);
      });
      if (!recent.length && !eventsPane.childElementCount) {
        eventsPane.appendChild(el('div', 'empty', '暂无日志或事件；历史可在轨迹页查看。'));
      }
      eventsPane.dataset.seeded = '1';
    }
    if (data.queue || data.steers) applyQueue(data);
    if (data.recovery) applyRecovery(data.recovery);
    if (data.pending_approvals && data.pending_approvals.length) {
      if (!document.querySelector('.approval')) {
        data.pending_approvals.forEach(addApproval);
      }
    }
    (data.subagents || []).forEach(mergeSubagent);
    return data;
  } catch (err) {
    if (requestSeq !== stateRequestSeq || (err && err.name === 'AbortError')) {
      return null;
    }
    metaEl.textContent = 'state unavailable';
    return null;
  } finally {
    if (stateAbortController === controller) stateAbortController = null;
  }
}
function applyQueue(data) {
  queueData = {
    queue: Array.isArray(data && data.queue) ? data.queue : [],
    steers: Array.isArray(data && data.steers) ? data.steers : []
  };
  if (data && data.queue_state) queueState = data.queue_state;
  renderQueue();
}
function updateQueueStartButton() {
  if (!queueStart) return;
  const hasQueue = (queueData.queue || []).length > 0;
  if (busy || !hasQueue) {
    queueStart.classList.add('hidden');
    return;
  }
  queueStart.classList.remove('hidden');
  const canStart = !!queueState.can_start;
  queueStart.disabled = !canStart;
  queueStart.classList.toggle('blocked', !canStart);
  queueStart.textContent = canStart
    ? '继续' : (queueState.reason || '暂不可继续');
  queueStart.title = queueState.detail
    || (canStart ? '继续执行队列中的第一条消息' : '当前会话状态不允许继续队列');
}
function renderQueue() {
  if (!queueList) return;
  const queued = queueData.queue || [];
  const steers = queueData.steers || [];
  const total = queued.length + steers.length;
  if (queueDock) queueDock.classList.toggle('hidden', total === 0);
  if (queueCount) queueCount.textContent = total ? total + ' 条' : '';
  updateQueueStartButton();
  queueList.replaceChildren();
  queued.forEach((item) => {
    const row = el('div', 'queue-item');
    row.appendChild(el('span', 'qt', item.text));
    const edit = el('button', 'qedit', '编辑');
    edit.title = '从队列取出并填入输入框';
    edit.onclick = () => takeQueued(item.id);
    const remove = el('button', 'qdel', '×');
    remove.title = '移除这条队列消息';
    remove.onclick = () => removeQueued(item.id);
    row.appendChild(edit);
    row.appendChild(remove);
    queueList.appendChild(row);
  });
  steers.forEach((item) => {
    const row = el('div', 'queue-item');
    row.appendChild(el('span', 'qkind', 'STEER'));
    row.appendChild(el('span', 'qt', item.text));
    queueList.appendChild(row);
  });
  updateScrollButtonPosition();
}
async function refreshQueue() {
  try {
    const response = await fetch('/api/queue');
    if (!response.ok) return;
    applyQueue(await response.json());
  } catch (error) { /* keep the current queue */ }
}
if (queueStart) {
  queueStart.onclick = async () => {
    if (queueStart.disabled) return;
    const response = await fetch('/api/queue/start', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'
    });
    const data = await response.json().catch(() => ({}));
    if (data.queue) applyQueue(data);
    if (!data.ok) addLog('error', data.detail || data.error || '队列无法继续');
  };
}
async function takeQueued(id) {
  const response = await fetch('/api/queue/take', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({id: id})
  });
  const data = await response.json().catch(() => ({}));
  if (!data.ok || !data.item) { refreshQueue(); return; }
  input.value = data.item.text;
  rememberDraft();
  input.focus();
  input.style.height = 'auto';
  input.style.height = Math.min(160, input.scrollHeight) + 'px';
  applyQueue(data);
}
async function removeQueued(id) {
  const response = await fetch('/api/queue/remove', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({id: id})
  });
  const data = await response.json().catch(() => ({}));
  applyQueue(data);
}
async function steerLastQueued() {
  const queued = queueData.queue || [];
  const item = queued[queued.length - 1];
  if (!item) return;
  const response = await fetch('/api/queue/promote', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({id: item.id})
  });
  const data = await response.json().catch(() => ({}));
  applyQueue(data);
  if (!data.ok && data.error) addLog('error', data.error);
}
function applyRecovery(data) {
  recoveryData = data || {kind: 'none', operations: []};
  const kind = recoveryData.kind || 'none';
  if (kind === 'interrupted' || kind === 'stale_running') {
    recoveryEl.classList.remove('hidden');
    recoveryTitle.textContent = '会话已中断';
    recoveryMessage.textContent = recoveryData.message || '';
    recoveryAction.textContent = '恢复会话';
    recoveryAction.dataset.action = 'recover';
    recoveryAction.disabled = false;
  } else if (kind === 'needs_reconciliation') {
    recoveryEl.classList.remove('hidden');
    recoveryTitle.textContent = '需要人工对账';
    recoveryMessage.textContent = recoveryData.message || '';
    recoveryAction.textContent = '打开对账';
    recoveryAction.dataset.action = 'reconcile';
    recoveryAction.disabled = false;
    if (reconcileModal && !reconcileModal.classList.contains('hidden')) {
      renderReconcile();
    }
  } else {
    recoveryEl.classList.add('hidden');
    if (reconcileModal) reconcileModal.classList.add('hidden');
  }
}
function renderGoalState(goal) {
  goalState = goal && typeof goal === 'object' ? goal : null;
  if (!goalStatusEl) return;
  if (!goalState || !goalState.goal_id) {
    goalStatusEl.hidden = true;
    goalStatusEl.textContent = '';
    goalStatusEl.title = '';
    return;
  }
  const status = String(goalState.status || 'unknown');
  const phase = String(goalState.phase || '');
  const reason = String(goalState.reason || '');
  const execution = goalState.execution && typeof goalState.execution === 'object'
    ? goalState.execution : null;
  const eventPublishFailed = execution && execution.event_publish_failed === true;
  goalStatusEl.hidden = false;
  goalStatusEl.textContent = 'Goal · ' + status
    + (eventPublishFailed ? ' · 观测降级' : '');
  goalStatusEl.title = [
    goalState.objective || '',
    phase ? '阶段：' + phase : '',
    reason ? '原因：' + reason : '',
    eventPublishFailed ? '事件观测暂不可用，执行状态仍以Goal账本为准' : '',
    goalState.can_resume ? '可继续' : '不可继续',
  ].filter(Boolean).join(' · ');
  goalStatusEl.className = 'status goal-status goal-' + status.replace(/[^a-z0-9_-]/gi, '_');
}
async function recoverSession() {
  if (recoveryAction.dataset.action === 'reconcile') {
    openReconcile();
    return;
  }
  recoveryAction.disabled = true;
  try {
    const response = await fetch('/api/session/recover', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'
    });
    const data = await response.json().catch(() => ({}));
    if (data.recovery) applyRecovery(data.recovery);
    if (!data.ok) {
      addLog('error', data.error || '恢复失败');
      return;
    }
    await refresh();
  } catch (error) {
    addLog('error', '恢复失败：' + ((error && error.message) || String(error)));
  } finally {
    recoveryAction.disabled = false;
  }
}
function openReconcile() {
  if (reconcileModal) reconcileModal.classList.remove('hidden');
  renderReconcile();
}
function renderReconcile() {
  if (!reconcileList) return;
  reconcileList.replaceChildren();
  const ops = recoveryData.operations || [];
  if (!ops.length) {
    reconcileList.appendChild(el('div', 'reconcile-empty', '没有待对账的工具调用。'));
    return;
  }
  ops.forEach((op) => reconcileList.appendChild(reconcileOperation(op)));
}
function reconcileOperation(op) {
  const card = el('div', 'reconcile-op');
  const head = el('div', 'op-head');
  head.appendChild(el('span', 'op-name', op.tool_name || 'tool'));
  head.appendChild(el('span', 'op-state', op.state || ''));
  head.appendChild(el('span', 'op-meta',
    String(op.call_id || '').slice(0, 12) + ' · ' + String(op.run_id || '').slice(0, 8)));
  card.appendChild(head);
  card.appendChild(el('pre', '', JSON.stringify(op.arguments || {}, null, 2)));
  if (op.last_result) {
    const last = op.last_result;
    card.appendChild(el('div', 'reconcile-empty',
      '上次结果：' + (last.status || 'unknown')
      + (last.output_preview ? ' · ' + String(last.output_preview).slice(0, 120) : '')));
  }
  const form = el('div', 'reconcile-form');
  form.appendChild(el('label', '', '结果'));
  const select = document.createElement('select');
  select.className = 'op-outcome';
  [['completed', '已完成'], ['not_executed', '未执行']].forEach(([value, text]) => {
    const option = document.createElement('option');
    option.value = value;
    option.textContent = text;
    select.appendChild(option);
  });
  form.appendChild(select);
  form.appendChild(el('label', '', '证据'));
  const evidence = document.createElement('textarea');
  evidence.className = 'op-evidence';
  evidence.placeholder = '粘贴平台记录、命令输出或复核说明（必填）';
  form.appendChild(evidence);
  const confirm = el('label', 'confirm');
  const checkbox = document.createElement('input');
  checkbox.type = 'checkbox';
  checkbox.className = 'op-confirm';
  confirm.appendChild(checkbox);
  confirm.appendChild(document.createTextNode(' 我确认以上是人工核对结果'));
  form.appendChild(confirm);
  const submit = el('button', '', '提交对账');
  submit.onclick = () => submitReconcile(op, form, submit);
  form.appendChild(submit);
  card.appendChild(form);
  return card;
}
async function submitReconcile(op, form, button) {
  const outcome = form.querySelector('.op-outcome').value;
  const evidence = form.querySelector('.op-evidence').value.trim();
  const confirmed = form.querySelector('.op-confirm').checked;
  if (!evidence) { addLog('warning', '请填写对账证据'); return; }
  if (!confirmed) { addLog('warning', '请勾选确认'); return; }
  button.disabled = true;
  try {
    const response = await fetch('/api/session/reconcile', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        run_id: op.run_id, call_id: op.call_id,
        outcome: outcome, evidence: evidence, confirmed: confirmed
      })
    });
    const data = await response.json().catch(() => ({}));
    if (!data.ok) {
      addLog('error', data.error || '对账失败');
      return;
    }
    if (data.recovery) applyRecovery(data.recovery);
    await refresh();
    renderReconcile();
  } catch (error) {
    addLog('error', '对账失败：' + ((error && error.message) || String(error)));
  } finally {
    button.disabled = false;
  }
}
if (recoveryAction) recoveryAction.onclick = recoverSession;
if (reconcileClose) reconcileClose.onclick = () => reconcileModal.classList.add('hidden');
if (reconcileModal) {
  reconcileModal.onclick = (event) => {
    if (event.target === reconcileModal) reconcileModal.classList.add('hidden');
  };
}
async function postChat(text, mode) {
  if (!busy) mode = 'send';
  if (mode === 'send' && busy) mode = 'queue';
  if (mode === 'send') resetLive();
  let response;
  try {
    response = await fetch('/api/chat', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({message: text, mode: mode})
    });
  } catch (error) {
    addLog('error', '发送失败：' + ((error && error.message) || String(error)));
    return false;
  }
  const data = await response.json().catch(() => ({}));
  if (data.queue) applyQueue(data);
  if (!response.ok || data.accepted === false) {
    addLog('error', data.error || ('发送失败：HTTP ' + response.status));
    return false;
  }
  return true;
}
function restoreDraft(text) {
  if (input.value.trim()) return;
  input.value = text;
  rememberDraft();
  input.focus();
  input.style.height = 'auto';
  input.style.height = Math.min(160, input.scrollHeight) + 'px';
}
async function sendMessage(mode) {
  const text = input.value.trim();
  if (!text) return;
  input.value = '';
  rememberDraft();
  input.style.height = 'auto';
  const accepted = await postChat(text, mode || (busy ? 'queue' : 'send'));
  if (!accepted) restoreDraft(text);
}

send.addEventListener('click', () => { if (busy) stopRun(); else sendMessage('send'); });
effort.addEventListener('change', async () => {
  await fetch('/api/settings', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({reasoning_effort: effort.value})
  });
  refresh();
});
// -- shell interactions ------------------------------------------------
function setupSplitter(handleId, variable, min, max, invert) {
  const handle = document.getElementById(handleId);
  if (!handle) return;
  let startX = 0;
  let startValue = 0;
  let dragging = false;
  const clamp = (value) => Math.min(max, Math.max(min, value));
  handle.addEventListener('pointerdown', (event) => {
    if (event.button !== 0) return;
    dragging = true;
    startX = event.clientX;
    startValue = parseInt(
      getComputedStyle(document.documentElement).getPropertyValue(variable), 10) || min;
    handle.setPointerCapture(event.pointerId);
    handle.classList.add('dragging');
    document.body.classList.add('split-dragging');
    event.preventDefault();
  });
  handle.addEventListener('pointermove', (event) => {
    if (!dragging) return;
    const delta = invert ? startX - event.clientX : event.clientX - startX;
    document.documentElement.style.setProperty(variable, clamp(startValue + delta) + 'px');
  });
  const finish = () => {
    if (!dragging) return;
    dragging = false;
    handle.classList.remove('dragging');
    document.body.classList.remove('split-dragging');
    try {
      localStorage.setItem(variable,
        getComputedStyle(document.documentElement).getPropertyValue(variable));
    } catch (error) { /* storage may be unavailable */ }
  };
  handle.addEventListener('pointerup', finish);
  handle.addEventListener('pointercancel', finish);
}
try {
  const savedSessions = localStorage.getItem('--sessions-w');
  if (savedSessions) document.documentElement.style.setProperty('--sessions-w', savedSessions);
} catch (error) { /* storage may be unavailable */ }
setupSplitter('split-sessions', '--sessions-w', 160, 320, false);

// -- 会话栏折叠 --------------------------------------------------------
const sessionsToggle = document.getElementById('sessions-toggle');
function applySessionsCollapsed(collapsed) {
  document.body.classList.toggle('sessions-collapsed', collapsed);
  if (!sessionsToggle) return;
  sessionsToggle.textContent = collapsed ? '›' : '‹';
  sessionsToggle.title = collapsed ? '展开会话栏' : '折叠会话栏';
  sessionsToggle.setAttribute('aria-expanded', String(!collapsed));
}
if (sessionsToggle) {
  sessionsToggle.onclick = () => {
    const collapsed = !document.body.classList.contains('sessions-collapsed');
    applySessionsCollapsed(collapsed);
    try {
      localStorage.setItem('sessions-collapsed', collapsed ? '1' : '0');
    } catch (error) { /* storage may be unavailable */ }
  };
  let savedCollapsed = false;
  try { savedCollapsed = localStorage.getItem('sessions-collapsed') === '1'; } catch (error) { /* ignore */ }
  applySessionsCollapsed(savedCollapsed);
}

// -- 快捷模型选择 ------------------------------------------------------
let currentModel = '';
async function pickModel(modelId) {
  if (!modelId) return;
  try {
    const res = await fetch('/api/models/select', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({model_id: modelId})
    });
    const data = await res.json();
    if (!res.ok || !data?.ok) throw new Error(data?.error || 'HTTP ' + res.status);
    refresh();
  } catch (error) {
    addLog('error', '模型选择失败：' + (error?.message || String(error)));
  }
}
if (modelPicker) {
  modelPicker.addEventListener('change', () => pickModel(modelPicker.value));
  modelPicker.addEventListener('focus', async () => {
    if (providerData.providers.length) return;
    await loadProviders();
    syncModelPicker(currentModel);
  }, {once: true});
}

if (scrollBottom) {
  scrollBottom.onclick = () => chat.scrollTo({top: chat.scrollHeight, behavior: 'smooth'});
}
chat.addEventListener('scroll', updateScrollButton, {passive: true});
updateScrollButton();

function applyPaneFilter(field, pane) {
  const query = field.value.trim().toLowerCase();
  pane.querySelectorAll('[data-search]').forEach((row) => {
    row.style.display = !query || (row.dataset.search || '').includes(query) ? '' : 'none';
  });
}
if (eventFilter) eventFilter.addEventListener('input', () => applyPaneFilter(eventFilter, eventsPane));
if (eventClear) eventClear.onclick = () => eventsPane.replaceChildren();

input.addEventListener('keydown', (event) => {
  if (event.key !== 'Enter' || event.isComposing) return;
  if (event.ctrlKey || event.metaKey) {
    event.preventDefault();
    if (busy) {
      if (input.value.trim()) sendMessage('steer');
      else steerLastQueued();
    } else {
      sendMessage('send');
    }
    return;
  }
  if (!event.shiftKey) {
    event.preventDefault();
    sendMessage(busy ? 'queue' : 'send');
  }
});
input.addEventListener('input', () => {
  rememberDraft();
  input.style.height = 'auto';
  input.style.height = Math.min(160, input.scrollHeight) + 'px';
  updateScrollButtonPosition();
});
window.addEventListener('resize', updateScrollButtonPosition);
document.addEventListener('keydown', (event) => {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault();
    input.focus();
  }
  if (event.key === 'Escape') {
    closeSettings();
  }
});

let source = null;
let eventSourceSeq = 0;
function closeEvents() {
  eventSourceSeq += 1;
  if (!source) return;
  const previous = source;
  source = null;
  previous.onopen = null;
  previous.onmessage = null;
  previous.onerror = null;
  previous.close();
}
function applyReconnectedCursor(connection, connectionSeq, previousGeneration, data) {
  if (connectionSeq !== eventSourceSeq || source !== connection) return;
  const cursor = parseStreamCursor(data && data.event_cursor);
  if (!cursor) return;
  if (cursor.generation && cursor.generation !== previousGeneration) {
    // A legacy bare numeric cursor has no previous generation.  The refresh
    // cursor is authoritative in that case, even when its sequence is lower.
    if (!establishStreamCursor(data.event_cursor)) return;
    connectEvents(streamCursor);
    return;
  }
  advanceStreamCursor(data.event_cursor);
}
function connectEvents(cursor) {
  closeEvents();
  gapRecoveryInProgress = false;
  const connectionSeq = eventSourceSeq;
  const requestedCursor = String(cursor || streamCursor || 'latest');
  if (requestedCursor !== 'latest') {
    if (!sseGeneration) establishStreamCursor(requestedCursor);
    else advanceStreamCursor(requestedCursor);
  }
  const initialCursor = requestedCursor === 'latest'
    ? requestedCursor : (streamCursor || requestedCursor);
  const connection = new EventSource(
    '/api/events?cursor=' + encodeURIComponent(initialCursor));
  source = connection;
  connection.onopen = () => {
    if (connectionSeq !== eventSourceSeq || source !== connection) return;
    metaEl.textContent = 'connected';
    const generationAtOpen = sseGeneration;
    // EventSource resumes from Last-Event-ID on reconnect. Refresh only the
    // metadata so an already painted streaming prefix is never discarded.
    refresh({skipEventCursor: true}).then((data) => {
      applyReconnectedCursor(
        connection, connectionSeq, generationAtOpen, data);
    });
  };
  connection.onerror = () => {
    if (connectionSeq !== eventSourceSeq || source !== connection) return;
    metaEl.textContent = 'reconnecting…';
  };
  connection.onmessage = (event) => {
    if (connectionSeq !== eventSourceSeq || source !== connection) return;
    onEvent(event);
  };
}
function onEvent(event) {
  let data;
  try { data = JSON.parse(event.data); } catch (err) { return; }
  if (!data || typeof data !== 'object') return;
  const kind = data.kind || '';
  if (!acceptEventSequence(event, data) || shouldDropRunEvent(kind, data)) return;
  if (kind === 'event_gap' || data.event_gap === true) {
    if (gapRecoveryInProgress) return;
    gapRecoveryInProgress = true;
    closeEvents();
    loadFullHistory(null, 0, activeHistorySession).then((history) => {
      if (history && !history.fallback && history.event_cursor) {
        connectEvents(history.event_cursor);
        return;
      }
      addLog('error', '事件流缺口恢复失败：无法加载历史');
      statusEl.textContent = 'history recovery failed';
      gapRecoveryInProgress = false;
    }).catch((err) => {
      addLog('error', '事件流缺口恢复失败：' + (err && err.message ? err.message : String(err)));
      statusEl.textContent = 'history recovery failed';
      gapRecoveryInProgress = false;
    });
    return;
  }
  if (kind === 'goal_state') {
    renderGoalState(data.goal);
    addEvent('goal_state', data.goal?.status || '', {
      goal_id: data.goal?.goal_id, phase: data.goal?.phase,
      reason: data.goal?.reason, can_resume: data.goal?.can_resume,
    }, data.ts);
  }
  else if (kind === 'goal_plan_proposed') {
    const retrySource = data.plan_retry && typeof data.plan_retry === 'object'
      ? data.plan_retry : null;
    const retryFields = retrySource ? {} : null;
    if (retrySource) {
      [
        'attempted', 'reason', 'initial_max_output_tokens',
        'retry_max_output_tokens', 'initial_input_tokens',
        'initial_output_tokens', 'retry_input_tokens',
        'retry_output_tokens', 'cumulative_input_tokens',
        'cumulative_output_tokens', 'cumulative_total_tokens',
        'initial_duration_seconds', 'retry_duration_seconds',
        'cumulative_duration_seconds', 'duration_complete',
        'usage_complete',
      ].forEach((field) => {
        if (Object.prototype.hasOwnProperty.call(retrySource, field)) {
          retryFields[field] = retrySource[field];
        }
      });
    }
    const goalPlanFields = {
      status: data.status ?? null,
      classification: data.classification ?? null,
      phase: data.phase ?? null,
      next_action: data.next_action ?? null,
      route_action: data.route_action ?? null,
      reason: data.reason ?? null,
      review_required: data.review_required ?? null,
      execution_started: data.execution_started ?? null,
      advisor_budget: data.advisor_budget ?? null,
      plan_retry: retryFields,
      handoff_modes: Array.isArray(data.handoff_modes)
        ? data.handoff_modes.slice() : null,
    };
    if (data.route_action === 'review_or_retry'
        || data.next_action === 'review_or_retry') {
      statusEl.textContent = '顾问计划未完整 · 复核后重试';
    }
    addEvent('goal_plan_proposed', data.status || '', goalPlanFields, data.ts);
  }
  else if (kind === 'goal_runner_result') {
    renderGoalState(data.goal);
    addEvent('goal_runner_result', data.result?.status || '', data.result || {}, data.ts);
  }
  else if (kind === 'goal_recovery_result') {
    renderGoalState(data.goal);
    addEvent('goal_recovery_result', data.ok ? 'ok' : 'failed', {
      error: data.error, recovery: data.recovery,
    }, data.ts);
  }
  else if (kind === 'goal_start_blocked') {
    statusEl.textContent = data.next_action === 'resolve_capability_gap'
      ? 'Goal能力缺口 · 需要处理配置'
      : 'Goal启动已暂停 · 需要补充条件';
    addEvent('goal_start_blocked', data.classification || '', {
      classification: data.classification,
      error_code: data.error_code,
      phase: data.phase,
      next_action: data.next_action,
      route_action: data.route_action,
      reason: data.reason,
    }, data.ts);
  }
  else if (kind === 'close_deferred') {
    statusEl.textContent = '关闭等待中 · Journal仍受保护';
    addEvent('close_deferred', data.reason || '', {
      reason: data.reason,
      timeout_seconds: data.timeout_seconds,
      session_id: data.session_id,
    }, data.ts);
  }
  else if (kind === 'budget_exceeded' || kind === 'needs_reconciliation'
      || kind === 'goal_lease_busy') {
    renderGoalState(data.goal);
    addEvent(kind, data.reason || '', {goal: data.goal}, data.ts);
  }
  else if (kind === 'engineer_batch_started'
      || kind === 'engineer_batch_reconciled') {
    addEvent(kind, data.status || data.classification || '', {
      batch_id: data.batch_id, status: data.status,
      classification: data.classification, reason: data.reason,
      children: data.children, recovery_scope: data.recovery_scope
    }, data.ts);
  }
  else if (kind === 'engineer_tool_projection') {
    addEvent('engineer_tool_projection', '', {
      removed_tools: Array.isArray(data.removed_tools) ? data.removed_tools : [],
      effective_tools: Array.isArray(data.effective_tools) ? data.effective_tools : [],
      reason: 'path_allowlist_shell_restriction'
    }, data.ts);
  }
  else if (kind === 'user_message') { addUser(data.text); }
  else if (kind === 'token') {
    if (data.message_id && draftId !== data.message_id) {
      retractDraft(draftId);
      draftId = data.message_id;
    }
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
  else if (kind === 'model_request_started') {
    const startedAt = Number(data.ts);
    modelWaiting = true;
    modelWaitStartedAt = Number.isFinite(startedAt) ? startedAt : null;
    statusEl.textContent = 'waiting for model';
    addEvent('model_request_started',
      'attempt ' + data.attempt + ' · ' + data.count + ' messages', {
        run_id: data.run_id, attempt: data.attempt, count: data.count
      }, data.ts);
  }
  else if (kind === 'model_response') {
    draftId = null;
    const hasTools = Number(data.tool_calls || 0) > 0;
    if (!currentAnswerWrap && data.text) {
      if (hasTools) addActivityText(data.text);
      else addAssistant(data.text);
    }
    if (currentThink) {
      flushMarkdown(currentThink.body);
      currentThink.box.querySelector('summary').textContent = thinkLabel(currentThink.chars);
    }
    if (currentAnswerWrap) {
      if (data.text) currentAnswerWrap.bubble.__mdRaw = data.text;
      flushMarkdown(currentAnswerWrap.bubble);
      if (hasTools) ensureActivity().body.appendChild(currentAnswerWrap.wrap);
      else clampBubble(currentAnswerWrap.wrap, currentAnswerWrap.bubble);
    }
    const responseTs = Number(data.ts);
    const responseDetails = {
      input_tokens: data.input_tokens, output_tokens: data.output_tokens,
      reasoning_chars: data.reasoning_chars, citations: data.citations,
      metrics: data.metrics
    };
    if (modelWaiting && modelWaitStartedAt !== null
        && Number.isFinite(responseTs)) {
      responseDetails.wait_ms = Math.max(
        0, Math.round((responseTs - modelWaitStartedAt) * 1000));
    }
    clearModelWait();
    if (busy && !stopping) statusEl.textContent = 'running';
    addEvent('model_response',
      data.finish_reason + (data.citation_count ? ' · ' + data.citation_count + ' citations' : ''),
      responseDetails, data.ts);
    currentThink = null;
    currentAnswerWrap = null;
  }
  else if (['model_refusal', 'provider_content_filter',
            'incomplete_reasoning', 'model_error'].includes(kind)) {
    clearModelWait();
    const outcomeLabels = {
      model_refusal: ['model refused · stop and review', 'refusal recorded'],
      provider_content_filter: ['provider filtered · stop and review',
        'provider filter recorded'],
      incomplete_reasoning: ['reasoning incomplete · inspect and resume',
        'incomplete reasoning recorded'],
      model_error: ['model error · action required', 'action required']
    };
    const [status, eventLabel] = outcomeLabels[kind];
    statusEl.textContent = status;
    addEvent(kind, eventLabel, data, data.ts);
  }
  else if (kind === 'provider_changed') {
    const providerId = String(data.provider || '');
    if (providerId && providerData.providers.some((item) => item.id === providerId)) {
      providerData.active = providerId;
    }
    currentModel = data.model || '';
    syncModelPicker(currentModel);
    refresh({expectedSession: activeHistorySession, skipEventCursor: true});
    addEvent('provider_changed', data.provider || '', {
      provider: data.provider, base_url: data.base_url, model: data.model
    }, data.ts);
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
    if (data.event_kind === 'message_tombstoned') retractDraft(payload.message_id);
    if (data.event_kind === 'message_committed' && draftId === payload.message_id) draftId = null;
    if (data.event_kind === 'tool_batch_summary') showToolBatch(payload);
    if (data.event_kind === 'tool_finished' || data.event_kind === 'tool_completed'
        || data.event_kind === 'tool_result') { finishTool(payload); }
    if (typeof trajectoryOnKernelEvent === 'function') {
      trajectoryOnKernelEvent(data.event_kind);
    }
    addEvent(data.event_kind, data.turn_id ? 'turn ' + data.turn_id : '',
             payload, data.ts);
  }
  else if (kind === 'log') {
    addEvent('log', data.level || 'info', {message: data.message || ''}, data.ts);
  }
  else if (kind === 'run_started') {
    const nextRunId = String(data.run_id || '');
    currentRunId = nextRunId;
    runFinished = false;
    clearModelWait();
    setBusy(true, 'running');
    refreshQueue();
    addEvent('run_started', data.run_id, {messages: data.messages,
             workspace: data.workspace, journal: data.journal}, data.ts);
  }
  else if (kind === 'run_finished') {
    clearModelWait();
    finishActivity(data.status || '');
    refreshQueue();
    if (typeof trajectorySchedule === 'function') trajectorySchedule(0);
    renderLastRun({status: data.status, seconds: data.seconds,
                   input_tokens: data.input_tokens,
                   output_tokens: data.output_tokens});
    setBusy(false, data.status || 'idle');
    addEvent('run_finished', data.status, {
      turns: data.turns, input_tokens: data.input_tokens, output_tokens: data.output_tokens,
      estimated_output_tokens: data.estimated_output_tokens,
      seconds: data.seconds, error: data.error,
      error_kind: data.error_kind, messages: data.messages}, data.ts);
    runFinished = true;
    refresh();
  }
  else if (kind === 'file_saved') {
    const eventSession = String(data.session_id || '');
    const eventPath = String(data.path || '');
    if (eventSession === currentFileSession() && eventPath === currentFilePath) {
      if (data.sha256) updateFileMeta(currentFilePath, data.sha256);
      setFileMessage('文件已由当前会话保存。', true);
    }
  }
  else if (kind === 'stop_requested') {
    clearModelWait();
    stopping = true;
    syncComposeAction();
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
  else if (kind === 'queue_updated') { applyQueue(data); }
  else if (kind === 'steer_injected') {
    addUser(data.text, true);
    refreshQueue();
  }
  else if (kind === 'state') {
    if (!data.busy) finishActivity(data.status || '');
    setBusy(!!data.busy, data.status); refresh();
  }
  else if (kind === 'reset') {
    chat.innerHTML = ''; eventsPane.innerHTML = '';
    delete eventsPane.dataset.seeded;
    const note = el('div', 'empty', '已清空。');
    chat.appendChild(note);
    currentActivity = null;
    activityChars = 0;
    activityTools = 0;
    if (typeof trajectoryReset === 'function') trajectoryReset();
    applyQueue({queue: [], steers: []});
    setBusy(false, 'idle');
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
function closeSettings() {
  hideProviderForm();
  settingsModal.classList.add('hidden');
}

let providerLoad = 0;
const syncingProviders = new Map();
async function loadProviders() {
  const version = ++providerLoad;
  try {
    const res = await fetch('/api/providers');
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const data = await res.json();
    if (version !== providerLoad) return;
    providerData = data;
    renderProviders();
    renderProviderView();
    syncModelPicker(currentModel);
    const active = currentProvider();
    if (active && !active.models?.length && !active.last_test) {
      refreshProvider(active.id);
    }
  } catch (error) {
    if (version === providerLoad) pvStatus.textContent = '加载失败：' + error.message;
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
      if (document.getElementById('pf-save').disabled) return;
      hideProviderForm();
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
  const models = provider.models?.length || !provider.model ? provider.models || []
    : [{id: provider.model, display_name: provider.model, provider: '当前配置'}];
  models.forEach((model) => {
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
      const row = el('div', 'model-row' + (model.id === (currentModel || provider.model) ? ' active' : ''));
      const tags = [];
      if (model.id === provider.model) tags.push({text: '默', title: '供应商默认模型'});
      if (model.vision) tags.push({text: '视', title: '多模态'});
      if (model.reasoning) tags.push({text: '思', title: '思考'});
      if (model.tools) tags.push({text: '具', title: '工具'});
      row.appendChild(el('span', 'name', model.display_name));
      tags.forEach((tag) => {
        const node = el('span', 'tag', tag.text);
        node.title = tag.title;
        row.appendChild(node);
      });
      row.appendChild(el('span', 'meta',
        'ctx ' + (model.context_window || '-') + ' · out ' + (model.max_output_tokens || '-')));
      row.onclick = () => selectModel(model.id);
      group.appendChild(row);
    });
    modelGroups.appendChild(group);
  });
}
async function selectModel(modelId) {
  try {
    const res = await fetch('/api/models/select', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({model_id: modelId})
    });
    const data = await res.json();
    if (!res.ok || !data?.ok) throw new Error(data?.error || 'HTTP ' + res.status);
    closeSettings();
    refresh();
  } catch (error) {
    pvStatus.textContent = '选择失败：' + (error?.message || String(error));
  }
}
async function refreshProvider(providerId, action = 'refresh') {
  pvStatus.textContent = action === 'test' ? '正在检测…' : '正在同步…';
  if (syncingProviders.has(providerId)) return;
  const request = fetch('/api/providers', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({action, provider_id: providerId})
  }).then(res => res.json());
  syncingProviders.set(providerId, request);
  try {
    const data = await request;
    const provider = currentProvider();
    if (provider?.id !== providerId || syncingProviders.get(providerId) !== request) return;
    if (!data.ok) throw new Error(data.error || '请求失败');
    provider.models = data.provider.models;
    provider.last_test = data.provider.last_test;
    renderProviderView();
    syncModelPicker(currentModel);
    refresh();
  } catch (error) {
    if (currentProvider()?.id === providerId && syncingProviders.get(providerId) === request) {
      pvStatus.textContent = (action === 'test' ? '检测失败：' : '同步失败：') + error.message;
    }
  } finally {
    if (syncingProviders.get(providerId) === request) syncingProviders.delete(providerId);
  }
}
function testProvider() {
  const provider = currentProvider();
  if (provider) refreshProvider(provider.id, 'test');
}
async function removeProvider() {
  const provider = currentProvider();
  if (!provider || provider.id === 'default') return;
  if (!confirm('删除供应商「' + (provider.name || provider.id)
      + '」？使用它的会话可能需要重新选择模型。')) return;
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
  const button = document.getElementById('pf-save');
  const errorBox = document.getElementById('pf-error');
  if (button.disabled) return;
  const editId = providerForm.dataset.providerId;
  if (editId && !model) { errorBox.textContent = '请填写默认模型'; return; }
  if (!baseUrl.split('/').some(Boolean)) { errorBox.textContent = 'API 地址不能为空'; return; }
  errorBox.textContent = '';
  button.disabled = true;
  button.textContent = '正在保存…';
  try {
    const res = await fetch('/api/providers', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({action: editId ? 'update' : 'add', provider_id: editId || undefined,
                            name: name || baseUrl, base_url: baseUrl, model, api_format: apiFormat,
                            api_key: editId && !apiKey ? undefined : apiKey})
    });
    const data = await res.json();
    if (!res.ok || !data.ok) throw new Error(data.error || 'HTTP ' + res.status);
    if (editId) syncingProviders.delete(editId);
    hideProviderForm();
    await loadProviders();
    refresh();
  } catch (error) {
    errorBox.textContent = '保存失败：' + error.message;
  } finally {
    button.disabled = false;
    button.textContent = editId ? '保存修改' : '保存并切换';
  }
}

function showProviderForm(provider) {
  const button = document.getElementById('pf-save');
  if (button.disabled) return;
  providerForm.dataset.providerId = provider?.id || '';
  document.getElementById('pf-title').textContent = provider ? '修改供应商' : '添加供应商';
  document.getElementById('pf-name').value = provider?.name || '';
  document.getElementById('pf-base').value = provider?.base_url || '';
  document.getElementById('pf-format').value = provider?.api_format || 'openai';
  document.getElementById('pf-model').value = provider?.model || '';
  const key = document.getElementById('pf-key');
  key.value = '';
  key.placeholder = provider?.has_key ? '留空保留原 Key，换地址需重填' : '仅保存在本次服务内存中';
  button.textContent = provider ? '保存修改' : '保存并切换';
  document.getElementById('pf-error').textContent = '';
  providerForm.classList.remove('hidden');
  providerView.classList.add('hidden');
}
function hideProviderForm() {
  providerForm.dataset.providerId = '';
  document.getElementById('pf-key').value = '';
  providerForm.classList.add('hidden');
  providerView.classList.remove('hidden');
}

settingsBtn.onclick = openSettings;
settingsClose.onclick = closeSettings;
settingsModal.onclick = (event) => { if (event.target === settingsModal) closeSettings(); };
modelSearch.oninput = () => { const provider = currentProvider(); if (provider) renderModels(provider); };
document.getElementById('pv-test').onclick = testProvider;
document.getElementById('pv-refresh').onclick = () => {
  const provider = currentProvider(); if (provider) refreshProvider(provider.id);
};
document.getElementById('pv-remove').onclick = removeProvider;
document.getElementById('provider-add-toggle').onclick = () => showProviderForm(null);
document.getElementById('pv-edit').onclick = () => {
  const provider = currentProvider();
  if (provider) showProviderForm(provider);
};
document.getElementById('pf-cancel').onclick = hideProviderForm;
document.getElementById('pf-save').onclick = saveProvider;
document.getElementById('new-session').onclick = newSession;
document.getElementById('clear-history').onclick = clearHistory;
document.getElementById('file-refresh').onclick = () => loadFileTree(fileTreePath, 1);
document.getElementById('file-save').onclick = saveFile;
document.getElementById('file-reload').onclick = () => {
  if (currentFilePath) loadFile(currentFilePath);
};

async function init() {
  const data = await refresh();
  if (!data) return;
  const history = await loadFullHistory(
    data.messages, data.message_count, data.session_id);
  if (!history) return;
  connectEvents(history.event_cursor || streamCursor);
  loadProviders();
}
// __WEB_CHAT_TRAJECTORY_MODULE__
// __WEB_CHAT_WORKER_VIEW_MODULE__
window.oiTarget = window.oiTarget || {node: '', child: '', label: '主会话'};
init();
</script>
</body>
</html>
"""

from .page_md import MARKDOWN_JS
from .page_theme import THEME_CSS
from .page_traj import TRAJECTORY_JS
from .page_worker import WORKER_VIEW_CSS, WORKER_VIEW_JS

PAGE = PAGE.replace("__THEME_CSS__", THEME_CSS)
PAGE = PAGE.replace("__WEB_CHAT_WORKER_VIEW_CSS__", WORKER_VIEW_CSS)
PAGE = PAGE.replace("// __WEB_CHAT_MARKDOWN_MODULE__", MARKDOWN_JS)
PAGE = PAGE.replace("// __WEB_CHAT_TRAJECTORY_MODULE__", TRAJECTORY_JS)
PAGE = PAGE.replace("// __WEB_CHAT_WORKER_VIEW_MODULE__", WORKER_VIEW_JS)
