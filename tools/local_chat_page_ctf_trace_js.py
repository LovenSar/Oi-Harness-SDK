"""CTF Mode trace stream: router decisions and worker runtime journals."""

CTF_TRACE_JS = r"""
let ctfTraceState = {
  source: "router",
  workerId: "",
  mode: "rows",
  events: [],
  rows: [],
  cursor: 0,
  follow: true,
  selected: "",
  loading: false,
  available: true,
  reason: "",
  hasOlder: false,
  workersSignature: "",
  queued: false,
};

const CTF_TRACE_KIND_LABELS = {
  decision: "决策", worker: "Worker", report: "报告", handoff: "换人",
  assign: "分配", flag: "FLAG", platform: "平台", files: "附件",
  metric: "指标", audit: "复盘", context: "上下文", error: "错误",
  event: "事件", message: "助手", tool: "工具", subtool: "子调用",
  compacted: "压缩", system: "系统", user: "用户",
  commander_input: "输入", commander_thought: "思考",
  commander_decision: "决策", commander_directive: "投递",
};

const CTF_TRACE_LANES = {
  router: ["决策", "FLAG", "平台"],
  commander: ["输入", "思考", "决策"],
  dispatch: ["分配", "执行", "结果"],
  worker: ["上下文", "模型", "工具"],
};

const CTF_DISPATCH_KINDS = new Set([
  "challenge_assigned", "worker_started", "worker_report",
  "worker_stopped", "worker_restart_limit", "handoff",
  "challenge_reassigned", "task_resumed", "task_finished",
  "flag_candidate", "flag_correct", "router_decision",
  "router_directive", "router_directive_failed",
  "router_worker_message", "router_worker_message_failed",
]);

const CTF_COMMANDER_KINDS = new Set([
  "commander_requested", "router_commander", "router_commander_merge",
  "router_commander_failed", "router_worker_message",
  "router_worker_message_failed", "router_directive",
  "router_directive_failed",
]);

const CTF_TRACE_REASON_LABELS = {
  work_dir_missing: "这个 Worker 还没有可读的运行日志",
  worker_not_found: "找不到这个 Worker",
  unavailable: "轨迹不可用",
};

function ctfTraceText(value, fallback = "—") {
  if (value === null || value === undefined || value === "") return fallback;
  return String(value);
}

function ctfTraceTime(epoch) {
  const value = Number(epoch);
  if (!Number.isFinite(value) || value <= 0) return "—";
  return new Date(value * 1000).toISOString().slice(11, 23);
}

function ctfTraceDuration(seconds) {
  const value = Number(seconds);
  if (seconds === null || seconds === undefined || !Number.isFinite(value)) return "—";
  const milliseconds = Math.max(0, value * 1000);
  if (milliseconds < 60000) return Math.round(milliseconds) + " ms";
  return Math.floor(milliseconds / 60000) + "m "
    + String(Math.round((milliseconds % 60000) / 1000)).padStart(2, "0") + "s";
}

function ctfTraceReasonLabel(reason) {
  const key = String(reason || "");
  return CTF_TRACE_REASON_LABELS[key] || key;
}

function ctfTraceKindLabel(kind) {
  const key = String(kind || "");
  return CTF_TRACE_KIND_LABELS[key] || key || "—";
}

function ctfTraceKey(item, raw) {
  return raw ? "event:" + item.seq : String(item.rowId || item.index);
}

function ctfTraceIsCommanderEvent(event) {
  const type = String(event?.type || "");
  if (type === "router_decision") {
    return String(event?.data?.source || "") === "model";
  }
  return CTF_COMMANDER_KINDS.has(type);
}

const CTF_DISPATCH_ACTIONS = new Set([
  "assign", "handoff", "park", "close", "extend",
]);

function ctfTraceIsDispatchEvent(event) {
  const type = String(event?.type || "");
  if (type === "router_decision") {
    return CTF_DISPATCH_ACTIONS.has(String(event?.data?.action || ""));
  }
  return CTF_DISPATCH_KINDS.has(type);
}

function ctfTraceVisibleEvents() {
  if (ctfTraceState.source === "commander") {
    return ctfTraceState.events.filter(ctfTraceIsCommanderEvent);
  }
  if (ctfTraceState.source === "dispatch") {
    return ctfTraceState.events.filter(ctfTraceIsDispatchEvent);
  }
  return ctfTraceState.events;
}

function ctfTraceDispatchLane(event) {
  const type = String(event?.type || "");
  if (type === "worker_started" || type === "task_resumed") return 1;
  if (["worker_report", "worker_stopped", "worker_restart_limit",
       "flag_candidate", "flag_correct", "task_finished"].includes(type)) {
    return 2;
  }
  return 0;
}

function ctfTraceCommanderLane(event) {
  const type = String(event?.type || "");
  if (type === "commander_requested" || type === "router_worker_message"
      || type === "router_worker_message_failed") return 0;
  if (type === "router_commander") return 1;
  return 2;
}

function ctfTraceCommanderRows() {
  const events = ctfTraceVisibleEvents();
  return events.map((event, index) => {
    const data = event.data || {};
    const type = String(event.type || "");
    let kind = "commander_decision";
    let text = ctfTraceText(event.summary, type);
    if (type === "commander_requested") {
      kind = "commander_input";
      const brief = data.brief || {};
      const queue = Array.isArray(brief.queue) ? brief.queue.length : 0;
      text = "输入简报 · " + (data.challenge_codes || []).length + " 题"
        + " · 队列 " + queue + " · " + ctfTraceText(data.model, "model");
    } else if (type === "router_commander") {
      kind = "commander_thought";
      const thought = String(data.thought || "").trim();
      const reasoning = String(data.reasoning || "").trim();
      text = "思考 · " + (thought || reasoning || "—")
        + (reasoning && thought ? " · " + reasoning.slice(0, 120) : "");
    } else if (type === "router_commander_merge") {
      kind = "commander_decision";
      text = "合并 · 接受 " + (data.accepted || []).length
        + " · 拒绝 " + (data.rejected || []).length;
    } else if (type === "router_commander_failed") {
      kind = "error";
      text = "指挥官失败 · " + ctfTraceText(data.error, "");
    } else if (type === "router_worker_message") {
      kind = "commander_input";
      text = "Worker 来信 · "
        + ctfTraceText(data.challenge_code || data.worker_id, "")
        + " · " + ctfTraceText(data.text || data.message, "");
    } else if (type === "router_worker_message_failed") {
      kind = "error";
      text = "Worker 来信失败 · " + ctfTraceText(data.error, "");
    } else if (type === "router_directive") {
      kind = "commander_directive";
      text = "投递 " + ctfTraceText(data.action, "")
        + " → " + ctfTraceText(data.challenge_code || data.worker_id, "")
        + (data.reason ? " · " + data.reason : "");
    } else if (type === "router_directive_failed") {
      kind = "error";
      text = "投递失败 · " + ctfTraceText(data.error, "");
    } else if (type === "router_decision") {
      kind = "commander_decision";
      text = "应用 " + ctfTraceText(data.action, "decision")
        + " · " + ctfTraceText(data.challenge_code, "")
        + (data.reason ? " · " + data.reason : "");
    }
    return {
      rowId: "commander:" + event.seq,
      index: index + 1,
      kind,
      text,
      turn: null,
      step: null,
      startedAt: event.time || 0,
      timeSeconds: Number.isFinite(Number(data.duration_seconds))
        ? Number(data.duration_seconds) : null,
      isError: kind === "error" || event.isError === true,
      sourceSeq: event.seq,
      data,
    };
  });
}

function ctfTraceItems() {
  if (ctfTraceState.mode === "raw") return ctfTraceVisibleEvents();
  if (ctfTraceState.source === "commander") return ctfTraceCommanderRows();
  return ctfTraceState.rows;
}

function ctfTraceSourceLabel() {
  if (ctfTraceState.source === "commander") return "指挥官决策流";
  if (ctfTraceState.source === "dispatch") return "任务调度流";
  if (ctfTraceState.source === "router") return "Router 决策流";
  return "Worker " + (ctfTraceState.workerId || "—");
}

function ctfTraceSourceKey() {
  if (ctfTraceState.source === "worker") {
    return "worker:" + (ctfTraceState.workerId || "");
  }
  return ctfTraceState.source;
}

function ctfTraceLaneOf(item, raw) {
  if (raw) {
    if (ctfTraceState.source === "commander") return ctfTraceCommanderLane(item);
    if (ctfTraceState.source === "dispatch") return ctfTraceDispatchLane(item);
    return Number(item.lane) || 0;
  }
  if (item.kind === "commander_input") return 0;
  if (item.kind === "commander_thought") return 1;
  if (item.kind === "commander_decision" || item.kind === "commander_directive"
      || item.kind === "error") return 2;
  if (item.kind === "tool" || item.kind === "subtool") return 2;
  if (item.kind === "message" || item.kind === "compacted") return 1;
  return 0;
}

function ctfTraceReset() {
  ctfTraceState.events = [];
  ctfTraceState.rows = [];
  ctfTraceState.cursor = 0;
  ctfTraceState.selected = "";
  ctfTraceState.hasOlder = false;
  ctfTraceState.available = true;
  ctfTraceState.reason = "";
  const detail = document.querySelector("#ctfTraceDetail");
  if (detail) {
    detail.hidden = true;
    detail.textContent = "";
  }
  renderCtfTrace();
}

function ctfTraceUrl() {
  const params = new URLSearchParams();
  params.set("after", String(ctfTraceState.cursor));
  params.set("limit", "300");
  if (ctfTraceState.source !== "worker") {
    return "/api/router/trace?" + params.toString();
  }
  if (!ctfTraceState.workerId) return null;
  params.set("worker_id", ctfTraceState.workerId);
  return "/api/router/worker/trace?" + params.toString();
}

function ctfTraceMerge(payload) {
  const last = ctfTraceState.events.length
    ? Number(ctfTraceState.events[ctfTraceState.events.length - 1].seq) : 0;
  for (const event of payload.events || []) {
    if (!event || !Number.isFinite(Number(event.seq))) continue;
    if (Number(event.seq) <= last) continue;
    ctfTraceState.events.push(event);
  }
  if (ctfTraceState.events.length > 2000) {
    ctfTraceState.events.splice(0, ctfTraceState.events.length - 2000);
  }
  const positions = new Map();
  ctfTraceState.rows.forEach((row, index) => positions.set(String(row.rowId), index));
  for (const row of payload.rows || []) {
    const key = String(row.rowId || "");
    const at = positions.get(key);
    if (at === undefined) {
      positions.set(key, ctfTraceState.rows.length);
      ctfTraceState.rows.push(row);
    } else {
      const previous = ctfTraceState.rows[at];
      const merged = Object.assign({}, previous, row, {index: previous.index});
      if (row.phase === "end") {
        merged.startedAt = previous.startedAt ?? row.startedAt;
        merged.turn = previous.turn ?? row.turn;
        merged.step = previous.step ?? row.step;
        merged.sourceSeq = previous.sourceSeq ?? row.sourceSeq;
      }
      ctfTraceState.rows[at] = merged;
    }
  }
  if (ctfTraceState.rows.length > 2000) {
    ctfTraceState.rows.splice(0, ctfTraceState.rows.length - 2000);
  }
  ctfTraceState.cursor = Math.max(
    ctfTraceState.cursor, Number(payload.cursor) || ctfTraceState.cursor);
  ctfTraceState.hasOlder = payload.has_older === true;
  ctfTraceState.available = payload.available !== false;
  ctfTraceState.reason = String(payload.reason || "");
}

async function refreshCtfTrace(depth = 0) {
  if (ctfTraceState.loading) { ctfTraceState.queued = true; return; }
  const key = ctfTraceSourceKey();
  const url = ctfTraceUrl();
  if (url === null) {
    ctfTraceState.available = false;
    ctfTraceState.reason = "请先点击顶部 Worker 槽位";
    renderCtfTrace();
    return;
  }
  ctfTraceState.loading = true;
  try {
    const response = await fetch(url, {cache: "no-store"});
    if (!response.ok) throw new Error("HTTP " + response.status);
    const payload = await response.json();
    if (ctfTraceSourceKey() !== key) return;
    if (payload.available === false) {
      ctfTraceState.events = [];
      ctfTraceState.rows = [];
      ctfTraceState.available = false;
      ctfTraceState.reason = String(payload.reason || "unavailable");
      renderCtfTrace();
      return;
    }
    const before = {
      cursor: ctfTraceState.cursor, hasOlder: ctfTraceState.hasOlder,
      available: ctfTraceState.available, reason: ctfTraceState.reason,
    };
    ctfTraceMerge(payload);
    const changed = (payload.events || []).length || (payload.rows || []).length
      || before.cursor !== ctfTraceState.cursor
      || before.hasOlder !== ctfTraceState.hasOlder
      || before.available !== ctfTraceState.available
      || before.reason !== ctfTraceState.reason;
    // Dispatch cards also reflect the latest live worker status.
    if (changed || ctfTraceState.source === "dispatch") renderCtfTrace();
    if (payload.has_more === true && depth < 3) {
      ctfTraceState.loading = false;
      await refreshCtfTrace(depth + 1);
    }
  } catch (error) {
    if (ctfTraceSourceKey() !== key) return;
    ctfTraceState.available = false;
    ctfTraceState.reason = "请求失败：" + (error?.message || error);
    renderCtfTrace();
  } finally {
    ctfTraceState.loading = false;
    if (ctfTraceState.queued) {
      ctfTraceState.queued = false;
      refreshCtfTrace();
    }
  }
}

function ctfTraceSyncWorkers(workers) {
  const list = workers || [];
  const signature = list.map((worker) =>
    `${worker.worker_id}:${worker.state || ""}:${worker.challenge_code || ""}`).join("|");
  if (signature === ctfTraceState.workersSignature) return;
  ctfTraceState.workersSignature = signature;
  const current = ctfTraceState.workerId;
  const preferred = routerSelected?.worker_id || "";
  const currentWorker = list.find((worker) => worker.worker_id === current);
  const active = list.find((worker) =>
    String(worker.work_dir || "").trim()
    && ["running", "local", "scouting"].includes(String(worker.state || "")));
  const hasTrace = currentWorker && String(currentWorker.work_dir || "").trim();
  let next = "";
  if (hasTrace || ctfTraceState.rows.length) next = current;
  else if (active) next = active.worker_id;
  else if (list.some((worker) => worker.worker_id === preferred)) next = preferred;
  else next = list[0]?.worker_id || "";
  if (next === ctfTraceState.workerId) return;
  ctfTraceState.workerId = next;
  if (ctfTraceState.source === "worker") {
    ctfTraceReset();
    refreshCtfTrace();
  }
}

function ctfTraceSelectWorker(workerId) {
  if (!workerId) return;
  ctfTraceState.workerId = workerId;
  const source = document.querySelector("#ctfTraceSource");
  if (source) source.value = "worker";
  ctfTraceApplySource();
}

function ctfTraceInitLabels() {
  const labels = CTF_TRACE_LANES[ctfTraceState.source];
  for (const [index, label] of labels.entries()) {
    const node = document.querySelector("#ctfTraceLane" + index);
    if (node) node.textContent = label;
  }
}

function ctfTraceApplySource() {
  const source = document.querySelector("#ctfTraceSource");
  const value = source?.value;
  ctfTraceState.source = ["worker", "commander", "dispatch"].includes(value)
    ? value : "router";
  ctfTraceInitLabels();
  ctfTraceReset();
  refreshCtfTrace();
}

function ctfTraceToggleMode() {
  ctfTraceState.mode = ctfTraceState.mode === "rows" ? "raw" : "rows";
  const button = document.querySelector("#ctfTraceMode");
  if (button) button.textContent = ctfTraceState.mode === "rows" ? "语义" : "原始";
  renderCtfTrace();
}

function ctfTraceUpdateFollow() {
  const button = document.querySelector("#ctfTraceFollow");
  if (!button) return;
  button.classList.toggle("active", ctfTraceState.follow);
  button.textContent = ctfTraceState.follow ? "跟随" : "暂停";
}

function ctfTraceToggleFollow() {
  ctfTraceState.follow = !ctfTraceState.follow;
  ctfTraceUpdateFollow();
  if (ctfTraceState.follow) {
    const wrap = document.querySelector("#ctfTraceTableWrap");
    if (wrap) wrap.scrollTop = wrap.scrollHeight;
  }
}

function ctfTraceChip(label, value) {
  const chip = document.createElement("span");
  chip.className = "ctf-trace-chip";
  chip.append(label);
  const strong = document.createElement("b");
  strong.textContent = String(value);
  chip.append(strong);
  return chip;
}

function ctfTraceRenderSummary() {
  const box = document.querySelector("#ctfTraceSummary");
  if (!box) return;
  box.replaceChildren();
  const events = ctfTraceVisibleEvents();
  const rows = ctfTraceState.source === "commander"
    ? ctfTraceCommanderRows()
    : ctfTraceState.source === "dispatch" ? events : ctfTraceState.rows;
  const count = (predicate) => rows.filter(predicate).length;
  const chips = [
    ctfTraceChip("事件", events.length),
    ctfTraceChip("行", rows.length),
  ];
  if (ctfTraceState.source === "commander") {
    const events = ctfTraceVisibleEvents();
    const countType = (type) =>
      events.filter((event) => String(event.type || "") === type).length;
    chips.push(
      ctfTraceChip("请求", countType("commander_requested")),
      ctfTraceChip("思考", countType("router_commander")),
      ctfTraceChip("投递", countType("router_directive")),
    );
  } else if (ctfTraceState.source === "dispatch") {
    const countType = (type) =>
      events.filter((event) => String(event.type || "") === type).length;
    chips.push(
      ctfTraceChip("分配", countType("challenge_assigned")),
      ctfTraceChip("启动", countType("worker_started")),
      ctfTraceChip("报告", countType("worker_report")),
      ctfTraceChip("换人", countType("handoff")),
    );
  } else if (ctfTraceState.source === "router") {
    chips.push(
      ctfTraceChip("决策", count((row) => row.kind === "decision")),
      ctfTraceChip("FLAG", count((row) => row.kind === "flag")),
      ctfTraceChip("平台", count((row) => row.kind === "platform")),
    );
  } else {
    chips.push(
      ctfTraceChip("模型", count((row) => String(row.rowId || "").startsWith("model:"))),
      ctfTraceChip("工具", count((row) => row.kind === "tool")),
      ctfTraceChip("上下文", count((row) =>
        row.kind === "context" || row.kind === "compacted" || row.kind === "system")),
    );
  }
  chips.push(ctfTraceChip("错误", count((row) => row.isError)));
  box.append(...chips);
}

function ctfTraceSelectedSeq() {
  if (!ctfTraceState.selected) return null;
  if (ctfTraceState.mode === "raw") {
    const value = Number(ctfTraceState.selected.replace(/^event:/, ""));
    return Number.isFinite(value) ? value : null;
  }
  const row = ctfTraceItems().find(
    (item) => String(item.rowId) === ctfTraceState.selected);
  return row ? Number(row.sourceSeq) : null;
}

function ctfTraceRenderBars() {
  const box = document.querySelector("#ctfTraceBars");
  if (!box) return;
  box.replaceChildren();
  const events = ctfTraceVisibleEvents().slice(-120);
  if (!events.length) {
    const empty = document.createElement("div");
    empty.className = "ctf-trace-empty";
    if (ctfTraceState.source === "worker" && !ctfTraceState.workerId) {
      empty.textContent = "请先点击顶部 Worker 槽位，再查看它的轨迹流。";
    } else if (ctfTraceState.source === "commander"
               && ctfTraceState.events.length > 0) {
      empty.textContent = "这段轨迹里还没有指挥官决策；开启指挥官并等待下一次裁决。";
    } else if (ctfTraceState.source === "dispatch"
               && ctfTraceState.events.length > 0) {
      empty.textContent = "这段轨迹里还没有调度事件；等待 Router 分配题目。";
    } else {
      empty.textContent = "暂无时间数据。";
    }
    box.append(empty);
    return;
  }
  const selectedSeq = ctfTraceSelectedSeq();
  events.forEach((event, index) => {
    const span = document.createElement("span");
    span.className = "ctf-trace-bar";
    span.dataset.lane = String(ctfTraceLaneOf(event, true));
    if (event.isError) span.dataset.error = "true";
    if (Number(event.seq) === selectedSeq) span.dataset.selected = "true";
    span.title = "#" + event.seq + " " + ctfTraceText(event.type)
      + (event.summary ? " · " + event.summary : "");
    span.style.left = (index / events.length * 100).toFixed(3) + "%";
    span.style.width = Math.max(0.35, 100 / events.length - 0.7).toFixed(3) + "%";
    span.style.top = (3 + (Number(event.lane) || 0) * 13) + "px";
    box.append(span);
  });
}

function ctfTraceRowCells(item, raw, position) {
  const turn = item.turn;
  const step = item.step;
  const turnStep = turn === null || turn === undefined
    ? "—"
    : "T" + turn + " / S" + ctfTraceText(step, "1");
  if (raw) {
    return [
      ["mono", "#" + item.seq],
      ["", ctfTraceText(item.type)],
      ["mono", turnStep],
      ["mono", ctfTraceTime(item.time)],
      ["mono", "—"],
      ["", ctfTraceText(item.summary)],
    ];
  }
  return [
    ["mono", "#" + (position + 1)],
    ["", ctfTraceKindLabel(item.kind)],
    ["mono", turnStep],
    ["mono", ctfTraceTime(item.startedAt)],
    ["mono", ctfTraceDuration(item.timeSeconds)],
    ["", ctfTraceText(item.text)],
  ];
}

function ctfTraceRenderTable() {
  const body = document.querySelector("#ctfTraceBody");
  if (!body) return;
  body.replaceChildren();
  const raw = ctfTraceState.mode === "raw";
  const items = ctfTraceItems();
  if (!ctfTraceState.available) {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = 6;
    cell.className = "ctf-trace-empty";
    cell.textContent = "轨迹不可用：" + ctfTraceReasonLabel(ctfTraceState.reason);
    row.append(cell);
    body.append(row);
    return;
  }
  if (!items.length) {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = 6;
    cell.className = "ctf-trace-empty";
    cell.textContent = "暂无轨迹记录。";
    row.append(cell);
    body.append(row);
    return;
  }
  const fragment = document.createDocumentFragment();
  for (const [position, item] of items.entries()) {
    const key = ctfTraceKey(item, raw);
    const row = document.createElement("tr");
    row.tabIndex = 0;
    if (item.isError) row.dataset.error = "true";
    if (key === ctfTraceState.selected) row.dataset.selected = "true";
    row.addEventListener("click", () => ctfTraceSelect(key));
    row.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" && event.key !== " ") return;
      event.preventDefault();
      ctfTraceSelect(key);
    });
    for (const [className, text] of ctfTraceRowCells(item, raw, position)) {
      const cell = document.createElement("td");
      if (className) cell.className = className;
      const span = document.createElement("span");
      span.className = "ctf-trace-text";
      span.textContent = text;
      span.title = text;
      cell.append(span);
      row.append(cell);
    }
    fragment.append(row);
  }
  body.append(fragment);
}

function ctfTraceDetailText(data) {
  const parts = [];
  const add = (label, value) => {
    if (value === null || value === undefined || value === "") return;
    parts.push(label + ":\n" + String(value));
  };
  add("系统提示", data.system_prompt);
  add("判断", data.thought);
  add("思考", data.reasoning);
  add("回复", data.text);
  add("参数", data.arguments);
  add("输出", data.output_preview);
  if (data.brief) add("简报", JSON.stringify(data.brief, null, 2));
  if (data.decisions) add("决策", JSON.stringify(data.decisions, null, 2));
  if (data.accepted || data.rejected) {
    add("合并", JSON.stringify(
      {accepted: data.accepted || [], rejected: data.rejected || []}, null, 2));
  }
  if (data.usage && Object.keys(data.usage).length) {
    add("用量", JSON.stringify(data.usage, null, 2));
  }
  const raw = JSON.stringify(data || {}, null, 2);
  return parts.length ? parts.join("\n\n") + "\n\n--- 原始 ---\n" + raw : raw;
}

function ctfTraceSelect(key) {
  ctfTraceState.selected = key === ctfTraceState.selected ? "" : key;
  const raw = ctfTraceState.mode === "raw";
  const item = ctfTraceItems().find((candidate) =>
    ctfTraceKey(candidate, raw) === ctfTraceState.selected);
  const detail = document.querySelector("#ctfTraceDetail");
  if (detail) {
    if (!item) {
      detail.hidden = true;
      detail.textContent = "";
    } else {
      detail.hidden = false;
      detail.textContent = ctfTraceDetailText(item.data || {});
    }
  }
  renderCtfTrace();
}

function renderCtfTrace() {
  const meta = document.querySelector("#ctfTraceMeta");
  if (meta) {
    const flowMode = typeof ctfFlowActive === "function" && ctfFlowActive();
    meta.textContent = ctfTraceState.available
      ? `${ctfTraceSourceLabel()} · ${ctfTraceState.events.length} 事件`
        + ` · ${ctfTraceState.rows.length} 行 · 游标 #${ctfTraceState.cursor}`
        + (ctfTraceState.hasOlder ? " · 更早未加载" : "")
        + (flowMode ? " · 展开卡片查看思考与 JSON" : "")
      : `${ctfTraceSourceLabel()} · ${ctfTraceReasonLabel(ctfTraceState.reason)}`;
  }
  const flowMode = typeof ctfFlowActive === "function" && ctfFlowActive();
  if (typeof ctfFlowRender === "function") ctfFlowRender();
  const tableWrap = document.querySelector("#ctfTraceTableWrap");
  if (tableWrap) tableWrap.hidden = flowMode;
  ctfTraceRenderSummary();
  ctfTraceRenderBars();
  if (flowMode) {
    const body = document.querySelector("#ctfTraceBody");
    if (body) body.replaceChildren();
  } else {
    ctfTraceRenderTable();
  }
  ctfTraceUpdateFollow();
  if (ctfTraceState.follow) {
    const wrap = flowMode ? document.querySelector("#ctfTraceFlow")
      : document.querySelector("#ctfTraceTableWrap");
    if (wrap) wrap.scrollTop = wrap.scrollHeight;
  }
}

document.querySelector("#ctfTraceSource")?.addEventListener("change", ctfTraceApplySource);
document.querySelector("#ctfTraceMode")?.addEventListener("click", ctfTraceToggleMode);
document.querySelector("#ctfTraceFollow")?.addEventListener("click", ctfTraceToggleFollow);
document.querySelector("#ctfTraceTableWrap")?.addEventListener("scroll", (event) => {
  const pane = event.currentTarget;
  const atBottom = pane.scrollHeight - pane.clientHeight - pane.scrollTop <= 4;
  if (ctfTraceState.follow !== atBottom) {
    ctfTraceState.follow = atBottom;
    ctfTraceUpdateFollow();
  }
});
document.querySelector("#ctfTraceFlow")?.addEventListener("scroll", (event) => {
  const pane = event.currentTarget;
  const atBottom = pane.scrollHeight - pane.clientHeight - pane.scrollTop <= 4;
  if (ctfTraceState.follow !== atBottom) {
    ctfTraceState.follow = atBottom;
    ctfTraceUpdateFollow();
  }
});
ctfTraceInitLabels();
"""
