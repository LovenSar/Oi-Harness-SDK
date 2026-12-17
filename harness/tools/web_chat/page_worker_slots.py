"""Router worker-slot panel markup, styles, and polling behavior.

这里显示的是 CTF Router 的槽位池，和模型派生的 worker 进程是两回事：
前者按 `worker-N` 命名，后者由 `subagent` 派生。因此页签叫「Router 槽位」，
避免和「worker」页签混淆。接口不可用时整个页签隐藏，不留空面板。
"""

WORKER_SLOTS_TAB = '<button data-pane="worker-slots">Router 槽位</button>'

WORKER_SLOTS_PANE = """<div class="pane" id="pane-worker-slots" aria-label="Router 槽位">
  <div class="worker-slots-toolbar">
    <span id="worker-slots-source">等待状态来源</span>
    <span id="worker-slots-freshness" aria-live="polite">等待首次读取</span>
    <span id="worker-slots-leases">活跃租约：— / —</span>
    <span id="worker-slots-count">Worker 总数：—</span>
  </div>
  <div class="worker-slots-list" id="worker-slots-list" aria-live="polite"></div>
</div>"""

WORKER_SLOTS_CSS = """
.worker-slots-toolbar{display:flex;flex-wrap:wrap;gap:6px 12px;align-items:center;padding:10px 12px;border-bottom:1px solid var(--line);color:var(--muted);font-size:12px}
.worker-slots-list{height:calc(100% - 44px);overflow:auto;padding:10px;display:grid;grid-template-columns:1fr;gap:8px;align-content:start}
.worker-slot{padding:10px 12px;border:1px solid var(--line);border-radius:10px;background:var(--panel);color:var(--text);font-size:13px}
.worker-slot-head,.worker-slot-main{display:flex;justify-content:space-between;gap:8px;align-items:center}
.worker-slot-head span{color:var(--muted)}
.worker-slot-main{justify-content:flex-start;flex-wrap:wrap;margin-top:7px;color:var(--muted)}
.worker-slot details{margin-top:8px;color:var(--muted)}
.worker-slot summary{cursor:pointer;user-select:none}
.worker-slot dl{display:grid;grid-template-columns:minmax(120px,auto) 1fr;gap:4px 10px;margin:8px 0 0;font-size:12px}
.worker-slot dt{color:var(--muted)}.worker-slot dd{margin:0;color:var(--text);overflow-wrap:anywhere}
.worker-slots-empty{color:var(--muted);font-size:12px;padding:12px 4px;line-height:1.7}
"""

