"""Router status tab for the local chat console."""

ROUTER_JS = r"""
let routerState = {status: {}, board: {}};
let routerTimer = null;
let routerSelected = null;
let routerDetailRequest = 0;

function routerText(value, fallback = "—") {
  if (value === null || value === undefined || value === "") return fallback;
  return String(value);
}

function routerAge(seconds) {
  if (seconds === null || seconds === undefined) return "—";
  const value = Number(seconds);
  if (!Number.isFinite(value)) return "—";
  if (value < 60) return value.toFixed(1) + "s";
  return Math.floor(value / 60) + "m " + Math.floor(value % 60) + "s";
}

function routerWorkTime(seconds) {
  const value = Math.max(0, Math.floor(Number(seconds) || 0));
  if (value < 60) return value + " 秒";
  if (value < 3600) {
    const minutes = Math.floor(value / 60);
    const rest = value % 60;
    return rest ? minutes + " 分 " + rest + " 秒" : minutes + " 分";
  }
  const hours = Math.floor(value / 3600);
  const minutes = Math.floor((value % 3600) / 60);
  return minutes ? hours + " 小时 " + minutes + " 分" : hours + " 小时";
}

function routerStatusBadge(status) {
  if (status.running && status.task_finished) return ["已完赛，值守中", "warn"];
  if (status.running) return ["运行中", "good"];
  if (status.halted) return ["已停止：" + status.halted, "bad"];
  if (status.reason === "router_status_missing") return ["未启动", "warn"];
  if (status.reason === "watchdog_recovering" ||
      status.reason === "watchdog_starting")
    return ["看门狗恢复中", "warn"];
  return ["未运行：" + (status.reason || "stale"), "warn"];
}

function routerMetric(label, value, cls = "") {
  const box = document.createElement("div");
  box.className = "router-metric";
  const em = document.createElement("em");
  em.textContent = label;
  const b = document.createElement("b");
  b.textContent = value;
  if (cls) b.className = cls;
  box.append(em, b);
  return box;
}

function renderRouter(data) {
  routerState = data || {status: {}, board: {}};
  const status = routerState.status || {};
  const board = routerState.board || {};
  const badge = document.querySelector("#routerBadge");
  if (badge) {
    const [text, cls] = routerStatusBadge(status);
    badge.textContent = text;
    badge.className = "router-badge " + cls;
  }
  const metrics = document.querySelector("#routerMetrics");
  if (metrics) {
    const workers = status.workers || [];
    const active = workers.filter((item) => item.state !== "reserve").length;
    metrics.replaceChildren(
      routerMetric("PID", routerText(status.pid)),
      routerMetric("看门狗",
        (status.watchdog || {}).alive
          ? "在线 · 启动 " + routerText((status.watchdog || {}).restarts, "0")
          : "离线",
        (status.watchdog || {}).alive ? "good" : "warn"),
      routerMetric("Tick", routerText(status.tick, "0")),
      routerMetric("活跃槽", `${status.active_leases || 0}/${status.active_slots || 0}`),
      routerMetric("Worker", `${active}/${status.max_workers || workers.length || 0}`),
      routerMetric("侦察", routerText(status.scouts, "0")),
      routerMetric("题板已解", routerText((status.counts || {}).solved, "0"), "good"),
      routerMetric("本轮验证", routerText((status.metrics || {}).solved, "0")),
      routerMetric("已关闭", routerText((status.metrics || {}).closed, "0")),
      routerMetric("运行时长", routerAge(status.uptime_seconds)),
    );
  }
  const pathBox = document.querySelector("#routerPaths");
  if (pathBox) {
    pathBox.textContent = "board: " + routerText(status.db_path || board.db_path)
      + " · status: " + routerText(status.status_path)
      + (board.available === false ? " · 题板不可读" : "");
  }
  renderRouterPlatform(routerState.platform || {}, status);
  renderRouterDependencies(status.dependencies || []);
  renderRouterWorkers(status.workers || []);
  if (typeof ctfTraceSyncWorkers === "function") {
    ctfTraceSyncWorkers(status.workers || []);
  }
  if (typeof refreshCtfTrace === "function"
      && (typeof currentView === "undefined" || currentView === "router")) {
    refreshCtfTrace();
  }
  renderRouterBoard(board.challenges || []);
  refreshRouterExternal();
  if (routerSelected) refreshRouterWorkerDetail();
}

function renderRouterPlatform(platform, status) {
  const configured = platform.configured !== false;
  const running = !!status.running;
  // The CTF Mode tab and the badge pulse while the router really runs.
  const tab = document.querySelector('[data-view=router]');
  if (tab) tab.classList.toggle("live", running);
  const badge = document.querySelector("#routerBadge");
  if (badge) badge.classList.toggle("live", running);
  const health = document.querySelector("#routerHealth");
  if (health) {
    const state = platform.health || {};
    health.textContent = state.reason ? "平台：" + state.reason : "";
    health.className = state.ok === false ? "muted bad-text" : "muted";
  }
  const setup = document.querySelector("#routerPlatformSetup");
  if (setup) {
    setup.hidden = configured;
    if (!configured) {
      const urlInput = document.querySelector("#routerPlatformUrl");
      if (urlInput && !urlInput.value) urlInput.value = platform.base_url || "";
      const competition = document.querySelector("#routerCompetitionId");
      if (competition && !competition.value) {
        competition.value = platform.competition_id || "";
      }
      const missing = document.querySelector("#routerPlatformMissing");
      if (missing) {
        const names = platform.missing || [];
        missing.textContent = names.length ? "缺少：" + names.join("、") : "凭据不完整";
      }
    }
  }
  const editor = document.querySelector("#routerEnvEditor");
  if (editor && !editor.dataset.loaded) {
    editor.dataset.loaded = "1";
    loadRouterEnv();
  }
  const startButton = document.querySelector("#routerStart");
  if (startButton) startButton.hidden = !configured || running;
}

function routerEnvRow(key, value, secret, set) {
  const row = document.createElement("div");
  row.className = "router-env-row";
  const keyInput = document.createElement("input");
  keyInput.value = key || "";
  keyInput.placeholder = "KEY";
  const valueInput = document.createElement("input");
  if (secret) {
    valueInput.type = "password";
    valueInput.placeholder = set ? "已设置（留空保持不变）" : "未设置";
    valueInput.dataset.secret = "1";
  } else {
    valueInput.value = value || "";
    valueInput.placeholder = "VALUE";
  }
  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "ghost";
  remove.textContent = "删除";
  remove.addEventListener("click", () => {
    row.dataset.remove = "1";
    row.hidden = true;
  });
  row.append(keyInput, valueInput, remove);
  return row;
}

async function loadRouterEnv() {
  const box = document.querySelector("#routerEnvList");
  if (!box) return;
  const response = await fetch("/api/env", {cache: "no-store"});
  if (!response.ok) return;
  const payload = await response.json();
  box.replaceChildren();
  for (const entry of payload.entries || []) {
    box.append(routerEnvRow(entry.key, entry.value, entry.secret, entry.set));
  }
}

async function saveRouterEnv() {
  const message = document.querySelector("#routerEnvMessage");
  const rows = Array.from(document.querySelectorAll("#routerEnvList .router-env-row"));
  const values = {};
  const remove = [];
  for (const row of rows) {
    const inputs = row.querySelectorAll("input");
    const key = (inputs[0] ? inputs[0].value : "").trim();
    if (!key) continue;
    if (row.dataset.remove === "1") {
      remove.push(key);
      continue;
    }
    const value = inputs[1] ? inputs[1].value : "";
    if (inputs[1] && inputs[1].dataset.secret === "1" && !value) continue;
    values[key] = value;
  }
  if (message) message.textContent = "正在保存…";
  try {
    const response = await fetch("/api/env", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({values, remove}),
    });
    const payload = await response.json();
    if (!response.ok || payload.ok === false) {
      if (message) message.textContent = "失败：" + (payload.error || "未知错误");
      return;
    }
    if (message) message.textContent = "已保存到 .env";
    await loadRouterEnv();
  } catch (error) {
    if (message) message.textContent = "失败：" + error;
  }
}

function routerDirectiveTarget() {
  // The commander listens on the router; a worker listens on the mailbox
  // named after the challenge it is working on.
  const worker = (typeof routerSelected !== "undefined") ? routerSelected : null;
  if (worker && worker.challenge_code) return worker.challenge_code;
  return "router";
}

function renderRouterDirectiveTarget() {
  const hint = document.querySelector("#routerDirectiveTarget");
  if (!hint) return;
  const worker = (typeof routerSelected !== "undefined") ? routerSelected : null;
  hint.textContent = worker && worker.challenge_code
    ? "在 CTF Mode 里输入会发送给选中的 worker：" + worker.challenge_code
    : "在 CTF Mode 里输入会发送给指挥官";
}

async function deliverRouterDirective(text) {
  // Put the operator's own words in front of the commander, or in front of
  // the worker they picked. They read them as an instruction that outranks
  // their own plan.
  const body = String(text || "").trim();
  if (!body) return false;
  const target = routerDirectiveTarget();
  const message = document.querySelector("#routerDirectiveMessage");
  const who = target === "router" ? "指挥官" : target;
  if (message) message.textContent = "正在发送给" + who + "…";
  try {
    const response = await fetch("/api/router/directive", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({text: body, target}),
    });
    const payload = await response.json();
    if (!response.ok || payload.ok === false) {
      if (message) {
        message.textContent = "未能发送给" + who + "：" + (payload.error || "未知错误");
      }
      return false;
    }
    if (message) message.textContent = "已发送给" + who + "，它会在下一次思考时采纳";
    return true;
  } catch (error) {
    if (message) message.textContent = "未能发送给" + who + "：" + error;
    return false;
  }
}

async function submitRouterPlatform() {
  const message = document.querySelector("#routerPlatformMessage");
  const tokenInput = document.querySelector("#routerPlatformToken");
  const body = {
    token: tokenInput ? tokenInput.value : "",
    competition: (document.querySelector("#routerCompetitionId") || {}).value || "",
    platform_url: (document.querySelector("#routerPlatformUrl") || {}).value || "",
  };
  if (message) message.textContent = "正在保存并启动…";
  try {
    const response = await fetch("/api/router/platform", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body),
    });
    const payload = await response.json();
    if (!response.ok || payload.ok === false) {
      if (message) message.textContent = "失败：" + (payload.error || "未知错误");
      return;
    }
    if (tokenInput) tokenInput.value = "";
    if (message) {
      const probe = payload.probe || {};
      message.textContent = probe.ok === false
        ? "已保存，但 " + (probe.reason || "平台拒绝了该令牌") + "，Router 可能起不来"
        : "已保存，Router 正在启动…";
    }
    await refreshRouter();
  } catch (error) {
    if (message) message.textContent = "失败：" + error;
  }
}

async function startRouterFromConsole() {
  const message = document.querySelector("#routerStartMessage");
  if (message) message.textContent = "正在启动…";
  try {
    const response = await fetch("/api/router/start", {method: "POST"});
    const payload = await response.json();
    if (!response.ok || payload.ok === false) {
      if (message) message.textContent = "失败：" + (payload.error || "未知错误");
      return;
    }
    if (message) message.textContent = "已启动，正在等待首个 tick…";
    await refreshRouter();
  } catch (error) {
    if (message) message.textContent = "失败：" + error;
  }
}

function renderRouterDependencies(dependencies) {
  const box = document.querySelector("#routerDependencies");
  if (!box) return;
  box.replaceChildren();
  if (!dependencies.length) {
    const empty = document.createElement("span");
    empty.className = "muted";
    empty.textContent = "平台未提供题目依赖；当前按独立题目调度。";
    box.append(empty);
    return;
  }
  for (const item of dependencies) {
    const chip = document.createElement("span");
    chip.className = "router-dependency";
    const code = document.createElement("b");
    code.textContent = item.challenge;
    chip.append(code, " ← " + (item.requires || []).join(", "));
    box.append(chip);
  }
}

let routerExternalCollapsed = false;

function renderRouterExternal(data) {
  const box = document.querySelector("#routerExternal");
  if (!box) return;
  box.replaceChildren();
  const sections = data?.sections || [];
  if (!sections.length) {
    const empty = document.createElement("div");
    empty.className = "external-empty";
    empty.textContent = "暂无外置笔记；Worker 启动后会生成 notes/ 与 ledger.md。";
    box.append(empty);
    return;
  }
  for (const section of sections) {
    const details = document.createElement("details");
    details.open = !routerExternalCollapsed;
    const summary = document.createElement("summary");
    summary.textContent = `${section.challenge_code} · ${section.worker_id} · ${section.mode}`;
    details.append(summary);
    const pre = document.createElement("pre");
    pre.textContent = [
      section.notes ? "== notes ==\n" + section.notes : "",
      section.ledger ? "== ledger ==\n" + section.ledger : "",
    ].filter(Boolean).join("\n\n") || "暂无内容";
    details.append(pre);
    box.append(details);
  }
}

async function refreshRouterExternal() {
  const box = document.querySelector("#routerExternal");
  if (!box) return;
  try {
    const response = await fetch("/api/router/external", {cache: "no-store"});
    if (!response.ok) return;
    renderRouterExternal(await response.json());
  } catch (_) {
    // The router or a worker may be between writes.
  }
}

function renderRouterWorkers(workers) {
  const box = document.querySelector("#routerWorkers");
  if (!box) return;
  box.replaceChildren();
  if (!workers.length) {
    const empty = document.createElement("div");
    empty.className = "muted";
    empty.textContent = "Router 未运行，暂无 worker。";
    box.append(empty);
    return;
  }
  for (const worker of workers) {
    const card = document.createElement("div");
    card.className = "router-worker " + (
      worker.state === "running" ? "running" :
      worker.state === "scouting" ? "scouting" :
      worker.state === "local" ? "local" : "reserve");
    if (routerSelected && routerSelected.worker_id === worker.worker_id) {
      card.classList.add("selected");
    }
    card.title = "点击查看该 Worker 的对话、日志和 Router 联动";
    card.addEventListener("click", () => selectRouterWorker(worker));
    const head = document.createElement("div");
    head.className = "router-worker-head";
    const name = document.createElement("strong");
    name.textContent = worker.worker_id;
    const state = document.createElement("span");
    state.textContent = worker.state === "running" ? "解题中" :
      worker.state === "scouting" ? "侦察中" :
      worker.state === "local" ? "本地解题" :
      worker.state === "starting" ? "启动中" :
      worker.state === "exited" ? "已退出" : "机动";
    head.append(name, state);
    const challenge = document.createElement("div");
    challenge.className = "router-worker-challenge";
    challenge.textContent = worker.challenge_code || "待命";
    const meta = document.createElement("div");
    meta.className = "router-worker-meta";
    const identity = worker.intent_id
      ? "intent " + worker.intent_id.slice(0, 10)
      : "pid " + routerText(worker.pid);
    meta.textContent = identity + " · 累计 " + routerWorkTime(worker.work_seconds);
    card.append(head, challenge, meta);
    box.append(card);
  }
}

function selectRouterWorker(worker) {
  routerSelected = {
    worker_id: worker.worker_id,
    challenge_code: worker.challenge_code || "",
  };
  if (typeof ctfTraceSelectWorker === "function") {
    ctfTraceSelectWorker(worker.worker_id);
  }
  renderRouterWorkers(routerState.status?.workers || []);
  renderRouterDirectiveTarget();
  const detail = document.querySelector("#routerWorkerDetail");
  if (detail) detail.hidden = false;
  refreshRouterWorkerDetail();
  if (typeof ctfThinkPoll === "function") ctfThinkPoll();
}

async function refreshRouterWorkerDetail() {
  if (!routerSelected) return;
  const selected = routerSelected;
  const request = ++routerDetailRequest;
  const params = new URLSearchParams({
    worker_id: selected.worker_id,
    challenge: selected.challenge_code || "",
    limit: "120",
  });
  try {
    const response = await fetch("/api/router/worker?" + params.toString(),
                                 {cache: "no-store"});
    if (!response.ok || request !== routerDetailRequest) return;
    renderRouterWorkerDetail(await response.json());
  } catch (_) {
    // The worker may exit between the status poll and this request.
  }
}

function renderRouterWorkerDetail(data) {
  const panel = document.querySelector("#routerWorkerDetail");
  if (!panel) return;
  panel.hidden = false;
  const worker = data.worker || routerSelected || {};
  const title = document.querySelector("#routerDetailTitle");
  const state = document.querySelector("#routerDetailState");
  const meta = document.querySelector("#routerDetailMeta");
  if (title) title.textContent = routerText(worker.worker_id, "worker");
  if (state) state.textContent = routerText(worker.state, "unknown");
  if (meta) {
    meta.textContent = [
      "challenge=" + routerText(worker.challenge_code),
      "mode=" + routerText(worker.mode),
      "intent=" + routerText(worker.intent_id),
      "pid=" + routerText(worker.pid),
      "work_dir=" + routerText(worker.work_dir),
    ].join(" · ");
  }
  renderRouterWorkerSummary(worker.summary || {});
  renderRouterWorkerStats(data.stats || {});
  const conversation = document.querySelector("#routerConversation");
  if (conversation) {
    conversation.replaceChildren();
    const messages = data.conversation || [];
    if (!messages.length) {
      const empty = document.createElement("div");
      empty.className = "muted";
      empty.textContent = data.available === false
        ? "暂时读不到该 Worker：" + routerText(data.reason)
        : "暂无对话消息。";
      conversation.append(empty);
    } else {
      for (const message of messages) {
        const turn = document.createElement("div");
        turn.className = "turn";
        const role = document.createElement("b");
        role.textContent = (message.phase || message.role || message.source || "?")
          + (message.ordinal !== undefined ? " · #" + message.ordinal : "");
        const text = document.createElement("span");
        text.textContent = message.content || "";
        turn.append(role, text);
        conversation.append(turn);
      }
      conversation.scrollTop = conversation.scrollHeight;
    }
  }
  const log = document.querySelector("#routerWorkerLog");
  if (log) {
    const parts = [];
    if (data.worker_log) parts.push("== worker.log ==\n" + data.worker_log);
    if (data.notes) parts.push("== notes.md ==\n" + data.notes);
    if (data.ledger) parts.push("== ledger.md ==\n" + data.ledger);
    log.textContent = parts.join("\n\n") || "暂无日志。";
    log.scrollTop = log.scrollHeight;
  }
  renderRouterEventRows(
    document.querySelector("#routerRelatedEvents"), data.related_events || []);
}

function routerStat(label, value) {
  const box = document.createElement("span");
  box.className = "router-stat";
  box.append(label);
  const b = document.createElement("b");
  b.textContent = routerText(value, "—");
  box.append(b);
  return box;
}

function renderRouterWorkerStats(stats) {
  const box = document.querySelector("#routerWorkerStats");
  if (!box) return;
  box.replaceChildren(
    routerStat("尝试", stats.attempts),
    routerStat("命令", stats.commands),
    routerStat("命令失败", stats.command_failures),
    routerStat("重试", stats.retries),
    routerStat("输入 token", stats.input_tokens),
    routerStat("输出 token", stats.output_tokens),
    routerStat("TTFT", stats.ttft_seconds === null || stats.ttft_seconds === undefined
      ? "—" : stats.ttft_seconds + "s"),
    routerStat("压缩", stats.compressions),
    routerStat("上下文峰值", stats.context_peak_tokens || "—"),
  );
}

function renderRouterWorkerSummary(summary) {
  const box = document.querySelector("#routerWorkerSummary");
  if (!box) return;
  box.replaceChildren();
  if (!summary.challenge_code) {
    const idle = document.createElement("div");
    idle.className = "summary-line";
    idle.textContent = "该 Worker 当前处于机动/待命状态；有开放题时会自动转为侦察或解题。";
    box.append(idle);
    return;
  }
  const lines = [
    ["题目", summary.challenge_code + " " + (summary.name || "")],
    ["场景", summary.scenario || summary.description || "—"],
    ["思路", summary.hypothesis || "—"],
    ["技术", summary.technique || "—"],
    ["工具", (summary.tools || []).join(", ") || "—"],
    ["尝试", `${summary.attempts || 0} 次报告 · ${summary.tool_calls || 0} 次工具调用`],
    ["事实", (summary.facts || []).slice(-4).join(" | ") || "—"],
    ["最近", summary.last_summary || "—"],
  ];
  for (const [label, text] of lines) {
    const line = document.createElement("div");
    line.className = "summary-line";
    const b = document.createElement("b");
    b.textContent = label;
    const span = document.createElement("span");
    span.textContent = text;
    line.append(b, span);
    box.append(line);
  }
}

function renderRouterEventRows(box, events) {
  if (!box) return;
  box.replaceChildren();
  if (!events.length) {
    const empty = document.createElement("div");
    empty.className = "muted";
    empty.textContent = "暂无联动事件。";
    box.append(empty);
    return;
  }
  for (const event of events.slice(-80)) {
    const row = document.createElement("div");
    row.className = "router-event";
    const seq = document.createElement("span");
    seq.className = "mono";
    seq.textContent = "#" + event.seq;
    const kind = document.createElement("strong");
    kind.textContent = event.kind;
    const detail = document.createElement("span");
    const payload = event.payload || {};
    detail.textContent = [
      payload.challenge_code,
      payload.worker_id,
      payload.action,
      payload.status,
      payload.reason,
    ].filter(Boolean).join(" · ") || "—";
    row.append(seq, kind, detail);
    box.append(row);
  }
  box.scrollTop = box.scrollHeight;
}

function renderRouterBoard(challenges) {
  const body = document.querySelector("#routerBoardBody");
  if (!body) return;
  body.replaceChildren();
  if (!challenges.length) {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = 8;
    cell.className = "muted";
    cell.textContent = "题板为空或 Router 未启动。";
    row.append(cell);
    body.append(row);
    return;
  }
  for (const item of challenges) {
    const row = document.createElement("tr");
    const scheduling = item.scheduling || {};
    const schedule = scheduling.mode === "local"
      ? "本地 · 可抢占"
      : scheduling.mode === "interactive"
        ? "交互 · 占槽"
        : "—";
    const values = [
      item.code, item.difficulty,
      `${item.correct_flags || 0}/${item.flag_count || 0}`,
      item.status, item.container_status,
      item.assigned_worker || "—", item.lease_id || "—", schedule,
    ];
    for (const [index, value] of values.entries()) {
      const cell = document.createElement("td");
      cell.textContent = routerText(value);
      if (index === 0) cell.className = "mono";
      if (index === 3) cell.className = "router-state-" + String(value || "");
      if (index === 7 && scheduling.reason) {
        cell.title = scheduling.reason;
        cell.className = scheduling.preemptible ? "router-local" : "router-slot";
      }
      row.append(cell);
    }
    body.append(row);
  }
}

async function refreshRouter() {
  try {
    const response = await fetch("/api/router/status", {cache: "no-store"});
    if (!response.ok) return;
    renderRouter(await response.json());
  } catch (_) {
    // The Router may be stopped while the page is open.
  }
}

function startRouterPolling() {
  if (routerTimer !== null) return;
  refreshRouter();
  routerTimer = setInterval(refreshRouter, 2000);
}

function stopRouterPolling() {
  if (routerTimer === null) return;
  clearInterval(routerTimer);
  routerTimer = null;
}

document.querySelector("#routerRefresh")?.addEventListener("click", refreshRouter);
document.querySelector("#routerPlatformSave")?.addEventListener("click", submitRouterPlatform);
document.querySelector("#routerStart")?.addEventListener("click", startRouterFromConsole);
document.querySelector("#routerEnvSave")?.addEventListener("click", saveRouterEnv);
document.querySelector("#routerEnvAdd")?.addEventListener("click", () => {
  const box = document.querySelector("#routerEnvList");
  if (box) box.append(routerEnvRow("", "", false, false));
});
document.querySelector("#routerExternalToggle")?.addEventListener("click", () => {
  const card = document.querySelector(".ctf-external-card");
  const panel = document.querySelector("#routerExternal");
  routerExternalCollapsed = !routerExternalCollapsed;
  card?.classList.toggle("collapsed", routerExternalCollapsed);
  if (panel) panel.hidden = routerExternalCollapsed;
  if (!routerExternalCollapsed) refreshRouterExternal();
});
"""
