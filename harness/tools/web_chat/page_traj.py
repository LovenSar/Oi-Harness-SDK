"""Trajectory tab JavaScript for the web console.

The tab is a read-only renderer over ``GET /api/trajectory``, which serves the
journal projection built by :func:`harness.tools.local_chat_trace.session_trajectory`.
It owns no kernel state and never parses chat DOM, so a broken chat transcript
cannot take the trajectory view down with it.
"""

TRAJECTORY_JS = r"""
// ---- trajectory tab ---------------------------------------------------
// One generic row per record kind. Tool names are data, not dispatch keys:
// adding a tool never requires editing this renderer.
const trajectoryRoot = document.getElementById('trajectory');
let trajectoryData = null;
let trajectoryRequest = 0;
let trajectoryTimer = null;

function trajectoryTabActive() {
  const tab = document.querySelector('#view-tabs button[data-view="trajectory"]');
  return !!(tab && tab.classList.contains('active'));
}
function trajectoryReset() {
  trajectoryData = null;
  trajectoryRequest += 1;
  if (trajectoryTimer) { clearTimeout(trajectoryTimer); trajectoryTimer = null; }
  if (trajectoryRoot) trajectoryRoot.replaceChildren();
}
function trajectorySchedule(delay) {
  if (!trajectoryRoot) return;
  if (trajectoryTimer) clearTimeout(trajectoryTimer);
  trajectoryTimer = setTimeout(() => {
    trajectoryTimer = null;
    trajectoryRefresh();
  }, delay === undefined ? 400 : delay);
}
function trajectoryOnKernelEvent(kind) {
  if (['model_started', 'model_completed', 'tool_started', 'tool_completed',
       'run_summary', 'run_stopped', 'context_compacted'].includes(kind)) {
    trajectorySchedule(350);
  }
}
function trajectoryStatusClass(status) {
  const text = String(status || '').toLowerCase();
  if (/(fail|error|cancel|reject|block)/.test(text)) return 'bad';
  if (/(unknown|pending|approval|prepare)/.test(text)) return 'warn';
  if (/(running|started|live)/.test(text)) return 'live';
  return 'ok';
}
function trajectoryDuration(seconds) {
  if (seconds === null || seconds === undefined || !isFinite(Number(seconds))) return '—';
  return Number(seconds).toFixed(2) + ' s';
}
function trajectoryBadge(text, cls) {
  return el('span', 'traj-badge' + (cls ? ' ' + cls : ''), text || '—');
}
function trajectoryClock(epoch) {
  if (!epoch) return '';
  return new Date(Number(epoch) * 1000).toLocaleTimeString();
}
function trajectoryTool(tool) {
  const status = String(tool.status || tool.state || 'unknown');
  const cls = trajectoryStatusClass(status);
  const box = el('div', 'traj-tool' + (cls === 'bad' ? ' bad' : cls === 'warn' ? ' warn' : ''));
  const head = el('div', 'traj-tool-head');
  head.appendChild(el('span', 'traj-tool-name', '⚙ ' + (tool.name || 'tool')));
  head.appendChild(trajectoryBadge(status, cls));
  head.appendChild(el('span', 'traj-muted', trajectoryDuration(tool.duration_seconds)));
  head.appendChild(el('span', 'traj-call', String(tool.call_id || '').slice(0, 14)));
  box.appendChild(head);
  if (tool.error || tool.arguments_preview || tool.output_preview) {
    const details = document.createElement('details');
    details.appendChild(Object.assign(document.createElement('summary'),
                                     {textContent: '参数与输出'}));
    if (tool.arguments_preview) {
      details.appendChild(el('div', 'traj-muted', '参数'));
      details.appendChild(el('pre', '', String(tool.arguments_preview)));
    }
    if (tool.output_preview) {
      details.appendChild(el('div', 'traj-muted', '输出'));
      details.appendChild(el('pre', '', String(tool.output_preview)));
    }
    if (tool.error) {
      details.appendChild(el('div', 'traj-muted', '错误'));
      details.appendChild(el('pre', '', String(tool.error)));
    }
    box.appendChild(details);
  }
  return box;
}
function trajectoryTurn(turn) {
  const box = document.createElement('details');
  box.className = 'traj-turn';
  box.open = turn.model_status === 'running';
  const summary = document.createElement('summary');
  const rawTurn = Number(turn.turn);
  const number = Number.isFinite(rawTurn) && rawTurn > 0 ? String(rawTurn) : '?';
  summary.appendChild(el('b', '', 'Step ' + number));
  summary.appendChild(trajectoryBadge(turn.model_status || 'unknown',
                                      trajectoryStatusClass(turn.model_status)));
  summary.appendChild(el('span', '', trajectoryDuration(turn.model_duration_seconds)));
  summary.appendChild(el('span', '', (turn.tools || []).length + ' 工具'));
  box.appendChild(summary);
  const body = el('div', 'traj-turn-body');
  const model = el('div', 'traj-model');
  const parts = [];
  if (turn.input_tokens !== null && turn.input_tokens !== undefined) {
    parts.push('in ' + turn.input_tokens);
  }
  if (turn.output_tokens !== null && turn.output_tokens !== undefined) {
    parts.push('out ' + turn.output_tokens);
  }
  if (turn.ttft_seconds !== null && turn.ttft_seconds !== undefined) {
    parts.push('TTFT ' + Math.round(Number(turn.ttft_seconds) * 1000) + ' ms');
  }
  if (turn.finish_reason) parts.push('finish ' + turn.finish_reason);
  if (turn.estimated_request_tokens !== null
      && turn.estimated_request_tokens !== undefined) {
    parts.push('est ' + turn.estimated_request_tokens + ' tok');
  }
  model.textContent = '模型 · ' + (parts.length ? parts.join(' · ') : '无用量数据');
  body.appendChild(model);
  for (const [label, text] of [
    ['思考', turn.model_reasoning],
    ['回复', turn.model_text],
  ]) {
    if (!text) continue;
    const details = document.createElement('details');
    details.className = 'traj-model-output';
    details.appendChild(Object.assign(document.createElement('summary'),
                                     {textContent: label}));
    details.appendChild(el('pre', '', String(text)));
    body.appendChild(details);
  }
  for (const tool of turn.tools || []) body.appendChild(trajectoryTool(tool));
  if ((turn.agents || []).length) {
    const agents = el('div', 'traj-model');
    agents.textContent = 'worker · ' + turn.agents.map(
      (agent) => (agent.name || agent.agent_id) + ':' + (agent.status || '')).join(' · ');
    body.appendChild(agents);
  }
  box.appendChild(body);
  return box;
}
function trajectoryDiagnostics(data) {
  const items = Array.isArray(data.diagnostics) ? data.diagnostics : [];
  if (!items.length) return null;
  const box = document.createElement('details');
  box.className = 'traj-diag';
  box.appendChild(Object.assign(document.createElement('summary'),
                                {textContent: '诊断 (' + items.length + ')'}));
  for (const item of items.slice(-30)) {
    const row = el('div', 'traj-diag-row');
    const severity = String(item.severity || 'info');
    row.appendChild(trajectoryBadge(severity, severity === 'error' ? 'bad'
      : severity === 'warn' ? 'warn' : ''));
    row.appendChild(el('span', '', ' ' + (item.title || item.category || '')));
    box.appendChild(row);
  }
  return box;
}
function trajectoryRender() {
  if (!trajectoryRoot) return;
  trajectoryRoot.replaceChildren();
  const data = trajectoryData;
  if (!data || !Array.isArray(data.runs) || !data.runs.length) {
    trajectoryRoot.appendChild(el('div', 'empty',
      '还没有轨迹。运行一次后这里会出现按轮次组织的操作线。'));
    return;
  }
  let turns = 0;
  let tools = 0;
  for (const run of data.runs) {
    for (const turn of run.turns || []) {
      turns += 1;
      tools += (turn.tools || []).length;
    }
  }
  const head = el('div', 'traj-head');
  head.appendChild(el('b', '', '会话轨迹'));
  head.appendChild(el('span', 'traj-muted',
    data.runs.length + ' 次运行 · ' + turns + ' 步 · ' + tools + ' 次工具'));
  const refresh = el('button', 'traj-refresh', '刷新');
  refresh.onclick = () => trajectoryRefresh();
  head.appendChild(refresh);
  trajectoryRoot.appendChild(head);
  for (const run of data.runs) {
    const section = el('section', 'traj-run');
    const title = el('div', 'traj-run-head');
    title.appendChild(el('span', 'traj-run-id',
      '运行 ' + String(run.run_id || '').slice(0, 8)));
    title.appendChild(trajectoryBadge(run.status || 'unknown',
                                      trajectoryStatusClass(run.status)));
    const summary = run.summary || {};
    title.appendChild(el('span', 'traj-muted',
                         trajectoryDuration(summary.duration_seconds)));
    const started = trajectoryClock(run.started_at);
    if (started) title.appendChild(el('span', 'traj-muted', started));
    section.appendChild(title);
    for (const turn of run.turns || []) section.appendChild(trajectoryTurn(turn));
    trajectoryRoot.appendChild(section);
  }
  const diagnostics = trajectoryDiagnostics(data);
  if (diagnostics) trajectoryRoot.appendChild(diagnostics);
}
async function trajectoryRefresh() {
  if (!trajectoryRoot || !trajectoryTabActive()) return;
  const requestId = ++trajectoryRequest;
  try {
    const node = (window.oiTarget && window.oiTarget.node) || '';
    const response = await fetch('/api/trajectory?node=' + encodeURIComponent(node));
    if (!response.ok) throw new Error('HTTP ' + response.status);
    const data = await response.json();
    if (requestId !== trajectoryRequest) return;
    trajectoryData = data;
    trajectoryRender();
  } catch (error) {
    if (requestId !== trajectoryRequest) return;
    trajectoryRoot.replaceChildren(el('div', 'empty', '轨迹不可用：' + error));
  }
}
document.querySelectorAll('#view-tabs button').forEach((button) => {
  if (button.dataset.view !== 'trajectory') return;
  button.addEventListener('click', () => trajectoryRefresh());
});
trajectoryRender();
"""
