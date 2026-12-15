"""Worker-slot panel markup, styles, and polling behavior."""

WORKER_SLOTS_TAB = '<button data-pane="worker-slots" class="active">Worker</button>'

WORKER_SLOTS_PANE = """<div class="pane active" id="pane-worker-slots" aria-label="Worker 槽位">
  <div class="worker-slots-toolbar">
    <span id="worker-slots-source">等待状态来源</span>
    <span id="worker-slots-freshness" aria-live="polite">等待首次读取</span>
    <span id="worker-slots-leases">活跃租约：— / —</span>
  </div>
  <div class="worker-slots-list">
    <article class="worker-slot" data-worker-id="worker-1">
      <div class="worker-slot-head"><b>worker-1</b><span id="ws-1-state">加载中</span></div>
      <div class="worker-slot-main"><span>角色：<span id="ws-1-role">—</span></span><span>题号：<span id="ws-1-challenge">—</span></span></div>
      <details><summary>详情</summary><dl><dt>Intent</dt><dd id="ws-1-intent">—</dd><dt>Elapsed / Work</dt><dd><span id="ws-1-elapsed">—</span> / <span id="ws-1-work">—</span> 秒</dd><dt>Context tokens</dt><dd id="ws-1-context">—</dd><dt>Attempts / Tool calls</dt><dd><span id="ws-1-attempts">—</span> / <span id="ws-1-tool-calls">—</span></dd><dt>Alive / PID</dt><dd><span id="ws-1-alive">—</span> / <span id="ws-1-pid">—</span></dd></dl></details>
    </article>
    <article class="worker-slot" data-worker-id="worker-2">
      <div class="worker-slot-head"><b>worker-2</b><span id="ws-2-state">加载中</span></div>
      <div class="worker-slot-main"><span>角色：<span id="ws-2-role">—</span></span><span>题号：<span id="ws-2-challenge">—</span></span></div>
      <details><summary>详情</summary><dl><dt>Intent</dt><dd id="ws-2-intent">—</dd><dt>Elapsed / Work</dt><dd><span id="ws-2-elapsed">—</span> / <span id="ws-2-work">—</span> 秒</dd><dt>Context tokens</dt><dd id="ws-2-context">—</dd><dt>Attempts / Tool calls</dt><dd><span id="ws-2-attempts">—</span> / <span id="ws-2-tool-calls">—</span></dd><dt>Alive / PID</dt><dd><span id="ws-2-alive">—</span> / <span id="ws-2-pid">—</span></dd></dl></details>
    </article>
    <article class="worker-slot" data-worker-id="worker-3">
      <div class="worker-slot-head"><b>worker-3</b><span id="ws-3-state">加载中</span></div>
      <div class="worker-slot-main"><span>角色：<span id="ws-3-role">—</span></span><span>题号：<span id="ws-3-challenge">—</span></span></div>
      <details><summary>详情</summary><dl><dt>Intent</dt><dd id="ws-3-intent">—</dd><dt>Elapsed / Work</dt><dd><span id="ws-3-elapsed">—</span> / <span id="ws-3-work">—</span> 秒</dd><dt>Context tokens</dt><dd id="ws-3-context">—</dd><dt>Attempts / Tool calls</dt><dd><span id="ws-3-attempts">—</span> / <span id="ws-3-tool-calls">—</span></dd><dt>Alive / PID</dt><dd><span id="ws-3-alive">—</span> / <span id="ws-3-pid">—</span></dd></dl></details>
    </article>
    <article class="worker-slot" data-worker-id="worker-4">
      <div class="worker-slot-head"><b>worker-4</b><span id="ws-4-state">加载中</span></div>
      <div class="worker-slot-main"><span>角色：<span id="ws-4-role">—</span></span><span>题号：<span id="ws-4-challenge">—</span></span></div>
      <details><summary>详情</summary><dl><dt>Intent</dt><dd id="ws-4-intent">—</dd><dt>Elapsed / Work</dt><dd><span id="ws-4-elapsed">—</span> / <span id="ws-4-work">—</span> 秒</dd><dt>Context tokens</dt><dd id="ws-4-context">—</dd><dt>Attempts / Tool calls</dt><dd><span id="ws-4-attempts">—</span> / <span id="ws-4-tool-calls">—</span></dd><dt>Alive / PID</dt><dd><span id="ws-4-alive">—</span> / <span id="ws-4-pid">—</span></dd></dl></details>
    </article>
    <article class="worker-slot" data-worker-id="worker-5">
      <div class="worker-slot-head"><b>worker-5</b><span id="ws-5-state">加载中</span></div>
      <div class="worker-slot-main"><span>角色：<span id="ws-5-role">—</span></span><span>题号：<span id="ws-5-challenge">—</span></span></div>
      <details><summary>详情</summary><dl><dt>Intent</dt><dd id="ws-5-intent">—</dd><dt>Elapsed / Work</dt><dd><span id="ws-5-elapsed">—</span> / <span id="ws-5-work">—</span> 秒</dd><dt>Context tokens</dt><dd id="ws-5-context">—</dd><dt>Attempts / Tool calls</dt><dd><span id="ws-5-attempts">—</span> / <span id="ws-5-tool-calls">—</span></dd><dt>Alive / PID</dt><dd><span id="ws-5-alive">—</span> / <span id="ws-5-pid">—</span></dd></dl></details>
    </article>
  </div>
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
"""

