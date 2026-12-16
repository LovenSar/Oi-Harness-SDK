'use strict';
(() => {
  const $ = id => document.getElementById(id);
  const file = location.protocol === 'file:';
  const icon = id => `<svg class="icon" aria-hidden="true"><use href="#${id}"/></svg>`;
  const escape = text => String(text).replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  })[c]);
  const number = value => Number.isFinite(value) ? value.toLocaleString('en-US') : '—';
  const duration = s => Number.isFinite(s) ? (s < 1 ? Math.round(s * 1000) + ' ms' : s.toFixed(2) + ' s') : '—';
  const clock = s => Number.isFinite(s) && s < 8.64e12
    ? new Date(s * 1000).toTimeString().slice(0, 8) : '—';
  const rate = turn => turn.seconds > 0 && Number.isFinite(turn.output) ? turn.output / turn.seconds : null;
  const states = {
    idle: '空闲', running: '运行中', started: '运行中', pending: '等待中', queued: '排队中',
    waiting_approval: '待审批', cancelling: '停止中', interrupted: '已中断', rejected: '已拒绝',
    cancelled: '已取消', stopped: '已停止', done: '已完成', completed: '已完成', answered: '已完成',
    ok: '成功', success: '成功', executed: '已执行', prepared: '准备中', failed: '失败', error: '错误',
    blocked: '已阻塞', killed: '已终止', timeout: '超时', timed_out: '超时', exception: '异常'
  };
  const status = s => states[s] || '未知';
  function tone(s) {
    if (['running', 'started'].includes(s)) return 'live';
    if (['failed', 'error', 'exception', 'timeout', 'timed_out', 'killed', 'blocked'].includes(s)) return 'bad';
    if (['success', 'answered', 'done', 'completed', 'ok', 'executed'].includes(s)) return 'done';
    if (['queued', 'pending', 'prepared', 'waiting_approval'].includes(s)) return 'wait';
    return 'dim';
  }

  // A fixed, offline document editing example. No browser or service connection.
  function example(id) {
    const tasks = [
      ['路由文档校对请求', 'route_document', '已识别中文技术手册，按目录拆分正文和附录，将校对请求交给 Commander。'],
      ['协调章节校对进度', 'assign_section', '已将正文分为七组。章节校对和术语检查可并行，等结果齐备后再整理校对清单。'],
      ['检查章节编号', 'read_outline', '目录与正文的章节顺序一致，已标记两个缺少编号的小节。'],
      ['整理中英文术语', 'match_terms', '已整理正文中的缩写，按术语表核对首次出现时的中文释义。'],
      ['校对文档中的交叉引用', 'check_references', '第 3 章的 12 处引用已核对，发现 2 处标题发生变更。已将它们标记为待复核，保留原文。'],
      ['检查图表标题', 'read_captions', '已收集图表标题，按编号排序后核对正文中的引用。'],
      ['核对附录页码', 'index_pages', '正文的附录索引已整理，等待最终排版后复核页码。'],
      ['复查段落格式', 'compare_styles', '已比对段落样式，代码块和引用段落单独记录。'],
      ['整理文档索引', 'build_index', '已将术语与小节标题合并，生成按首字母排列的文档索引。']
    ];
    const nodes = tasks.map(([task], i) => ({
      id: i < 2 ? ['router', 'commander'][i] : 'worker-' + (i - 1),
      name: i < 2 ? ['Router', 'Commander'][i] : 'Worker 0' + (i - 1),
      parent: i < 2 ? ['', 'router'][i] : 'commander',
      role: i < 2 ? ['root', 'commander'][i] : 'child',
      status: ['running', 'running', 'completed', 'running', 'running', 'running', 'pending', 'completed', 'running'][i],
      task
    }));
    const index = Math.max(0, nodes.findIndex(node => node.id === (id || 'worker-3')));
    const selected = nodes[index].id;
    const [task, tool, note] = tasks[index];
    const total = 20 + index;
    const end = new Date(2026, 8, 1, 14, 38, 52).getTime() / 1000;
    const turns = Array.from({ length: total }, (_, i) => {
      const offset = total - i - 1;
      const seed = (i + 4) * (index + 11);
      const output = 200 + (seed * 47) % 643;
      const speed = 53 + index * 4 + 12 * Math.cos(i * 1.4) + 8 * Math.sin(seed * 5) + i * 0.86;
      const at = end - offset * 21 - index;
      const seconds = output / speed;
      const action = [tool, 'read_document', 'list_sections'][offset % 3];
      return {
        id: String(i), at, output, seconds, status: 'completed', ttft: 0.28 + (seed * 7 % 43) / 100,
        input: 980 + seed * 43 % 1312, cached: 400 + seed % 217, attempts: 1,
        note: offset === 0 ? note : [
          '完成本轮校对，已将结果与上一轮记录对照，保留需要人工确认的条目。',
          `已读取第 ${i + 1} 节正文和相关目录项，接下来将${task}。`,
          '已确认本节的起止位置，后续检查将沿用文档中的原始编号。'
        ][offset % 3],
        tools: offset === 0 ? [] : [{name: action, at: at + seconds, status: 'ok', seconds: (seed * 13 % 70 + 8) / 100}]
      };
    });
    return {state: 'ok', nodes, selected, turns, total};
  }

  // Decorative elevation lines in the header, intentionally separate from the measured chart.
  function terrain() {
    const y = (x, j) => {
      const ridge = (a, b) => Math.exp(-(((x - a) / b) ** 2));
      return 97 + j * 1.55 + 10 * Math.sin(x / 41 + j * .13)
        - (85 - j * 1.1) * ridge(379 + j * 4.9, 76)
        - (51 + j * .25) * ridge(602 + j * 2.6, 73)
        - 20 * ridge(125 + j * 3, 61) + 6 * Math.sin(x / 19 + j * .21);
    };
    const lines = [];
    for (let j = 0; j < 42; j++) {
      const pts = [];
      for (let x = 0; x <= 760; x += 4) pts.push(x + ',' + y(x, j).toFixed(1));
      lines.push(`<polyline points="${pts.join(' ')}" opacity="${.86 - j * .016}"/>`);
    }
    for (let x = 0; x < 760; x += 12) {
      const pts = Array.from({length: 42}, (_, j) => [x + j * .9, y(x + j * .9, j).toFixed(1)]);
      lines.push(`<polyline points="${pts.join(' ')}" opacity=".16"/>`);
    }
    $('terrain').insertAdjacentHTML('beforeend', `<g fill="none" stroke="url(#wire)" stroke-width=".95">${lines.join('')}</g>`);
    for (const [x, j, color] of [[241, 9, '#47fce8'], [408, 4, '#75fefa'], [568, 17, '#bda7ff'], [640, 4, '#efaeff']]) {
      const h = y(x, j);
      $('terrain').insertAdjacentHTML('beforeend', `<g fill="${color}"><path d="M${x} ${h}V0" stroke="${color}" stroke-dasharray="2 4" opacity=".5"/><circle cx="${x}" cy="${h}" r="3"/><circle cx="${x}" cy="${h}" r="7" opacity=".13"/></g>`);
    }
  }

  const views = new Map();
  const hiddenBranches = new Set();
  let data, view, source, serial = 0, timer, controller;
  const initialControls = document.querySelectorAll('#search, #filter button, #chart-mode button, #fold-all');
  initialControls.forEach(control => { control.disabled = true; });
  function showTree() {
    const query = $('search').value.toLowerCase().trim();
    const children = parent => data.nodes.filter(node => node.parent === parent);
    function entry(node) {
      const kids = children(node.id);
      const subtree = kids.map(entry).join('');
      if (query && !subtree && !node.name.toLowerCase().includes(query)) return '';
      const folded = !query && hiddenBranches.has(node.id);
      const toggle = kids.length ? `<button data-branch="${node.id}" aria-label="${folded ? '展开' : '折叠'} ${escape(node.name)}" aria-expanded="${!folded}">${icon('chevron')}</button>` : '';
      const symbol = {root:'tree', commander:'layers', child:'cpu'}[node.role];
      const current = data.selected === node.id;
      return `<li><div class="node ${node.role} ${current ? 'active' : ''}">${toggle}
        <a href="#${source}/${node.id}" ${current ? 'aria-current="page"' : ''}>
          ${icon(symbol)}<span>${escape(node.name)}</span>
          <i class="dot ${tone(node.status)}" title="${status(node.status)}" aria-label="${status(node.status)}"></i>
        </a></div>${subtree && !folded ? '<ul>' + subtree + '</ul>' : ''}</li>`;
    }
    const tree = children('').map(entry).join('');
    $('nodes').innerHTML = tree ? '<ul>' + tree + '</ul>' : '<p class="hint">' + (query ? '没有匹配的进程' : '暂无可用进程') + '</p>';
    $('count').textContent = data.nodes.length;
    const groups = new Map();
    for (const node of data.nodes) groups.set(node.status, (groups.get(node.status) || 0) + 1);
    $('legend').innerHTML = Array.from(groups, ([s, n]) => `<span><i class="dot ${tone(s)}"></i>${status(s)} ${n}</span>`).join('');
  }
  function identity(node) {
    const ancestors = [];
    for (let p = node; p; p = data.nodes.find(item => item.id === p.parent)) ancestors.unshift(p);
    $('path').innerHTML = ancestors.map(item => `<a href="#${source}/${item.id}">${escape(item.name)}</a>`).join(icon('chevron'));
    $('name').textContent = node?.name || '进程观察';
    $('state').hidden = !node;
    if (node) {
      $('state').className = tone(node.status);
      $('state').innerHTML = `<i class="dot"></i>${status(node.status)}`;
    }
    $('description').textContent = node?.task || (node ? (node.parent ? '子会话' : '当前对话') + '  /  ' +
      (data.total ? `共 ${number(data.total)} 轮，展示最近 ${data.turns.length} 轮` : '等待首轮活动') : '本机会话暂不可用');
    document.title = $('name').textContent + ' · Oi Kernel';
  }

  function sum(values) {
    const valid = values.filter(Number.isFinite);
    return valid.length ? valid.reduce((a, b) => a + b, 0) : null;
  }
  function metrics(turns) {
    const samples = turns.filter(t => Number.isFinite(rate(t)));
    const speed = sum(samples.map(t => t.output)) / sum(samples.map(t => t.seconds));
    const delays = turns.map(t => t.ttft).filter(Number.isFinite).sort((a, b) => a - b);
    const mid = Math.floor(delays.length / 2);
    const median = (delays[mid] + delays[Math.floor((delays.length - 1) / 2)]) / 2;
    const input = sum(turns.map(t => t.input));
    const output = sum(turns.map(t => t.output));
    $('speed').textContent = Number.isFinite(speed) ? speed.toFixed(1) : '—';
    $('latency').textContent = number(Math.round(median * 1000));
    $('total-out').textContent = $('output').textContent = number(output);
    $('tools').textContent = number(sum(turns.map(t => t.tools.length)));
    $('input').textContent = number(input);
    $('cache').textContent = number(sum(turns.map(t => t.cached)));
    $('retries').textContent = number(sum(turns.map(t => t.attempts == null ? null : Math.max(t.attempts - 1, 0))));
    $('turn-count').textContent = `${turns.length} 轮`;
    const ratio = input != null && output != null && input + output ? (input / (input + output)) * 100 : null;
    $('bar').style.background = ratio === null ? '' : `linear-gradient(90deg, var(--violet) ${ratio}%, var(--mint) ${ratio}%)`;
  }

  function select(group, value) {
    for (const button of $(group).querySelectorAll('button')) button.setAttribute('aria-pressed', button.dataset.kind === value);
  }
  function chart() {
    const delay = view.chart === 'ttft';
    select('chart-mode', view.chart);
    const unit = delay ? 'ms' : 'tok/s';
    const points = data.turns.map((turn, i) => ({
      n: data.total - data.turns.length + i + 1,
      y: delay ? (Number.isFinite(turn.ttft) ? turn.ttft * 1000 : null) : rate(turn)
    }));
    const values = points.filter(p => Number.isFinite(p.y));
    $('unit').textContent = unit;
    $('range').textContent = values.length ? `最近 ${points.length} 轮 · ${values.length} 个采样` : '暂无采样';
    if (!values.length) {
      $('plot').innerHTML = '<p class="hint">暂无' + (delay ? '首字延迟' : '输出速度') + '记录</p>';
      return;
    }
    const step = Math.max(1, Math.ceil(Math.max(...values.map(p => p.y)) / 12) * 3);
    const color = delay ? 'var(--violet)' : 'var(--mint)';
    const lines = [0, 1, 2, 3, 4].map(i => `<text x="0" y="${117 - i*26}">${i*step}</text><path d="M38 ${113-i*26}h270" class="grid"/>`);
    for (const [i, p] of points.entries()) {
      p.x = points.length === 1 ? 173 : 38 + 270 * i / (points.length - 1);
      p.top = 113 - 26 * p.y / step;
    }
    let plot = '';
    for (let start = 0; start < values.length;) {
      let stop = start + 1;
      while (stop < values.length && values[stop].n === values[stop-1].n + 1) stop++;
      const group = values.slice(start, stop);
      const pts = group.map(p => p.x + ',' + p.top).join(' ');
      const last = group[group.length - 1];
      plot += `<polygon points="${group[0].x},113 ${pts} ${last.x},113" fill="url(#area)"/>
        <polyline points="${pts}" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/>
        <circle cx="${last.x}" cy="${last.top}" r="3" fill="currentColor"/>`;
      start = stop;
    }
    $('plot').innerHTML = `<svg viewBox="0 0 316 120" preserveAspectRatio="none" style="color:${color}" role="img" aria-label="每轮${delay ? '首字延迟' : '输出速度'}">
      <defs><linearGradient id="area" x2="0" y2="1"><stop stop-color="currentColor" stop-opacity=".35"/><stop offset="1" stop-color="currentColor" stop-opacity=".015"/></linearGradient></defs>
      ${lines.join('')}${plot}<g id="cursor" visibility="hidden"><path d="M0 0V113" stroke="currentColor" stroke-dasharray="3 3"/><circle r="4" fill="currentColor"/></g>
      </svg><output hidden></output>`;
    const svg = $('plot').querySelector('svg');
    const tooltip = $('plot').querySelector('output');
    svg.onpointermove = e => {
      const x = (e.clientX - svg.getBoundingClientRect().left) * 316 / svg.clientWidth;
      const p = values.reduce((a, b) => Math.abs(a.x - x) < Math.abs(b.x - x) ? a : b);
      $('cursor').setAttribute('transform', `translate(${p.x} 0)`);
      $('cursor').lastElementChild.setAttribute('cy', p.top);
      $('cursor').setAttribute('visibility', 'visible');
      tooltip.hidden = false;
      tooltip.textContent = `第 ${p.n} 轮  ·  ${p.y.toFixed(delay ? 0 : 1)} ${unit}`;
    };
    svg.onpointerleave = () => {
      $('cursor').setAttribute('visibility', 'hidden');
      tooltip.hidden = true;
    };
  }

  function activity() {
    const rows = [];
    for (const [i, turn] of data.turns.entries()) {
      const n = data.total - data.turns.length + i + 1;
      const label = `第 ${n} 轮`;
      const note = turn.note || `模型请求${status(turn.status)}，记录了 ${turn.tools.length} 次工具调用。`;
      rows.push({
        key: turn.id, type: 'summary', name: '思考摘要', label, at: turn.at, seconds: turn.seconds,
        body: `<p>${escape(note)}</p><span>输入 ${number(turn.input)} · 输出 ${number(turn.output)} tokens</span><span>TTFT ${duration(turn.ttft)}</span>`
      });
      for (const [j, tool] of turn.tools.entries()) {
        rows.push({
          key: turn.id + '-' + j, type: 'tool', name: tool.name, at: tool.at, seconds: tool.seconds,
          label: status(tool.status), color: tone(tool.status),
          body: `<p>${label} · 第 ${j + 1} 次工具调用</p><span>开始 ${clock(tool.at)}</span><span>耗时 ${duration(tool.seconds)}</span>`
        });
      }
    }
    return rows.reverse().filter(row => view.filter === 'all' || row.type === view.filter);
  }
  function foldLabel() {
    const open = Boolean($('events').querySelector('details[open]'));
    const button = $('fold-all');
    button.disabled = !$('events').querySelector('details');
    button.title = open ? '全部折叠' : '全部展开';
    button.setAttribute('aria-label', button.title);
    button.classList.toggle('expand', !open);
  }
  function timeline() {
    select('filter', view.filter);
    const rows = activity();
    if (view.expanded === null && rows.length) {
      view.expanded = new Set(rows.filter(r => r.type === 'summary').slice(0, 1).map(r => r.key));
    }
    const events = $('events');
    if (rows.length) {
      events.innerHTML = rows.map(row => `<details class="${row.type}" data-id="${row.key}" ${view.expanded.has(row.key) ? 'open' : ''}>
        <summary><time>${clock(row.at)}</time><span class="event-mark">${icon(row.type === 'summary' ? 'spark' : 'command')}</span>
          <b>${escape(row.name)}</b><small class="${row.color || ''}">${row.label}</small>
          <span class="duration">${duration(row.seconds)}</span>${icon('chevron')}</summary>
        <div class="body">${row.body}</div></details>`).join('');
    } else if (data.turns.length) {
      events.innerHTML = '<p class="hint">没有匹配的活动</p>';
    } else {
      const message = {
        ok: '等待第一轮对话', disabled: '当前会话未启用记录', unavailable: '暂时无法读取本机会话',
        changed: '会话已切换，正在同步'
      }[data.state] || '暂无活动';
      events.innerHTML = `<div class="empty">${icon('pulse')}<h3>${message}</h3><p>在对话中发送消息，或查看文档校对示例。</p>
        <div><a href="/">打开对话</a><a href="#demo">查看示例</a></div></div>`;
    }
    events.scrollTop = view.scroll;
    foldLabel();
  }
  function remember() {
    if (!view || !view.expanded) return;
    view.scroll = $('events').scrollTop;
    for (const d of $('events').querySelectorAll('details')) {
      if (d.open) view.expanded.add(d.dataset.id);
      else view.expanded.delete(d.dataset.id);
    }
  }

  function drawer(open) {
    $('sidebar').classList.toggle('visible', open);
    $('menu').setAttribute('aria-expanded', open);
    $('shade').hidden = !open;
    if (open) $('search').focus();
  }
  function render(payload, mode) {
    remember();
    if (!data) initialControls.forEach(control => { control.disabled = false; });
    if (source !== mode) $('search').value = '';
    source = mode;
    data = {turns: [], total: 0, ...payload};
    const key = source + '/' + data.selected;
    if (!views.has(key)) views.set(key, {chart: 'rate', filter: 'all', expanded: null, scroll: 0});
    view = views.get(key);
    for (const id of [source, source === 'demo' ? 'local' : 'demo']) {
      $(id).setAttribute('aria-current', id === mode ? 'page' : 'false');
    }
    $('refresh').hidden = mode === 'demo';
    showTree();
    identity(data.nodes.find(n => n.id === data.selected));
    metrics(data.turns);
    timeline();
    chart();
  }
  async function load() {
    clearTimeout(timer);
    const version = ++serial;
    controller?.abort();
    const [page, id] = location.hash.slice(1).split('/');
    if (file || page === 'demo') {
      render(example(id), 'demo');
      $('source').textContent = '静态示例 · 文档校对';
      return;
    }
    const request = controller = new AbortController();
    const timeout = setTimeout(() => request.abort(), 15000);
    $('refresh').classList.add('busy');
    let payload;
    try {
      const res = await fetch('/api/process-view?node=' + encodeURIComponent(id || ''), {signal: request.signal});
      payload = res.ok ? await res.json() : {state: 'unavailable', nodes: []};
    } catch {
      payload = {state: 'unavailable', nodes: []};
    } finally {
      clearTimeout(timeout);
      if (version === serial || source === 'demo') $('refresh').classList.remove('busy');
    }
    if (version !== serial) return;
    const changed = source !== 'local' || JSON.stringify({turns: [], total: 0, ...payload}) !== JSON.stringify(data);
    if (changed) render(payload, 'local');
    $('source').textContent = payload.state === 'ok' ? '本机只读 · 更新于 ' + clock(Date.now() / 1000) : '本机只读 · 等待数据';
    if (!document.hidden) timer = setTimeout(load, 6000);
  }

  $('events').addEventListener('toggle', foldLabel, true);
  $('fold-all').onclick = () => {
    const open = !$('events').querySelector('details[open]');
    for (const d of $('events').querySelectorAll('details')) d.open = open;
    foldLabel();
  };
  $('filter').onclick = e => {
    if (!e.target.dataset.kind) return;
    remember();
    view.filter = e.target.dataset.kind;
    view.scroll = 0;
    timeline();
  };
  $('chart-mode').onclick = e => {
    if (e.target.dataset.kind) {
      view.chart = e.target.dataset.kind;
      chart();
    }
  };
  $('nodes').onclick = e => {
    const button = e.target.closest('button');
    if (button) {
      const id = button.dataset.branch;
      if (!hiddenBranches.delete(id)) hiddenBranches.add(id);
      showTree();
    } else if (e.target.closest('a')) drawer(false);
  };
  $('search').oninput = showTree;
  $('menu').onclick = () => drawer(true);
  $('shade').onclick = $('dismiss').onclick = () => drawer(false);
  $('help').onclick = () => $('guide').showModal();
  $('refresh').onclick = load;
  matchMedia('(max-width: 1100px)').addEventListener('change', () => drawer(false));
  window.addEventListener('keydown', event => {
    if ($('guide').open || event.ctrlKey || event.altKey || event.metaKey) return;
    if (event.key === 'Escape') drawer(false);
    if (event.key === '/' && event.target !== $('search')) {
      event.preventDefault();
      if ($('menu').offsetWidth) drawer(true);
      $('search').focus();
    }
  });
  window.addEventListener('hashchange', load);
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) clearTimeout(timer);
    else if (!file && source === 'local') load();
  });
  $('local').hidden = $('to-chat').hidden = file;
  terrain();
  load();
})();
