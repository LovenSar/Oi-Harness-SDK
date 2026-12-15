"""CSS, DOM, and live polling for the CTF Mode thinking streams.

The Router and each Worker write their own thinking into different
stores, so the console keeps two independent streams.  Both are read
with a cursor so a poll only appends what is new.
"""

CTF_THINK_CSS = r"""
  .ctf-think-grid {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
    gap: 12px; margin-bottom: 12px; align-items: stretch;
  }
  .ctf-think-card { display: flex; flex-direction: column; min-width: 0; min-height: 0; }
  .ctf-think-head { display: flex; align-items: baseline; gap: 10px; margin-bottom: 7px; }
  .ctf-think-head strong { color: var(--text); font-size: 12px; }
  .ctf-think-state { margin-left: auto; color: var(--text-faint); font: 10px var(--mono); }
  .ctf-think-state.live { color: var(--green); }
  .ctf-think-stream {
    display: flex; flex-direction: column; gap: 7px;
    flex: 1 1 auto; min-height: 120px; max-height: 30vh; overflow-y: auto;
    padding-right: 2px;
  }
  .ctf-think-item { border-left: 2px solid var(--border-soft); padding: 1px 0 3px 8px; }
  .ctf-think-item.live { border-left-color: var(--green); }
  .ctf-think-item-head { display: flex; align-items: baseline; gap: 8px; font: 10px var(--mono); }
  .ctf-think-item-head b { color: var(--accent); font-weight: 600; }
  .ctf-think-item-head span { color: var(--text-faint); margin-left: auto; }
  .ctf-think-lead { color: var(--text); font-size: 11.5px; margin-top: 3px; overflow-wrap: anywhere; }
  .ctf-think-body {
    color: var(--text-dim); font-size: 11px; line-height: 1.55;
    margin-top: 3px; white-space: pre-wrap; overflow-wrap: anywhere;
  }
  .ctf-think-caret { color: var(--green); font: 11px var(--mono); }
  .ctf-think-empty { color: var(--text-faint); font-size: 11px; }
"""

