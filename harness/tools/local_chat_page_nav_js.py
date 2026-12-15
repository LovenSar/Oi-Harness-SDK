"""Browser session sidebar and session switching."""

NAV_JS = """function formatClock(epoch) {
  if (!epoch) return "";
  const date = new Date(epoch * 1000);
  return date.toLocaleString("zh-CN", {month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit"});
}

function renderSessions(list) {
  lastSessions = list;
  if (!sessionsBox) return;
  sessionsBox.replaceChildren();
  const active = list.find((item) => item.session_id === activeSession);
  if (active) {
    const row = document.createElement("button");
    row.type = "button";
    row.className = "session-summary-row";
    const dot = document.createElement("span");
    dot.className = "dot";
    dot.style.background = STATUS_COLORS[active.status] || "#8b949e";
    const name = document.createElement("span");
    name.textContent = "当前会话 · " + active.session_id.slice(0, 8)
      + "（" + (STATUS_LABELS[active.status] || active.status) + "）";
    row.append(dot, name);
    row.addEventListener("click", () => selectSession(active.session_id));
    sessionsBox.append(row);
  }
  // A session that was left running belongs to a console that died; it is
  // the one piece of history an operator has to act on.
  for (const session of list) {
    if (session.session_id === activeSession) continue;
    if (session.status !== "running" && session.status !== "needs_reconciliation")
      continue;
    const note = document.createElement("div");
    note.className = "session-summary-note";
    note.textContent = "上次会话 " + session.session_id.slice(0, 8)
      + " 被中断，接管命令：python harness/tools/local_chat.py --web --resume "
      + session.session_id;
    sessionsBox.append(note);
  }
}

async function refreshSessions() {
  const response = await fetch("/api/sessions");
  if (!response.ok) return;
  const data = await response.json();
  const previousActive = lastActiveSession || activeSession;
  const wasFollowing = !viewing || viewing === previousActive;
  activeSession = data.active || "";
  // Follow a restarted console to its new active session, but keep a session
  // the user deliberately opened read-only.
  if (wasFollowing) viewing = activeSession;
  lastActiveSession = activeSession;
  readOnly = viewing !== activeSession;
  renderSessions(data.sessions || []);
  setComposerEnabled(!readOnly);
  updateSessionHint();
}

function updateSessionHint() {
  if (readOnly) {
    sessionHint.textContent = "只读查看 " + viewing.slice(0, 8)
      + "；当前活动会话是 " + activeSession.slice(0, 8)
      + "。要接管请重启进程，用 --resume 指定会话。";
  } else {
    sessionHint.textContent = "";
  }
}

function setComposerEnabled(enabled) {
  box.disabled = !enabled;
  for (const selector of ["#send", "#steer", "#cancel", "#reset"]) {
    const node = document.querySelector(selector);
    if (node) node.disabled = !enabled;
  }
  if (enabled) box.focus();
}

async function selectSession(sessionId) {
  if (!sessionId) return;
  viewing = sessionId;
  readOnly = sessionId !== activeSession;
  renderSessions(lastSessions);
  updateSessionHint();
  setComposerEnabled(!readOnly);
  approvals.hidden = readOnly;
  reconciliations.hidden = readOnly;
  log.replaceChildren();
  rawDetail.hidden = true;
  if (readOnly || !liveEvents.length) {
    const response = await fetch("/api/sessions/" + encodeURIComponent(sessionId));
    if (!response.ok) {
      add("error", "读取失败", "无法读取该会话的记录");
      return;
    }
    const data = await response.json();
    for (const event of data.events || []) appendEvent(event, {scroll: false});
    if (data.truncated) add("note", "提示", "记录过长，只显示前面的部分事件。", {scroll: false});
  } else {
    for (const event of liveEvents) appendEvent(event, {scroll: false});
  }
  log.scrollTop = log.scrollHeight;
  await loadTrace(sessionId);
}

function loadTrajectory(sessionId) {
  return loadTrace(sessionId);
}

function scheduleTrajectory() {
  scheduleTrace();
}
"""
