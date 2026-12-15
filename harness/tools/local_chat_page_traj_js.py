"""Browser trajectory view: run/turn timeline, CTF inference, raw events."""

TRAJ_JS = """let traceTurnMap = new Map();
let traceCallMap = new Map();
let traceFlagCalls = new Set();
let traceTurnKinds = new Map();
let traceCtf = null;
let selectedDiagSequence = null;
let lastRawFetchAt = 0;

const SEVERITY_LABELS = {info: "信息", warn: "警告", error: "错误"};

function shortText(text, limit = 120) {
  const value = String(text == null ? "" : text).replace(/\\s+/g, " ").trim();
  return value.length > limit ? value.slice(0, limit) + "…" : value;
}

function formatDuration(seconds) {
  if (seconds == null || Number.isNaN(Number(seconds))) return "";
  const value = Number(seconds);
  if (value < 1) return Math.round(value * 1000) + "ms";
  if (value < 60) return value.toFixed(2) + "s";
  const minutes = Math.floor(value / 60);
  return minutes + "m" + Math.round(value % 60) + "s";
}

function formatEventTime(epoch) {
  if (!epoch) return "";
  const date = new Date(epoch * 1000);
  const clock = date.toLocaleTimeString("zh-CN", {hour12: false});
  return clock + "." + String(date.getMilliseconds()).padStart(3, "0");
}

function statusBadgeClass(status) {
  if (status === "completed") return "good";
  if (status === "failed" || status === "unknown") return "bad";
  if (status === "running") return "info";
  return "warn";
}

function statusDotClass(status) {
  if (status === "failed") return "failed";
  if (status === "unknown") return "unknown";
  if (status === "running") return "running";
  return "";
}

function badgeNode(text, variant, title) {
  const node = document.createElement("span");
  node.className = "badge" + (variant ? " " + variant : "");
  node.textContent = text;
  if (title) node.title = title;
  return node;
}

function firstNumber() {
  for (let index = 0; index < arguments.length; index += 1) {
    const value = arguments[index];
    if (value == null || value === "") continue;
    const number = Number(value);
    if (!Number.isNaN(number)) return number;
  }
  return null;
}

function formatTokens(count) {
  if (count == null || count === "") return "";
  const value = Number(count);
  if (Number.isNaN(value)) return "";
  if (value < 1000) return String(Math.round(value));
  if (value < 1000000) return (value / 1000).toFixed(1) + "k";
  return (value / 1000000).toFixed(1) + "M";
}

function formatBytes(count) {
  if (count == null || count === "") return "";
  const value = Number(count);
  if (Number.isNaN(value) || value < 0) return "";
  if (value < 1024) return Math.round(value) + "B";
  if (value < 1024 * 1024) return (value / 1024).toFixed(1) + "KB";
  return (value / (1024 * 1024)).toFixed(1) + "MB";
}

function stopReasonClass(reason) {
  const value = String(reason || "");
  if (value === "completed" || value === "answer") return "good";
  if (value === "failed" || value === "error") return "bad";
  if (value === "running") return "info";
  return value ? "warn" : "";
}

function stopReasonLabel(reason) {
  return STATUS_LABELS[reason] || String(reason || "");
}

function toolIcon(name) {
  const value = String(name || "");
  if (value === "bash") return "›_";
  if (value.includes("file")) return "▤";
  if (value === "browser") return "◍";
  if (value === "submit_flag" || value === "record_answer") return "⚑";
  if (value === "oob") return "↯";
  if (value === "mcp") return "⇄";
  return "◇";
}

function commandOf(tool) {
  const raw = String(tool.arguments_preview || "");
  try {
    const parsed = JSON.parse(raw);
    if (parsed && typeof parsed.command === "string") return parsed.command;
    if (parsed && typeof parsed.url === "string") return parsed.url;
    if (parsed && Array.isArray(parsed.commands))
      return parsed.commands.map((item, index) => {
        const label = item && typeof item === "object"
          ? String(item.label || ("cmd" + (index + 1))) : "cmd" + (index + 1);
        const command = item && typeof item === "object"
          ? String(item.command || "") : String(item);
        return label + ": " + command;
      }).join("; ");
    if (parsed && parsed.arguments && typeof parsed.arguments.command === "string")
      return parsed.arguments.command;
  } catch (error) {
    // The preview is capped by the journal projection, so long commands end
    // mid-string. Recover the first useful field instead of showing raw JSON.
    const match = raw.match(/"(command|url|query|path|name)"\\s*:\\s*"((?:\\\\.|[^"\\\\])*)/);
    if (match) {
      try { return JSON.parse('"' + match[2] + '"'); }
      catch (ignored) {
        return match[2].replace(/\\\\n/g, "\\n").replace(/\\\\"/g, '"')
          .replace(/\\\\\\\\/g, "\\\\");
      }
    }
  }
  return raw;
}

function flagOf(text) {
  const match = String(text || "").match(/\\b(?:flag|FLAG|CTF|ctf)\\{[A-Za-z0-9_-]{4,200}\\}/);
  if (!match) return "";
  const body = match[0].slice(match[0].indexOf("{") + 1, -1).toLowerCase();
  if (["flag", "test", "example", "placeholder", "dummy", "redacted", "todo",
       "none", "null", "xxx"].includes(body)) return "";
  if (body.startsWith("your") || body.startsWith("insert")) return "";
  return match[0];
}

function challengeIdsOf(text) {
  const found = new Set();
  const value = String(text || "");
  for (const match of value.matchAll(/\\b[a-z]\\d?-\\d{2}\\b/gi))
    found.add(match[0].toLowerCase());
  for (const match of value.matchAll(/"unique_code"\\s*:\\s*"([^"]+)"/g))
    found.add(match[1].toLowerCase());
  return [...found];
}

function allTools() {
  const rows = [];
  for (const run of (traceData && traceData.runs) || []) {
    for (const turn of run.turns || []) {
      for (const tool of turn.tools || []) rows.push({run, turn, tool});
    }
  }
  return rows;
}

function buildChallenges() {
  const map = new Map();
  for (const item of allTools()) {
    const command = commandOf(item.tool);
    const ids = challengeIdsOf(command + "\\n" + item.tool.arguments_preview);
    if (!ids.length) continue;
    const flag = flagOf(item.tool.output_preview) || flagOf(item.tool.arguments_preview);
    const started = command.includes("/start");
    const submitted = command.includes("/submit");
    const closed = command.includes("/close");
    for (const id of ids) {
      let entry = map.get(id);
      if (!entry) {
        entry = {id, state: "probe", started: false, submitted: false,
                 closed: false, flags: new Set(), lastTool: "", turn: null,
                 runId: "", updatedAt: 0};
        map.set(id, entry);
      }
      if (started) { entry.started = true; entry.state = "started"; }
      if (submitted) { entry.submitted = true; entry.state = "submitted"; }
      if (closed) { entry.closed = true; entry.state = "closed"; }
      if (flag) entry.flags.add(flag);
      entry.lastTool = item.tool.name || entry.lastTool;
      entry.turn = item.turn.turn;
      entry.runId = item.run.run_id;
      entry.updatedAt = item.tool.completed_at || item.tool.started_at || entry.updatedAt;
    }
  }
  const list = [...map.values()].sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0));
  const flags = new Set();
  for (const entry of list) for (const flag of entry.flags) flags.add(flag);
  const active = list.filter(entry => entry.started && !entry.closed).length;
  const submitted = list.filter(entry => entry.submitted).length;
  const current = list.find(entry => entry.started || entry.submitted) || list[0] || null;
  return {list, active, submitted, flags: [...flags], current};
}

function renderMetrics(ctf) {
  const runs = (traceData && traceData.runs) || [];
  const latest = runs.length ? runs[runs.length - 1] : null;
  const prefix = readOnly ? "只读 · " : "";
  if (latest) {
    metricRun.textContent = prefix + (STATUS_LABELS[latest.status] || latest.status || "未知");
    metricRun.className = statusBadgeClass(latest.status);
  } else {
    metricRun.textContent = prefix + "空闲";
    metricRun.className = "";
  }
  metricChallenge.textContent = ctf.current ? ctf.current.id : "—";
  metricActive.textContent = String(ctf.active);
  metricActive.className = ctf.active > 3 ? "bad" : (ctf.active ? "warn" : "");
  metricSubmitted.textContent = String(ctf.submitted);
  metricFlags.textContent = String(ctf.flags.length);
  metricFlags.className = ctf.flags.length ? "good" : "";
}

function normalizeSeverity(value) {
  const text = String(value || "").toLowerCase();
  if (text === "error" || text === "warn" || text === "info") return text;
  if (text === "warning") return "warn";
  if (text === "critical" || text === "fatal") return "error";
  return "info";
}

function diagTime(epoch) {
  if (!epoch) return "";
  const value = Number(epoch);
  if (Number.isNaN(value)) return "";
  return formatEventTime(value > 1e12 ? value / 1000 : value).slice(0, 8);
}

function currentScopeRun() {
  if (!selectedRunId) return null;
  const runs = (traceData && traceData.runs) || [];
  return runs.find(item => item.run_id === selectedRunId) || null;
}

function turnTotal(run, fields) {
  let total = null;
  for (const turn of (run && run.turns) || []) {
    for (const field of fields) {
      const value = firstNumber(turn[field]);
      if (value == null) continue;
      total = (total == null ? 0 : total) + value;
      break;
    }
  }
  return total;
}

function turnPeak(run, fields) {
  let peak = null;
  for (const turn of (run && run.turns) || []) {
    for (const field of fields) {
      const value = firstNumber(turn[field]);
      if (value == null) continue;
      if (peak == null || value > peak) peak = value;
      break;
    }
  }
  return peak;
}

function buildDiagnostics(run) {
  const source = traceData && Array.isArray(traceData.diagnostics)
    ? traceData.diagnostics : [];
  const rows = [];
  for (const item of source) {
    if (!item || typeof item !== "object") continue;
    if (run && item.run_id && item.run_id !== run.run_id) continue;
    if (!run && selectedRunId && item.run_id !== selectedRunId) continue;
    rows.push(item);
  }
  rows.sort((left, right) => {
    const a = firstNumber(left.sequence, left.at);
    const b = firstNumber(right.sequence, right.at);
    return (a == null ? 0 : a) - (b == null ? 0 : b);
  });
  return rows;
}

function renderDiagSummary(ctf) {
  if (!diagSummary) return;
  diagSummary.replaceChildren();
  const run = currentScopeRun();
  const summary = (run && run.summary) || {};
  const metrics = (run && run.metrics) || {};
  const sessionMetrics = (traceData && traceData.metrics) || {};
  const pick = (key) => run ? firstNumber(metrics[key], summary[key])
                            : firstNumber(sessionMetrics[key]);

  let ttft = pick("ttft_seconds_avg");
  if (ttft == null && run) {
    const values = [];
    for (const turn of run.turns || []) {
      const value = firstNumber(turn.ttft_seconds);
      if (value != null) values.push(value);
    }
    if (values.length)
      ttft = values.reduce((left, right) => left + right, 0) / values.length;
  }
  let model = pick("model_seconds");
  if (model == null && run) model = turnTotal(run, ["model_duration_seconds"]);
  let toolSeconds = pick("tool_seconds");
  if (toolSeconds == null && run) toolSeconds = turnTotal(run, ["tool_duration_seconds"]);
  if (toolSeconds == null && run) {
    let total = null;
    for (const turn of run.turns || []) for (const tool of turn.tools || []) {
      const value = firstNumber(tool.duration_seconds);
      if (value == null) continue;
      total = (total == null ? 0 : total) + value;
    }
    toolSeconds = total;
  }
  let peak = null;
  let windowTokens = null;
  for (const item of (run ? [run] : ((traceData && traceData.runs) || []))) {
    const value = turnPeak(item, ["estimated_request_tokens"]);
    if (value != null && (peak == null || value > peak)) peak = value;
    const windowValue = turnPeak(item, ["context_window_tokens"]);
    if (windowValue != null && (windowTokens == null || windowValue > windowTokens))
      windowTokens = windowValue;
  }
  let compactions = pick("compactions");
  if (compactions == null && run && (run.turns || []).length) {
    compactions = 0;
    for (const turn of run.turns || [])
      if (turn.compacted || turn.compaction) compactions += 1;
  }
  const errors = pick("errors");
  const diagnosticsCount = traceData && Array.isArray(traceData.diagnostics)
    ? buildDiagnostics(run).length : null;

  const scope = document.createElement("span");
  scope.className = "diag-scope";
  scope.textContent = run ? "run " + String(run.run_id || "").slice(0, 8) : "会话";
  diagSummary.append(scope);

  const addStat = (label, value, variant, hint) => {
    const card = document.createElement("span");
    card.className = "diag-stat";
    const name = document.createElement("em");
    name.textContent = label;
    const number = document.createElement("b");
    number.textContent = value == null || value === "" ? "—" : String(value);
    if (variant) number.className = variant;
    card.append(name, number);
    if (hint) {
      const note = document.createElement("small");
      note.textContent = hint;
      card.append(note);
    }
    diagSummary.append(card);
  };

  addStat("TTFT 均值", formatDuration(ttft));
  addStat("模型耗时", formatDuration(model));
  addStat("工具耗时", formatDuration(toolSeconds));
  const contextValue = peak == null ? ""
    : formatTokens(peak) + (windowTokens == null ? "" : " / " + formatTokens(windowTokens));
  addStat("上下文峰值", contextValue, "",
    compactions == null ? "" : "压缩 " + compactions + " 次");
  addStat("错误 / 诊断",
    (errors == null ? "—" : String(errors)) + " / "
      + (diagnosticsCount == null ? "—" : String(diagnosticsCount)),
    errors != null && errors > 0 ? "bad" : "");
  addStat("FLAG", String(ctf && ctf.flags ? ctf.flags.length : 0),
    ctf && ctf.flags && ctf.flags.length ? "good" : "");
}

function renderDiagnostics() {
  if (!diagList) return;
  const all = buildDiagnostics(currentScopeRun());
  const errorsOnly = Boolean(diagErrorsOnly && diagErrorsOnly.checked);
  const visible = errorsOnly
    ? all.filter(item => normalizeSeverity(item.severity) !== "info") : all;
  if (diagToggle) {
    diagToggle.textContent = errorsOnly && visible.length !== all.length
      ? "诊断 (" + visible.length + "/" + all.length + ")"
      : "诊断 (" + all.length + ")";
  }
  diagList.replaceChildren();
  if (!visible.length) {
    const empty = document.createElement("div");
    empty.className = "diag-empty";
    empty.textContent = all.length ? "当前开关下没有诊断事件。" : "没有诊断事件。";
    diagList.append(empty);
    return;
  }
  for (const item of visible) {
    const severity = normalizeSeverity(item.severity);
    const row = document.createElement("button");
    row.type = "button";
    row.className = "diag-row severity-" + severity
      + (selectedDiagSequence != null
         && String(item.sequence) === String(selectedDiagSequence)
         && (!item.run_id || item.run_id === selectedRunId) ? " active" : "");
    const severityLabel = document.createElement("span");
    severityLabel.className = "diag-sev";
    severityLabel.textContent = SEVERITY_LABELS[severity] || severity;
    const time = document.createElement("span");
    time.className = "diag-time";
    time.textContent = diagTime(item.at);
    const category = document.createElement("span");
    category.className = "diag-cat";
    category.textContent = String(item.category || "");
    const title = document.createElement("span");
    title.className = "diag-title";
    title.textContent = String(item.title || item.detail || severity);
    row.title = [item.category, item.title, item.detail].filter(Boolean).join(" · ");
    row.append(severityLabel);
    if (time.textContent) row.append(time);
    if (category.textContent) row.append(category);
    row.append(title);
    row.addEventListener("click", () => selectDiagnostic(item));
    diagList.append(row);
  }
}

function diagnosticCallKnown(runId, callId) {
  if (!callId) return false;
  for (const item of allTools()) {
    if (item.run.run_id === runId && item.tool.call_id === callId) return true;
  }
  for (const event of rawEvents) {
    if ((event.payload || {}).call_id === callId) return true;
  }
  return false;
}

function findRawEvent(sequence) {
  if (sequence == null) return null;
  const target = String(sequence);
  return rawEvents.find(event => String(event.sequence) === target) || null;
}

function selectDiagnostic(item) {
  const runId = String(item.run_id || "");
  const turnId = String(item.turn_id || "");
  const callId = String(item.call_id || "");
  selectedRunId = runId;
  selectedTurnKey = runId && turnId ? runId + ":" + turnId : "";
  selectedCallId = diagnosticCallKnown(runId, callId) ? callId : "";
  selectedToolName = String(item.category || "");
  selectedDiagSequence = item.sequence == null ? null : item.sequence;
  const ctf = traceCtf || buildChallenges();
  renderTimeline(ctf);
  const anchor = runId && turnId ? "turn-" + runId + "-" + turnId : "";
  let node = anchor ? document.getElementById(anchor) : null;
  if (!node && (traceFilter !== "all" || traceQuery)) {
    traceFilter = "all";
    traceQuery = "";
    if (traceSearch) traceSearch.value = "";
    for (const chip of traceFilters.querySelectorAll(".filter-chip"))
      chip.classList.toggle("active", chip.dataset.filter === "all");
    renderTimeline(ctf);
    node = anchor ? document.getElementById(anchor) : null;
  }
  if (node) {
    const card = node.closest(".run-card");
    if (card) card.classList.remove("collapsed");
    node.scrollIntoView({block: "center", behavior: "smooth"});
  }
  renderRaw();
  renderDiagSummary(ctf);
  renderDiagnostics();
  const event = findRawEvent(item.sequence);
  if (event) {
    showRawDetail(event);
  } else {
    rawDetail.hidden = false;
    rawDetail.textContent = JSON.stringify(item, null, 2);
  }
}

function turnAnchor(run, turn) {
  return "turn-" + run.run_id + "-" + turn.turn_id;
}

function toolLooksCtf(tool) {
  if (String(tool.name || "").startsWith("ctf_")) return true;
  if (String(tool.kind || "").startsWith("ctf_")) return true;
  return String(tool.arguments_preview || "").indexOf("ctf_") >= 0;
}

function toolMatches(tool, ctf) {
  const status = tool.status || "completed";
  if (traceFilter === "error" && status !== "failed" && status !== "unknown") return false;
  if (traceFilter === "flag" && !flagOf(tool.output_preview)) return false;
  if (traceFilter === "ctf" && !toolLooksCtf(tool)) return false;
  if (traceFilter === "tool" || traceFilter === "all" || traceFilter === "flag" ||
      traceFilter === "error" || traceFilter === "ctf" || traceFilter === "context") {
    if (traceQuery) {
      const haystack = [tool.name, commandOf(tool), tool.output_preview, status,
        tool.duration_seconds].join(" ").toLowerCase();
      if (!haystack.includes(traceQuery)) return false;
    }
  }
  return true;
}

function turnKindMatch(run, turn) {
  if (traceFilter !== "ctf" && traceFilter !== "context") return true;
  const key = String(run.run_id || "") + ":" + String(turn.turn_id || "");
  const kinds = traceTurnKinds.get(key);
  const hasToolPrefix = (prefix) => (turn.tools || []).some(
    tool => String(tool.name || "").startsWith(prefix)
      || String(tool.kind || "").startsWith(prefix));
  if (traceFilter === "ctf") {
    if (hasToolPrefix("ctf_")) return true;
    if (kinds) for (const kind of kinds) if (kind.startsWith("ctf_")) return true;
    return false;
  }
  if (turn.compacted || turn.compaction) return true;
  if (kinds) for (const kind of kinds) {
    if (kind.startsWith("context_") || /compact/i.test(kind)) return true;
  }
  return false;
}

function renderMini(allTurns) {
  const box = document.querySelector("#traceMini");
  box.replaceChildren();
  for (const {run, turn} of allTurns) {
    const bar = document.createElement("div");
    const tools = turn.tools || [];
    const failed = tools.some(tool => tool.status === "failed" || tool.status === "unknown");
    bar.className = "mini-bar" + (failed ? " fail" :
      turn.model_status === "running" ? " running" : "");
    const height = Math.min(22, 7 + tools.length * 3);
    bar.style.height = height + "px";
    bar.title = "T" + (turn.turn == null ? "?" : turn.turn) + " · "
      + (STATUS_LABELS[turn.model_status] || turn.model_status || "")
      + " · " + tools.length + " 个工具";
    bar.addEventListener("click", () => {
      const node = document.getElementById(turnAnchor(run, turn));
      if (node) node.scrollIntoView({block: "center", behavior: "smooth"});
    });
    box.append(bar);
  }
}

function renderRunSummary(run) {
  const summary = run.summary || {};
  const metrics = run.metrics || {};
  const pick = (key) => firstNumber(summary[key], metrics[key]);
  const badges = [];
  const stop = run.stop_reason || summary.stop_reason;
  if (stop) badges.push(badgeNode("停止 " + stopReasonLabel(stop),
    stopReasonClass(stop), String(stop)));
  const model = pick("model_seconds");
  if (model != null) badges.push(badgeNode("模型 " + formatDuration(model),
    "", "模型耗时"));
  const toolSeconds = pick("tool_seconds");
  if (toolSeconds != null) badges.push(badgeNode("工具 " + formatDuration(toolSeconds),
    "", "工具耗时"));
  const ttft = pick("ttft_seconds_avg");
  if (ttft != null) badges.push(badgeNode("TTFT " + formatDuration(ttft),
    "", "首 token 平均耗时"));
  const inputTokens = pick("input_tokens");
  const outputTokens = pick("output_tokens");
  if (inputTokens != null || outputTokens != null) {
    const text = (inputTokens != null ? "入 " + formatTokens(inputTokens) : "")
      + (inputTokens != null && outputTokens != null ? " · " : "")
      + (outputTokens != null ? "出 " + formatTokens(outputTokens) : "");
    badges.push(badgeNode(text, "", "token 用量"));
  }
  const compactions = pick("compactions");
  if (compactions != null) badges.push(badgeNode("压缩 " + compactions,
    compactions ? "info" : "", "上下文压缩次数"));
  const errors = pick("errors");
  if (errors != null) badges.push(badgeNode("错误 " + errors,
    errors > 0 ? "bad" : "", "错误数"));
  if (!badges.length) return null;
  const box = document.createElement("div");
  box.className = "run-summary";
  box.append(...badges);
  return box;
}

function renderRunTimebar(run) {
  const summary = run.summary || {};
  const metrics = run.metrics || {};
  const model = firstNumber(metrics.model_seconds, summary.model_seconds);
  const toolSeconds = firstNumber(metrics.tool_seconds, summary.tool_seconds);
  let total = firstNumber(metrics.duration_seconds, summary.duration_seconds);
  if (total == null && run.started_at && run.ended_at)
    total = firstNumber(run.ended_at - run.started_at);
  if (model == null || toolSeconds == null || total == null) return null;
  const modelValue = model;
  const toolValue = toolSeconds;
  const other = Math.max(0, total - modelValue - toolValue);
  const scale = Math.max(total, modelValue + toolValue, 0.000001);
  const bar = document.createElement("div");
  bar.className = "run-timebar";
  const add = (className, value, label) => {
    const part = document.createElement("span");
    part.className = className;
    part.style.flex = String(value / scale) + " 1 0";
    part.title = label + "：" + formatDuration(value);
    bar.append(part);
  };
  add("model", modelValue, "模型");
  add("tool", toolValue, "工具");
  add("other", other, "其他");
  bar.title = "模型 " + formatDuration(modelValue) + " · 工具 "
    + formatDuration(toolValue) + " · 其他 " + formatDuration(other);
  return bar;
}

function renderTimeline(ctf) {
  const timeline = document.querySelector("#traceTimeline");
  timeline.replaceChildren();
  const runs = (traceData && traceData.runs) || [];
  if (!runs.length) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = "还没有运行记录。";
    timeline.append(empty);
    return;
  }

  const allTurns = [];
  for (const run of runs) for (const turn of run.turns || []) allTurns.push({run, turn});
  renderMini(allTurns);

  for (const run of runs) {
    const card = document.createElement("section");
    card.className = "run-card";
    const head = document.createElement("div");
    head.className = "run-head";
    const dot = document.createElement("span");
    dot.className = "status-dot " + statusDotClass(run.status);
    const id = document.createElement("span");
    id.className = "run-id";
    id.textContent = "run " + String(run.run_id || "").slice(0, 8);
    const status = document.createElement("span");
    status.className = "badge " + statusBadgeClass(run.status);
    status.textContent = STATUS_LABELS[run.status] || run.status || "未知";
    const meta = document.createElement("span");
    meta.className = "run-meta";
    const duration = run.started_at && run.ended_at
      ? formatDuration(run.ended_at - run.started_at)
      : formatDuration(firstNumber((run.summary || {}).duration_seconds,
                                   (run.metrics || {}).duration_seconds));
    meta.textContent = (run.turns || []).length + " 轮"
      + (run.started_at ? " · " + formatEventTime(run.started_at) : "")
      + (duration ? " · " + duration : "");
    const spacer = document.createElement("span");
    spacer.style.flex = "1";
    head.append(dot, id, status, spacer, meta);
    head.addEventListener("click", () => card.classList.toggle("collapsed"));
    card.append(head);
    const runSummary = renderRunSummary(run);
    if (runSummary) card.append(runSummary);
    const timebar = renderRunTimebar(run);
    if (timebar) card.append(timebar);

    const body = document.createElement("div");
    body.className = "run-body";
    let shownTurns = 0;
    for (const turn of run.turns || []) {
      const tools = (turn.tools || []).filter(tool => toolMatches(tool, ctf));
      let turnMatches = false;
      if (traceQuery) {
        const haystack = ["t" + (turn.turn == null ? "?" : turn.turn),
          turn.model_status, turn.tools ? turn.tools.length : 0].join(" ").toLowerCase();
        turnMatches = haystack.includes(traceQuery);
      }
      if (!turnKindMatch(run, turn)) continue;
      if (traceFilter === "model") {
        if (traceQuery && !turnMatches) continue;
      } else if ((traceFilter === "tool" || traceFilter === "error" || traceFilter === "flag")
                 && !tools.length && !turnMatches) {
        continue;
      } else if (traceQuery && !turnMatches && !tools.length) {
        continue;
      }

      const turnNode = document.createElement("div");
      turnNode.className = "turn";
      turnNode.id = turnAnchor(run, turn);
      const turnHead = document.createElement("div");
      turnHead.className = "turn-head";
      const turnDot = document.createElement("span");
      turnDot.className = "turn-dot" + (turn.model_status === "running" ? " running" : "");
      const title = document.createElement("span");
      title.className = "turn-title";
      title.textContent = "T" + (turn.turn == null ? "?" : turn.turn);
      const turnMeta = document.createElement("span");
      turnMeta.className = "turn-meta";
      const parts = [];
      if (turn.input_tokens != null) parts.push("入 " + turn.input_tokens);
      if (turn.output_tokens != null) parts.push("出 " + turn.output_tokens);
      if (turn.started_at && turn.ended_at)
        parts.push(formatDuration(turn.ended_at - turn.started_at));
      else if (turn.model_duration_seconds != null)
        parts.push(formatDuration(turn.model_duration_seconds));
      parts.push((turn.tools || []).length + " 工具");
      if (turn.model_status === "running") parts.push("进行中");
      turnMeta.textContent = parts.join(" · ");
      const badges = document.createElement("span");
      badges.className = "turn-badges";
      if (turn.ttft_seconds != null)
        badges.append(badgeNode("TTFT " + formatDuration(turn.ttft_seconds),
          "", "首 token 耗时"));
      const estimated = firstNumber(turn.estimated_request_tokens);
      const windowTokens = firstNumber(turn.context_window_tokens);
      if (estimated != null)
        badges.append(badgeNode("ctx " + formatTokens(estimated)
          + (windowTokens != null ? "/" + formatTokens(windowTokens) : ""),
          "", "估算请求 token / 上下文窗口"));
      const attempts = firstNumber(turn.request_attempts);
      if (attempts != null && attempts > 1)
        badges.append(badgeNode("重试 " + (attempts - 1), "warn",
          "请求尝试 " + attempts + " 次"));
      if (turn.compacted)
        badges.append(badgeNode("压缩", "info", "该轮发生上下文压缩"));
      if (String(turn.finish_reason || "") === "length")
        badges.append(badgeNode("截断", "bad", "输出达到长度上限"));
      const turnSpacer = document.createElement("span");
      turnSpacer.style.flex = "1";
      if (badges.childElementCount)
        turnHead.append(turnDot, title, badges, turnMeta, turnSpacer);
      else
        turnHead.append(turnDot, title, turnMeta, turnSpacer);
      turnHead.addEventListener("click", () => turnNode.classList.toggle("collapsed"));
      turnNode.append(turnHead);

      if (traceFilter !== "model") {
        const toolsBox = document.createElement("div");
        toolsBox.className = "turn-tools";
        for (const tool of tools) {
          const statusValue = tool.status || "completed";
          const row = document.createElement("div");
          row.className = "tool-row"
            + (selectedCallId && selectedCallId === tool.call_id ? " selected" : "");
          const icon = document.createElement("span");
          icon.className = "tool-icon";
          icon.textContent = toolIcon(tool.name);
          const name = document.createElement("span");
          name.className = "tool-name";
          name.textContent = tool.name || "?";
          const cmd = document.createElement("span");
          cmd.className = "tool-cmd";
          cmd.textContent = shortText(commandOf(tool), 110) || "(no preview)";
          cmd.title = commandOf(tool);
          const flag = flagOf(tool.output_preview);
          const duration = document.createElement("span");
          duration.className = "tool-dur";
          duration.textContent = formatDuration(tool.duration_seconds);
          const outSize = document.createElement("span");
          outSize.className = "tool-out";
          outSize.textContent = formatBytes(tool.output_chars);
          outSize.title = "输出大小";
          const state = document.createElement("span");
          state.className = "status-dot " + statusDotClass(statusValue);
          state.title = statusValue;
          row.append(icon, name);
          if (flag) row.append(badgeNode("FLAG", "flag"));
          if (statusValue === "failed")
            row.append(badgeNode("失败", "bad", tool.error || "工具执行失败"));
          else if (statusValue === "unknown")
            row.append(badgeNode("未知", "warn", "副作用未确认"));
          row.append(cmd);
          if (outSize.textContent) row.append(outSize);
          row.append(duration, state);
          row.title = (tool.error || "") + "\\n" + commandOf(tool);
          row.addEventListener("click", (event) => {
            event.stopPropagation();
            selectTool(run, turn, tool);
          });
          toolsBox.append(row);
        }
        if (tools.length) turnNode.append(toolsBox);
      }
      body.append(turnNode);
      shownTurns += 1;
    }
    if (!shownTurns) {
      const empty = document.createElement("div");
      empty.className = "empty";
      empty.textContent = "当前过滤条件下没有匹配的轮次。";
      body.append(empty);
    }
    card.append(body);
    timeline.append(card);
  }
}

function rawEventMatches(event) {
  if (selectedRunId && event.run_id !== selectedRunId) return false;
  if (selectedTurnKey) {
    const index = selectedTurnKey.indexOf(":");
    const turnId = index >= 0 ? selectedTurnKey.slice(index + 1) : "";
    if (turnId && event.turn_id !== turnId) return false;
  }
  if (selectedCallId) {
    const payload = event.payload || {};
    if (payload.call_id !== selectedCallId) return false;
  }
  const kind = String(event.kind || "");
  if (traceFilter === "error") {
    const payload = event.payload || {};
    if (!/error|fail/i.test(kind) && payload.status !== "failed"
        && payload.status !== "unknown" && !/error|fail/i.test(JSON.stringify(payload)))
      return false;
  } else if (traceFilter === "model") {
    if (!/^(model_|answer$|context_|empty_response|run_|budget_|turn_limit)/.test(kind))
      return false;
  } else if (traceFilter === "tool") {
    if (!kind.startsWith("tool_")) return false;
  } else if (traceFilter === "flag") {
    const callId = (event.payload || {}).call_id;
    if (!callId || !traceFlagCalls.has(callId)) return false;
  } else if (traceFilter === "ctf") {
    if (!kind.startsWith("ctf_")) return false;
  } else if (traceFilter === "context") {
    const payload = event.payload || {};
    if (!kind.startsWith("context_") && !/compact/i.test(kind) && !payload.compacted)
      return false;
  }
  if (traceQuery) {
    const haystack = [kind, event.run_id, event.turn_id, JSON.stringify(event.payload || {})]
      .join(" ").toLowerCase();
    if (!haystack.includes(traceQuery)) return false;
  }
  return true;
}

function eventLevel(event) {
  const payload = event.payload || {};
  const severity = String(payload.severity || "").toLowerCase();
  if (severity === "error" || severity === "info") return severity;
  if (severity === "warn" || severity === "warning") return "warn";
  if (severity === "critical" || severity === "fatal") return "error";
  const kind = String(event.kind || "");
  if (/error|fail/i.test(kind) || payload.status === "failed"
      || payload.status === "unknown" || payload.side_effect_unknown)
    return "error";
  if (/warn|stall|timeout|retry|budget|limit|truncat|reconcil|compact|interrupt/i.test(kind))
    return "warn";
  return "info";
}

function eventDuration(event) {
  const payload = event.payload || {};
  return firstNumber(payload.duration_seconds, event.duration_seconds);
}

function turnStepLabel(event) {
  const runId = String(event.run_id || "");
  const turnId = String(event.turn_id || "");
  const payload = event.payload || {};
  let turn = payload.turn;
  if (turn == null) turn = traceTurnMap.get(runId + ":" + turnId);
  let step = payload.ordinal;
  if (step == null && payload.call_id)
    step = traceCallMap.get(runId + ":" + payload.call_id);
  const parts = [];
  parts.push("T" + (turn == null ? "?" : turn));
  if (step != null) parts.push("S" + (Number(step) + 1));
  return parts.join(" · ");
}

function renderRaw() {
  const wrap = rawBody.closest(".raw-table-wrap");
  const atBottom = wrap
    ? wrap.scrollTop + wrap.clientHeight >= wrap.scrollHeight - 24 : false;
  const scrollTop = wrap ? wrap.scrollTop : 0;
  rawBody.replaceChildren();
  if (!rawEvents.length) {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = 7;
    cell.className = "empty";
    cell.textContent = "还没有运行时事件。";
    row.append(cell);
    rawBody.append(row);
    rawMeta.textContent = "0 事件";
    return;
  }
  const filtered = rawEvents.filter(rawEventMatches);
  const visible = filtered.slice(-1600);
  if (rawHasMore && !selectedRunId && !selectedTurnKey && !selectedCallId) {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = 7;
    cell.className = "older-row";
    const button = document.createElement("button");
    button.type = "button";
    button.className = "link-btn";
    button.textContent = "加载更早的事件";
    button.addEventListener("click", loadOlderEvents);
    cell.append(button);
    row.append(cell);
    rawBody.append(row);
  }
  for (const event of visible) {
    const row = document.createElement("tr");
    if (selectedCallId && (event.payload || {}).call_id === selectedCallId)
      row.className = "selected";
    const seq = document.createElement("td");
    seq.className = "raw-seq";
    seq.textContent = event.sequence;
    const kind = document.createElement("td");
    kind.className = "raw-kind" + (/error|fail/i.test(event.kind || "") ? " error" :
      String(event.kind || "").startsWith("tool_") ? " tool" : "");
    kind.textContent = event.kind;
    kind.title = event.kind;
    const levelValue = eventLevel(event);
    const level = document.createElement("td");
    level.className = "raw-level " + levelValue;
    level.textContent = SEVERITY_LABELS[levelValue] || levelValue;
    const ts = document.createElement("td");
    ts.className = "raw-ts";
    ts.textContent = turnStepLabel(event);
    const clock = document.createElement("td");
    clock.className = "raw-ts";
    clock.textContent = formatEventTime(event.created_at);
    const durationValue = eventDuration(event);
    const durationCell = document.createElement("td");
    durationCell.className = "raw-dur";
    durationCell.textContent = durationValue == null ? "" : formatDuration(durationValue);
    const payloadCell = document.createElement("td");
    payloadCell.className = "raw-payload";
    const payloadText = JSON.stringify(event.payload || {});
    payloadCell.textContent = shortText(payloadText, 220);
    payloadCell.title = payloadText;
    row.append(seq, kind, level, ts, clock, durationCell, payloadCell);
    row.addEventListener("click", () => showRawDetail(event));
    rawBody.append(row);
  }
  rawMeta.textContent = filtered.length + (filtered.length !== rawEvents.length
    ? " / " + rawEvents.length : "") + " 事件";
  const selectedTurn = traceTurnMap.get(selectedTurnKey);
  rawFilter.textContent = selectedCallId
    ? "过滤：T" + (selectedTurn == null ? "?" : selectedTurn)
      + " · " + (selectedToolName || "工具")
    : (selectedRunId ? "过滤：run " + selectedRunId.slice(0, 8) : "");
  rawClear.disabled = !selectedRunId && !selectedTurnKey && !selectedCallId;
  if (wrap) wrap.scrollTop = atBottom ? wrap.scrollHeight : scrollTop;
}

function showRawDetail(event) {
  rawDetail.hidden = false;
  rawDetail.textContent = JSON.stringify({
    sequence: event.sequence, kind: event.kind, run_id: event.run_id,
    turn_id: event.turn_id, created_at: event.created_at,
    created_local: event.created_at ? new Date(event.created_at * 1000).toString() : "",
    payload: event.payload || {}
  }, null, 2);
}

async function showToolDetail(runId, callId) {
  rawDetail.hidden = false;
  rawDetail.textContent = "读取工具详情…";
  try {
    const response = await fetch("/api/runs/" + encodeURIComponent(runId)
      + "/calls/" + encodeURIComponent(callId));
    if (!response.ok) throw new Error("HTTP " + response.status);
    const data = await response.json();
    const result = data.result || {};
    let output = String(result.output || "");
    if (output.length > 24000)
      output = output.slice(0, 24000) + "\\n… (+" + (output.length - 24000) + " chars)";
    rawDetail.textContent = "工具：" + (data.name || "") + "  [" + (data.state || "") + "]"
      + "\\n运行：" + data.run_id + "  调用：" + data.call_id
      + "\\n\\n参数：\\n" + JSON.stringify(data.arguments || {}, null, 2)
      + "\\n\\n结果：" + (result.status || "") + "\\n" + output;
  } catch (error) {
    rawDetail.textContent = "读取工具详情失败：" + error;
  }
}

function selectTool(run, turn, tool) {
  if (selectedCallId === tool.call_id) {
    selectedRunId = "";
    selectedTurnKey = "";
    selectedCallId = "";
    selectedToolName = "";
    rawDetail.hidden = true;
  } else {
    selectedRunId = run.run_id;
    selectedTurnKey = run.run_id + ":" + turn.turn_id;
    selectedCallId = tool.call_id;
    selectedToolName = tool.name || "";
    showToolDetail(run.run_id, tool.call_id);
  }
  const left = document.querySelector(".trace-left");
  const scrollTop = left ? left.scrollTop : 0;
  const ctf = traceCtf || buildChallenges();
  renderTimeline(ctf);
  if (left) left.scrollTop = scrollTop;
  renderRaw();
  renderDiagSummary(ctf);
  renderDiagnostics();
}

async function loadOlderEvents() {
  if (!rawBefore || !viewing) return;
  const response = await fetch("/api/sessions/" + encodeURIComponent(viewing)
    + "/events?before=" + encodeURIComponent(rawBefore) + "&limit=1000");
  if (!response.ok) return;
  const data = await response.json();
  const wrap = rawBody.closest(".raw-table-wrap");
  const beforeHeight = wrap ? wrap.scrollHeight : 0;
  rawEvents = [...(data.events || []), ...rawEvents];
  rawHasMore = Boolean(data.truncated);
  rawBefore = data.next_before || null;
  renderRaw();
  if (wrap) wrap.scrollTop += wrap.scrollHeight - beforeHeight;
}

async function loadTrace(sessionId, options = {}) {
  if (!sessionId) {
    traceData = null;
    rawEvents = [];
    renderTrace();
    return;
  }
  const requestId = ++traceRequestId;
  const liveEventsDue = options.live && (Date.now() - lastRawFetchAt > 2500);
  const needEvents = options.force || !options.live || !rawEvents.length || liveEventsDue;
  traceMeta.textContent = "加载中…";
  try {
    const responses = await Promise.all([
      fetch("/api/sessions/" + encodeURIComponent(sessionId) + "/trajectory"),
      needEvents ? fetch("/api/sessions/" + encodeURIComponent(sessionId)
        + "/events?limit=3000") : Promise.resolve(null)
    ]);
    if (requestId !== traceRequestId) return;
    if (!responses[0].ok) throw new Error("HTTP " + responses[0].status);
    const trajectory = await responses[0].json();
    if (requestId !== traceRequestId) return;
    traceData = trajectory;
    if (responses[1]) {
      if (!responses[1].ok) throw new Error("HTTP " + responses[1].status);
      const events = await responses[1].json();
      lastRawFetchAt = Date.now();
      rawEvents = events.events || [];
      rawHasMore = Boolean(events.truncated);
      rawBefore = events.next_before || null;
    }
    renderTrace();
  } catch (error) {
    if (requestId !== traceRequestId) return;
    traceMeta.textContent = "轨迹不可用：" + error;
  }
}

function renderTrace() {
  if (!traceData) {
    if (traceMeta) traceMeta.textContent = "没有轨迹";
    if (diagSummary) diagSummary.replaceChildren();
    if (diagList) diagList.replaceChildren();
    if (diagToggle) diagToggle.textContent = "诊断 (0)";
    return;
  }
  traceTurnMap = new Map();
  traceCallMap = new Map();
  for (const run of traceData.runs || []) {
    for (const turn of run.turns || []) {
      traceTurnMap.set(run.run_id + ":" + turn.turn_id, turn.turn);
      for (const tool of turn.tools || [])
        traceCallMap.set(run.run_id + ":" + tool.call_id, tool.ordinal);
    }
  }
  traceFlagCalls = new Set();
  for (const item of allTools())
    if (flagOf(item.tool.output_preview)) traceFlagCalls.add(item.tool.call_id);
  traceTurnKinds = new Map();
  for (const event of rawEvents) {
    const key = String(event.run_id || "") + ":" + String(event.turn_id || "");
    let kinds = traceTurnKinds.get(key);
    if (!kinds) {
      kinds = new Set();
      traceTurnKinds.set(key, kinds);
    }
    kinds.add(String(event.kind || ""));
  }
  traceCtf = buildChallenges();
  renderMetrics(traceCtf);
  renderDiagSummary(traceCtf);
  const left = document.querySelector(".trace-left");
  const leftAtBottom = left
    ? left.scrollTop + left.clientHeight >= left.scrollHeight - 24 : false;
  const leftTop = left ? left.scrollTop : 0;
  renderTimeline(traceCtf);
  if (left) left.scrollTop = leftAtBottom ? left.scrollHeight : leftTop;
  renderRaw();
  renderDiagnostics();
  const runs = (traceData.runs || []).length;
  let turns = 0;
  for (const run of traceData.runs || []) turns += (run.turns || []).length;
  traceMeta.textContent = runs + " 个运行 · " + turns + " 轮 · "
    + rawEvents.length + " 事件";
}

if (diagToggle && diagPanel)
  diagToggle.addEventListener("click", () => diagPanel.classList.toggle("collapsed"));
if (diagErrorsOnly)
  diagErrorsOnly.addEventListener("change", renderDiagnostics);

function scheduleTrace() {
  clearTimeout(traceTimer);
  traceTimer = setTimeout(() => {
    if (currentView === "trace") loadTrace(viewing || activeSession, {live: true});
  }, 900);
}
"""
