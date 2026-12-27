"""Worker selection and per-target views for the web console.

控制台分两层：先选目标（主会话或某个 worker），再看这个目标的对话、轨迹、日志与
状态。这里实现第一层的选择器、第二层的视图切换，以及状态栏上的指标条、用量明细
与性能趋势浮层。数据来自只读投影接口，控制台不直接读内核。
"""

WORKER_VIEW_CSS = r"""
.target-btn{display:flex;align-items:center;gap:7px;height:30px;padding:0 10px;border:1px solid var(--line);border-radius:8px;background:var(--panel);color:var(--text);font-size:13px;max-width:220px}
.target-btn:hover{border-color:var(--accent);color:var(--text)}
.target-btn[aria-expanded="true"]{border-color:var(--accent);color:var(--text)}
.target-btn .label{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.target-btn .caret{color:var(--muted);font-size:11px}
.target-dot{width:7px;height:7px;border-radius:50%;background:var(--muted);flex:none}
.target-dot.live{background:var(--accent)}.target-dot.wait{background:#e0b155}
.target-dot.bad{background:#e2687f}.target-dot.done{background:#5aa9e6}

.popover{position:fixed;z-index:40;top:52px;right:16px;width:min(360px,92vw);max-height:70vh;overflow:auto;background:var(--panel);border:1px solid var(--line);border-radius:12px;box-shadow:0 18px 48px #0009;padding:10px}
.popover[hidden]{display:none}
.popover-head{display:flex;justify-content:space-between;align-items:baseline;gap:8px;padding:4px 6px 8px;color:var(--muted);font-size:12px}
.popover-head b{color:var(--text);font-size:13px}
.popover-group{margin-top:6px;padding:6px 6px 2px;color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.06em}
.target-item{display:flex;align-items:center;gap:9px;width:100%;padding:8px 9px;border-radius:8px;color:var(--text);text-align:left}
.target-item:hover{background:var(--panel-2)}
.target-item.active{background:var(--panel-2);box-shadow:inset 0 0 0 1px var(--line)}
.target-item .name{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.target-item .meta{color:var(--muted);font-size:11px;white-space:nowrap}
.target-item .name{font-family:var(--mono);font-size:12px}
.popover-empty{color:var(--muted);font-size:12px;padding:10px 6px;line-height:1.7}

.view-tabs{display:flex;align-items:center;gap:4px;padding:8px 14px;border-bottom:1px solid var(--line);background:var(--panel)}
.view-tabs button{padding:5px 12px;border-radius:7px;color:var(--muted);font-size:13px}
.view-tabs button:hover{color:var(--text)}
.view-tabs button.active{background:var(--panel-2);color:var(--text);box-shadow:inset 0 0 0 1px var(--line)}
.target-stop{margin-left:auto;padding:4px 10px;border:1px solid #6d3341;border-radius:7px;color:#e2687f;font-size:12px}
.target-stop:hover{background:#3a1b22}
.view{flex:1;min-height:0;display:flex;flex-direction:column}
.view[hidden]{display:none}
#worker-chat{padding:14px 16px;overflow:auto;flex:1}
.worker-msg{margin-bottom:14px;max-width:820px}
.worker-msg.tool{padding:10px 12px}
.worker-msg .head{display:flex;align-items:center;gap:8px;margin-bottom:5px;color:var(--muted);font-size:11px}
.worker-msg .head b{color:var(--text);font-size:12px}
.worker-msg .body{white-space:pre-wrap;word-break:break-word;color:var(--text);font-size:13px;line-height:1.75}
.worker-msg .body.md{white-space:normal;overflow-wrap:anywhere;overflow-x:auto}
.worker-msg.system .body{color:var(--muted);font-family:var(--mono);font-size:12px}
.worker-think{margin:6px 0;padding:8px 10px;border-left:2px solid var(--line);background:var(--panel);color:var(--muted);font-size:12px;white-space:pre-wrap;word-break:break-word}
.worker-tools{margin-top:6px;display:grid;gap:4px}
.worker-tool{padding:5px 9px;border:1px solid var(--line);border-radius:7px;color:var(--muted);font-family:var(--mono);font-size:11px;overflow-wrap:anywhere}
.worker-tool b{color:var(--text);font-weight:600}
.worker-empty{color:var(--muted);font-size:13px;padding:24px 4px;text-align:center}

"""