WORKER_SLOTS_JS = r"""
(() => {
  const slotIds = ['worker-1', 'worker-2', 'worker-3', 'worker-4', 'worker-5'];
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
  let hasSnapshot = false;
  let polling = false;

  function renderSlot(slot, index) {
    const n = index + 1;
    setText(`ws-${n}-state`, labels[slot.state] || '未知');
    setText(`ws-${n}-role`, value(slot.role));
    setText(`ws-${n}-challenge`, value(slot.challenge_code));
    setText(`ws-${n}-intent`, value(slot.intent_id));
    setText(`ws-${n}-elapsed`, value(slot.elapsed_seconds));
    setText(`ws-${n}-work`, value(slot.work_seconds));
    setText(`ws-${n}-context`, value(slot.context_tokens));
    setText(`ws-${n}-attempts`, value(slot.summary && slot.summary.attempts));
    setText(`ws-${n}-tool-calls`, value(slot.summary && slot.summary.tool_calls));
    setText(`ws-${n}-alive`, slot.alive === null || slot.alive === undefined
      ? '—' : (slot.alive ? '是' : '否'));
    setText(`ws-${n}-pid`, value(slot.pid));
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
      if (!response.ok) throw new Error('status request failed');
      const data = await response.json();
      if (!data || !Array.isArray(data.workers) || data.workers.length !== slotIds.length) {
        throw new Error('invalid status response');
      }
      hasSnapshot = true;
      const synthetic = data.source === 'worker_smoke';
      const router = data.source === 'local_chat_router.read_status';
      setText('worker-slots-source', synthetic
        ? '来源：本机合成夹具（离线，只读）'
        : (router ? '来源：本机 Router 快照（只读）' : '来源：未知快照'));
      setText('worker-slots-freshness', synthetic ? syntheticStatus(data) : freshness(data));
      setText('worker-slots-leases', synthetic
        ? '合成夹具：不适用 Router 租约 / Tick'
        : `活跃租约：${value(data.active_leases)} / ${value(data.lease_limit)} · Tick ${value(data.tick)}`);
      data.workers.forEach((slot, index) => renderSlot(slot || {}, index));
    } catch (_) {
      setText('worker-slots-freshness', '请求断开');
      setText('worker-slots-leases', '活跃租约：— / —');
      if (!hasSnapshot) {
        slotIds.forEach((_, index) => {
          setText(`ws-${index + 1}-state`, '无快照');
        });
      }
    } finally {
      polling = false;
      window.setTimeout(poll, 2000);
    }
  }

  slotIds.forEach((_, index) => setText(`ws-${index + 1}-state`, '加载中'));
  poll();
})();
"""


__all__ = [
    "WORKER_SLOTS_CSS",
    "WORKER_SLOTS_JS",
    "WORKER_SLOTS_PANE",
    "WORKER_SLOTS_TAB",
]
