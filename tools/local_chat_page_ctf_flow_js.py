"""Flow renderers for commander cycles and challenge dispatch history."""

CTF_FLOW_JS = r"""
function ctfFlowActive() {
  return ctfTraceState.mode === "rows"
    && (ctfTraceState.source === "commander"
        || ctfTraceState.source === "dispatch"
        || ctfTraceState.source === "worker");
}

function ctfFlowNode(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function ctfFlowSection(label, children) {
  const section = document.createElement("div");
  section.className = "ctf-flow-section";
  section.append(ctfFlowNode("span", "ctf-flow-label", label));
  for (const child of children || []) {
    if (child) section.append(child);
  }
  return section;
}

function ctfFlowDetails(summaryText, value) {
  const details = document.createElement("details");
  details.className = "ctf-flow-json";
  const summary = document.createElement("summary");
  summary.textContent = summaryText || "JSON";
  const pre = document.createElement("pre");
  pre.textContent = typeof value === "string"
    ? value : JSON.stringify(value || {}, null, 2);
  details.append(summary, pre);
  return details;
}

function ctfFlowWorkerChip(workerId) {
  const value = String(workerId || "").trim();
  if (!value) return document.createTextNode("");
  const chip = document.createElement("button");
  chip.type = "button";
  chip.className = "ctf-flow-worker";
  chip.textContent = value;
  chip.addEventListener("click", (event) => {
    event.stopPropagation();
    if (typeof ctfTraceSelectWorker === "function") {
      ctfTraceSelectWorker(value);
    }
  });
  return chip;
}

function ctfFlowChip(text) {
  return ctfFlowNode("span", "ctf-flow-chip", text);
}

function ctfFlowCommanderCycles(events) {
  const cycles = [];
  let current = null;
  for (const event of events) {
    const type = String(event.type || "");
    if (type === "commander_requested" || current === null) {
      current = {tick: event.data?.tick ?? null,
                 request: type === "commander_requested" ? event : null,
                 responses: [], merges: [], directives: [],
                 applied: [], messages: [], failures: []};
      cycles.push(current);
      if (type === "commander_requested") continue;
    }
    if (type === "router_commander") current.responses.push(event);
    else if (type === "router_commander_merge") current.merges.push(event);
    else if (type === "router_directive"
             || type === "router_directive_failed") {
      current.directives.push(event);
    } else if (type === "router_decision") current.applied.push(event);
    else if (type === "router_worker_message"
             || type === "router_worker_message_failed") {
      current.messages.push(event);
    } else if (type === "router_commander_failed") {
      current.failures.push(event);
    }
  }
  return cycles;
}

function ctfFlowCommanderHead(cycle) {
  const data = cycle.responses[cycle.responses.length - 1]?.data || {};
  const usage = data.usage || {};
  const tokens = usage.total_tokens ?? usage.prompt_tokens;
  const parts = ["Tick " + (cycle.tick ?? "—"), data.model || "指挥官"];
  if (data.duration_seconds !== null && data.duration_seconds !== undefined) {
    parts.push(ctfTraceDuration(data.duration_seconds));
  }
  if (tokens !== null && tokens !== undefined) parts.push(tokens + " tokens");
  parts.push((data.decisions || []).length + " 条建议");
  return parts.join(" · ");
}

function ctfFlowRenderCommander(box) {
  const cycles = ctfFlowCommanderCycles(ctfTraceVisibleEvents());
  box.replaceChildren();
  if (!cycles.length) {
    box.append(ctfFlowNode("div", "ctf-trace-empty",
      "还没有指挥官决策；开启指挥官并等待下一次裁决。"));
    return;
  }
  cycles.forEach((cycle, index) => {
    const card = document.createElement("details");
    card.className = "ctf-flow-cycle";
    card.open = index === cycles.length - 1;
    if (cycle.failures.length) card.dataset.error = "true";
    card.append(ctfFlowNode("summary", "", ctfFlowCommanderHead(cycle)));

    if (cycle.request) {
      const request = cycle.request.data || {};
      const brief = request.brief || {};
      const queue = (brief.queue || []).join(", ") || "—";
      const board = brief.board || {};
      const updates = (brief.worker_messages || []).map((item) =>
        (item.challenge_code || item.worker_id || "") + ": "
        + (item.text || item.message || ""));
      card.append(ctfFlowSection("输入简报", [
        ctfFlowNode("div", "ctf-flow-text",
          "题板 " + JSON.stringify(board) + " · 队列 " + queue),
        ...updates.map((text) =>
          ctfFlowNode("div", "ctf-flow-line", "Worker 来信 · " + text)),
        ctfFlowDetails("完整简报 JSON", brief),
        ctfFlowDetails("系统提示", request.system_prompt || ""),
      ]));
    }
    if (cycle.messages.length) {
      const lines = cycle.messages.map((event) => {
        const data = event.data || {};
        return ctfFlowNode("div", "ctf-flow-line",
          "Worker 来信 · " + (data.challenge_code || data.worker_id || "")
          + " · " + (data.text || data.message || data.error || ""));
      });
      card.append(ctfFlowSection("执行中回报", lines));
    }
    if (cycle.responses.length) {
      for (const response of cycle.responses) {
        const data = response.data || {};
        const children = [
          ctfFlowNode("div", "ctf-flow-text ctf-flow-thought",
                      data.thought || "—"),
        ];
        if (data.reasoning) {
          children.push(ctfFlowDetails("推理原文", data.reasoning));
        }
        if (data.content) {
          children.push(ctfFlowDetails("模型原始回复", data.content));
        }
        if (data.usage && Object.keys(data.usage).length) {
          children.push(ctfFlowDetails("Token 用量", data.usage));
        }
        card.append(ctfFlowSection("思考", children));
        const decisions = data.decisions || [];
        if (decisions.length) {
          const chips = decisions.map((decision) => ctfFlowChip(
            (decision.action || "?") + " · "
            + (decision.challenge_code || decision.target || "")
            + (decision.reason ? " · " + decision.reason : "")));
          card.append(ctfFlowSection("建议决策", chips));
        }
        card.append(ctfFlowSection("响应 JSON", [
          ctfFlowDetails("展开原始响应", data),
        ]));
      }
    } else if (cycle.request && !cycle.failures.length) {
      card.append(ctfFlowSection("思考", [
        ctfFlowNode("div", "ctf-flow-text", "等待模型响应…"),
      ]));
    }
    for (const merge of cycle.merges) {
      const data = merge.data || {};
      const chips = [
        ...(data.accepted || []).map((item) => ctfFlowChip(
          "接受 " + (item.action || "") + " · "
          + (item.challenge_code || "")
          + (item.reason ? " · " + item.reason : ""))),
        ...(data.rejected || []).map((item) => ctfFlowChip(
          "拒绝 " + (item.action || "") + " · "
          + (item.challenge_code || "")
          + " · " + (item.reason_rejected || item.reason || ""))),
      ];
      card.append(ctfFlowSection("规则合并", [
        ...chips, ctfFlowDetails("合并 JSON", data),
      ]));
    }
    if (cycle.applied.length) {
      const lines = cycle.applied.map((event) => {
        const data = event.data || {};
        return ctfFlowNode("div", "ctf-flow-line",
          "执行 " + (data.action || "") + " · "
          + (data.challenge_code || "")
          + (data.reason ? " · " + data.reason : ""));
      });
      card.append(ctfFlowSection("实际动作", lines));
    }
    if (cycle.directives.length) {
      const lines = cycle.directives.map((event) => {
        const data = event.data || {};
        const line = document.createElement("div");
        line.className = "ctf-flow-line";
        line.append(document.createTextNode(
          "投递 " + (data.action || "") + " → "));
        line.append(ctfFlowWorkerChip(
          data.worker_id || data.challenge_code || ""));
        if (data.reason) {
          line.append(document.createTextNode(" · " + data.reason));
        }
        line.append(ctfFlowDetails("JSON", data));
        return line;
      });
      card.append(ctfFlowSection("已投递", lines));
    }
    for (const failure of cycle.failures) {
      const data = failure.data || {};
      card.append(ctfFlowSection("失败", [
        ctfFlowNode("div", "ctf-flow-text ctf-flow-thought",
                    data.error || "指挥官调用失败"),
        ctfFlowDetails("失败 JSON", data),
      ]));
    }
    box.append(card);
  });
  if (ctfTraceState.follow) box.scrollTop = box.scrollHeight;
}

const CTF_FLOW_LABELS = {
  challenge_assigned: "分配", worker_started: "启动",
  worker_report: "报告", worker_stopped: "停止",
  worker_restart_limit: "重启上限", handoff: "换人",
  challenge_reassigned: "换人", task_resumed: "续跑",
  task_finished: "结束", flag_candidate: "FLAG",
  flag_correct: "FLAG", router_decision: "判定",
  router_directive: "指令", router_directive_failed: "指令失败",
  router_worker_message: "来信", router_worker_message_failed: "来信失败",
};

function ctfFlowDispatchText(event) {
  const data = event.data || {};
  const type = String(event.type || "");
  const worker = data.worker_id || data.to_worker || "";
  if (type === "challenge_assigned") {
    return "指派 · 预算 " + (data.budget_seconds || "?") + "s"
      + (data.difficulty ? " · " + data.difficulty : "")
      + (data.points !== undefined ? " · " + data.points + "分" : "");
  }
  if (type === "worker_started") {
    return "任务 · " + (data.mode || "solve")
      + (data.resume ? " · 续跑" : " · 新会话")
      + (data.hypothesis ? " · 假设 " + data.hypothesis : "")
      + (data.technique ? " · 技术 " + data.technique : "");
  }
  if (type === "worker_report") {
    return "回报 · " + (data.status || "")
      + (data.summary ? " · " + data.summary : "");
  }
  if (type === "worker_stopped") {
    return "停止 · " + (data.reason || data.status || "");
  }
  if (type === "handoff") {
    return "换人 " + (data.from_worker || "?") + " → "
      + (data.to_worker || "?") + " · " + (data.reason || "");
  }
  if (type === "router_decision") {
    return "判定 " + (data.action || "") + " · "
      + (data.reason || "");
  }
  if (type === "router_directive") {
    return "派发 " + (data.action || "") + " · "
      + (data.reason || "");
  }
  if (type === "router_worker_message") {
    return "来信 · " + (data.text || data.message || "");
  }
  if (type === "flag_candidate" || type === "flag_correct") {
    return "FLAG · " + (data.flag || data.value || data.question_id || "");
  }
  return event.summary || type;
}

function ctfFlowDispatchLine(event) {
  const data = event.data || {};
  const type = String(event.type || "");
  const line = document.createElement("div");
  line.className = "ctf-flow-line";
  line.append(ctfFlowNode("time", "", ctfTraceTime(event.time)));
  const lane = typeof ctfTraceDispatchLane === "function"
    ? ctfTraceDispatchLane(event) : 0;
  const badge = ctfFlowNode("span", "ctf-flow-badge",
                            CTF_FLOW_LABELS[type] || type);
  badge.dataset.lane = String(lane);
  line.append(badge);
  const worker = data.worker_id || data.to_worker || "";
  if (worker) line.append(ctfFlowWorkerChip(worker));
  line.append(document.createTextNode(ctfFlowDispatchText(event)));
  line.append(ctfFlowDetails("JSON", data));
  return line;
}

const ctfFlowWorkerCache = new Map();

async function ctfFlowHydrateWorker(workerId) {
  if (!workerId || ctfFlowWorkerCache.has(workerId)) return;
  ctfFlowWorkerCache.set(workerId, null);
  if (typeof fetch !== "function") return;
  try {
    const response = await fetch(
      "/api/router/worker?worker_id=" + encodeURIComponent(workerId),
      {cache: "no-store"});
    ctfFlowWorkerCache.set(workerId, response.ok
      ? ((await response.json()).worker || {}) : {});
  } catch (_error) {
    ctfFlowWorkerCache.set(workerId, {});
  }
  if (ctfTraceState.source === "dispatch") ctfFlowRender();
}

function ctfFlowRenderDispatch(box) {
  const groups = new Map();
  for (const event of ctfTraceVisibleEvents()) {
    const data = event.data || {};
    const code = String(data.challenge_code || data.code || "未命名挑战");
    if (!groups.has(code)) groups.set(code, []);
    groups.get(code).push(event);
  }
  const statusWorkers = (typeof routerState !== "undefined"
    && routerState?.status?.workers) || [];
  for (const worker of statusWorkers) {
    const code = String(worker.challenge_code || "");
    if (!code) continue;
    if (!groups.has(code)) groups.set(code, []);
  }
  const statusById = new Map(statusWorkers.map((worker) =>
    [worker.worker_id, worker]));
  const ordered = [...groups.entries()].sort((left, right) => {
    const lastLeft = left[1][left[1].length - 1]?.time || 0;
    const lastRight = right[1][right[1].length - 1]?.time || 0;
    return lastLeft - lastRight;
  });
  box.replaceChildren();
  if (!ordered.length) {
    box.append(ctfFlowNode("div", "ctf-trace-empty",
      "还没有调度记录；等待 Router 分配题目。"));
    return;
  }
  ordered.forEach(([code, events], index) => {
    const card = document.createElement("details");
    card.className = "ctf-flow-cycle";
    card.open = index >= ordered.length - 3;
    const eventWorkers = events.map((event) =>
      event.data?.worker_id || event.data?.to_worker).filter(Boolean);
    const liveWorkers = statusWorkers.filter((worker) =>
      String(worker.challenge_code || "") === code).map((worker) =>
      worker.worker_id);
    const workers = [...new Set([...eventWorkers, ...liveWorkers])];
    const latest = workers[workers.length - 1] || "";
    const detail = ctfFlowWorkerCache.get(latest) || {};
    const task = detail.technique ? " · " + detail.technique : "";
    card.append(ctfFlowNode("summary", "",
      code + " · " + events.length + " 事件 · "
      + (workers.join(" → ") || "无 worker") + task));
    for (const worker of workers) {
      if (ctfFlowWorkerCache.has(worker)) continue;
      ctfFlowHydrateWorker(worker);
    }
    if (workers.length) {
      const lines = workers.map((worker) => {
        const info = ctfFlowWorkerCache.get(worker) || {};
        const live = statusById.get(worker) || {};
        const line = document.createElement("div");
        line.className = "ctf-flow-line";
        line.append(ctfFlowWorkerChip(worker));
        if (info.hypothesis) {
          line.append(ctfFlowNode("span", "ctf-flow-text",
            "任务: " + String(info.hypothesis).slice(0, 240)));
        } else if (live.state || live.mode) {
          line.append(ctfFlowNode("span", "ctf-flow-text",
            "任务: " + (live.mode || "solve")
            + " · 状态 " + (live.state || "—")));
        } else {
          line.append(ctfFlowNode("span", "ctf-flow-text", "任务: 读取中…"));
        }
        if (info.technique) {
          line.append(ctfFlowChip("技术 " + info.technique));
        }
        if (info.tool_calls !== undefined) {
          line.append(ctfFlowChip("工具 " + info.tool_calls));
        }
        if (info.attempts !== undefined) {
          line.append(ctfFlowChip("尝试 " + info.attempts));
        }
        if (Array.isArray(info.commands) && info.commands.length) {
          line.append(ctfFlowDetails(
            "最近命令 (" + info.commands.length + ")",
            info.commands.slice(-8).join("\n")));
        }
        if (Array.isArray(info.tools) && info.tools.length) {
          line.append(ctfFlowDetails("用过的工具", info.tools.join(", ")));
        }
        return line;
      });
      card.append(ctfFlowSection("当前任务", lines));
    }
    card.append(ctfFlowSection("执行链",
      events.map(ctfFlowDispatchLine)));
    box.append(card);
  });
  if (ctfTraceState.follow) box.scrollTop = box.scrollHeight;
}

function ctfFlowWorkerTurns(rows) {
  const turns = new Map();
  for (const row of rows || []) {
    const key = row.turn === null || row.turn === undefined
      ? 0 : Number(row.turn);
    if (!turns.has(key)) turns.set(key, []);
    turns.get(key).push(row);
  }
  return [...turns.entries()].sort((left, right) => left[0] - right[0]);
}

function ctfFlowWorkerLine(row) {
  const data = row.data || {};
  const line = document.createElement("div");
  line.className = "ctf-flow-line";
  line.append(ctfFlowNode("time", "", ctfTraceTime(row.startedAt)));
  const kind = String(row.kind || "event");
  const badge = ctfFlowNode("span", "ctf-flow-badge",
                            ctfTraceKindLabel(kind));
  badge.dataset.lane = String(ctfTraceLaneOf(row, false));
  line.append(badge);
  const name = data.name || data.action || "";
  if (name) line.append(ctfFlowNode("b", "", name));
  if (data.arguments) {
    line.append(ctfFlowNode("code", "ctf-flow-text",
                            ctfTraceText(data.arguments)));
  }
  if (data.output_preview) {
    line.append(ctfFlowNode("span", "ctf-flow-text",
                            "→ " + data.output_preview));
  } else if (row.text) {
    line.append(ctfFlowNode("span", "ctf-flow-text", row.text));
  }
  if (row.timeSeconds !== null && row.timeSeconds !== undefined) {
    line.append(ctfFlowNode("span", "ctf-flow-chip",
                            ctfTraceDuration(row.timeSeconds)));
  }
  const detail = ctfFlowDetails("JSON", data);
  detail.dataset.flowKey = "row:" + String(row.rowId || row.sourceSeq || row.index);
  line.append(detail);
  return line;
}

function ctfFlowRenderWorker(box) {
  const workerId = String(ctfTraceState.workerId || "");
  const openTurns = new Map();
  const openDetails = new Map();
  for (const card of box.children) {
    if (card.dataset.flowWorker !== workerId || card.dataset.flowTurn === undefined)
      continue;
    openTurns.set(card.dataset.flowTurn, card.open);
    for (const detail of card.querySelectorAll(".ctf-flow-json[data-flow-key]"))
      openDetails.set(detail.dataset.flowKey, detail.open);
  }
  box.replaceChildren();
  if (!workerId) {
    box.append(ctfFlowNode("div", "ctf-trace-empty",
      "请先点击顶部 Worker 槽位，再查看它的执行流。"));
    return;
  }
  const turns = ctfFlowWorkerTurns(ctfTraceState.rows);
  if (!turns.length) {
    box.append(ctfFlowNode("div", "ctf-trace-empty", "暂无执行记录。"));
    return;
  }
  turns.forEach(([turn, rows], index) => {
    const card = document.createElement("details");
    card.className = "ctf-flow-cycle";
    card.dataset.flowWorker = workerId;
    card.dataset.flowTurn = String(turn);
    card.open = openTurns.has(card.dataset.flowTurn)
      ? openTurns.get(card.dataset.flowTurn) : index === turns.length - 1;
    const model = rows.find((row) => row.kind === "message");
    const data = model?.data || {};
    const parts = ["Turn " + (turn || "—")];
    if (data.input_tokens !== undefined && data.input_tokens !== null) {
      parts.push(data.input_tokens + " → " + (data.output_tokens || 0) + " tokens");
    }
    if (model?.timeSeconds !== null && model?.timeSeconds !== undefined) {
      parts.push(ctfTraceDuration(model.timeSeconds));
    }
    parts.push(rows.length + " 行");
    card.append(ctfFlowNode("summary", "", parts.join(" · ")));
    if (data.reasoning) {
      card.append(ctfFlowSection("思考", [
        ctfFlowNode("div", "ctf-flow-text ctf-flow-thought", data.reasoning),
      ]));
    }
    if (data.text) {
      card.append(ctfFlowSection("回复", [
        ctfFlowNode("div", "ctf-flow-text", data.text),
      ]));
    }
    const toolLines = rows.filter((row) =>
      row.kind === "tool" || row.kind === "subtool").map(ctfFlowWorkerLine);
    if (toolLines.length) {
      card.append(ctfFlowSection("工具调用", toolLines));
    }
    const contextLines = rows.filter((row) =>
      row.kind !== "message" && row.kind !== "tool"
      && row.kind !== "subtool").map(ctfFlowWorkerLine);
    if (contextLines.length) {
      card.append(ctfFlowSection("运行与上下文", contextLines));
    }
    if (model) {
      const detail = ctfFlowDetails("本轮模型事件 JSON", model.data || {});
      detail.dataset.flowKey = "model:" + String(turn);
      card.append(detail);
    }
    for (const detail of card.querySelectorAll(".ctf-flow-json[data-flow-key]")) {
      if (openDetails.has(detail.dataset.flowKey))
        detail.open = openDetails.get(detail.dataset.flowKey);
    }
    box.append(card);
  });
  if (ctfTraceState.follow) box.scrollTop = box.scrollHeight;
}

function ctfFlowRender() {
  const box = document.querySelector("#ctfTraceFlow");
  if (!box) return;
  if (!ctfFlowActive()) {
    box.hidden = true;
    box.replaceChildren();
    return;
  }
  box.hidden = false;
  if (ctfTraceState.source === "commander") ctfFlowRenderCommander(box);
  else if (ctfTraceState.source === "worker") ctfFlowRenderWorker(box);
  else ctfFlowRenderDispatch(box);
}
"""