WORKER_VIEW_JS = r"""
(() => {
  const $ = (id) => document.getElementById(id);
  const target = {node: '', child: '', label: '主会话', status: '', seconds: null, role: 'root'};
  let nodes = [];
  let conversation = [];
  let logs = [];
  let sessionState = null;
  let trajectory = null;
  let activeView = 'chat';
  let trendMode = 'rate';
  let timer = null;
  let request = 0;

  const number = (value) => Number.isFinite(value) ? value.toLocaleString('en-US') : '—';
  const seconds = (value) => Number.isFinite(value)
    ? (value < 60 ? value.toFixed(1) + 's' : Math.floor(value / 60) + 'm' + Math.round(value % 60) + 's')
    : '—';
  const states = {
    idle: '空闲', running: '运行中', started: '运行中', pending: '等待中', queued: '排队中',
    waiting_approval: '待审批', cancelling: '停止中', interrupted: '已中断', rejected: '已拒绝',
    cancelled: '已取消', stopped: '已停止', done: '已完成', completed: '已完成', answered: '已完成',
    ok: '成功', success: '成功', executed: '已执行', prepared: '准备中', failed: '失败',
    error: '错误', blocked: '已阻塞', killed: '已终止', timeout: '超时', timed_out: '超时',
    exception: '异常', scouting: '侦察中', reserve: '预留', starting: '启动中',
    exited: '已退出', local: '本地', leased: '已租用', unknown: '未知'
  };
  const stateText = (value) => states[value] || '未知';
  const tone = (value) => {
    if (['running', 'started', 'scouting', 'starting', 'local', 'leased'].includes(value)) return 'live';
    if (['failed', 'error', 'exception', 'timeout', 'timed_out', 'killed', 'blocked'].includes(value)) return 'bad';
    if (['success', 'answered', 'done', 'completed', 'ok', 'executed'].includes(value)) return 'done';
    if (['queued', 'pending', 'prepared', 'preparing', 'reserve', 'waiting_approval', 'cancelling'].includes(value)) return 'wait';
    return '';
  };
  const escape = (text) => String(text).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  })[c]);

  // -- 目标选择 --------------------------------------------------------
  function targetNode() {
    return nodes.find((node) => node.id === target.node) || nodes[0] || null;
  }
  function syncTargetChrome() {
    window.oiTarget = {node: target.node, child: target.child, label: target.label, role: target.role};
    syncComposeAction();
    const label = $('target-label');
    if (label) label.textContent = target.label;
    const dot = $('target-dot');
    if (dot) dot.className = 'target-dot ' + tone(target.status);
    const stop = $('target-stop');
    if (stop) {
      const live = target.role === 'child' && ['running', 'started', 'pending', 'queued', 'cancelling'].includes(target.status);
      stop.hidden = !live || !target.child;
      stop.disabled = target.status === 'cancelling';
      stop.textContent = stop.disabled ? '停止中…' : '停止 Worker';
    }
    const root = target.role === 'root';
    const liveChat = $('chat');
    if (liveChat) liveChat.hidden = !root;
    const workerChat = $('worker-chat');
    if (workerChat) workerChat.hidden = root;
    const hint = $('compose-hint');
    if (hint) {
      hint.textContent = root
        ? 'Enter 发送/排队 · Ctrl+Enter Steer · Shift+Enter 换行'
        : '当前查看 ' + target.label + ' · ' + stateText(target.status) + ' · 输入仍发往主会话';
    }
  }
  function applyTarget(node) {
    target.node = node ? node.id : '';
    target.child = node ? (node.child_id || '') : '';
    target.label = node ? node.name : '主会话';
    target.status = node ? node.status : '';
    target.seconds = node ? node.seconds : null;
    target.role = node ? node.role : 'root';
    syncTargetChrome();
    renderPopover();
    renderWorkerChat();
    renderLogs();
    renderState();
    if (typeof trajectorySchedule === 'function') trajectorySchedule(0);
  }
  function selectTarget(node) {
    applyTarget(node);
    closePopover();
    load();
  }
  function renderPopover() {
    const list = $('target-list');
    if (!list) return;
    list.textContent = '';
    const group = (title) => {
      const head = document.createElement('div');
      head.className = 'popover-group';
      head.textContent = title;
      list.appendChild(head);
    };
    const item = (name, meta, state, onclick) => {
      const button = document.createElement('button');
      button.className = 'target-item' + (target.node === name.key ? ' active' : '');
      button.type = 'button';
      const dot = document.createElement('i');
      dot.className = 'target-dot ' + tone(state);
      const label = document.createElement('span');
      label.className = 'name';
      label.textContent = name.text;
      const meta_ = document.createElement('span');
      meta_.className = 'meta';
      meta_.textContent = meta;
      button.append(dot, label, meta_);
      button.onclick = onclick;
      list.appendChild(button);
    };
    group('本会话进程');
    nodes.forEach((node) => {
      item({key: node.id, text: node.role === 'root' ? '主会话' : node.name},
           stateText(node.status) + ' · ' + seconds(node.seconds),
           node.status, () => selectTarget(node));
    });
    if (!nodes.length) {
      const empty = document.createElement('p');
      empty.className = 'popover-empty';
      empty.textContent = '本机会话还没有落盘的 worker。';
      list.appendChild(empty);
    }
    // Router capacity and unstarted smoke slots are not selectable workers.
    const slots = (window.oiRouterSlots || []).filter(slot =>
      slot.state !== 'reserve' && slot.state !== 'not_started');
    if (slots.length) {
      group('Router Worker');
      slots.forEach((slot) => {
        const key = 'router:' + slot.worker_id;
        const elapsed = Number.isFinite(slot.elapsed_seconds) && slot.elapsed_seconds > 0
          ? slot.elapsed_seconds : slot.work_seconds;
        const meta = [stateText(slot.state)];
        if (slot.challenge_code) meta.push(slot.challenge_code);
        if (Number.isFinite(elapsed)) meta.push(seconds(elapsed));
        item({key: key, text: slot.worker_id}, meta.join(' · '), slot.state,
             () => selectTarget({
               id: key, name: slot.worker_id, child_id: '',
               role: 'router-worker', status: slot.state, seconds: elapsed
             }));
      });
    }
  }
  function openPopover() {
    const popover = $('target-popover');
    if (!popover) return;
    popover.hidden = false;
    $('target-btn').setAttribute('aria-expanded', 'true');
  }
  function closePopover() {
    const popover = $('target-popover');
    if (!popover) return;
    popover.hidden = true;
    $('target-btn').setAttribute('aria-expanded', 'false');
  }

  // -- 视图内容 --------------------------------------------------------
  function workerBody(role, text) {
    if (role !== 'tool') return renderMarkdown(text);
    // A diff can contain Markdown list markers and fenced source lines.
    const diff = /^(?:diff --git |@@ .* @@|--- .*\r?\n\+\+\+ |--- diff |[ MADRCU?][MDARCU?] )/m.exec(text);
    const fence = text.search(/^```/m);
    if (diff && (fence < 0 || diff.index < fence)) return renderCodeBlock('diff', text);
    const markdown = /^(?:#{1,6} |[-*] |\d+\. |> |\|)|\*\*[^*\n]+\*\*|`[^`\n]+`|\[.+?\]\(https?:/m;
    return fence >= 0 || markdown.test(text) ? renderMarkdown(text) : renderCodeBlock('text', text);
  }
  function renderWorkerChat() {
    const box = $('worker-chat');
    if (!box) return;
    const rows = target.role === 'root' ? [] : conversation;
    // Polling must not reset code scroll positions or the user's selection.
    const signature = JSON.stringify([target.node, rows]);
    if (box.__workerSignature === signature) return;
    box.__workerSignature = signature;
    box.textContent = '';
    if (!rows.length) {
      const empty = document.createElement('p');
      empty.className = 'worker-empty';
      empty.textContent = target.role === 'root'
        ? '当前目标是主会话，对话在上方主视图里实时显示。'
        : '这个 worker 没有落盘的消息。';
      box.appendChild(empty);
      return;
    }
    const names = {user: '用户', assistant: '助手', system: '系统', tool: '工具'};
    rows.forEach((row) => {
      const article = document.createElement('article');
      article.className = 'worker-msg ' + (row.role || 'unknown');
      const head = document.createElement('div');
      head.className = 'head';
      const who = document.createElement('b');
      who.textContent = names[row.role] || row.role || '未知';
      head.appendChild(who);
      const count = document.createElement('span');
      count.textContent = row.chars + ' 字' + (row.truncated ? ' · 已截断' : '');
      head.appendChild(count);
      article.appendChild(head);
      if (row.thinking) {
        const think = document.createElement('div');
        think.className = 'worker-think';
        think.textContent = row.thinking;
        article.appendChild(think);
      }
      if (row.content) {
        const body = document.createElement('div');
        body.className = 'body';
        if (row.role === 'assistant' || row.role === 'tool') {
          body.className = 'body md';
          body.innerHTML = workerBody(row.role, row.content);
        } else {
          body.textContent = row.content;
        }
        article.appendChild(body);
      }
      if (row.tools && row.tools.length) {
        const tools = document.createElement('div');
        tools.className = 'worker-tools';
        row.tools.forEach((call) => {
          const line = document.createElement('div');
          line.className = 'worker-tool';
          const name = document.createElement('b');
          name.textContent = call.name;
          line.appendChild(name);
          line.appendChild(document.createTextNode(' ' + call.arguments));
          tools.appendChild(line);
        });
        article.appendChild(tools);
      }
      box.appendChild(article);
    });
  }
  function renderLogs() {
    const box = $('view-logs-body');
    if (!box) return;
    box.textContent = '';
    const root = target.role === 'root';
    const liveLogs = $('event-list');
    const toolbar = $('root-log-toolbar');
    if (liveLogs) liveLogs.hidden = !root;
    if (toolbar) toolbar.hidden = !root;
    box.hidden = root;
    if (target.role === 'root') {
      return;
    }
    if (!logs.length) {
      const note = document.createElement('p');
      note.className = 'worker-empty';
      note.textContent = '这个 worker 没有可读的事件日志。';
      box.appendChild(note);
      return;
    }
    logs.forEach((row) => {
      const line = document.createElement('div');
      line.className = 'logline';
      line.dataset.search = (row.kind + ' ' + row.payload).toLowerCase();
      const at = new Date((row.at || 0) * 1000).toLocaleTimeString();
      line.textContent = '[' + at + '] ' + row.kind + ' ' + row.payload;
      box.appendChild(line);
    });
  }
  function renderState() {
    const box = $('view-state-body');
    if (!box) return;
    box.textContent = '';
    const root = target.role === 'root';
    const json = $('state-json');
    if (json) json.hidden = !root;
    box.hidden = root;
    if (target.role === 'root') {
      const note = document.createElement('p');
      note.className = 'worker-empty';
      note.textContent = '主会话的完整状态在右侧「状态」面板里，这里显示 worker 的会话状态。';
      box.appendChild(note);
      return;
    }
    const routerWorker = sessionState && sessionState.router_worker;
    let rows;
    if (routerWorker) {
      const alive = routerWorker.alive === true ? '是'
        : routerWorker.alive === false ? '否' : '—';
      rows = [
        ['状态', stateText(routerWorker.state || target.status)],
        ['角色', routerWorker.role || '—'],
        ['题目', routerWorker.challenge_code || '—'],
        ['意图', routerWorker.intent_id || '—'],
        ['PID', routerWorker.pid === null || routerWorker.pid === undefined
          ? '—' : routerWorker.pid],
        ['进程存活', alive],
        ['租约已运行', seconds(routerWorker.elapsed_seconds)],
        ['累计工作', seconds(routerWorker.work_seconds)],
        ['上下文 Tokens', number(routerWorker.context_tokens)],
        ['已载入消息', sessionState ? number(sessionState.messages) : '—'],
      ];
      const stats = sessionState.stats || {};
      [
        ['模型调用', 'model_calls'], ['工具调用', 'tool_calls'],
        ['输入 Tokens', 'input_tokens'], ['输出 Tokens', 'output_tokens'],
        ['上下文压缩', 'compressions'], ['命令失败', 'command_failures'],
        ['重复调用', 'retries'],
      ].forEach(([label, key]) => {
        if (Number.isFinite(stats[key])) rows.push([label, number(stats[key])]);
      });
    } else {
      rows = [
        ['会话标识', sessionState ? sessionState.session_id : '—'],
        ['会话类型', sessionState ? sessionState.kind : '—'],
        ['状态', stateText(target.status)],
        ['worker 标识', sessionState ? sessionState.child_id : '—'],
        ['父会话', sessionState ? sessionState.parent : '—'],
        ['运行时长', seconds(target.seconds)],
        ['消息数', sessionState ? number(sessionState.messages) : '—'],
        ['创建时间', sessionState && sessionState.created_at
          ? new Date(sessionState.created_at * 1000).toLocaleString() : '—'],
        ['更新时间', sessionState && sessionState.updated_at
          ? new Date(sessionState.updated_at * 1000).toLocaleString() : '—'],
      ];
    }
    const list = document.createElement('dl');
    list.className = 'state-list';
    rows.forEach(([label, value]) => {
      const row = document.createElement('div');
      const dt = document.createElement('dt');
      dt.textContent = label;
      const dd = document.createElement('dd');
      dd.textContent = String(value);
      row.append(dt, dd);
      list.appendChild(row);
    });
    box.appendChild(list);
  }

  // -- 指标条 ----------------------------------------------------------
  function turnList() {
    const turns = [];
    for (const run of (trajectory && trajectory.runs) || []) {
      for (const turn of run.turns || []) turns.push(turn);
    }
    return turns;
  }
  const sum = (values) => {
    const valid = values.filter(Number.isFinite);
    return valid.length ? valid.reduce((a, b) => a + b, 0) : null;
  };
  function median(values) {
    const sorted = values.filter(Number.isFinite).sort((a, b) => a - b);
    if (!sorted.length) return null;
    const mid = Math.floor(sorted.length / 2);
    return (sorted[mid] + sorted[Math.floor((sorted.length - 1) / 2)]) / 2;
  }
  function renderMetrics() {
    const turns = turnList();
    const modelSeconds = sum(turns.map((turn) => turn.model_duration_seconds));
    const output = sum(turns.map((turn) => turn.output_tokens));
    const speed = modelSeconds && output !== null ? output / modelSeconds : null;
    const ttft = median(turns.map((turn) => turn.ttft_seconds === null
      || turn.ttft_seconds === undefined ? null : turn.ttft_seconds * 1000));
    const tools = sum(turns.map((turn) => (turn.tools || []).length));
    const input = sum(turns.map((turn) => turn.input_tokens));
    const cache = sum(turns.map((turn) => {
      const metrics = turn.model_metrics || {};
      const value = metrics.cache_read_tokens;
      return Number.isFinite(value) ? value : null;
    }));
    const retries = sum(turns.map((turn) => Number.isFinite(turn.request_attempts)
      ? Math.max(turn.request_attempts - 1, 0) : null));
    const set = (id, value) => { const node = $(id); if (node) node.textContent = value; };
    set('m-speed', speed === null ? '—' : speed.toFixed(1));
    set('m-ttft', ttft === null ? '—' : String(Math.round(ttft)));
    set('m-out', number(output));
    set('m-tools', number(tools));
    set('stats-rounds', turns.length ? turns.length + ' 轮' : '暂无数据');
    set('u-in', number(input));
    set('u-cache', number(cache));
    set('u-retry', number(retries));
    if (typeof window.oiTrendData === 'function') window.oiTrendData();
  }

  // -- 性能趋势 --------------------------------------------------------
  function trendPoints() {
    const turns = turnList();
    const delay = trendMode === 'ttft';
    return turns.map((turn, index) => ({
      n: index + 1,
      y: delay
        ? (Number.isFinite(turn.ttft_seconds) ? turn.ttft_seconds * 1000 : null)
        : (turn.model_duration_seconds > 0 && Number.isFinite(turn.output_tokens)
            ? turn.output_tokens / turn.model_duration_seconds : null)
    }));
  }
  function renderTrend() {
    const box = $('trend-plot');
    if (!box) return;
    box.textContent = '';
    const points = trendPoints();
    const values = points.map((point) => point.y).filter(Number.isFinite);
    const unit = trendMode === 'ttft' ? 'ms' : 'tok/s';
    $('trend-note-left').textContent = values.length
      ? '最近 ' + points.length + ' 轮 · ' + values.length + ' 个采样' : '暂无采样';
    $('trend-note-right').textContent = unit;
    if (!values.length) {
      const note = document.createElement('p');
      note.className = 'worker-empty';
      note.textContent = '还没有可用的采样。';
      box.appendChild(note);
      return;
    }
    const step = Math.max(1, Math.ceil(Math.max.apply(null, values) / 12) * 3);
    const color = trendMode === 'ttft' ? '#a78bfa' : '#4ee0b4';
    const width = 320;
    const height = 120;
    const lines = [0, 1, 2, 3, 4].map((i) =>
      '<text x="0" y="' + (height - 5 - i * 26) + '">' + (i * step) + '</text>'
      + '<path class="grid" d="M30 ' + (height - 5 - i * 26) + 'h' + (width - 30) + '"/>').join('');
    let plot = '';
    let group = [];
    const flush = () => {
      if (!group.length) return;
      const points_ = group.map((point) => point.x + ',' + point.y).join(' ');
      const first = group[0];
      const last = group[group.length - 1];
      plot += '<polygon points="' + first.x + ',' + (height - 5) + ' ' + points_ + ' '
        + last.x + ',' + (height - 5) + '" fill="' + color + '" fill-opacity=".18"/>'
        + '<polyline points="' + points_ + '" fill="none" stroke="' + color
        + '" stroke-width="2" stroke-linejoin="round"/>'
        + '<circle cx="' + last.x + '" cy="' + last.y + '" r="3" fill="' + color + '"/>';
      group = [];
    };
    points.forEach((point, index) => {
      if (!Number.isFinite(point.y)) { flush(); return; }
      point.x = points.length === 1 ? width / 2 : 30 + (width - 30) * index / (points.length - 1);
      point.y = height - 5 - (height - 20) * point.y / step;
      group.push(point);
    });
    flush();
    box.innerHTML = '<svg viewBox="0 0 ' + width + ' ' + height + '" preserveAspectRatio="none" role="img"'
      + ' aria-label="性能趋势">' + lines + plot + '</svg>';
  }
  function clearStatsPopoverPosition() {
    const popover = $('stats-popover');
    if (!popover) return;
    ['position', 'left', 'right', 'bottom', 'width'].forEach((property) => {
      popover.style.removeProperty(property);
    });
  }
  function syncStatsPopoverPosition() {
    const popover = $('stats-popover');
    const stats = $('stats-wrap');
    const trigger = $('stats-trigger');
    if (!popover || !stats || !trigger || !stats.classList.contains('open')
        || window.innerWidth > 920) {
      clearStatsPopoverPosition();
      return;
    }
    const rect = trigger.getBoundingClientRect();
    popover.style.position = 'fixed';
    popover.style.left = '12px';
    popover.style.right = '12px';
    popover.style.width = 'auto';
    popover.style.bottom = (window.innerHeight - rect.top + 12) + 'px';
  }
  function openTrend() {
    const trend = $('trend');
    if (!trend) return;
    const stats = $('stats-wrap');
    const trigger = $('stats-trigger');
    if (stats) stats.classList.remove('open');
    if (trigger) trigger.setAttribute('aria-expanded', 'false');
    clearStatsPopoverPosition();
    trend.hidden = false;
    renderTrend();
  }
  function closeTrend() {
    const trend = $('trend');
    if (trend) trend.hidden = true;
  }
  window.oiTrendData = renderTrend;

  // -- 数据装载 --------------------------------------------------------
  async function load() {
    const version = ++request;
    const query = target.child ? 'child:' + target.child : (target.node || '');
    try {
      const response = await fetch('/api/process-view?node=' + encodeURIComponent(query));
      const payload = response.ok ? await response.json() : {state: 'unavailable', nodes: []};
      if (version !== request) return;
      if (payload.state !== 'ok') {
        if (target.role !== 'router-worker') nodes = [];
        conversation = [];
        logs = [];
        sessionState = null;
        renderPopover();
        renderWorkerChat();
        renderLogs();
        renderState();
        loadRouterSlots();
        schedule();
        return;
      }
      nodes = payload.nodes || [];
      conversation = payload.conversation || [];
      logs = payload.logs || [];
      sessionState = payload.session || null;
      if (target.role === 'router-worker' && payload.target) {
        target.label = payload.target.name || target.label;
        target.status = payload.target.status || target.status;
        target.seconds = payload.target.seconds;
        syncTargetChrome();
        renderPopover();
      } else {
        const current = nodes.find((node) => node.id === target.node) || nodes[0] || null;
        if (current) applyTarget(current);
      }
      renderWorkerChat();
      renderLogs();
      renderState();
    } catch (error) {
      if (version !== request) return;
    }
    try {
      const response = await fetch('/api/trajectory?node=' + encodeURIComponent(query));
      if (response.ok) {
        const payload = await response.json();
        if (version !== request) return;
        trajectory = payload;
        renderMetrics();
      } else if (version === request) {
        trajectory = {runs: []};
        renderMetrics();
      }
    } catch (error) {
      if (version !== request) return;
    }
    loadRouterSlots();
    schedule();
  }
  function schedule() {
    if (timer) clearTimeout(timer);
    timer = setTimeout(load, 5000);
  }
  function resetWorker() {
    // Drop the previous session's targets and data before the next poll so
    // the popover never offers workers that belong to another session.
    request += 1;
    if (timer) clearTimeout(timer);
    timer = null;
    nodes = [];
    conversation = [];
    logs = [];
    sessionState = null;
    trajectory = {runs: []};
    window.oiRouterSlots = [];
    target.node = '';
    target.child = '';
    target.label = '主会话';
    target.status = '';
    target.seconds = null;
    target.role = 'root';
    closePopover();
    syncTargetChrome();
    renderPopover();
    renderWorkerChat();
    renderLogs();
    renderState();
    renderMetrics();
    load();
  }
  window.oiResetWorkerView = resetWorker;
  async function loadRouterSlots() {
    try {
      const response = await fetch('/api/router/status');
      if (!response.ok) throw new Error('HTTP ' + response.status);
      const payload = await response.json();
      window.oiRouterSlots = Array.isArray(payload.workers) ? payload.workers : [];
      renderPopover();
    } catch (error) {
      window.oiRouterSlots = [];
      renderPopover();
    }
  }

  // -- 视图切换 --------------------------------------------------------
  function setView(name) {
    activeView = name;
    for (const button of document.querySelectorAll('#view-tabs button[data-view]')) {
      const active = button.dataset.view === name;
      button.classList.toggle('active', active);
      button.setAttribute('aria-selected', String(active));
    }
    const chat = $('view-chat');
    if (chat) chat.hidden = name !== 'chat';
    const trajectory = $('view-trajectory');
    if (trajectory) trajectory.hidden = name !== 'trajectory';
    const logs = $('view-logs');
    if (logs) logs.hidden = name !== 'logs';
    const state = $('view-state');
    if (state) state.hidden = name !== 'state';
    const files = $('view-files');
    if (files) files.hidden = name !== 'files';
    if (name === 'trajectory' && typeof trajectorySchedule === 'function') {
      trajectorySchedule(0);
    }
    if (name === 'logs') renderLogs();
    if (name === 'state') renderState();
    if (name === 'files' && typeof loadFileTree === 'function') loadFileTree('.', 1);
    if (name === 'chat') renderWorkerChat();
  }
  window.oiSetView = setView;

  document.addEventListener('DOMContentLoaded', () => {
    const button = $('target-btn');
    if (button) {
      button.onclick = (event) => {
        event.stopPropagation();
        const popover = $('target-popover');
        if (popover && popover.hidden) openPopover(); else closePopover();
      };
    }
    document.addEventListener('click', (event) => {
      const popover = $('target-popover');
      if (popover && !popover.hidden && !popover.contains(event.target)
          && !(button && button.contains(event.target))) closePopover();
    });
    const tabs = $('view-tabs');
    if (tabs) {
      tabs.onclick = (event) => {
        const item = event.target.closest('button[data-view]');
        if (item) setView(item.dataset.view);
      };
    }
    const stop = $('target-stop');
    if (stop) {
      stop.onclick = async () => {
        if (!target.child || stop.hidden || stop.disabled) return;
        await fetch('/api/subagent/cancel', {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({child_id: target.child})
        });
        load();
      };
    }
    const metric = $('metric-speed');
    if (metric) {
      metric.onclick = (event) => {
        event.stopPropagation();
        const trend = $('trend');
        if (!trend) return;
        if (trend.hidden) openTrend(); else closeTrend();
      };
    }
    const stats = $('stats-wrap');
    const statsTrigger = $('stats-trigger');
    if (stats && statsTrigger) {
      statsTrigger.onclick = (event) => {
        event.stopPropagation();
        const open = !stats.classList.contains('open');
        stats.classList.toggle('open', open);
        statsTrigger.setAttribute('aria-expanded', String(open));
        syncStatsPopoverPosition();
      };
    }
    const trendMode_ = $('trend-mode');
    if (trendMode_) {
      trendMode_.onclick = (event) => {
        const item = event.target.closest('button[data-mode]');
        if (!item) return;
        trendMode = item.dataset.mode;
        for (const button of trendMode_.querySelectorAll('button')) {
          button.classList.toggle('active', button.dataset.mode === trendMode);
        }
        renderTrend();
      };
    }
    document.addEventListener('click', (event) => {
      const trend = $('trend');
      if (!trend || trend.hidden) return;
      if (trend.contains(event.target)) return;
      if (event.target.closest('#metric-speed')) return;
      closeTrend();
    });
    document.addEventListener('click', (event) => {
      if (!stats || !statsTrigger || !stats.classList.contains('open')) return;
      if (stats.contains(event.target) || statsTrigger.contains(event.target)) return;
      stats.classList.remove('open');
      statsTrigger.setAttribute('aria-expanded', 'false');
      clearStatsPopoverPosition();
    });
    window.addEventListener('resize', () => {
      if (stats && stats.classList.contains('open')) syncStatsPopoverPosition();
      else clearStatsPopoverPosition();
    });
    load();
    loadRouterSlots();
  });
})();
"""


__all__ = ["WORKER_VIEW_CSS", "WORKER_VIEW_JS"]