WORKER_SLOTS_JS = r"""
(() => {
  const MAX_WORKERS = 64;
  const isWorkerId = (value) => {
    if (typeof value !== 'string' || !value.startsWith('worker-')) return false;
    const suffix = value.slice('worker-'.length);
    const number = Number(suffix);
    return Number.isInteger(number) && number >= 1 && number <= MAX_WORKERS
      && String(number) === suffix;
  };
  const labels = {
    running: '运行中', preparing: '准备中', starting: '启动中', scouting: '侦察中', leased: '已租用',
    idle: '空闲', waiting: '等待中', paused: '已暂停', completed: '已完成',
    failed: '失败', cancelled: '已取消', timed_out: '已超时', not_started: '未启动',
    stopped: '已停止', error: '错误', unknown: '未知',
    reserve: '预留中', exited: '已退出', local: '本地运行',
    missing: '无槽位观测', no_snapshot: '无快照', unavailable: '不可用'
  };
  const reasons = {
    router_status_missing: '暂无 Router 快照', watchdog_starting: 'Router 状态初始化中',
    watchdog_recovering: 'Router 正在恢复', router_status_stale: '快照已陈旧',
    router_stopped: 'Router 已停止', router_halted: 'Router 已停止',
    status_read_failed: '状态读取失败', status_unavailable: '状态不可用',
    invalid_snapshot: '快照格式无效'
  };
  const value = (item) => item === null || item === undefined ? '—' : String(item);
  const setText = (id, text) => {
    const node = document.getElementById(id);
    if (node) node.textContent = text;
  };
  const list = document.getElementById('worker-slots-list');
  let hasSnapshot = false;
  let polling = false;
  let disabled = false;

  function makeNode(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function appendPair(parent, label, text) {
    const row = makeNode('div');
    row.appendChild(makeNode('dt', '', label));
    row.appendChild(makeNode('dd', '', text));
    parent.appendChild(row);
  }

  function renderSlot(slot) {
    const id = slot.worker_id;
    const article = makeNode('article', 'worker-slot');
    article.dataset.workerId = id;
    const head = makeNode('div', 'worker-slot-head');
    head.appendChild(makeNode('b', '', id));
    head.appendChild(makeNode('span', '', labels[slot.state] || '未知'));
    article.appendChild(head);

    const main = makeNode('div', 'worker-slot-main');
    main.appendChild(makeNode('span', '', `角色：${value(slot.role)}`));
    main.appendChild(makeNode('span', '', `题号：${value(slot.challenge_code)}`));
    article.appendChild(main);

    const details = makeNode('details');
    details.appendChild(makeNode('summary', '', '详情'));
    const rows = makeNode('dl');
    appendPair(rows, 'Intent', value(slot.intent_id));
    appendPair(rows, 'Elapsed / Work', `${value(slot.elapsed_seconds)} / ${value(slot.work_seconds)} 秒`);
    appendPair(rows, 'Context tokens', value(slot.context_tokens));
    appendPair(rows, 'Attempts / Tool calls', `${value(slot.summary && slot.summary.attempts)} / ${value(slot.summary && slot.summary.tool_calls)}`);
    appendPair(rows, 'Alive / PID', `${slot.alive === null || slot.alive === undefined ? '—' : (slot.alive ? '是' : '否')} / ${value(slot.pid)}`);
    details.appendChild(rows);
    article.appendChild(details);
    return article;
  }

  function safeWorkers(data) {
    if (!Array.isArray(data.workers) || data.workers.length > MAX_WORKERS) return null;
    const seen = new Set();
    return data.workers.filter((slot) => {
      if (!slot || typeof slot !== 'object' || typeof slot.worker_id !== 'string'
          || !isWorkerId(slot.worker_id) || seen.has(slot.worker_id)) return false;
      seen.add(slot.worker_id);
      return true;
    });
  }

  function renderWorkers(workers, total) {
    if (!list) return;
    list.textContent = '';
    workers.forEach((slot) => list.appendChild(renderSlot(slot)));
    setText('worker-slots-count', `Worker 总数：${total}`);
  }

  function renderUnavailable() {
    if (!list) return;
    list.textContent = '';
    list.appendChild(makeNode('p', 'worker-slots-empty',
      '本机没有可读的 Router 快照。槽位列表不可用，这里不显示占位条目。'));
    setText('worker-slots-count', 'Worker 总数：—');
  }

  function hidePanel() {
    const tab = document.querySelector('.tabs button[data-pane="worker-slots"]');
    const pane = document.getElementById('pane-worker-slots');
    if (tab) tab.hidden = true;
    if (pane) pane.hidden = true;
  }

  function freshness(data) {
    const age = Number.isFinite(data.age_seconds) && data.age_seconds >= 0
      ? `${data.age_seconds.toFixed(1)} 秒前` : '年龄未知';
    if (data.status === 'running') return `新鲜度：${age}`;
    const reason = reasons[data.reason] || '状态不可用';
    return `${reason} · ${age}`;
  }

  function syntheticStatus(data) {
    return `合成夹具状态：${labels[data.status] || '未知'}`;
  }

  async function poll() {
    if (polling) return;
    polling = true;
    try {
      const response = await fetch('/api/router/status', {method: 'GET', cache: 'no-store'});
      if (response.status === 404) {
        disabled = true;
        hidePanel();
        return;
      }
      if (!response.ok) throw new Error('status request failed');
      const data = await response.json();
      const workers = data && safeWorkers(data);
      if (!data || !workers) {
        throw new Error('invalid status response');
      }
      hasSnapshot = true;
      const declaredWorkers = Number.isInteger(data.max_workers)
        && data.max_workers >= 1 && data.max_workers <= MAX_WORKERS
        ? data.max_workers : workers.length;
      const activeLeases = Number.isInteger(data.active_leases)
        && data.active_leases >= 0 && data.active_leases <= 3 ? data.active_leases : null;
      const leaseLimit = Number.isInteger(data.lease_limit)
        && data.lease_limit >= 1 && data.lease_limit <= 3 ? data.lease_limit : null;
      renderWorkers(workers, Math.max(declaredWorkers, workers.length));
      const synthetic = data.source === 'worker_smoke';
      const router = data.source === 'local_chat_router.read_status';
      setText('worker-slots-source', synthetic
        ? '来源：本机合成夹具（离线，只读）'
        : (router ? '来源：本机 Router 快照（只读）' : '来源：未知快照'));
      setText('worker-slots-freshness', synthetic ? syntheticStatus(data) : freshness(data));
      setText('worker-slots-leases', synthetic
        ? '合成夹具：不适用 Router 租约 / Tick'
        : `活跃租约：${value(activeLeases)} / ${value(leaseLimit)} · Tick ${value(data.tick)}`);
    } catch (_) {
      setText('worker-slots-freshness', '请求断开');
      setText('worker-slots-leases', '活跃租约：— / —');
      if (!hasSnapshot) {
        renderUnavailable();
      }
    } finally {
      polling = false;
      if (!disabled) window.setTimeout(poll, 2000);
    }
  }

  setText('worker-slots-count', 'Worker 总数：—');
  poll();
})();
"""


__all__ = [
    "WORKER_SLOTS_CSS",
    "WORKER_SLOTS_JS",
    "WORKER_SLOTS_PANE",
    "WORKER_SLOTS_TAB",
]
