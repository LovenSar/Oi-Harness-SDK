"""Browser chat core: transcript rendering, live events, composer, approvals."""

PAGE_JS = """
const log = document.querySelector("#log");
const box = document.querySelector("#box");
const pending = document.querySelector("#pending");
const approvals = document.querySelector("#approvals");
const reconciliations = document.querySelector("#reconciliations");
const sessionsBox = document.querySelector("#sessions");
const sessionHint = document.querySelector("#sessionHint");
const chatView = document.querySelector("#chatView");
const chatPanel = document.querySelector("#chatPanel");
const traceView = document.querySelector("#traceView");
const traceSearch = document.querySelector("#traceSearch");
const traceFilters = document.querySelector("#traceFilters");
const traceMeta = document.querySelector("#traceMeta");
const traceRefresh = document.querySelector("#traceRefresh");
const rawBody = document.querySelector("#rawBody");
const rawDetail = document.querySelector("#rawDetail");
const rawMeta = document.querySelector("#rawMeta");
const rawFilter = document.querySelector("#rawFilter");
const rawClear = document.querySelector("#rawClear");
const diagSummary = document.querySelector("#diagSummary");
const diagPanel = document.querySelector("#diagPanel");
const diagToggle = document.querySelector("#diagToggle");
const diagErrorsOnly = document.querySelector("#diagErrorsOnly");
const diagList = document.querySelector("#diagList");
const metricRun = document.querySelector("#metricRun");
const metricChallenge = document.querySelector("#metricChallenge");
const metricActive = document.querySelector("#metricActive");
const metricSubmitted = document.querySelector("#metricSubmitted");
const metricFlags = document.querySelector("#metricFlags");

let activeSession = "";
let viewing = "";
let lastActiveSession = "";
let liveEvents = [];
let readOnly = false;
let currentView = "chat";
let lastSessions = [];
let traceData = null;
let rawEvents = [];
let rawHasMore = false;
let rawBefore = null;
let selectedRunId = "";
let selectedTurnKey = "";
let selectedCallId = "";
let selectedToolName = "";
let traceQuery = "";
let traceFilter = "all";
let traceTimer = null;
let traceRequestId = 0;

const STATUS_LABELS = {
  idle: "空闲", running: "运行中", completed: "完成", cancelled: "已取消",
  deadline_exceeded: "超时", failed: "失败", max_turns: "步数上限",
  budget_exceeded: "预算用尽", needs_reconciliation: "待核对",
  waiting_approval: "待审批", interrupted: "中断", unknown: "未知"
};
const STATUS_COLORS = {
  idle: "#8b949e", running: "#5aa9ff", completed: "#3ddc97",
  cancelled: "#8b949e", deadline_exceeded: "#f2b84b", failed: "#ff6b6b",
  max_turns: "#f2b84b", budget_exceeded: "#f2b84b",
  needs_reconciliation: "#ff6b6b", waiting_approval: "#f2b84b",
  interrupted: "#f2b84b"
};

function setText(node, text) {
  if (node) node.textContent = text == null ? "" : String(text);
}

function add(className, tag, text, options = {}) {
  const node = document.createElement("article");
  node.className = "msg " + className;
  const label = document.createElement("span");
  label.className = "tag";
  label.textContent = tag;
  const body = document.createElement(className === "tool" ? "pre" : "div");
  body.className = "body";
  body.textContent = text == null ? "" : String(text);
  node.append(label, body);

  if (text) {
    const copy = document.createElement("button");
    copy.type = "button";
    copy.className = "copy-btn";
    copy.textContent = "复制";
    copy.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(String(text));
        copy.textContent = "已复制";
      } catch (error) {
        copy.textContent = "复制失败";
      }
      setTimeout(() => { copy.textContent = "复制"; }, 1200);
    });
    node.append(copy);
  }

  if (className === "tool") {
    body.classList.add("tool-output");
    const lines = String(text || "").split("\\n");
    if (lines.length > 18) {
      const toggle = document.createElement("button");
      toggle.type = "button";
      toggle.className = "tool-toggle";
      toggle.textContent = "展开全部 " + lines.length + " 行";
      toggle.addEventListener("click", () => {
        const expanded = body.classList.toggle("expanded");
        toggle.textContent = expanded ? "收起" : "展开全部 " + lines.length + " 行";
      });
      node.append(toggle);
    }
  }

  log.append(node);
  if (options.scroll !== false) node.scrollIntoView({block: "nearest"});
  return node;
}

function updateBar(event) {
  if (!Object.prototype.hasOwnProperty.call(event, "queue")) return;
  const queue = (event.queue || []).join(" | ");
  const steers = (event.steers || []).join(" | ");
  pending.textContent = (event.busy ? "工作中" : "空闲")
    + (queue ? "\\n队列：" + queue : "")
    + (steers ? "\\n待插入：" + steers : "");
  metricRun.textContent = event.busy ? "运行中" : "空闲";
  metricRun.className = event.busy ? "warn" : "";
}

function appendEvent(event, options = {}) {
  if (event.kind === "you") add("you", "你", event.text || "", options);
  else if (event.kind === "queued") add("you", "排队", event.text || "", options);
  else if (event.kind === "steer") add("you",
    event.status === "promoted" ? "改为插入" : "待插入", event.text || "", options);
  else if (event.kind === "steered") add("you", "自动检查 / 插入", event.text || "", options);
  else if (event.kind === "think") add("think", "思考", event.text || "", options);
  else if (event.kind === "tool") {
    const detail = event.detail ? event.detail + "\\n" : "";
    add("tool", "工具 · " + (event.name || ""), detail + (event.output || ""), options);
  } else if (event.kind === "answer") add("answer", "回答", event.text || "", options);
  else if (event.kind === "error") add("error", "错误", event.text || "", options);
  else if (event.kind === "empty") add("error", "错误", "模型没有返回正文", options);
  else if (event.kind === "note") add("note", "提示", event.text || "", options);
  else if (event.kind === "cancel_requested")
    add("error", "停止请求", "正在停止当前运行", options);
}

function onLiveEvent(event) {
  updateBar(event);
  if (event.kind === "approval_state" ||
      (event.kind === "error" && (event.text || "").includes("approval"))) refreshApprovals();
  if (event.kind === "reconciliation_state" || event.kind === "needs_reconciliation")
    refreshReconciliations();
  if (event.kind === "session_reset") {
    liveEvents = [];
    viewing = "";
    log.replaceChildren();
    refreshSessions();
    return;
  }
  liveEvents.push(event);
  if (liveEvents.length > 5000) liveEvents.splice(0, liveEvents.length - 5000);
  if (!readOnly && viewing === activeSession) appendEvent(event);
  if (["model", "tool", "steered", "answer", "error", "needs_reconciliation"].includes(event.kind))
    scheduleTrace();
}

function newRequestId() {
  if (globalThis.crypto && typeof globalThis.crypto.randomUUID === "function")
    return globalThis.crypto.randomUUID();
  return Date.now().toString(36) + "-" + Math.random().toString(36).slice(2);
}

async function post(action, text, requestId = null) {
  const payload = {action, text};
  if (requestId) payload.request_id = requestId;
  const options = {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(payload)
  };
  let response;
  try {
    response = await fetch("/api/input", options);
  } catch (error) {
    if (!requestId) throw error;
    response = await fetch("/api/input", options);
  }
  return response.json();
}

async function sendText() {
  if (readOnly) {
    add("note", "只读", "当前显示的是历史会话，不能发送。");
    return;
  }
  const text = box.value;
  if (!text.trim()) return;
  box.value = "";
  // The CTF Mode view talks to the commander (or to the selected worker),
  // not to the local agent; the chat view talks to the local agent only.
  if (currentView === "router") {
    if (typeof deliverRouterDirective === "function") {
      await deliverRouterDirective(text);
    }
    return;
  }
  const requestId = newRequestId();
  const result = await post("send", text, requestId);
  if (result.status === "duplicate") {
    const state = await post("request_status", "", requestId);
    if (state.request) add("note", "请求状态", JSON.stringify(state.request));
  }
  if (result.status === "waiting_approval")
    add("error", "待审批", "请先批准待处理的工具调用，或恢复会话处理审批。");
  if (result.status === "needs_reconciliation")
    add("error", "待人工核对", "请先核对未确定的工具操作；核对后需另发新消息继续。");
}

function steerText() {
  if (readOnly) {
    add("note", "只读", "当前显示的是历史会话，不能插入。");
    return;
  }
  const text = box.value;
  box.value = "";
  post("steer", text, text.trim() ? newRequestId() : null).then((result) => {
    if (result.status === "needs_reconciliation")
      add("error", "待人工核对", "请先核对未确定的工具操作；核对后需另发新消息继续。");
  });
}

function setView(name) {
  currentView = ["chat", "trace", "router"].includes(name) ? name : "chat";
  for (const tab of document.querySelectorAll(".view-tab"))
    tab.classList.toggle("active", tab.dataset.view === currentView
      || (tab.dataset.view === "chat" && currentView === "trace"));
  for (const tab of document.querySelectorAll(".chat-tab"))
    tab.classList.toggle("active", tab.dataset.chatView === currentView);
  chatView.classList.toggle("active", currentView === "chat" || currentView === "trace");
  if (chatPanel) chatPanel.hidden = currentView === "trace";
  traceView.classList.toggle("active", currentView === "trace");
  if (typeof routerView !== "undefined")
    routerView.classList.toggle("active", currentView === "router");
  const routerMetrics = document.querySelector("#routerMetrics");
  const topMetrics = document.querySelector("#topMetrics");
  if (routerMetrics) routerMetrics.hidden = currentView !== "router";
  if (topMetrics) topMetrics.hidden = currentView === "router";
  if (currentView === "trace") {
    traceSearch.focus();
    loadTrace(viewing || activeSession);
  }
  if (currentView === "router" && typeof startRouterPolling === "function")
    startRouterPolling();
  else if (typeof stopRouterPolling === "function")
    stopRouterPolling();
  if (typeof startCtfThink === "function") startCtfThink();
}

for (const tab of document.querySelectorAll(".view-tab"))
  tab.addEventListener("click", () => setView(tab.dataset.view));

for (const tab of document.querySelectorAll(".chat-tab"))
  tab.addEventListener("click", () => setView(tab.dataset.chatView));

box.addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.isComposing) return;
  if (event.shiftKey) return;
  event.preventDefault();
  if (event.ctrlKey || event.metaKey) steerText();
  else sendText();
});

document.querySelector("#form").addEventListener("submit", (event) => {
  event.preventDefault();
  sendText();
});
document.querySelector("#steer").addEventListener("click", steerText);
(function () {
  // The rail splits between the commander stream and the composer; the bar
  // between them slides so the operator can give either side more room.
  const divider = document.querySelector("#railDivider");
  const card = document.querySelector(".rail-think");
  if (!divider || !card) return;
  const rail = divider.parentElement;
  let dragging = false;
  divider.addEventListener("pointerdown", (event) => {
    dragging = true;
    divider.classList.add("dragging");
    divider.setPointerCapture(event.pointerId);
    event.preventDefault();
  });
  divider.addEventListener("pointermove", (event) => {
    if (!dragging) return;
    const rect = rail.getBoundingClientRect();
    const ratio = (event.clientY - rect.top) / Math.max(1, rect.height);
    card.style.height = (Math.min(0.8, Math.max(0.12, ratio)) * 100).toFixed(1) + "%";
  });
  const stop = (event) => {
    if (!dragging) return;
    dragging = false;
    divider.classList.remove("dragging");
    if (event.pointerId !== undefined && divider.hasPointerCapture(event.pointerId))
      divider.releasePointerCapture(event.pointerId);
  };
  divider.addEventListener("pointerup", stop);
  divider.addEventListener("pointercancel", stop);
})();
document.querySelector("#cancel").addEventListener("click", () => {
  if (!readOnly) post("cancel", "");
});
traceRefresh.addEventListener("click", () => loadTrace(viewing || activeSession, {force: true}));
let traceSearchTimer = null;
traceSearch.addEventListener("input", () => {
  clearTimeout(traceSearchTimer);
  traceSearchTimer = setTimeout(() => {
    traceQuery = traceSearch.value.trim().toLowerCase();
    renderTrace();
  }, 120);
});
for (const chip of traceFilters.querySelectorAll(".filter-chip")) {
  chip.addEventListener("click", () => {
    traceFilter = chip.dataset.filter || "all";
    for (const item of traceFilters.querySelectorAll(".filter-chip"))
      item.classList.toggle("active", item === chip);
    renderTrace();
  });
}
rawClear.addEventListener("click", () => {
  selectedRunId = "";
  selectedTurnKey = "";
  selectedCallId = "";
  selectedToolName = "";
  rawFilter.textContent = "";
  renderTrace();
});

async function refreshApprovals() {
  const response = await fetch("/api/approvals");
  if (!response.ok) return;
  const rows = await response.json();
  approvals.replaceChildren();
  for (const item of rows) {
    const card = document.createElement("article");
    card.className = "approval";
    const details = document.createElement("div");
    details.textContent = "工具：" + item.tool_name + "\\n调用：" + item.call_id
      + "\\n工作区：" + item.workspace + "\\n策略版本：" + item.policy_version
      + "\\n所需能力：" + JSON.stringify(item.required_capabilities)
      + "\\n参数摘要：" + item.arguments_sha256
      + "\\n参数：\\n" + JSON.stringify(item.arguments, null, 2);
    const button = document.createElement("button");
    button.type = "button";
    button.className = "primary";
    button.textContent = "批准并执行此调用一次";
    button.addEventListener("click", async () => {
      button.disabled = true;
      const response = await fetch("/api/input", {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({action: "approve", run_id: item.run_id, call_id: item.call_id})
      });
      const result = await response.json();
      add(response.ok ? "note" : "error", "审批结果",
          result.status || result.error || "未知结果");
      await refreshApprovals();
    });
    const reject = document.createElement("button");
    reject.type = "button";
    reject.className = "ghost";
    reject.textContent = "拒绝执行";
    reject.addEventListener("click", async () => {
      reject.disabled = true;
      const response = await fetch("/api/input", {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({action: "reject", run_id: item.run_id, call_id: item.call_id})
      });
      const result = await response.json();
      add(response.ok ? "note" : "error", "审批结果",
          result.status || result.error || "未知结果");
      await refreshApprovals();
    });
    card.append(details, button, reject);
    approvals.append(card);
  }
}

async function refreshReconciliations() {
  const response = await fetch("/api/reconciliation");
  if (!response.ok) return;
  const rows = await response.json();
  reconciliations.replaceChildren();
  for (const item of rows) {
    const card = document.createElement("article");
    card.className = "reconciliation";
    const details = document.createElement("div");
    const last = item.last_result || {};
    details.textContent = "待核对工具：" + item.tool_name + "\\n运行：" + item.run_id
      + "\\n调用：" + item.call_id + "\\n当前状态：" + item.state
      + "\\n参数：\\n" + JSON.stringify(item.arguments, null, 2)
      + (last.error ? "\\n上次错误：" + last.error : "");
    const outcome = document.createElement("select");
    for (const [value, label] of [["completed", "我已核实：操作已完成"],
                                  ["not_executed", "我已核实：操作未执行"]]) {
      const option = document.createElement("option");
      option.value = value;
      option.textContent = label;
      outcome.append(option);
    }
    const evidence = document.createElement("textarea");
    evidence.placeholder = "填写核对依据，例如外部回执编号或文件状态检查";
    evidence.maxLength = 8000;
    const confirmLabel = document.createElement("label");
    const confirmed = document.createElement("input");
    confirmed.type = "checkbox";
    confirmLabel.append(confirmed, document.createTextNode(
      " 我已核对证据；此操作不会自动重放，继续任务需另发新消息。"));
    const button = document.createElement("button");
    button.type = "button";
    button.className = "primary";
    button.textContent = "保存人工核对";
    button.addEventListener("click", async () => {
      if (!confirmed.checked || !evidence.value.trim()) {
        add("error", "核对未保存", "请确认结论并填写核对依据。");
        return;
      }
      button.disabled = true;
      const response = await fetch("/api/input", {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({action: "reconcile", run_id: item.run_id,
          call_id: item.call_id, outcome: outcome.value, evidence: evidence.value,
          confirmed: confirmed.checked})
      });
      const result = await response.json();
      add(response.ok ? "note" : "error", "人工核对结果",
          result.session_status || result.error || "未知结果");
      await refreshReconciliations();
    });
    card.append(details, outcome, evidence, document.createElement("br"),
                confirmLabel, document.createElement("br"), button);
    reconciliations.append(card);
  }
}

document.querySelector("#reset").addEventListener("click", async () => {
  if (readOnly) return;
  const response = await fetch("/api/reset", {method: "POST"});
  if (!response.ok) {
    const result = await response.json();
    add("error", "清空未完成", result.error || "当前会话不能清空。");
    return;
  }
  log.replaceChildren();
  liveEvents = [];
  viewing = "";
  pending.textContent = "空闲";
  await refreshSessions();
  selectSession(activeSession);
  box.focus();
});

const source = new EventSource("/api/events");
source.onmessage = (message) => onLiveEvent(JSON.parse(message.data));

async function init() {
  await refreshSessions();
  if (!viewing) viewing = activeSession;
  if (viewing) await selectSession(viewing);
  await refreshApprovals();
  await refreshReconciliations();
  fetch("/api/status").then(r => r.ok ? r.json() : null)
    .then(state => { if (state) updateBar(state); });
  setInterval(refreshSessions, 5000);
}
queueMicrotask(init);
"""
