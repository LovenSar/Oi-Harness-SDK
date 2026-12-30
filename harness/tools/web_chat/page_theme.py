"""Shared visual system for the web console.

One type scale, one palette, one radius/shadow set.  The page keeps a single
HTML string; this module only supplies the stylesheet so the layout and the
Markdown renderer can evolve without growing ``page.py`` further.
"""

THEME_CSS = r"""
:root {
  --bg: #eef2f7;
  --panel: #ffffff;
  --panel-2: #f8fafc;
  --panel-3: #f1f5f9;
  --line: #e2e8f0;
  --line-strong: #cbd5e1;
  --text: #0f172a;
  --muted: #64748b;
  --faint: #94a3b8;
  --accent: #2563eb;
  --accent-2: #0ea5e9;
  --accent-soft: #e8f1ff;
  --think: #fffbeb;
  --think-line: #f1dfae;
  --tool: #f5faff;
  --tool-line: #cfe3fb;
  --error: #dc2626;
  --error-soft: #fef2f2;
  --ok: #059669;
  --ok-soft: #ecfdf5;
  --warn: #d97706;
  --warn-soft: #fffbeb;
  --ink: #0b1220;
  --radius: 12px;
  --radius-sm: 8px;
  --shadow: 0 1px 2px rgba(15, 23, 42, .05), 0 10px 30px rgba(15, 23, 42, .06);
  --fs-micro: 11px;
  --fs-sm: 12px;
  --fs-base: 13px;
  --fs-prose: 14px;
  --fs-lg: 16px;
  --fs-xl: 19px;
  --mono: ui-monospace, "Cascadia Code", Consolas, "Courier New", monospace;
  --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif;
  --sessions-w: 220px;
  --header-h: 56px;
}
* { box-sizing: border-box; }
.hidden { display: none !important; }
html, body { height: 100%; }
body {
  margin: 0; height: 100dvh; overflow: hidden;
  display: flex; flex-direction: column;
  background: var(--bg); color: var(--text);
  font: var(--fs-base)/1.55 var(--sans);
  -webkit-font-smoothing: antialiased;
}
button, input, select, textarea { font: inherit; color: inherit; }
button { cursor: pointer; }
::selection { background: rgba(37, 99, 235, .18); }
::-webkit-scrollbar { width: 10px; height: 10px; }
::-webkit-scrollbar-thumb {
  background: rgba(100, 116, 139, .28); border-radius: 999px;
  border: 3px solid transparent; background-clip: content-box;
}
::-webkit-scrollbar-thumb:hover { background: rgba(100, 116, 139, .45); background-clip: content-box; }
::-webkit-scrollbar-track { background: transparent; }

/* ---- header ------------------------------------------------------- */
header {
  height: var(--header-h); flex: 0 0 auto;
  display: flex; align-items: center; gap: 14px; padding: 0 16px;
  color: #e2e8f0; position: relative; z-index: 30;
  background: linear-gradient(180deg, #0b1220 0%, #111c31 100%);
  border-bottom: 1px solid #1e293b;
}
header::after {
  content: ''; position: absolute; left: 0; right: 0; bottom: -1px; height: 1px;
  background: linear-gradient(90deg, transparent, rgba(56, 189, 248, .55), transparent);
}
.brand { display: flex; align-items: center; gap: 10px; min-width: 0; }
.brand-mark {
  width: 30px; height: 30px; flex: 0 0 auto; border-radius: 9px;
  display: grid; place-items: center;
  font: 700 12px/1 var(--mono); color: #082f49;
  background: linear-gradient(135deg, #bae6fd, #38bdf8);
  box-shadow: 0 0 0 1px rgba(125, 211, 252, .35), 0 0 18px rgba(56, 189, 248, .22);
}
.brand-text { display: flex; flex-direction: column; min-width: 0; line-height: 1.2; }
.brand-text b { font-size: var(--fs-base); font-weight: 650; letter-spacing: .02em; white-space: nowrap; }
.brand-text span {
  font-size: var(--fs-micro); color: #94a3b8; white-space: nowrap;
  overflow: hidden; text-overflow: ellipsis; max-width: 280px;
}
.header-meta { display: flex; align-items: center; gap: 8px; flex: 1; min-width: 0; }
.chip {
  min-width: 0; max-width: 360px; padding: 3px 9px; border-radius: 999px;
  background: rgba(148, 163, 184, .12); border: 1px solid rgba(148, 163, 184, .18);
  font: var(--fs-micro)/1.4 var(--mono); color: #cbd5e1;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.chip.path { cursor: pointer; }
.chip.path:hover { color: #7dd3fc; border-color: rgba(56, 189, 248, .4); }
.header-actions { display: flex; align-items: center; gap: 8px; flex: 0 0 auto; }
header select, header .icon {
  height: 28px; padding: 0 9px; border-radius: 8px;
  border: 1px solid rgba(148, 163, 184, .22);
  background: rgba(148, 163, 184, .10); color: #e2e8f0;
  font-size: var(--fs-sm); outline: none; transition: .15s ease;
}
header select:hover, header .icon:hover {
  background: rgba(56, 189, 248, .14); border-color: rgba(56, 189, 248, .45);
}
header select option { color: var(--text); background: var(--panel); }
header select:focus-visible, header .icon:focus-visible,
button:focus-visible, input:focus-visible, textarea:focus-visible {
  box-shadow: 0 0 0 3px rgba(56, 189, 248, .25); border-color: var(--accent-2);
}
.icon { display: inline-grid; place-items: center; min-width: 30px; }
.status {
  display: inline-flex; align-items: center; gap: 6px;
  height: 28px; padding: 0 10px; border-radius: 999px;
  background: rgba(148, 163, 184, .12); color: #cbd5e1;
  font: var(--fs-micro)/1 var(--mono); white-space: nowrap;
}
.status::before {
  content: ''; width: 6px; height: 6px; border-radius: 50%;
  background: #64748b; flex: 0 0 auto;
}
.status.running { color: #7dd3fc; background: rgba(56, 189, 248, .12); }
.status.running::before { background: #38bdf8; animation: pulse 1.15s ease-in-out infinite; }
@keyframes pulse {
  0%, 100% { box-shadow: 0 0 0 0 rgba(56, 189, 248, .45); }
  50% { box-shadow: 0 0 0 4px rgba(56, 189, 248, 0); }
}

/* ---- shell -------------------------------------------------------- */
main {
  flex: 1; min-height: 0; display: grid;
  grid-template-columns: var(--sessions-w) 5px minmax(0, 1fr);
  background: var(--bg);
}
#sessions {
  min-width: 0; min-height: 0; display: flex; flex-direction: column;
  background: var(--panel); border-right: 1px solid var(--line);
}
#left { min-width: 0; min-height: 0; display: flex; flex-direction: column; }
.splitter { position: relative; cursor: col-resize; background: transparent; z-index: 5; }
.splitter::after {
  content: ''; position: absolute; top: 0; bottom: 0; left: 2px; width: 1px;
  background: var(--line); transition: background .12s ease;
}
.splitter:hover::after, .splitter.dragging::after { background: var(--accent-2); width: 2px; left: 1.5px; }
body.split-dragging { cursor: col-resize; user-select: none; }
body.sessions-collapsed main { grid-template-columns: 0 0 minmax(0, 1fr); }
body.sessions-collapsed #sessions { border-right: 0; }
body.sessions-collapsed #sessions #clear-history,
body.sessions-collapsed #sessions #new-session,
body.sessions-collapsed #sessions #session-list { display: none; }
.edge-toggle {
  position: absolute; right: -10px; top: 50%; transform: translateY(-50%);
  width: 20px; height: 44px; border-radius: 7px; border: 1px solid var(--line);
  background: var(--panel-2); color: var(--muted); font-size: 11px; z-index: 6;
}
.edge-toggle:hover { color: var(--accent); background: var(--accent-soft); }
#sessions { position: relative; }

/* ---- sessions ----------------------------------------------------- */
#clear-history { margin: 0 12px 8px; padding: 6px; color: var(--muted); font-size: var(--fs-sm); }
#clear-history:hover { color: var(--danger, #e65c62); }
#new-session {
  margin: 12px 12px 8px; padding: 9px 10px; border-radius: 10px;
  border: 1px dashed var(--line-strong); background: var(--panel-2);
  font-size: var(--fs-sm); color: var(--muted); transition: .15s ease;
}
#new-session:hover { background: var(--accent-soft); border-color: #93c5fd; color: var(--accent); }
#session-list { flex: 1; min-height: 0; overflow: auto; padding: 0 8px 10px; }
.session-item {
  padding: 9px 10px; border-radius: 10px; cursor: pointer;
  border: 1px solid transparent; margin-bottom: 4px; transition: .12s ease;
}
.session-item:hover { background: var(--panel-2); }
.session-item.active { background: var(--accent-soft); border-color: #bfdbfe; }
.session-head { display: flex; align-items: center; gap: 6px; }
.session-head b {
  flex: 1; min-width: 0; font-size: var(--fs-sm); font-weight: 600;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.session-item > span {
  display: block; margin-top: 2px; color: var(--muted);
  font: var(--fs-micro)/1.4 var(--mono);
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.session-item .copy {
  border: 0; background: transparent; color: var(--faint);
  font-size: var(--fs-base); padding: 0 2px; opacity: .45; transition: .12s ease;
}
.session-item:hover .copy, .session-item.active .copy { opacity: 1; }
.session-item .copy:hover { color: var(--accent); }
.session-item .copy.delete:hover { color: var(--error); }
.target-stop {
  padding: 4px 10px; border: 1px solid #7f1d1d; border-radius: 7px;
  background: transparent; color: #f87171; font-size: var(--fs-sm);
}
.target-stop:hover { background: #2b1214; }
.session-path {
  font: var(--fs-micro)/1.4 var(--mono); color: var(--muted); cursor: pointer;
  max-width: 430px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.session-path:hover { color: var(--accent); }

/* ---- chat --------------------------------------------------------- */
#chat {
  flex: 1; min-height: 0; overflow: auto; padding: 20px 20px 28px;
  scroll-behavior: smooth; overscroll-behavior: contain;
}
#chat > * { max-width: 860px; margin-left: auto; margin-right: auto; }
.msg { margin: 0 auto 16px; }
.msg .role {
  font: 600 var(--fs-micro)/1.3 var(--mono); color: var(--faint);
  letter-spacing: .08em; text-transform: uppercase; margin-bottom: 5px;
}
.msg.user { display: flex; flex-direction: column; align-items: flex-end; }
.msg.user .bubble {
  max-width: min(78%, 680px); padding: 9px 13px; border-radius: 13px 13px 4px 13px;
  background: linear-gradient(135deg, #e8f1ff, #dbeafe); border: 1px solid #bfdbfe;
  white-space: pre-wrap; word-break: break-word;
}
.msg.user.steer .bubble {
  background: linear-gradient(135deg, #ecfeff, #cffafe); border-color: #a5f3fc;
}
.msg.user.steer .role { color: #0e7490; }
.msg.assistant .bubble { padding: 0; border: 0; background: transparent; }
.bubble { word-break: break-word; }
.bubble.clamped { max-height: 440px; overflow: hidden; position: relative; }
.bubble.clamped::after {
  content: ''; position: absolute; left: 0; right: 0; bottom: 0; height: 56px;
  pointer-events: none; background: linear-gradient(rgba(238, 242, 247, 0), var(--bg));
}
.msg.user .bubble.clamped::after {
  background: linear-gradient(rgba(232, 241, 255, 0), #e8f1ff);
}
button.expand {
  margin-top: 6px; padding: 3px 0; border: 0; background: transparent;
  color: var(--accent); font-size: var(--fs-sm);
}
button.expand:hover { text-decoration: underline; }
.note { color: var(--muted); font-size: var(--fs-sm); padding: 2px 2px 8px; }
.empty { color: var(--muted); font-size: var(--fs-sm); padding: 10px 2px; }
.scroll-bottom {
  position: absolute; right: 26px; bottom: 128px; z-index: 8;
  width: 34px; height: 34px; border-radius: 50%;
  border: 1px solid var(--line-strong); background: var(--panel);
  color: var(--accent); box-shadow: var(--shadow); font-size: 16px;
  display: grid; place-items: center; transition: .15s ease;
}
.scroll-bottom:hover { border-color: #93c5fd; transform: translateY(-1px); }
.scroll-bottom.hidden { display: none; }
#left { position: relative; }

/* ---- activity / think / tool ------------------------------------- */
.activity {
  border: 1px solid var(--line); border-radius: var(--radius);
  background: var(--panel); margin: 0 auto 14px; overflow: hidden;
}
.activity > summary {
  list-style: none; cursor: pointer; padding: 9px 12px;
  background: var(--panel-2); color: var(--muted);
  font-size: var(--fs-sm); display: flex; align-items: center; gap: 7px;
}
.activity > summary::-webkit-details-marker { display: none; }
.activity > summary::before { content: '▸'; color: var(--faint); font-size: 10px; }
.activity[open] > summary::before { content: '▾'; }
.activity-body { padding: 10px 12px 2px; border-top: 1px solid var(--line); }
.think {
  background: var(--think); border: 1px solid var(--think-line);
  border-radius: 10px; padding: 8px 11px; margin: 0 0 10px;
  color: #6b5310; font-size: var(--fs-sm);
}
.think > summary {
  list-style: none; cursor: pointer; font-size: var(--fs-micro);
  color: #8a6d1a; display: flex; align-items: center; gap: 6px;
}
.think > summary::-webkit-details-marker { display: none; }
.think > summary::before { content: '▸'; font-size: 10px; }
.think[open] > summary::before { content: '▾'; }
.think .md { color: #6b5310; font-size: var(--fs-sm); }
.tool {
  background: var(--panel); border: 1px solid var(--line);
  border-left: 3px solid var(--accent-2); border-radius: 10px;
  margin: 0 0 10px; overflow: hidden; font-size: var(--fs-sm);
}
.tool.bad { border-left-color: var(--error); }
.tool.warn { border-left-color: var(--warn); }
.tool > summary {
  list-style: none; cursor: pointer; padding: 7px 10px;
  display: flex; align-items: center; gap: 8px; background: var(--panel-2);
}
.tool > summary::-webkit-details-marker { display: none; }
.tool > summary::before { content: '▸'; color: var(--faint); font-size: 10px; }
.tool[open] > summary::before { content: '▾'; }
.tool-name { font-weight: 650; color: #1e40af; font-family: var(--mono); }
.tool.bad .tool-name { color: var(--error); }
.tool-call-id { color: var(--faint); font: var(--fs-micro)/1 var(--mono); }
.tool-status {
  margin-left: auto; padding: 1px 7px; border-radius: 999px;
  background: var(--panel-3); color: var(--muted); font: var(--fs-micro)/1.5 var(--mono);
}
.tool-status.ok { background: var(--ok-soft); color: var(--ok); }
.tool-status.bad { background: var(--error-soft); color: var(--error); }
.tool-status.warn { background: var(--warn-soft); color: var(--warn); }
.tool-status.live { background: var(--accent-soft); color: var(--accent); }
.tool-body { padding: 2px 10px 8px; }
.tool-label {
  margin: 6px 0 3px; color: var(--faint);
  font: 600 var(--fs-micro)/1.3 var(--mono); letter-spacing: .04em; text-transform: uppercase;
}
.tool pre {
  margin: 0 0 4px; padding: 7px 9px; background: var(--panel-2);
  border: 1px solid var(--line); border-radius: 7px;
  overflow: auto; max-height: 220px;
  font: 12px/1.5 var(--mono); white-space: pre-wrap; word-break: break-word;
}
.history-raw {
  margin: 8px 0 2px; padding: 9px 11px; background: var(--panel-2);
  border: 1px solid var(--line); border-radius: 8px; color: var(--text);
  overflow: auto; max-height: 420px;
  font: 12px/1.55 var(--mono); white-space: pre-wrap; overflow-wrap: anywhere;
}
.history-system .history-raw { max-height: 520px; }
.history-think .history-raw {
  background: rgba(255, 255, 255, .5); border-color: var(--think-line);
  color: #6b5310;
}
.approval {
  background: var(--warn-soft); border: 1px solid #f5d9a8; border-radius: 11px;
  padding: 11px 13px; margin: 0 auto 12px; font-size: var(--fs-base);
}
.approval .title { font-weight: 650; color: var(--warn); }
.approval .args {
  font: 12px/1.5 var(--mono); color: #6b5310; word-break: break-all; margin: 5px 0 9px;
}
.approval button {
  margin-right: 6px; padding: 5px 11px; border-radius: 8px;
  border: 1px solid var(--line); background: var(--panel);
}
.approval button.primary { background: var(--accent); color: #fff; border-color: var(--accent); }
.approval button.danger { color: var(--error); border-color: #f0c7c2; }

/* ---- markdown ----------------------------------------------------- */
.md { font-size: var(--fs-prose); line-height: 1.7; color: var(--text); }
.md > :first-child { margin-top: 0; }
.md > :last-child { margin-bottom: 0; }
.md p { margin: 0 0 10px; }
.md h1, .md h2, .md h3, .md h4, .md h5, .md h6 {
  margin: 18px 0 8px; line-height: 1.3; font-weight: 650; color: var(--text);
}
.md h1 { font-size: var(--fs-xl); }
.md h2 { font-size: var(--fs-lg); }
.md h3 { font-size: var(--fs-prose); }
.md h4, .md h5, .md h6 { font-size: var(--fs-base); color: var(--muted); }
.md ul, .md ol { margin: 0 0 10px; padding-left: 1.5em; }
.md li { margin: 2px 0; }
.md li > p { margin: 0 0 4px; }
.md blockquote {
  margin: 0 0 10px; padding: 6px 12px; border-left: 3px solid var(--accent-2);
  background: var(--panel-2); color: var(--muted); border-radius: 0 7px 7px 0;
}
.md hr { border: 0; border-top: 1px solid var(--line); margin: 14px 0; }
.md a { color: var(--accent); text-decoration: none; }
.md a:hover { text-decoration: underline; }
.md code {
  padding: 1px 5px; border-radius: 5px; background: var(--panel-3);
  border: 1px solid var(--line); font: 12px/1.5 var(--mono); color: #9d174d;
}
.md pre {
  margin: 0 0 12px; padding: 10px 12px; background: #0f172a; color: #e2e8f0;
  border-radius: 9px; overflow: auto; max-height: 420px;
  font: 12px/1.55 var(--mono); white-space: pre;
}
.md pre code { padding: 0; border: 0; background: transparent; color: inherit; font: inherit; }
.md table { border-collapse: collapse; width: 100%; margin: 0 0 12px; font-size: var(--fs-sm); }
.md th, .md td { border: 1px solid var(--line); padding: 5px 8px; text-align: left; }
.md th { background: var(--panel-2); font-weight: 600; }
.md .task { list-style: none; margin-left: -1.2em; }
.md .task input { margin-right: 6px; accent-color: var(--accent); }
.code-block {
  margin: 0 0 12px; border-radius: 9px; overflow: hidden;
  border: 1px solid #1e293b; background: #0f172a;
}
.code-head {
  display: flex; align-items: center; gap: 8px; padding: 5px 10px;
  background: #111c31; color: #94a3b8; font: var(--fs-micro)/1.4 var(--mono);
}
.code-head .lang { color: #7dd3fc; }
.code-head button {
  margin-left: auto; padding: 2px 8px; border-radius: 6px;
  border: 1px solid rgba(148, 163, 184, .25); background: transparent;
  color: #cbd5e1; font: var(--fs-micro)/1.4 var(--mono);
}
.code-head button:hover { border-color: rgba(56, 189, 248, .5); color: #7dd3fc; }
.code-block pre { margin: 0; border-radius: 0; max-height: 420px; }

/* ---- status bar / compose ---------------------------------------- */
#statusbar {
  flex: 0 0 auto; display: flex; align-items: center; gap: 10px; min-width: 0;
  padding: 6px 20px; border-top: 1px solid var(--line); background: var(--panel-2);
  color: var(--muted); font: var(--fs-micro)/1.4 var(--mono);
}
.stat { display: inline-flex; align-items: baseline; gap: 5px; white-space: nowrap; }
.model-roles { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.stat i { font-style: normal; color: var(--faint); }
.stat b { color: var(--text); font-weight: 650; }
.stat em { font-style: normal; color: var(--faint); }
.stat.last-run { margin-left: auto; color: var(--muted); }
.view-tabs {
  flex: 0 0 auto; display: flex; align-items: center; gap: 3px;
  padding: 5px 14px; border-bottom: 1px solid var(--line); background: var(--panel);
}
.view-tabs button {
  padding: 5px 12px; border: 0; border-radius: 7px; background: transparent;
  color: var(--muted); font-size: var(--fs-sm); transition: .12s ease;
}
.view-tabs button:hover { background: var(--panel-2); color: var(--text); }
.view-tabs button.active { background: var(--accent-soft); color: var(--accent); }
.view-tabs .target-stop { margin-left: auto; }
.view { flex: 1; min-height: 0; display: flex; flex-direction: column; }
.view[hidden] { display: none; }
.files-toolbar { display: flex; align-items: center; gap: 8px; padding: 8px 14px; border-bottom: 1px solid var(--line); background: var(--panel); font-size: 12px; }
.files-toolbar .file-sha { font-family: var(--mono); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.files-toolbar #file-path { font-family: var(--mono); flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.file-conflict { padding: 8px 14px; background: #3a1b22; color: #f09aaa; border-bottom: 1px solid #6d3341; font-size: 12px; }
.files-layout { display: grid; grid-template-columns: minmax(180px, 28%) 1fr; gap: 0; min-height: 0; flex: 1; }
.file-tree { overflow: auto; padding: 8px; border-right: 1px solid var(--line); background: var(--panel); }
.file-tree-item { display: block; width: 100%; padding: 6px 8px; border-radius: 5px; text-align: left; color: var(--text); font-family: var(--mono); font-size: 12px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.file-tree-item:hover { background: var(--panel-2); }
.file-tree-item.directory { color: var(--accent); }
.file-editor { min-width: 0; min-height: 0; width: 100%; height: 100%; resize: none; border: 0; border-radius: 0; padding: 12px; background: var(--bg); color: var(--text); font-family: var(--mono); font-size: 12px; line-height: 1.55; }
.file-editor:disabled { opacity: .55; }
.speed-wrap, .stats-wrap { position: relative; display: inline-flex; align-items: center; }
.stat-button {
  padding: 2px 4px; border: 0; border-radius: 6px; background: transparent;
  color: inherit; font: inherit; cursor: pointer;
}
.stat-button:hover { background: var(--panel); color: var(--accent); }
.stats-trigger {
  display: grid; place-items: center; width: 28px; height: 24px; padding: 0;
  border: 1px solid var(--line); border-radius: 7px; background: var(--panel);
  color: var(--muted); cursor: pointer;
}
.stats-trigger:hover, .stats-trigger[aria-expanded="true"] {
  border-color: var(--accent); color: var(--accent); background: var(--accent-soft);
}
.stats-trigger svg { width: 15px; height: 15px; fill: none; stroke: currentColor; stroke-width: 1.8; stroke-linecap: round; }
.stats-popover {
  position: absolute; left: 0; bottom: calc(100% + 12px); z-index: 50;
  width: min(450px, calc(100vw - 24px)); padding: 12px;
  border: 1px solid var(--line); border-radius: 12px; background: var(--panel);
  box-shadow: 0 18px 48px #0009; visibility: hidden; opacity: 0;
  transform: translateY(5px); pointer-events: none; transition: .14s ease;
}
.stats-wrap:hover .stats-popover, .stats-wrap:focus-within .stats-popover,
.stats-wrap.open .stats-popover {
  visibility: visible; opacity: 1; transform: translateY(0); pointer-events: auto;
}
.stats-popover-head {
  display: flex; align-items: baseline; justify-content: space-between; gap: 12px;
  padding: 0 2px 8px; color: var(--muted);
}
.stats-popover-head b { color: var(--text); font: 650 var(--fs-base)/1.4 var(--sans); }
.stats-popover-group {
  margin: 11px 2px 6px; color: var(--faint); font-size: var(--fs-micro);
  letter-spacing: .06em;
}
.metric-strip {
  display: grid; grid-template-columns: repeat(4, minmax(0, 1fr));
  border: 1px solid var(--line); border-radius: 8px; overflow: hidden;
  background: var(--panel-2);
}
.metric-strip .metric {
  display: flex; flex-wrap: wrap; align-items: baseline; gap: 2px 4px;
  min-width: 0; padding: 8px 9px; color: var(--text);
  font: var(--fs-micro)/1.5 var(--mono);
}
.metric-strip .metric + .metric { border-left: 1px solid var(--line); }
.metric-strip .metric i { flex: 0 0 100%; font-style: normal; color: var(--faint); }
.metric-strip .metric b { color: var(--text); font-weight: 650; }
.metric-strip .metric em { font-style: normal; color: var(--faint); }
.usage-strip {
  display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px;
  padding: 9px 10px; border: 1px solid var(--line); border-radius: 8px;
  background: var(--panel-2);
}
.usage-strip span { display: flex; flex-wrap: wrap; align-items: baseline; gap: 2px 4px; }
.usage-strip span i { font-style: normal; color: var(--faint); }
.usage-strip span b { color: var(--text); font-weight: 600; }
.trend {
  position: absolute; left: 0; bottom: calc(100% + 12px); z-index: 55;
  width: min(360px, calc(100vw - 24px)); padding: 12px 14px;
  border: 1px solid var(--line); border-radius: 12px; background: var(--panel);
  box-shadow: 0 18px 48px #0009;
}
.trend[hidden] { display: none; }
.trend-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 6px; }
.trend-head b { font-size: 13px; }
.trend .switch { display: flex; gap: 2px; padding: 2px; border-radius: 7px; background: var(--panel-2); }
.trend .switch button { padding: 3px 10px; border-radius: 5px; color: var(--muted); font-size: 12px; }
.trend .switch button.active { background: var(--panel-3); color: var(--text); }
.trend-plot { position: relative; height: 132px; }
.trend-plot svg { position: absolute; inset: 0; width: 100%; height: 100%; overflow: visible; }
.trend-plot text { fill: var(--muted); font: 10px var(--mono); }
.trend-plot .grid { stroke: var(--line); stroke-dasharray: 3 4; }
.trend-note { display: flex; justify-content: space-between; margin-top: 6px; color: var(--muted); font-size: 11px; }
.queue-dock {
  flex: 0 0 auto; max-height: 156px; overflow: auto;
  padding: 6px 20px 0; background: var(--panel); border-top: 1px solid var(--line);
}
.queue-head {
  display: flex; align-items: center; gap: 8px; margin-bottom: 4px;
  color: var(--muted); font: 600 var(--fs-micro)/1.4 var(--mono);
}
.queue-count { color: var(--faint); font-weight: 400; }
.queue-head .queue-start {
  margin-left: auto; padding: 1px 9px; border: 1px solid var(--line);
  border-radius: 6px; background: var(--panel); color: var(--accent);
  font: var(--fs-micro)/1.5 var(--mono);
}
.queue-head .queue-start:hover { border-color: #93c5fd; background: var(--accent-soft); }
.queue-head .queue-start:disabled, .queue-head .queue-start.blocked {
  color: var(--warn); border-color: #f5d9a8; background: var(--warn-soft);
  cursor: not-allowed;
}
.queue-head .queue-start:disabled:hover, .queue-head .queue-start.blocked:hover {
  color: var(--warn); border-color: #f5d9a8; background: var(--warn-soft);
}
.queue-item {
  display: flex; align-items: center; gap: 6px; padding: 5px 8px;
  margin-bottom: 4px; border: 1px solid var(--line); border-radius: 8px;
  background: var(--panel-2); font-size: var(--fs-sm);
}
.queue-item .qt {
  flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis;
  white-space: nowrap;
}
.queue-item .qkind {
  flex: 0 0 auto; padding: 0 5px; border-radius: 4px;
  background: #cffafe; color: #0e7490; font: var(--fs-micro)/1.6 var(--mono);
}
.queue-item button {
  border: 0; background: transparent; color: var(--muted);
  font-size: var(--fs-sm); padding: 1px 4px; border-radius: 4px;
}
.queue-item button:hover { color: var(--accent); background: var(--accent-soft); }
.queue-item button.qdel:hover { color: var(--error); background: var(--error-soft); }
#compose { flex: 0 0 auto; padding: 9px 20px 12px; background: var(--panel); }
.compose-box {
  display: flex; align-items: flex-end; gap: 8px; padding: 7px;
  background: var(--panel); border: 1px solid var(--line-strong);
  border-radius: 14px; box-shadow: var(--shadow); transition: .15s ease;
}
.compose-box:focus-within { border-color: var(--accent); box-shadow: 0 0 0 3px rgba(37, 99, 235, .12); }
#input {
  flex: 1; min-width: 0; min-height: 38px; max-height: 160px; resize: none;
  border: 0; outline: 0; background: transparent; padding: 8px 9px;
  font: var(--fs-prose)/1.55 var(--sans);
}
#send {
  height: 38px; padding: 0 18px; border: 0; border-radius: 10px;
  background: linear-gradient(135deg, #2563eb, #0ea5e9); color: #fff;
  font-weight: 600; letter-spacing: .02em; box-shadow: 0 4px 12px rgba(37, 99, 235, .22);
  transition: .15s ease;
}
#send:hover { filter: brightness(1.05); transform: translateY(-1px); }
#send.stop { background: linear-gradient(135deg, #b91c1c, #dc2626); box-shadow: 0 4px 12px rgba(220, 38, 38, .2); }
#send:disabled { filter: grayscale(.3); opacity: .65; cursor: default; transform: none; }
.compose-actions { display: flex; align-items: flex-end; gap: 4px; }
.picker-icon {
  position: relative; display: grid; place-items: center; width: 34px; height: 34px;
  border: 1px solid var(--line); border-radius: 9px; background: var(--panel-2);
  color: var(--muted); cursor: pointer; transition: .12s ease;
}
.picker-icon:hover, .picker-icon:focus-within {
  border-color: var(--accent); background: var(--accent-soft); color: var(--accent);
}
.picker-icon svg {
  width: 17px; height: 17px; fill: none; stroke: currentColor;
  stroke-width: 1.7; stroke-linecap: round; stroke-linejoin: round; pointer-events: none;
}
.picker-icon select {
  position: absolute; inset: 0; width: 100%; height: 100%;
  border: 0; padding: 0; opacity: 0; cursor: pointer;
}
.compose-hint { margin-top: 5px; color: var(--faint); font: var(--fs-micro)/1.4 var(--mono); text-align: right; }

/* ---- logs / trajectory ------------------------------------------- */
.pane-toolbar {
  flex: 0 0 auto; display: flex; gap: 6px; padding: 8px 10px;
  border-bottom: 1px solid var(--line); background: var(--panel);
}
.pane-toolbar input {
  flex: 1; min-width: 0; padding: 5px 9px; border-radius: 7px;
  border: 1px solid var(--line); background: var(--panel-2); font-size: var(--fs-sm);
}
.pane-toolbar input:focus { outline: none; border-color: var(--accent); background: var(--panel); }
.pane-toolbar button {
  padding: 5px 9px; border-radius: 7px; border: 1px solid var(--line);
  background: var(--panel); color: var(--muted); font-size: var(--fs-sm);
}
.pane-toolbar button:hover { color: var(--error); border-color: #f0c7c2; }
.pane-body { flex: 1; min-height: 0; overflow: auto; padding: 8px 10px 12px; }
.evt {
  border-bottom: 1px solid var(--line); padding: 5px 2px; font-size: var(--fs-sm);
}
.evt > summary { list-style: none; cursor: pointer; display: flex; align-items: center; gap: 7px; }
.evt > summary::-webkit-details-marker { display: none; }
.evt .k {
  font: 600 var(--fs-micro)/1.5 var(--mono); padding: 1px 6px;
  border-radius: 5px; background: var(--panel-3); color: #334155;
}
.evt.model .k { background: #e0f2fe; color: #0369a1; }
.evt.tool .k { background: #dcfce7; color: #047857; }
.evt.run .k { background: #ede9fe; color: #6d28d9; }
.evt.error .k { background: var(--error-soft); color: var(--error); }
.evt .t { margin-left: auto; color: var(--faint); font: var(--fs-micro)/1.4 var(--mono); }
.evt pre {
  margin: 5px 0 2px; padding: 7px 8px; background: var(--panel-2);
  border: 1px solid var(--line); border-radius: 7px; color: #475569;
  font: 12px/1.5 var(--mono); white-space: pre-wrap; word-break: break-word;
  max-height: 240px; overflow: auto;
}
.logline {
  font: 12px/1.55 var(--mono); padding: 3px 2px;
  border-bottom: 1px solid var(--panel-3); white-space: pre-wrap;
}
.logline.error { color: var(--error); }
.logline.warning { color: var(--warn); }
.agent {
  border: 1px solid var(--line); border-left: 3px solid var(--accent-2);
  border-radius: 10px; padding: 9px 11px; margin: 0 0 8px;
  background: var(--panel); font-size: var(--fs-sm);
}
.agent .head { display: flex; align-items: center; gap: 8px; }
.agent .name { font-weight: 650; color: #1e40af; font-family: var(--mono); }
.agent .status {
  margin-left: auto; height: auto; font-size: var(--fs-micro);
  padding: 1px 7px; background: var(--accent-soft); color: var(--accent);
}
.agent .status::before { display: none; }
.agent .status.completed, .agent .status.answered { background: var(--ok-soft); color: var(--ok); }
.agent .status.cancelled, .agent .status.budget_exceeded { background: var(--error-soft); color: var(--error); }
.agent .task { color: #334155; margin: 5px 0; }
.agent .meta { color: var(--muted); font: var(--fs-micro)/1.4 var(--mono); }
.agent .summary { color: #334155; margin-top: 4px; white-space: pre-wrap; }
.agent button {
  margin-top: 6px; padding: 3px 9px; border-radius: 6px;
  border: 1px solid #f0c7c2; color: var(--error); background: var(--panel);
}
#state-json {
  margin: 0; padding: 10px; background: var(--panel-2); border: 1px solid var(--line);
  border-radius: 9px; font: 12px/1.55 var(--mono); white-space: pre-wrap;
  word-break: break-word;
}
.json-key { color: #7c3aed; }
.json-string { color: #0f766e; }
.json-num { color: #b45309; }
.json-bool { color: #2563eb; }
.json-null { color: var(--muted); }

/* ---- trajectory --------------------------------------------------- */
.traj-head {
  display: flex; align-items: baseline; gap: 8px; margin: 2px 0 10px;
  position: sticky; top: 0; z-index: 2; background: var(--panel);
  padding: 2px 0 6px; border-bottom: 1px solid var(--line);
}
.traj-head b { font-size: var(--fs-base); }
.traj-head .traj-refresh {
  margin-left: auto; padding: 2px 8px; border: 1px solid var(--line);
  border-radius: 6px; background: var(--panel); color: var(--muted);
  font: var(--fs-micro)/1.4 var(--mono);
}
.traj-head .traj-refresh:hover { color: var(--accent); border-color: #93c5fd; }
.traj-muted { color: var(--muted); font-size: var(--fs-micro); }
.traj-run { position: relative; margin: 0 0 14px; padding-left: 14px; }
.traj-run::before {
  content: ''; position: absolute; left: 4px; top: 20px; bottom: 2px;
  width: 1px; background: var(--line-strong);
}
.traj-run-head {
  position: relative; display: flex; align-items: center; gap: 7px;
  padding: 2px 0 7px; margin-left: -14px; padding-left: 14px;
}
.traj-run-head::before {
  content: ''; position: absolute; left: 1px; top: 8px; width: 7px; height: 7px;
  border-radius: 50%; background: var(--accent-2); box-shadow: 0 0 0 3px var(--bg);
}
.traj-run-id { font: var(--fs-micro)/1.4 var(--mono); color: var(--muted); }
.traj-turn {
  position: relative; border: 1px solid var(--line); border-radius: 10px;
  background: var(--panel); margin: 0 0 8px; overflow: hidden;
}
.traj-turn::before {
  content: ''; position: absolute; left: -13px; top: 15px; width: 6px; height: 6px;
  border-radius: 50%; background: var(--line-strong); box-shadow: 0 0 0 3px var(--panel);
}
.traj-turn[open]::before { background: var(--accent); }
.traj-turn > summary {
  list-style: none; cursor: pointer; padding: 7px 10px;
  display: flex; align-items: center; gap: 7px; font-size: var(--fs-sm);
  background: var(--panel-2);
}
.traj-turn > summary::-webkit-details-marker { display: none; }
.traj-turn > summary::before { content: '▸'; color: var(--faint); font-size: 10px; }
.traj-turn[open] > summary::before { content: '▾'; }
.traj-turn-body { padding: 8px 10px 4px; border-top: 1px solid var(--line); }
.traj-model {
  font-size: var(--fs-sm); color: var(--muted); padding: 0 0 7px;
  border-bottom: 1px dashed var(--line); margin-bottom: 7px;
}
.traj-tool {
  border: 1px solid var(--line); border-left: 2px solid var(--line-strong);
  border-radius: 8px; padding: 6px 8px; margin: 0 0 6px 10px;
  background: var(--tool); font-size: var(--fs-sm);
}
.traj-tool.bad { background: var(--error-soft); border-color: #f0c7c2; border-left-color: var(--error); }
.traj-tool.warn { background: var(--warn-soft); border-color: #f5d9a8; border-left-color: var(--warn); }
.traj-tool-head { display: flex; align-items: center; gap: 6px; }
.traj-tool-name { font-weight: 650; color: #1e40af; font-family: var(--mono); }
.traj-tool.bad .traj-tool-name { color: var(--error); }
.traj-call { margin-left: auto; font: var(--fs-micro)/1.3 var(--mono); color: var(--faint); }
.traj-tool details { margin-top: 4px; }
.traj-tool summary { cursor: pointer; font-size: var(--fs-micro); color: var(--muted); }
.traj-tool pre {
  margin: 4px 0 0; padding: 6px 8px; background: var(--panel); border-radius: 6px;
  border: 1px solid var(--line); overflow: auto; max-height: 180px;
  font: 12px/1.5 var(--mono); white-space: pre-wrap; word-break: break-word;
}
.traj-badge {
  font: var(--fs-micro)/1.5 var(--mono); padding: 1px 6px; border-radius: 999px;
  background: var(--panel-3); color: var(--muted);
}
.traj-badge.ok { background: var(--ok-soft); color: var(--ok); }
.traj-badge.bad { background: var(--error-soft); color: var(--error); }
.traj-badge.warn { background: var(--warn-soft); color: var(--warn); }
.traj-badge.live { background: var(--accent-soft); color: var(--accent); }
.traj-diag { margin-top: 10px; font-size: var(--fs-sm); }
.traj-diag summary { cursor: pointer; color: var(--muted); }
.traj-diag-row { padding: 3px 0; border-bottom: 1px solid var(--line); }

/* ---- recovery / reconciliation ---------------------------------- */
.recovery {
  flex: 0 0 auto; display: flex; align-items: center; gap: 10px;
  padding: 8px 16px; background: var(--warn-soft);
  border-bottom: 1px solid #f5d9a8; color: #6b5310; font-size: var(--fs-sm);
}
.recovery.hidden { display: none; }
.recovery b { font-size: var(--fs-sm); white-space: nowrap; }
.recovery-message {
  min-width: 0; overflow: hidden; text-overflow: ellipsis;
  white-space: nowrap; color: var(--muted);
}
.recovery-action {
  margin-left: auto; padding: 4px 10px; border-radius: 7px;
  border: 1px solid #f5d9a8; background: var(--panel); color: var(--warn);
  font-size: var(--fs-sm); white-space: nowrap;
}
.recovery-action:hover { background: #fff; border-color: var(--warn); }
.recovery-action:disabled { opacity: .6; cursor: default; }
.reconcile-box { width: min(780px, 94vw); height: min(720px, 88vh); }
.reconcile-body {
  flex: 1; min-height: 0; overflow: auto; padding: 14px 16px;
  display: flex; flex-direction: column; gap: 10px;
}
.reconcile-op {
  border: 1px solid var(--line); border-radius: 10px; padding: 10px 12px;
  background: var(--panel-2);
}
.reconcile-op .op-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.reconcile-op .op-name { font-weight: 650; color: #1e40af; font-family: var(--mono); }
.reconcile-op .op-state { color: var(--warn); font: var(--fs-micro)/1.4 var(--mono); }
.reconcile-op .op-meta {
  margin-left: auto; color: var(--faint); font: var(--fs-micro)/1.4 var(--mono);
}
.reconcile-op pre {
  margin: 6px 0; padding: 7px 9px; background: var(--panel);
  border: 1px solid var(--line); border-radius: 7px;
  font: 12px/1.5 var(--mono); white-space: pre-wrap; word-break: break-word;
  max-height: 140px; overflow: auto;
}
.reconcile-form {
  display: grid; grid-template-columns: 120px minmax(0, 1fr);
  gap: 8px; align-items: center; margin-top: 8px;
}
.reconcile-form label { font-size: var(--fs-sm); color: var(--muted); }
.reconcile-form select, .reconcile-form input[type="text"],
.reconcile-form textarea {
  width: 100%; padding: 6px 8px; border: 1px solid var(--line);
  border-radius: 7px; background: var(--panel); font-size: var(--fs-sm);
}
.reconcile-form textarea { min-height: 52px; resize: vertical; }
.reconcile-form .confirm {
  grid-column: 1 / -1; display: flex; align-items: center;
  gap: 6px; color: var(--muted); font-size: var(--fs-sm);
}
.reconcile-form .confirm input { width: auto; }
.reconcile-form button {
  grid-column: 1 / -1; justify-self: start; padding: 5px 12px;
  border: 1px solid var(--accent); border-radius: 7px;
  background: var(--accent); color: #fff; font-size: var(--fs-sm);
}
.reconcile-form button:disabled { opacity: .55; cursor: default; }
.reconcile-empty { color: var(--muted); font-size: var(--fs-sm); }
@media (max-width: 680px) {
  .reconcile-form { grid-template-columns: 1fr; }
  .recovery-message { display: none; }
}

/* ---- settings modal ---------------------------------------------- */
.modal {
  position: fixed; inset: 0; background: rgba(2, 6, 23, .55); z-index: 60;
  display: flex; align-items: center; justify-content: center; backdrop-filter: blur(2px);
}
.modal.hidden { display: none; }
.modal-box {
  width: min(980px, 94vw); height: min(720px, 88vh); background: var(--panel);
  border-radius: 14px; display: flex; flex-direction: column;
  box-shadow: 0 24px 70px rgba(2, 6, 23, .35); overflow: hidden;
}
.modal-head {
  display: flex; align-items: center; padding: 13px 16px;
  border-bottom: 1px solid var(--line); background: var(--panel-2);
}
.modal-head h2 { font-size: var(--fs-lg); margin: 0; }
.modal-head .icon { margin-left: auto; height: 28px; }
.modal-body { flex: 1; min-height: 0; display: grid; grid-template-columns: 240px 1fr; }
.provider-list {
  border-right: 1px solid var(--line); padding: 10px;
  display: flex; flex-direction: column; gap: 6px; overflow: auto;
}
.provider-item {
  padding: 8px 10px; border-radius: 8px; cursor: pointer;
  border: 1px solid transparent; transition: .12s ease;
}
.provider-item:hover { background: var(--panel-2); }
.provider-item.active { background: var(--accent-soft); border-color: #bfdbfe; }
.provider-item b { display: block; font-size: var(--fs-base); }
.provider-item span { color: var(--muted); font-size: var(--fs-micro); word-break: break-all; }
.provider-list > button {
  margin-top: auto; padding: 8px; border-radius: 8px;
  border: 1px dashed var(--line-strong); background: var(--panel); color: var(--muted);
}
.provider-panel { padding: 14px 16px; overflow: auto; }
#provider-form {
  display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: 12px; max-width: 760px; align-content: start;
}
#provider-form .form-actions { grid-column: 1 / -1; }
@media (max-width: 820px) { #provider-form { grid-template-columns: minmax(0, 1fr); } }
#provider-form label {
  display: flex; flex-direction: column; gap: 4px; font-size: var(--fs-sm); color: var(--muted);
}
#provider-form input, #provider-form select {
  padding: 8px 10px; border: 1px solid var(--line); border-radius: 8px;
  background: var(--panel); font-size: var(--fs-base);
}
#provider-form input:focus, #provider-form select:focus {
  outline: none; border-color: var(--accent); box-shadow: 0 0 0 3px rgba(37, 99, 235, .1);
}
.form-actions { display: flex; gap: 8px; }
.form-actions button, .provider-actions button {
  padding: 6px 12px; border-radius: 8px; border: 1px solid var(--line);
  background: var(--panel); font-size: var(--fs-sm);
}
.form-actions .primary { background: var(--accent); color: #fff; border-color: var(--accent); }
.provider-actions .danger { color: var(--error); border-color: #f0c7c2; }
.provider-head { display: flex; align-items: flex-start; gap: 12px; flex-wrap: wrap; }
.provider-actions { margin-left: auto; display: flex; gap: 6px; flex-wrap: wrap; justify-content: flex-end; }
.provider-actions button { white-space: nowrap; }
.provider-head .muted { display: block; color: var(--muted); font-size: var(--fs-sm); }
#pv-status { margin: 8px 0; font-size: var(--fs-sm); color: var(--muted); }
#model-search {
  width: 100%; padding: 8px 10px; border: 1px solid var(--line);
  border-radius: 8px; background: var(--panel); font-size: var(--fs-base); margin-bottom: 10px;
}
.model-group { margin-bottom: 12px; }
.model-group h3 {
  font: 600 var(--fs-micro)/1.3 var(--mono); color: var(--faint);
  margin: 0 0 4px; text-transform: uppercase; letter-spacing: .05em;
}
.model-row {
  display: flex; align-items: center; gap: 8px; padding: 6px 8px;
  border-radius: 7px; cursor: pointer; transition: .1s ease;
}
.model-row:hover { background: var(--panel-2); }
.model-row.active { background: var(--accent-soft); }
.model-row .name { font-size: var(--fs-base); }
.model-row .meta { color: var(--muted); font-size: var(--fs-micro); margin-left: auto; font-family: var(--mono); }
.model-row .tag {
  font-size: var(--fs-micro); padding: 0 5px; border-radius: 5px;
  background: var(--panel-3); color: #475569; min-width: 18px; text-align: center;
}

/* ---- responsive --------------------------------------------------- */
@media (max-width: 1180px) {
  :root { --sessions-w: 184px; }
  .chip.path { max-width: 240px; }
  .brand-text span { max-width: 200px; }
}
@media (max-width: 920px) {
  main { grid-template-columns: var(--sessions-w) 5px minmax(0, 1fr); }
  .chip.path { display: none; }
  .stats-popover {
    position: fixed; left: 12px; right: 12px; bottom: 0; width: auto;
  }
}
@media (max-width: 680px) {
  header { gap: 8px; padding: 0 10px; }
  .header-actions { gap: 4px; }
  header select { max-width: 112px; }
  .header-actions > .status:not(.goal-status) { display: none; }
  .brand-text b {
    max-width: 120px; overflow: hidden; text-overflow: ellipsis;
  }
  main { grid-template-columns: minmax(0, 1fr); }
  #sessions, #split-sessions { display: none; }
  .brand-text span { display: none; }
  .header-meta { display: none; }
  #chat { padding: 16px 12px 20px; }
  #compose { padding: 8px 12px 10px; }
  #statusbar { padding: 6px 12px; }
  .stats-popover {
    max-height: calc(100dvh - 24px); overflow: auto;
  }
  .stat.last-run { display: none; }
  .msg.user .bubble { max-width: 88%; }
  .modal-body { grid-template-columns: minmax(0, 1fr); }
  .provider-list {
    border-right: 0; border-bottom: 1px solid var(--line); max-height: 170px;
  }
}
@media (max-width: 440px) {
  .brand-text { display: none; }
  header select { max-width: 96px; }
  .icon { min-width: 28px; }
}
"""
