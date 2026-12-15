"""Static browser UI for the local chat server."""

try:
    from local_chat_page_ctf_flow_js import CTF_FLOW_JS
    from local_chat_page_ctf_think import CTF_THINK_CSS, CTF_THINK_HTML, CTF_THINK_JS
    from local_chat_page_ctf_trace import CTF_TRACE_CSS, CTF_TRACE_HTML
    from local_chat_page_ctf_trace_js import CTF_TRACE_JS
    from local_chat_page_js import PAGE_JS
    from local_chat_page_nav_js import NAV_JS
    from local_chat_page_router_js import ROUTER_JS
    from local_chat_page_traj_js import TRAJ_JS
except ImportError:  # imported as a package (harness.tools.local_chat_page)
    from .local_chat_page_ctf_flow_js import CTF_FLOW_JS
    from .local_chat_page_ctf_think import CTF_THINK_CSS, CTF_THINK_HTML, CTF_THINK_JS
    from .local_chat_page_ctf_trace import CTF_TRACE_CSS, CTF_TRACE_HTML
    from .local_chat_page_ctf_trace_js import CTF_TRACE_JS
    from .local_chat_page_js import PAGE_JS
    from .local_chat_page_nav_js import NAV_JS
    from .local_chat_page_router_js import ROUTER_JS
    from .local_chat_page_traj_js import TRAJ_JS

PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="icon" href="data:,">
<title>CTF Agent 控制台</title>
<style>
  :root {
    color-scheme: dark;
    --bg: #0b0f14;
    --bg-soft: #10161e;
    --panel: #141b24;
    --panel-2: #1a2330;
    --panel-3: #223044;
    --border: #263241;
    --border-soft: #1d2733;
    --text: #dbe4ee;
    --text-dim: #93a1b2;
    --text-faint: #627184;
    --accent: #5aa9ff;
    --accent-strong: #2f8cff;
    --green: #3ddc97;
    --red: #ff6b6b;
    --orange: #f2b84b;
    --purple: #b18cff;
    --mono: "Cascadia Code", "SFMono-Regular", Consolas, "Liberation Mono", monospace;
    --sans: "Inter", "Segoe UI", "Microsoft YaHei", sans-serif;
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; }
  body {
    margin: 0; height: 100vh; overflow: hidden;
    display: grid; grid-template-rows: 58px minmax(0, 1fr);
    background:
      radial-gradient(900px 420px at 18% -10%, rgba(90,169,255,.10), transparent 60%),
      radial-gradient(700px 380px at 92% 0%, rgba(124,92,255,.08), transparent 55%),
      var(--bg);
    color: var(--text); font: 14px/1.55 var(--sans);
  }
  button, input, textarea, select { font: inherit; }
  button {
    height: 32px; padding: 0 12px; border: 1px solid transparent; border-radius: 8px;
    background: var(--panel-3); color: var(--text); cursor: pointer;
    transition: background .15s ease, border-color .15s ease, opacity .15s ease;
  }
  button:hover { background: #2b3d56; }
  button:disabled { opacity: .45; cursor: default; }
  button.primary {
    background: linear-gradient(135deg, var(--accent), var(--accent-strong));
    color: #04101f; font-weight: 700;
  }
  button.ghost { background: transparent; border-color: var(--border); color: var(--text-dim); }
  button.ghost:hover { background: var(--panel-2); }
  button.icon-btn { width: 30px; height: 30px; padding: 0; color: var(--text-dim); }
  input, textarea {
    background: var(--bg-soft); color: var(--text);
    border: 1px solid var(--border); border-radius: 8px; outline: none;
  }
  input:focus, textarea:focus {
    border-color: rgba(90,169,255,.7);
    box-shadow: 0 0 0 3px rgba(90,169,255,.12);
  }
  * { scrollbar-width: thin; scrollbar-color: #2b394a transparent; }
  ::-webkit-scrollbar { width: 8px; height: 8px; }
  ::-webkit-scrollbar-thumb { background: #2b394a; border-radius: 8px; }
  ::-webkit-scrollbar-track { background: transparent; }

  .topbar {
    display: flex; align-items: center; gap: 22px; padding: 0 16px;
    background: rgba(16,22,30,.92); border-bottom: 1px solid var(--border);
    backdrop-filter: blur(12px); min-width: 0;
  }
  .brand { display: flex; align-items: center; gap: 10px; min-width: 176px; }
  .brand-mark {
    width: 30px; height: 30px; border-radius: 9px; display: grid; place-items: center;
    background: linear-gradient(135deg, var(--accent), var(--purple));
    color: #06101c; font-weight: 900; font-size: 15px;
  }
  .brand strong { display: block; font-size: 14px; letter-spacing: .2px; }
  .brand small { display: block; color: var(--text-faint); font-size: 10px; letter-spacing: .6px; text-transform: uppercase; }
  .brand a { color: var(--text-faint); font-size: 11px; text-decoration: none; margin-left: 6px; }
  .brand a:hover { color: var(--accent); }
  .view-tabs {
    display: flex; gap: 3px; padding: 3px; border-radius: 10px;
    background: var(--bg-soft); border: 1px solid var(--border-soft);
    flex: 0 0 auto;
  }
  .view-tab {
    height: 28px; padding: 0 14px; border: 0; border-radius: 7px;
    background: transparent; color: var(--text-faint); font-size: 12px; font-weight: 600;
    white-space: nowrap;
  }
  .view-tab:hover { color: var(--text); background: var(--panel-2); }
  .view-tab.active { color: var(--text); background: var(--panel-3); box-shadow: 0 1px 4px rgba(0,0,0,.3); }
  @keyframes ctfLivePulse {
    0%, 100% { box-shadow: 0 0 0 0 rgba(61,220,151,.55); }
    50% { box-shadow: 0 0 0 6px rgba(61,220,151,0); }
  }
  .view-tab.live {
    color: var(--green); background: rgba(61,220,151,.08);
    animation: ctfLivePulse 1.6s ease-out infinite;
  }
  .router-badge.live { animation: ctfLivePulse 1.6s ease-out infinite; }
  .view-tabs-right { flex: 0 0 auto; margin-left: 10px; }
  .chat-tabs { display: flex; gap: 3px; padding: 3px; align-self: flex-start; margin: 0 18px 8px; border-radius: 10px; background: var(--bg-soft); border: 1px solid var(--border-soft); }
  .chat-tab { height: 24px; padding: 0 12px; border: 0; border-radius: 7px; background: transparent; color: var(--text-faint); font-size: 11px; font-weight: 600; }
  .chat-tab:hover { color: var(--text); background: var(--panel-2); }
  .chat-tab.active { color: var(--text); background: var(--panel-3); box-shadow: 0 1px 4px rgba(0,0,0,.3); }
  .chat-panel { flex: 1 1 auto; min-height: 0; display: flex; flex-direction: column; }
  .chat-panel[hidden] { display: none; }
  .top-metrics { display: flex; gap: 6px; align-items: center; min-width: 0; overflow-x: auto; overflow-y: hidden; flex: 1 1 auto; justify-content: flex-start; }
  .top-metrics-set { display: flex; gap: 6px; align-items: center; min-width: 0; margin-left: auto; }
  .top-metrics-set[hidden] { display: none; }
  .metric {
    min-width: 70px; padding: 4px 9px; border-radius: 8px;
    background: var(--bg-soft); border: 1px solid var(--border-soft);
  }
  .metric em {
    display: block; font-style: normal; font-size: 9px; letter-spacing: .8px;
    text-transform: uppercase; color: var(--text-faint);
  }
  .metric b {
    display: block; font-size: 12px; font-weight: 650; color: var(--text);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 120px;
  }
  .metric b.good { color: var(--green); }
  .metric b.warn { color: var(--orange); }
  .metric b.bad { color: var(--red); }

  .app { display: flex; min-width: 0; min-height: 0; }
  .rail {
    width: 20%; flex: 0 0 20%; min-width: 260px; max-width: 520px;
    display: flex; flex-direction: column; min-height: 0;
    background: rgba(13,18,25,.82); border-right: 1px solid var(--border);
  }
  .rail-nav {
    flex: 1 1 auto; min-height: 120px; max-height: 42vh; overflow-y: auto;
    padding: 12px 12px 10px;
  }
  .session-summary { display: flex; flex-direction: column; gap: 6px; }
  .rail-think {
    flex: 0 0 auto; height: 46%; min-height: 130px; max-height: 80%;
    margin: 12px 12px 0;
    display: flex; flex-direction: column; overflow: hidden;
  }
  .rail-think .ctf-think-stream {
    flex: 1 1 auto; min-height: 0; max-height: none;
  }
  .rail-divider {
    flex: 0 0 auto; height: 10px; margin: 2px 12px 0; cursor: row-resize;
    display: flex; align-items: center; justify-content: center;
    touch-action: none;
  }
  .rail-divider::before {
    content: ""; width: 44px; height: 3px; border-radius: 2px;
    background: var(--border-soft);
  }
  .rail-divider:hover::before, .rail-divider.dragging::before {
    background: var(--accent);
  }
  .session-summary-row {
    display: flex; align-items: center; gap: 7px; width: 100%;
    padding: 5px 8px; border: 1px solid var(--border-soft); border-radius: 8px;
    background: var(--panel); color: var(--text-dim); font-size: 11px;
  }
  .session-summary-row:hover { color: var(--text); border-color: var(--border); }
  .session-summary-note {
    padding: 5px 8px; border: 1px solid rgba(226,153,42,.35); border-radius: 8px;
    background: rgba(226,153,42,.07); color: var(--text-dim); font-size: 10.5px;
    overflow-wrap: anywhere;
  }
  .side-block { margin-bottom: 16px; }
  .side-title {
    display: flex; align-items: center; justify-content: space-between;
    margin: 0 2px 8px; color: var(--text-faint); font-size: 10px;
    letter-spacing: .9px; text-transform: uppercase; font-weight: 700;
  }
  .dot { width: 7px; height: 7px; border-radius: 50%; flex: 0 0 auto; }
  .muted { color: var(--text-faint); font-size: 11px; }

  .workspace { flex: 1; min-width: 0; min-height: 0; display: flex; flex-direction: column; }
  .view { display: none; flex: 1; min-width: 0; min-height: 0; }
  .view.active { display: flex; flex-direction: column; }
  .router-wrap { flex: 1; min-height: 0; overflow-y: auto; padding: 14px 18px 24px; }
  .router-toolbar { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 10px; }
  .router-badge { padding: 3px 9px; border-radius: 999px; font-size: 11px; font-weight: 700; border: 1px solid var(--border); }
  .router-badge.good { color: var(--green); border-color: rgba(61,220,151,.4); background: rgba(61,220,151,.08); }
  .router-badge.warn { color: var(--orange); border-color: rgba(242,184,75,.4); background: rgba(242,184,75,.08); }
  .router-badge.bad { color: var(--red); border-color: rgba(255,107,107,.4); background: rgba(255,107,107,.08); }
  .ctf-mode { width: 100%; max-width: 1500px; box-sizing: border-box; flex: 1 1 auto; min-width: 0; min-height: 0; overflow-y: auto; margin: 0 auto; padding: 14px 18px 28px; }
  .ctf-header { display: flex; flex-wrap: wrap; align-items: center; gap: 10px 14px; margin-bottom: 10px; min-width: 0; }
  .ctf-header-slots { display: flex; align-items: center; min-width: 0; flex: 1 1 320px; }
  .ctf-title { display: flex; align-items: center; gap: 10px; flex: 0 0 auto; }
  .ctf-grid { display: grid; grid-template-columns: minmax(0, 1.65fr) minmax(300px, .85fr); gap: 12px; align-items: stretch; }
  .ctf-left, .ctf-right { display: flex; flex-direction: column; gap: 12px; min-width: 0; min-height: 0; height: 100%; }
  .ctf-left .ctf-card:last-child { flex: 1 1 auto; min-height: 180px; display: flex; flex-direction: column; }
  .ctf-left .ctf-card:last-child .router-table-wrap { flex: 1 1 auto; min-height: 0; max-height: none; }
  .ctf-card { border: 1px solid var(--border-soft); border-radius: 10px; background: var(--panel); padding: 10px; min-width: 0; }
  .ctf-card-head { display: flex; justify-content: space-between; gap: 8px; align-items: baseline; margin-bottom: 7px; }
  .ctf-card-head strong { color: var(--text); font-size: 12px; }
  .ctf-card-head .muted { font-size: 10px; }
  .router-dependencies { display: flex; flex-wrap: wrap; gap: 6px; font-size: 11px; }
  .router-dependency { padding: 5px 8px; border: 1px solid var(--border-soft); border-radius: 7px; background: var(--bg-soft); font-family: var(--mono); font-size: 10px; color: var(--text-dim); }
  .router-dependency b { color: var(--accent); }
  .router-dependencies .muted { font-size: 11px; }
  .ctf-external-card { position: sticky; top: 0; display: flex; flex-direction: column; height: 100%; min-height: 0; }
  .ctf-external-toggle { width: 100%; display: flex; justify-content: space-between; align-items: center; border: 0; background: transparent; color: var(--text); font: inherit; font-weight: 700; padding: 2px 0 6px; cursor: pointer; }
  .ctf-external-chevron { color: var(--text-faint); transition: transform .15s ease; }
  .ctf-external-card.collapsed .ctf-external-chevron { transform: rotate(-90deg); }
  .ctf-external-card.collapsed .ctf-external-hint, .ctf-external-card.collapsed .ctf-external-body { display: none; }
  .ctf-external-hint { color: var(--text-faint); font-size: 10px; margin-bottom: 7px; }
  .ctf-external-body { flex: 1 1 auto; min-height: 0; max-height: 64vh; overflow-y: auto; display: flex; flex-direction: column; }
  .ctf-external-body details { flex: 0 0 auto; min-height: 0; overflow: visible; border: 1px solid var(--border-soft); border-radius: 8px; margin-bottom: 7px; background: var(--bg-soft); }
  .ctf-external-body summary { cursor: pointer; padding: 6px 8px; color: var(--text); font-family: var(--mono); font-size: 10.5px; }
  .ctf-external-body pre { margin: 0; padding: 7px 8px; border-top: 1px solid var(--border-soft); white-space: pre-wrap; overflow-wrap: anywhere; font-size: 10px; color: var(--text-dim); max-height: 38vh; overflow: auto; }
  .ctf-external-body .external-empty { color: var(--text-faint); font-size: 11px; }
  @media (max-width: 1000px) { .ctf-grid { grid-template-columns: 1fr; } .ctf-external-card { position: static; } }
  .router-metrics { display: flex; gap: 6px; align-items: center; }
  .router-metric { min-width: 70px; padding: 4px 9px; border: 1px solid var(--border-soft); border-radius: 8px; background: var(--bg-soft); }
  .router-metric em { display: block; font-style: normal; color: var(--text-faint); font-size: 9px; letter-spacing: .8px; text-transform: uppercase; }
  .router-metric b { display: block; color: var(--text); font-size: 12px; font-weight: 650; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 120px; }
  .router-metric b.good { color: var(--green); }
  .router-paths { margin-bottom: 12px; color: var(--text-faint); font-family: var(--mono); font-size: 10px; overflow-wrap: anywhere; }
  .router-directive-note { display: flex; gap: 10px; align-items: center; margin-bottom: 12px; flex-wrap: wrap; font-size: 11px; }
  .router-setup { margin-bottom: 12px; }
  .router-setup-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 8px; }
  .router-setup-grid label { display: flex; flex-direction: column; gap: 4px; font-size: 11px; color: var(--text-dim); }
  .router-setup-grid input { height: 32px; padding: 0 9px; }
  .router-setup-actions { display: flex; align-items: center; gap: 10px; margin-top: 9px; flex-wrap: wrap; }
  .router-setup-actions .muted { font-size: 11px; }
  .bad-text { color: var(--red); }
  .router-env-list { display: flex; flex-direction: column; gap: 6px; }
  .router-env-row { display: grid; grid-template-columns: minmax(130px, 210px) 1fr auto; gap: 6px; align-items: center; }
  .router-env-row input { height: 30px; padding: 0 9px; font-family: var(--mono); font-size: 11px; }
  .router-env-row .secret-set { color: var(--text-faint); font-size: 11px; }
  .router-section-title { margin: 12px 0 7px; color: var(--text-faint); font-size: 10px; letter-spacing: .9px; text-transform: uppercase; font-weight: 700; }
  .router-workers { display: flex; gap: 8px; overflow-x: auto; padding-bottom: 3px; flex: 1 1 auto; min-width: 0; }
  .router-worker { flex: 0 0 120px; max-width: 120px; padding: 6px 9px; border: 1px solid var(--border-soft); border-radius: 9px; background: var(--panel); }
  .router-worker.running { border-color: rgba(61,220,151,.38); background: #0f1a18; }
  .router-worker.scouting { border-color: rgba(122,162,247,.35); background: #111827; }
  .router-worker.local { border-color: rgba(61,220,151,.22); background: #0e1716; }
  .router-worker.reserve { opacity: .72; }
  .router-worker-head { display: flex; justify-content: space-between; gap: 6px; align-items: center; font-size: 10.5px; }
  .router-worker-head span { color: var(--text-faint); font-size: 9.5px; }
  .router-worker-challenge { margin-top: 3px; font-family: var(--mono); font-size: 11.5px; color: var(--text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .router-worker-meta { margin-top: 2px; color: var(--text-faint); font-size: 9.5px; font-family: var(--mono); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .router-worker { cursor: pointer; }
  .router-worker.selected { outline: 1px solid var(--accent); }
  .router-detail { margin-bottom: 12px; }
  .router-detail[hidden] { display: none; }
  .router-detail-head { display: flex; justify-content: space-between; gap: 10px; align-items: baseline; }
  .router-detail-head strong { font-family: var(--mono); color: var(--accent); font-size: 12px; }
  .router-detail-meta { color: var(--text-faint); font-family: var(--mono); font-size: 10px; margin: 4px 0 7px; }
  .router-worker-stats { display: flex; gap: 6px; flex-wrap: wrap; margin: 0 0 9px; }
  .router-stat { padding: 4px 7px; border: 1px solid var(--border-soft); border-radius: 7px; background: var(--bg-soft); font-size: 10px; color: var(--text-dim); }
  .router-stat b { color: var(--text); font-family: var(--mono); margin-left: 4px; }
  .router-worker-summary { margin: 0 0 9px; padding: 7px 9px; border: 1px solid var(--border-soft); border-radius: 8px; background: var(--bg-soft); font-size: 11px; line-height: 1.55; }
  .router-worker-summary .summary-line { margin: 2px 0; white-space: pre-wrap; overflow-wrap: anywhere; }
  .router-worker-summary b { color: var(--accent); font-family: var(--mono); font-size: 10px; margin-right: 5px; }
  .router-detail-grid { display: grid; grid-template-columns: minmax(0,1.45fr) minmax(0,1fr); gap: 10px; }
  @media (max-width: 900px) { .router-detail-grid { grid-template-columns: 1fr; } }
  .router-detail h4 { margin: 0 0 5px; color: var(--text-faint); font-size: 10px; letter-spacing: .7px; text-transform: uppercase; }
  .router-conversation, .router-detail-log { max-height: 34vh; overflow: auto; border: 1px solid var(--border-soft); border-radius: 8px; background: var(--bg-soft); padding: 7px 9px; }
  .router-conversation .turn { padding: 5px 0; border-bottom: 1px solid rgba(38,50,65,.45); font-size: 11px; white-space: pre-wrap; overflow-wrap: anywhere; }
  .router-conversation .turn:last-child { border-bottom: 0; }
  .router-conversation .turn b { color: var(--accent); font-family: var(--mono); font-size: 9px; text-transform: uppercase; margin-right: 5px; }
  .router-detail-log { font-family: var(--mono); font-size: 10px; white-space: pre-wrap; overflow-wrap: anywhere; }
  .router-table-wrap { overflow: auto; border: 1px solid var(--border-soft); border-radius: 9px; }
  .router-table { width: 100%; height: 100%; border-collapse: collapse; font-size: 11px; }
  .router-table th, .router-table td { padding: 6px 8px; text-align: left; border-bottom: 1px solid var(--border-soft); white-space: nowrap; }
  .router-table th { position: sticky; top: 0; background: var(--panel-2); color: var(--text-faint); font-size: 9px; letter-spacing: .6px; text-transform: uppercase; }
  .router-table .mono { font-family: var(--mono); }
  .router-table .router-local { color: #3ddc97; }
  .router-table .router-slot { color: #f2b84b; }
  .router-events { max-height: 28vh; overflow-y: auto; border: 1px solid var(--border-soft); border-radius: 9px; background: var(--bg-soft); padding: 6px 9px; }
  .router-event { display: flex; gap: 8px; align-items: baseline; padding: 3px 0; border-bottom: 1px solid rgba(38,50,65,.45); font-size: 11px; }
  .router-event:last-child { border-bottom: 0; }
  .router-event strong { color: var(--accent); font-family: var(--mono); font-size: 10.5px; }
  .router-event span:last-child { color: var(--text-dim); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .session-hint { flex: 0 0 auto; padding: 6px 16px; color: #d8b45a; background: #201b10; font-size: 11px; }
  .session-hint:empty { display: none; }
  .notices { flex: 0 0 auto; max-height: 30vh; overflow-y: auto; padding: 10px 18px 0; }
  #pending { margin: 0 0 8px; color: var(--text-faint); font-size: 12px; white-space: pre-wrap; }
  #log { flex: 1 1 auto; overflow-y: auto; padding: 16px 20px 28px; }
  .msg {
    position: relative; max-width: 1120px; margin: 0 auto 11px; padding: 11px 13px;
    border: 1px solid var(--border-soft); border-radius: 10px; background: var(--panel);
  }
  .msg .tag {
    display: flex; align-items: center; gap: 7px; margin-bottom: 5px;
    color: var(--text-faint); font-size: 10px; letter-spacing: .7px;
    text-transform: uppercase; font-weight: 700;
  }
  .msg .body { white-space: pre-wrap; overflow-wrap: anywhere; }
  .msg.you { border-left: 3px solid var(--accent); background: #111f31; }
  .msg.think { border-left: 3px solid var(--purple); background: #171a28; color: #c9c4e6; }
  .msg.tool { border-left: 3px solid var(--green); background: #0f1a18; }
  .msg.tool .body { font-family: var(--mono); font-size: 12.5px; color: #b7e6cd; }
  .msg.answer { border-left: 3px solid var(--accent); background: #101c2a; }
  .msg.error { border-left: 3px solid var(--red); background: #241416; }
  .msg.note { border-left: 3px solid var(--orange); background: #211c10; }
  .msg .copy-btn {
    position: absolute; top: 8px; right: 8px; height: 24px; padding: 0 8px;
    opacity: 0; background: var(--panel-3); color: var(--text-dim); font-size: 10px;
  }
  .msg:hover .copy-btn { opacity: 1; }
  .tool-output { max-height: 260px; overflow: auto; }
  .tool-output.expanded { max-height: none; }
  .tool-toggle {
    margin-top: 6px; height: 24px; padding: 0 8px; font-size: 10px;
    background: transparent; border: 1px solid var(--border); color: var(--text-dim);
  }
  .approval, .reconciliation {
    max-width: 1120px; margin: 0 auto 10px; padding: 11px 13px;
    border: 1px solid #6b5420; border-radius: 10px; background: #211c10;
    white-space: pre-wrap; overflow-wrap: anywhere; font-size: 12px;
  }
  .reconciliation { border-color: #6b3f2a; background: #231610; }
  .approval button, .reconciliation button { margin-top: 8px; margin-right: 6px; }
  .reconciliation textarea { display: block; width: 100%; min-height: 60px; margin-top: 8px; padding: 7px; }

  .trace-toolbar {
    flex: 0 0 auto; display: flex; align-items: center; gap: 8px;
    padding: 8px 14px; background: var(--bg-soft); border-bottom: 1px solid var(--border);
    flex-wrap: wrap;
  }
  .trace-toolbar input { flex: 1; min-width: 200px; height: 32px; padding: 0 10px; font-size: 12px; }
  .filter-chips { display: flex; gap: 3px; flex-wrap: wrap; }
  .filter-chip {
    height: 28px; padding: 0 10px; border: 1px solid var(--border-soft);
    background: transparent; color: var(--text-faint); font-size: 11px;
  }
  .filter-chip.active { background: var(--panel-3); color: var(--text); border-color: var(--border); }
  .diag-summary {
    flex: 0 0 auto; display: flex; align-items: stretch; gap: 6px;
    padding: 6px 14px; overflow-x: auto;
    background: var(--bg-soft); border-bottom: 1px solid var(--border);
  }
  .diag-summary:empty { display: none; }
  .diag-stat {
    min-width: 92px; padding: 3px 8px; border-radius: 7px;
    background: var(--panel); border: 1px solid var(--border-soft);
  }
  .diag-stat em {
    display: block; font-style: normal; font-size: 9px; letter-spacing: .7px;
    text-transform: uppercase; color: var(--text-faint); white-space: nowrap;
  }
  .diag-stat b {
    display: block; font-size: 12px; font-weight: 650; color: var(--text);
    white-space: nowrap;
  }
  .diag-stat b.good { color: var(--green); }
  .diag-stat b.warn { color: var(--orange); }
  .diag-stat b.bad { color: var(--red); }
  .diag-stat small { display: block; color: var(--text-faint); font-size: 9px; white-space: nowrap; }
  .diag-scope {
    align-self: center; margin-right: 2px; color: var(--text-faint);
    font-family: var(--mono); font-size: 10.5px; white-space: nowrap;
  }
  .diag-panel {
    margin-bottom: 8px; border: 1px solid var(--border-soft); border-radius: 9px;
    background: rgba(20,27,36,.72); overflow: hidden;
  }
  .diag-head {
    display: flex; align-items: center; gap: 8px;
    padding: 4px 8px; background: var(--panel-2);
  }
  .diag-toggle {
    flex: 1; min-width: 0; height: 24px; padding: 0; background: transparent;
    border: 0; color: var(--text-dim); font-size: 11px; font-weight: 650; text-align: left;
  }
  .diag-toggle:hover { background: transparent; color: var(--text); }
  .diag-toggle::before { content: "▾ "; color: var(--text-faint); }
  .diag-panel.collapsed .diag-toggle::before { content: "▸ "; }
  .diag-panel.collapsed #diagList { display: none; }
  .diag-switch {
    display: inline-flex; align-items: center; gap: 4px;
    color: var(--text-faint); font-size: 10px; white-space: nowrap; cursor: pointer;
  }
  .diag-switch input {
    width: 12px; height: 12px; margin: 0; padding: 0;
    appearance: auto; background: transparent; border: 0; border-radius: 0;
    box-shadow: none; accent-color: var(--accent);
  }
  .diag-switch input:focus { box-shadow: none; }
  .diag-list { max-height: 26vh; overflow-y: auto; }
  .diag-empty { padding: 10px; color: var(--text-faint); font-size: 11px; text-align: center; }
  .diag-row {
    display: flex; align-items: baseline; gap: 6px; width: 100%; height: auto;
    padding: 4px 8px; border: 0; border-top: 1px solid var(--border-soft);
    border-radius: 0; background: transparent; color: var(--text-dim);
    font-size: 11px; text-align: left;
  }
  .diag-row:hover { background: var(--panel-2); }
  .diag-row.active { background: #13243a; }
  .diag-row.severity-error { box-shadow: inset 2px 0 0 var(--red); }
  .diag-row.severity-warn { box-shadow: inset 2px 0 0 var(--orange); }
  .diag-row.severity-info { box-shadow: inset 2px 0 0 var(--accent); }
  .diag-sev { flex: 0 0 auto; font-size: 9px; font-weight: 700; }
  .diag-row.severity-error .diag-sev { color: var(--red); }
  .diag-row.severity-warn .diag-sev { color: var(--orange); }
  .diag-row.severity-info .diag-sev { color: var(--accent); }
  .diag-time { flex: 0 0 auto; color: var(--text-faint); font-family: var(--mono); font-size: 9.5px; }
  .diag-cat { flex: 0 0 auto; color: var(--accent); font-family: var(--mono); font-size: 9.5px; }
  .diag-title { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .trace-split { flex: 1; min-height: 0; display: grid; grid-template-columns: minmax(340px, 46%) minmax(0, 1fr); }
  .trace-left { min-height: 0; overflow: auto; padding: 8px 10px 24px; border-right: 1px solid var(--border); }
  .trace-right { min-height: 0; display: flex; flex-direction: column; }
  .mini-bars {
    display: flex; align-items: flex-end; gap: 2px; height: 28px;
    padding: 4px 2px 5px; margin-bottom: 8px;
    border-bottom: 1px solid var(--border-soft); overflow: hidden;
  }
  .mini-bar {
    flex: 1 1 0; min-width: 2px; max-width: 7px; border-radius: 2px 2px 0 0;
    background: var(--green); opacity: .7; cursor: pointer;
  }
  .mini-bar:hover { opacity: 1; }
  .mini-bar.fail { background: var(--red); }
  .mini-bar.running { background: var(--accent); }
  .run-card {
    margin-bottom: 10px; border: 1px solid var(--border-soft); border-radius: 10px;
    background: rgba(20,27,36,.72); overflow: hidden;
  }
  .run-head {
    display: flex; align-items: center; gap: 8px; padding: 8px 10px;
    background: var(--panel-2); cursor: pointer; user-select: none;
  }
  .run-head:hover { background: #202c3c; }
  .run-id { font-family: var(--mono); font-size: 11.5px; color: var(--text); }
  .run-meta { color: var(--text-faint); font-size: 10.5px; }
  .run-body { padding: 5px 7px 8px; }
  .run-card.collapsed .run-body { display: none; }
  .run-summary { display: flex; flex-wrap: wrap; gap: 4px; padding: 0 10px 6px; }
  .run-summary .badge { height: 17px; }
  .run-timebar {
    display: flex; gap: 2px; height: 4px; margin: 0 10px 7px;
    border-radius: 3px; overflow: hidden; background: var(--border-soft);
  }
  .run-timebar span { display: block; height: 100%; min-width: 0; }
  .run-timebar .model { background: var(--accent); }
  .run-timebar .tool { background: var(--green); }
  .run-timebar .other { background: var(--text-faint); opacity: .55; }
  .turn { border-left: 1px solid var(--border); margin: 0 0 4px 9px; padding: 0 0 3px 10px; }
  .turn-head {
    display: flex; align-items: center; gap: 8px; padding: 4px 6px;
    border-radius: 6px; cursor: pointer; user-select: none;
  }
  .turn-head:hover { background: var(--panel-2); }
  .turn-title { font-family: var(--mono); font-size: 11.5px; color: var(--text); min-width: 52px; }
  .turn-meta { color: var(--text-faint); font-size: 10.5px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .turn-badges { display: flex; align-items: center; gap: 3px; flex: 0 0 auto; overflow: hidden; }
  .turn-badges .badge { height: 16px; padding: 0 5px; font-size: 9px; }
  .turn-dot { width: 6px; height: 6px; border-radius: 50%; background: var(--green); flex: 0 0 auto; }
  .turn-dot.running { background: var(--accent); }
  .turn-tools { display: flex; flex-direction: column; gap: 2px; margin: 2px 0 0 6px; }
  .turn.collapsed .turn-tools { display: none; }
  .tool-row {
    display: flex; align-items: center; gap: 7px; min-width: 0;
    padding: 4px 7px; border: 1px solid transparent; border-radius: 6px;
    cursor: pointer; font-size: 11.5px;
  }
  .tool-row:hover { background: var(--panel-2); }
  .tool-row.selected { border-color: rgba(90,169,255,.6); background: #13243a; }
  .tool-icon { width: 16px; text-align: center; color: var(--text-faint); flex: 0 0 auto; }
  .tool-name { font-family: var(--mono); color: var(--accent); min-width: 62px; flex: 0 0 auto; }
  .tool-cmd { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--text-dim); }
  .tool-dur { color: var(--text-faint); font-family: var(--mono); font-size: 10px; flex: 0 0 auto; }
  .tool-out { color: var(--text-faint); font-family: var(--mono); font-size: 10px; flex: 0 0 auto; }
  .status-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--green); flex: 0 0 auto; }
  .status-dot.failed { background: var(--red); }
  .status-dot.unknown { background: var(--orange); }
  .status-dot.running { background: var(--accent); }
  .badge {
    display: inline-flex; align-items: center; height: 18px; padding: 0 6px;
    border-radius: 5px; background: var(--panel-3); color: var(--text-dim);
    font-size: 9.5px; font-weight: 650; letter-spacing: .3px; white-space: nowrap;
  }
  .badge.good { background: rgba(61,220,151,.13); color: var(--green); }
  .badge.bad { background: rgba(255,107,107,.13); color: var(--red); }
  .badge.warn { background: rgba(242,184,75,.13); color: var(--orange); }
  .badge.info { background: rgba(90,169,255,.13); color: var(--accent); }
  .badge.flag { background: rgba(177,140,255,.15); color: var(--purple); }
  .empty { padding: 26px 12px; color: var(--text-faint); font-size: 12px; text-align: center; }
  .raw-head {
    flex: 0 0 auto; display: flex; align-items: center; gap: 10px;
    padding: 8px 12px; background: var(--panel-2); border-bottom: 1px solid var(--border);
  }
  .raw-head strong { font-size: 11px; letter-spacing: .6px; text-transform: uppercase; color: var(--text-dim); }
  .raw-head .spacer { flex: 1; }
  .link-btn { height: 24px; padding: 0 8px; background: transparent; color: var(--accent); font-size: 10.5px; }
  .raw-table-wrap { flex: 1; min-height: 0; overflow: auto; }
  .raw-table { width: 100%; border-collapse: collapse; table-layout: fixed; font: 11.5px/1.45 var(--mono); }
  .raw-table th {
    position: sticky; top: 0; z-index: 1; padding: 6px 8px; text-align: left;
    background: var(--panel-2); color: var(--text-faint); font-weight: 600;
    border-bottom: 1px solid var(--border); white-space: nowrap;
  }
  .raw-table td { padding: 4px 8px; border-bottom: 1px solid var(--border-soft); vertical-align: top; }
  .raw-table tr:hover td { background: rgba(90,169,255,.05); }
  .raw-table tr.selected td { background: rgba(90,169,255,.11); }
  .raw-table th:nth-child(1) { width: 44px; }
  .raw-table th:nth-child(2) { width: 22%; }
  .raw-table th:nth-child(3) { width: 40px; }
  .raw-table th:nth-child(4) { width: 58px; }
  .raw-table th:nth-child(5) { width: 80px; }
  .raw-table th:nth-child(6) { width: 56px; }
  .raw-seq { color: var(--text-faint); }
  .raw-kind { color: var(--accent); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .raw-kind.error { color: var(--red); }
  .raw-kind.tool { color: var(--green); }
  .raw-level { white-space: nowrap; font-size: 10px; font-weight: 650; }
  .raw-level.error { color: var(--red); }
  .raw-level.warn { color: var(--orange); }
  .raw-level.info { color: var(--text-faint); font-weight: 500; }
  .raw-ts { color: var(--text-faint); white-space: nowrap; font-size: 10.5px; overflow: hidden; text-overflow: ellipsis; }
  .raw-dur { color: var(--text-faint); white-space: nowrap; font-size: 10.5px; }
  .raw-payload {
    color: var(--text-dim); white-space: nowrap; overflow: hidden;
    text-overflow: ellipsis;
  }
  .raw-detail {
    flex: 0 0 auto; margin: 0; padding: 9px 12px; max-height: 34vh; overflow: auto;
    border-top: 1px solid var(--border); background: #080c11;
    font: 11.5px/1.45 var(--mono); white-space: pre-wrap; color: #b9c7d6;
  }
  .older-row { text-align: center; padding: 8px; }

  .composer {
    display: flex; gap: 8px; align-items: flex-end; padding: 10px 16px 13px;
    background: rgba(13,18,25,.96); border-top: 1px solid var(--border);
  }
  .composer-input { flex: 1 1 auto; min-width: 0; }
  .composer textarea {
    width: 100%; min-height: 48px; max-height: 170px; resize: vertical;
    padding: 8px 10px; font-size: 13px;
  }
  .composer .actions { display: flex; gap: 5px; flex-wrap: wrap; justify-content: flex-end; }
  .composer .hint { display: block; margin-top: 4px; color: var(--text-faint); font-size: 10px; text-align: right; }
  .rail .composer {
    flex: 0 0 auto; margin-top: auto; flex-direction: column;
    align-items: stretch; gap: 7px;
    padding: 10px 12px 12px;
  }
  .rail .composer-input { flex: 0 0 auto; }
  .rail .composer textarea { min-height: 66px; max-height: 38vh; font-size: 12.5px; }
  .rail .composer .actions {
    display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 5px;
  }
  .rail .composer .actions button { width: 100%; padding: 0 4px; }
  .rail .composer .hint { text-align: left; line-height: 1.45; }

  @media (max-width: 980px) {
    .rail { width: 260px; flex-basis: 260px; }
    .top-metrics .metric:nth-child(n+4) { display: none; }
    .trace-split { grid-template-columns: minmax(280px, 52%) minmax(0, 1fr); }
  }
  @media (max-width: 760px) {
    .rail { width: 232px; flex-basis: 232px; }
    .top-metrics { display: none; }
    .brand small { display: none; }
  }
""" + CTF_TRACE_CSS + CTF_THINK_CSS + """
</style>
</head>
<body>
<header class="topbar">
  <div class="brand">
    <div class="brand-mark">C</div>
    <div>
      <strong>CTF Agent</strong>
      <small>TSecBench · local debug</small>
    </div>
  </div>
  <nav class="view-tabs" role="tablist" aria-label="视图">
    <button type="button" class="view-tab active" data-view="chat" role="tab">对话</button>
  </nav>
  <div class="top-metrics">
    <div id="topMetrics" class="top-metrics-set">
      <span class="metric"><em>运行</em><b id="metricRun">空闲</b></span>
      <span class="metric"><em>当前题目</em><b id="metricChallenge">—</b></span>
      <span class="metric"><em>活跃靶场</em><b id="metricActive">0</b></span>
      <span class="metric"><em>已提交</em><b id="metricSubmitted">0</b></span>
      <span class="metric"><em>FLAG</em><b id="metricFlags">0</b></span>
    </div>
    <div id="routerMetrics" class="router-metrics top-metrics-set" hidden></div>
  </div>
  <nav class="view-tabs view-tabs-right" role="tablist" aria-label="CTF 视图">
    <button type="button" class="view-tab" data-view="router" role="tab">CTF Mode</button>
  </nav>
</header>

<div class="app">
  <aside class="rail">
    <section class="rail-think ctf-card ctf-think-card">
      <div class="ctf-think-head">
        <strong>指挥官思考流</strong>
        <span id="routerThinkState" class="ctf-think-state">等待</span>
      </div>
      <div id="routerThinkStream" class="ctf-think-stream"></div>
    </section>
    <div id="railDivider" class="rail-divider" role="separator" aria-orientation="horizontal" title="拖动调整高度"></div>
    <div class="rail-nav">
      <section class="side-block">
        <div id="sessions" class="session-summary"></div>
      </section>
    </div>
    <form id="form" class="composer">
      <div class="composer-input">
        <textarea id="box" placeholder="回车发送。Shift+回车换行。Ctrl+回车插入到下一次模型调用。" autofocus></textarea>
        <span class="hint">Ctrl+Enter 插入 · 空输入插入时提升最新队列项</span>
      </div>
      <div class="actions">
        <button type="submit" id="send" class="primary">发送</button>
        <button type="button" id="steer" class="ghost">插入</button>
        <button type="button" id="cancel" class="ghost">停止</button>
        <button type="button" id="reset" class="ghost">清空</button>
      </div>
    </form>
  </aside>

  <main class="workspace">
    <div id="sessionHint" class="session-hint"></div>

    <section id="chatView" class="view active" role="tabpanel">
      <div class="chat-tabs" role="tablist" aria-label="会话视图">
        <button type="button" class="chat-tab active" data-chat-view="chat" role="tab">对话</button>
        <button type="button" class="chat-tab" data-chat-view="trace" role="tab">轨迹</button>
      </div>
      <div id="chatPanel" class="chat-panel">
        <div class="notices">
          <p id="pending">空闲</p>
          <section id="approvals"></section>
          <section id="reconciliations"></section>
        </div>
        <main id="log"></main>
      </div>
      <section id="traceView" class="view" role="tabpanel">
        <div class="trace-toolbar">
          <input id="traceSearch" placeholder="搜索轮次、工具、命令、事件...">
          <div class="filter-chips" id="traceFilters">
            <button type="button" class="filter-chip active" data-filter="all">全部</button>
            <button type="button" class="filter-chip" data-filter="model">模型</button>
            <button type="button" class="filter-chip" data-filter="tool">工具</button>
            <button type="button" class="filter-chip" data-filter="error">错误</button>
            <button type="button" class="filter-chip" data-filter="flag">FLAG</button>
            <button type="button" class="filter-chip" data-filter="ctf">CTF</button>
            <button type="button" class="filter-chip" data-filter="context">上下文</button>
          </div>
          <button type="button" id="traceRefresh" class="icon-btn" title="刷新轨迹">↻</button>
          <span id="traceMeta" class="muted"></span>
        </div>
        <div id="diagSummary" class="diag-summary"></div>
        <div class="trace-split">
          <div class="trace-left">
            <section id="diagPanel" class="diag-panel">
              <div class="diag-head">
                <button type="button" id="diagToggle" class="diag-toggle" title="折叠诊断">诊断 (0)</button>
                <label class="diag-switch"><input type="checkbox" id="diagErrorsOnly">只看警告/错误</label>
              </div>
              <div id="diagList" class="diag-list"><div class="diag-empty">还没有诊断事件。</div></div>
            </section>
            <div id="traceMini" class="mini-bars"></div>
            <div id="traceTimeline"></div>
          </div>
          <div class="trace-right">
            <div class="raw-head">
              <strong>原始事件</strong>
              <span id="rawFilter" class="muted"></span>
              <span class="spacer"></span>
              <span id="rawMeta" class="muted"></span>
              <button type="button" id="rawClear" class="link-btn">清除过滤</button>
            </div>
            <div class="raw-table-wrap">
              <table class="raw-table">
                <thead><tr><th>序号</th><th>类型</th><th>级别</th><th>轮/步</th><th>时间 (本地)</th><th>耗时</th><th>数据</th></tr></thead>
                <tbody id="rawBody"></tbody>
              </table>
            </div>
            <pre id="rawDetail" class="raw-detail" hidden></pre>
          </div>
        </div>
      </section>
    </section>

    <section id="routerView" class="view" role="tabpanel">
      <div class="ctf-mode">
        <header class="ctf-header">
          <div class="ctf-title">
            <span id="routerBadge" class="router-badge warn">检查中</span>
            <span id="routerHealth" class="muted"></span>
            <button type="button" id="routerRefresh" class="ghost">刷新</button>
            <button type="button" id="routerStart" class="ghost" hidden>启动 Router</button>
            <span id="routerStartMessage" class="muted"></span>
          </div>
          <div class="ctf-header-slots">
            <div id="routerWorkers" class="router-workers"></div>
          </div>
        </header>
        <div id="routerPaths" class="router-paths"></div>
        <div class="router-directive-note">
          <span id="routerDirectiveTarget" class="muted">在 CTF Mode 里输入会发送给指挥官</span>
          <span id="routerDirectiveMessage" class="muted"></span>
        </div>
        <section id="routerPlatformSetup" class="ctf-card router-setup" hidden>
          <div class="ctf-card-head">
            <strong>配置平台并启动 Router</strong>
            <span id="routerPlatformMissing" class="muted"></span>
          </div>
          <div class="router-setup-grid">
            <label>比赛链接或赛事 ID<input id="routerCompetitionId" type="text" autocomplete="off" placeholder="https://ctfy.io/competitions/&lt;id&gt;"></label>
            <label>平台地址<input id="routerPlatformUrl" type="url" autocomplete="off" placeholder="https://ctfy.tsinghua.edu.cn"></label>
            <label>平台令牌<input id="routerPlatformToken" type="password" autocomplete="off" placeholder="CTFY_TOKEN"></label>
          </div>
          <div class="router-setup-actions">
            <button type="button" id="routerPlatformSave" class="primary">保存并启动 Router</button>
            <span id="routerPlatformMessage" class="muted"></span>
          </div>
        </section>
        <details id="routerEnvEditor" class="ctf-card router-setup">
          <summary>环境变量<span class="muted">写入本机 .env；令牌类只显示「已设置」</span></summary>
          <div id="routerEnvList" class="router-env-list"></div>
          <div class="router-setup-actions">
            <button type="button" id="routerEnvAdd" class="ghost">添加一项</button>
            <button type="button" id="routerEnvSave" class="primary">保存环境变量</button>
            <span id="routerEnvMessage" class="muted"></span>
          </div>
        </details>
        <section id="routerWorkerDetail" class="ctf-card router-detail" hidden>
          <div class="ctf-card-head">
            <strong>Worker 详情</strong>
            <span id="routerDetailState" class="muted"></span>
          </div>
          <div class="router-detail-head">
            <strong id="routerDetailTitle">worker</strong>
          </div>
          <div id="routerDetailMeta" class="router-detail-meta"></div>
          <div id="routerWorkerStats" class="router-worker-stats"></div>
          <div id="routerWorkerSummary" class="router-worker-summary"></div>
          <div class="router-detail-grid">
            <section>
              <h4>Worker 对话</h4>
              <div id="routerConversation" class="router-conversation"></div>
            </section>
            <section>
              <h4>工具日志 / notes / ledger</h4>
              <div id="routerWorkerLog" class="router-detail-log"></div>
            </section>
          </div>
          <div class="router-section-title">该 Worker 的 Router 联动</div>
          <div id="routerRelatedEvents" class="router-events"></div>
        </section>
""" + CTF_THINK_HTML + CTF_TRACE_HTML + """
        <div class="ctf-grid">
          <main class="ctf-left">
            <section class="ctf-card">
              <div class="ctf-card-head">
                <strong>题目依赖</strong>
                <span class="muted">Router 填写并消费的前置关系</span>
              </div>
              <div id="routerDependencies" class="router-dependencies"></div>
            </section>
            <section class="ctf-card">
              <div class="ctf-card-head"><strong>题板</strong><span class="muted">平台状态与租约</span></div>
              <div class="router-table-wrap">
                <table class="router-table">
                  <thead><tr><th>题目</th><th>难度</th><th>FLAG</th><th>状态</th><th>容器</th><th>Worker</th><th>Lease</th><th>调度</th></tr></thead>
                  <tbody id="routerBoardBody"></tbody>
                </table>
              </div>
            </section>
          </main>
          <aside class="ctf-right">
            <section class="ctf-card ctf-external-card">
              <button type="button" id="routerExternalToggle" class="ctf-external-toggle">
                <span>外置结构</span>
                <span class="ctf-external-chevron">▾</span>
              </button>
              <div class="ctf-external-hint">notes / ledger / 工作区索引，不属于会话记录</div>
              <div id="routerExternal" class="ctf-external-body"></div>
            </section>
          </aside>
        </div>
      </div>
    </section>

  </main>
</div>

<script>
""" + PAGE_JS + NAV_JS + ROUTER_JS + CTF_TRACE_JS + CTF_THINK_JS + CTF_FLOW_JS + TRAJ_JS + """
</script>
<script>
if (typeof startCtfThink === "function") startCtfThink();
</script>
</body>
</html>
"""
