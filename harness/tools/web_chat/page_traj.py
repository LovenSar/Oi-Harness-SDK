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
       'skill_selected', 'skill_injected', 'skill_evaluated', 'tool_dispatched',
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
  box.dataset.call = tool.call_id;
  const head = el('div', 'traj-tool-head');
  head.appendChild(el('span', 'traj-tool-name', '⚙ ' + (tool.name || 'tool')));
  head.appendChild(trajectoryBadge(status, cls));
  if (tool.dispatched !== undefined) head.appendChild(trajectoryBadge(
    tool.dispatched ? '已调度' : '未见调度', tool.dispatched ? '' : 'warn'));
  head.appendChild(el('span', 'traj-muted', trajectoryDuration(tool.duration_seconds)));
  head.appendChild(el('span', 'traj-call', String(tool.call_id || '').slice(0, 14)));
  box.appendChild(head);
  if (tool.error || tool.arguments_preview || tool.output_preview) {
    const details = document.createElement('details');
    details.dataset.track = 'call:' + tool.call_id;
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
function skillJump(node, ref) {
  const section = node.closest('.traj-run');
  const row = Array.from(section.querySelectorAll('.traj-turn'))
                   .find(t => t.dataset.turn === ref.turn_id);
  if (!row) return;
  row.open = true;
  const tool = ref.call_id && Array.from(row.querySelectorAll('.traj-tool'))
    .find(t => t.dataset.call === ref.call_id);
  const detail = tool ? tool.querySelector('details') :
    (ref.evidence === 'answer' && row.querySelector('.traj-answer'));
  if (detail) detail.open = true;
  const target = tool || row;
  target.tabIndex = -1;
  target.focus({preventScroll: true});
  target.scrollIntoView({block: 'center'});
}
function skillMetric(title, value, hint) {
  const box = el('div', 'skill-metric');
  box.append(el('span', 'traj-muted', title), el('strong', '', value));
  if (typeof hint === 'string') box.append(el('span', 'traj-muted', hint));
  else if (hint != null) {
    const meter = el('progress', '');
    meter.max = 1;
    meter.value = hint;
    meter.setAttribute('aria-label', title);
    box.append(meter);
  }
  return box;
}
function skillScope(box, scope, card) {
  const grid = el('div', 'skill-grid');
  grid.append(skillMetric('独立对象', String(scope.object_count),
    '读 ' + scope.read + ' · 写 ' + scope.write + ' · 列目录 ' + scope.list));
  grid.append(skillMetric('工具调用',
    [scope.requested, scope.dispatched, scope.succeeded].join(' / '), '请求 / 调度 / 成功'));
  if (card) {
    const defined = card.depth != null;
    const ratio = n => defined ? n + ' / ' + card.total : '未定义';
    grid.append(skillMetric('有序深度', ratio(card.depth),
      defined ? card.depth_ratio : (card.invalid_steps ? '步骤声明无效' : '未声明步骤')));
    grid.append(skillMetric('步骤覆盖', ratio(card.covered), defined ? card.coverage : null));
  }
  box.append(grid);
  const counts = el('div', 'skill-counts');
  for (const [key, name] of [['rejected','拒绝'], ['failed','失败'], ['unknown','结果未知'],
       ['pending','待完成'], ['unconfirmed','未确认调度'], ['unmapped','成功但对象未识别']]) {
    if (!scope[key]) continue;
    const ref = (scope.first_exception || {})[key];
    const label = name + ' ' + scope[key];
    if (!ref) { counts.append(trajectoryBadge(label, 'warn')); continue; }
    const link = el('button', 'skill-exception', label + ' · ' + ref.name + ' ↗');
    link.title = '查看首个' + name + '的工具调用';
    link.onclick = () => skillJump(link, ref);
    counts.append(link);
  }
  if (counts.childElementCount) box.append(counts);
  if (scope.objects.length) {
    const objects = el('details', 'skill-objects');
    objects.dataset.track = 'objects:' + (card ? card.skill_id : '*');
    objects.open = scope.objects.length <= 4;
    objects.append(el('summary', '', '对象明细 · ' + scope.objects.length));
    const list = el('div', 'skill-counts');
    for (const obj of scope.objects) {
      const ops = obj.ops.map(op => ({read:'读', write:'写', list:'列目录'})[op]);
      const link = el('button', 'skill-target', ops.join('/') + '  ' + obj.name + ' ×' + obj.count);
      link.title = '定位第一次成功操作';
      link.onclick = () => skillJump(link, obj);
      list.append(link);
    }
    objects.append(list);
    box.append(objects);
  }
}
function trajectorySkill(card) {
  const box = el('article', 'traj-skill');
  const head = el('div', 'skill-title');
  const source = {auto:'自动匹配', explicit:'显式选择', sdk:'SDK', embedded:'内嵌', fallback:'默认'};
  head.append(el('b', 'skill-tag', 'SKILL'), el('strong', '', card.name));
  if (card.version) head.append(el('span', 'traj-muted', 'v' + card.version));
  head.append(el('span', 'traj-muted', source[card.source] || card.source));
  head.append(trajectoryBadge(card.requests ?
    card.active_turns + ' / ' + card.requests + ' 轮可见' : '已选择，尚无请求',
    card.requests && !card.absent && !card.partial ? 'ok' : 'warn'));
  if (card.partial) head.append(trajectoryBadge('截断 ' + card.partial + ' 轮', 'warn'));
  if (card.absent) head.append(trajectoryBadge('缺失 ' + card.absent + ' 轮', 'warn'));
  if (card.compactions) head.append(trajectoryBadge('压缩 ' + card.compactions + ' 轮'));
  const hash = el('code', 'traj-muted', String(card.digest || '').slice(0, 10));
  hash.title = 'SHA-256  ' + card.digest + '\n步骤  ' + card.spec_digest;
  head.append(hash);
  box.append(head);
  if (card.shared_turns) box.append(el('div', 'skill-warn', card.shared_turns +
    ' 轮与其他 Skill 共享。下方范围仅统计单卡轮次，共享调用单列。'));
  skillScope(box, card.scope, card);
  if (card.total) {
    const steps = el('div', 'skill-steps');
    for (const [i, s] of card.steps.entries()) {
      const hit = s.status === 'verified';
      const late = s.status === 'out_of_order';
      const item = el(s.turn_id ? 'button' : 'span', 'skill-step ' + (hit ? 'hit' : late ? 'late' : 'miss'));
      item.append(el('b', '', (i+1) + '  ' + s.id));
      const via = s.evidence === 'answer' ? '回答' : '工具';
      const proof = s.turn_id ? '第 ' + s.turn + ' 轮 · ' + via + (s.shared ? ' · 共享' : '') : '未验证';
      item.append(el('span', '', (late ? '顺序未满足 · ' : hit ? '已验证 · ' : '') + proof));
      if (s.turn_id) {
        item.title = '定位证据 #' + s.sequence + (s.call_id ? ' · ' + s.call_id : '');
        item.onclick = () => skillJump(item, s);
      }
      steps.append(item);
    }
    box.append(steps);
    if (card.covered > card.depth) box.append(el('div', 'skill-warn',
      '后续步骤有证据，但未按顺序连续完成。点击已命中步骤查看对应轮次。'));
  }
  return box;
}
function trajectoryTurn(turn) {
  const box = document.createElement('details');
  box.className = 'traj-turn';
  box.dataset.turn = turn.turn_id;
  box.dataset.track = 'turn:' + turn.turn_id;
  box.open = turn.model_status === 'running';
  const summary = document.createElement('summary');
  const rawTurn = Number(turn.turn);
  const number = Number.isFinite(rawTurn) && rawTurn > 0 ? String(rawTurn) : '?';
  const tracked = (turn.skills || []).length > 0;
  summary.appendChild(el('b', '', tracked ? '第 ' + number + ' 轮' : 'Step ' + number));
  const modelLabel = tracked && turn.model_status === 'completed' ? '模型完成' : turn.model_status;
  summary.appendChild(trajectoryBadge(modelLabel || 'unknown', trajectoryStatusClass(turn.model_status)));
  summary.appendChild(el('span', '', trajectoryDuration(turn.model_duration_seconds)));
  summary.appendChild(el('span', '', tracked ? (turn.tool_calls || 0) + ' 次工具请求'
                                             : (turn.tools || []).length + ' 工具'));
  for (const view of turn.skills || []) {
    const state = {full:'完整', partial:'截断', absent:'缺失'}[view.state];
    const badge = trajectoryBadge(view.name + ' · ' + state + ' ' + view.chars + ' 字' +
      (view.compacted ? ' · 压缩后' : ''), view.state === 'full' ? '' : 'warn');
    badge.title = view.fragment_digest || '请求中未找到技能正文';
    summary.append(badge);
  }
  for (const t of turn.tools || []) {
    if (t.skill_outcome && t.skill_outcome !== 'completed') {
      const status = {rejected:'工具拒绝', failed:'工具失败', unknown:'结果未知',
                      pending:'等待结果', unconfirmed:'未确认调度'}[t.skill_outcome];
      summary.append(trajectoryBadge(status || t.skill_outcome, 'warn'));
    }
  }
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
    details.className = 'traj-model-output' + (label === '回复' ? ' traj-answer' : '');
    details.dataset.track = label + ':' + turn.turn_id;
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
  const expanded = new Set(Array.from(trajectoryRoot.querySelectorAll('details[open][data-track]'),
    item => item.dataset.track));
  const collapsed = new Set(Array.from(trajectoryRoot.querySelectorAll('.skill-objects:not([open])'),
    item => item.dataset.track));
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
    data.runs.length + ' 次运行 · ' + turns + ' 轮 · ' + tools + ' 条工具记录'));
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
    for (const card of run.skills || []) section.append(trajectorySkill(card));
    if (run.shared_scope) {
      const shared = el('article', 'traj-skill');
      shared.append(el('strong', '', '共享调用 · 同轮多张 Skill，按调用去重'));
      skillScope(shared, run.shared_scope, null);
      section.append(shared);
    }
    for (const turn of run.turns || []) section.appendChild(trajectoryTurn(turn));
    for (const item of section.querySelectorAll('details[data-track]')) {
      item.dataset.track = run.run_id + '/' + item.dataset.track;
      if (expanded.has(item.dataset.track)) item.open = true;
      if (collapsed.has(item.dataset.track)) item.open = false;
    }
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