CTF_THINK_HTML = r"""
        <div class="ctf-think-grid">
          <section class="ctf-card ctf-think-card">
            <div class="ctf-think-head">
              <strong>Worker 思考</strong>
              <span id="workerThinkState" class="ctf-think-state">未选择 Worker</span>
            </div>
            <div id="workerThinkStream" class="ctf-think-stream"></div>
          </section>
        </div>
"""
CTF_THINK_JS = r"""
let ctfThink = {
  routerCursor: 0,
  routerCount: 0,
  workerId: "",
  workerCursor: 0,
  workerCount: 0,
  workerSession: "",
  timer: null,
  busy: false,
};

function ctfThinkClock(epoch) {
  const value = Number(epoch);
  if (!Number.isFinite(value) || value <= 0) return "";
  const date = new Date(value * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  return pad(date.getHours()) + ":" + pad(date.getMinutes())
    + ":" + pad(date.getSeconds());
}

function ctfThinkNode(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function ctfThinkItem(entry) {
  const item = ctfThinkNode("div", "ctf-think-item");
  const head = ctfThinkNode("div", "ctf-think-item-head");
  head.append(ctfThinkNode("b", "", entry.label || entry.kind || ""));
  head.append(ctfThinkNode("span", "", ctfThinkClock(entry.at)));
  item.append(head);
  if (entry.head) item.append(ctfThinkNode("div", "ctf-think-lead", entry.head));
  if (entry.text) item.append(ctfThinkNode("div", "ctf-think-body", entry.text));
  return item;
}

function ctfThinkAppend(box, entries) {
  if (!box) return;
  if (!entries.length) {
    if (!box.childElementCount) {
      box.append(ctfThinkNode("div", "ctf-think-empty", "还没有思考记录。"));
    }
    return;
  }
  const empty = box.querySelector(".ctf-think-empty");
  if (empty) empty.remove();
  const near = box.scrollHeight - box.scrollTop - box.clientHeight < 48;
  for (const entry of entries) box.append(ctfThinkItem(entry));
  if (near) box.scrollTop = box.scrollHeight;
}

function ctfThinkMarkLive(box, live) {
  if (!box) return;
  const items = box.querySelectorAll(".ctf-think-item");
  if (!items.length) return;
  const last = items[items.length - 1];
  last.classList.toggle("live", !!live);
  const caret = last.querySelector(".ctf-think-caret");
  if (live && !caret) last.append(ctfThinkNode("span", "ctf-think-caret", "▌"));
  if (!live && caret) caret.remove();
}

function ctfThinkTarget() {
  if (typeof routerSelected !== "undefined" && routerSelected
      && routerSelected.worker_id) {
    return String(routerSelected.worker_id);
  }
  const status = (typeof routerState !== "undefined" && routerState.status) || {};
  const workers = status.workers || [];
  const active = workers.find((item) => item.state !== "reserve");
  const pick = active || workers[0];
  return pick ? String(pick.worker_id || "") : "";
}

async function ctfThinkPollRouter() {
  const box = document.querySelector("#routerThinkStream");
  const state = document.querySelector("#routerThinkState");
  if (!box) return;
  const params = new URLSearchParams({
    after: String(ctfThink.routerCursor),
    limit: "120",
  });
  let data = null;
  try {
    const response = await fetch("/api/router/think?" + params.toString(),
                                 {cache: "no-store"});
    if (!response.ok) return;
    data = await response.json();
  } catch (_) {
    return;
  }
  if (!data.available) {
    if (state) {
      state.textContent = "不可用";
      state.classList.remove("live");
    }
    return;
  }
  const entries = data.entries || [];
  ctfThink.routerCursor = Number(data.cursor) || ctfThink.routerCursor;
  ctfThink.routerCount += entries.length;
  ctfThinkAppend(box, entries);
  ctfThinkMarkLive(box, !!data.streaming);
  if (state) {
    state.textContent = data.streaming ? "思考中"
      : (ctfThink.routerCount ? "已同步 " + ctfThink.routerCount : "等待");
    state.classList.toggle("live", !!data.streaming);
  }
}

async function ctfThinkPollWorker() {
  const box = document.querySelector("#workerThinkStream");
  const state = document.querySelector("#workerThinkState");
  if (!box) return;
  const workerId = ctfThinkTarget();
  if (!workerId) {
    if (state) {
      state.textContent = "未选择 Worker";
      state.classList.remove("live");
    }
    if (ctfThink.workerId) {
      ctfThink.workerId = "";
      ctfThink.workerCursor = 0;
      ctfThink.workerCount = 0;
      ctfThink.workerSession = "";
      box.replaceChildren();
    }
    return;
  }
  if (workerId !== ctfThink.workerId) {
    ctfThink.workerId = workerId;
    ctfThink.workerCursor = 0;
    ctfThink.workerCount = 0;
    ctfThink.workerSession = "";
    box.replaceChildren();
  }
  const params = new URLSearchParams({
    worker_id: workerId,
    after: String(ctfThink.workerCursor),
    limit: "120",
  });
  let data = null;
  try {
    const response = await fetch("/api/router/worker/think?" + params.toString(),
                                 {cache: "no-store"});
    if (!response.ok) return;
    data = await response.json();
  } catch (_) {
    return;
  }
  if (!data.available) {
    if (state) {
      state.textContent = workerId + " · 不可用";
      state.classList.remove("live");
    }
    return;
  }
  if (data.session_id && ctfThink.workerSession
      && data.session_id !== ctfThink.workerSession) {
    ctfThink.workerSession = data.session_id;
    ctfThink.workerCursor = 0;
    ctfThink.workerCount = 0;
    box.replaceChildren();
    return;
  }
  ctfThink.workerSession = data.session_id || ctfThink.workerSession;
  const entries = data.entries || [];
  ctfThink.workerCursor = Number(data.cursor) || ctfThink.workerCursor;
  ctfThink.workerCount += entries.length;
  ctfThinkAppend(box, entries);
  ctfThinkMarkLive(box, !!data.streaming);
  if (state) {
    state.textContent = workerId + " · " + (data.streaming ? "思考中"
      : (ctfThink.workerCount ? "已同步 " + ctfThink.workerCount : "等待"));
    state.classList.toggle("live", !!data.streaming);
  }
}

async function ctfThinkPoll() {
  if (ctfThink.busy) return;
  ctfThink.busy = true;
  try {
    // The commander stream floats in the chat rail, so it is always read.
    await ctfThinkPollRouter();
    // The worker stream belongs to the CTF Mode view.
    if (typeof currentView === "undefined" || currentView === "router") {
      await ctfThinkPollWorker();
    }
  } finally {
    ctfThink.busy = false;
  }
}

function startCtfThink() {
  if (ctfThink.timer !== null) return;
  ctfThink.timer = setInterval(ctfThinkPoll, 1500);
  ctfThinkPoll();
}

function stopCtfThink() {
  if (ctfThink.timer === null) return;
  clearInterval(ctfThink.timer);
  ctfThink.timer = null;
}
"""

__all__ = ["CTF_THINK_CSS", "CTF_THINK_HTML", "CTF_THINK_JS"]
