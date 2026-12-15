"""CSS and DOM skeleton for the CTF Mode trace stream."""

CTF_TRACE_CSS = r"""
  .ctf-trace-card {
    margin-bottom: 12px; min-width: 0; max-width: 100%; overflow: hidden;
  }
  .ctf-trace-head { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .ctf-trace-head > strong { font-size: 14px; }
  .ctf-trace-controls { margin-left: auto; display: flex; align-items: center; gap: 8px; }
  .ctf-trace-select {
    height: 28px; padding: 0 8px; border-radius: 6px;
    border: 1px solid var(--border); background: var(--panel-2); color: var(--text);
  }
  .ctf-trace-summary { display: flex; flex-wrap: wrap; gap: 6px; padding: 10px 14px 0; }
  .ctf-trace-chip {
    display: inline-flex; align-items: center; gap: 5px; padding: 2px 8px;
    border: 1px solid var(--border-soft); border-radius: 999px;
    background: var(--panel-2); color: var(--text-dim); font-size: 11px;
  }
  .ctf-trace-chip b { color: var(--text); font-weight: 600; }
  .ctf-trace-bars {
    position: relative; height: 44px; margin: 8px 14px 0;
    background: var(--bg-soft); border: 1px solid var(--border-soft);
    border-radius: 6px; overflow: hidden;
  }
  .ctf-trace-bar {
    position: absolute; height: 8px; border-radius: 2px;
    opacity: .85; cursor: pointer;
  }
  .ctf-trace-bar[data-lane="0"] { background: var(--purple); }
  .ctf-trace-bar[data-lane="1"] { background: var(--accent); }
  .ctf-trace-bar[data-lane="2"] { background: var(--orange); }
  .ctf-trace-bar[data-error="true"] { background: var(--red); }
  .ctf-trace-bar[data-selected="true"] { outline: 1px solid var(--text); }
  .ctf-trace-legend {
    display: flex; gap: 14px; padding: 4px 14px 8px;
    color: var(--text-faint); font-size: 11px;
  }
  .ctf-trace-legend span { display: inline-flex; align-items: center; gap: 4px; }
  .ctf-trace-legend i { width: 8px; height: 8px; border-radius: 2px; display: inline-block; }
  .ctf-trace-legend i[data-lane="0"] { background: var(--purple); }
  .ctf-trace-legend i[data-lane="1"] { background: var(--accent); }
  .ctf-trace-legend i[data-lane="2"] { background: var(--orange); }
  .ctf-trace-table-wrap {
    max-height: 320px; overflow: auto; border-top: 1px solid var(--border-soft);
  }
  .ctf-trace-table { width: 100%; border-collapse: collapse; font-size: 12px; }
  .ctf-trace-table th {
    position: sticky; top: 0; z-index: 1; padding: 6px 8px; text-align: left;
    background: var(--panel-2); color: var(--text-dim); font-weight: 600;
    border-bottom: 1px solid var(--border);
  }
  .ctf-trace-table td {
    padding: 5px 8px; border-bottom: 1px solid var(--border-soft);
    vertical-align: top;
  }
  .ctf-trace-table tr { cursor: pointer; }
  .ctf-trace-table tr:hover td { background: var(--panel-2); }
  .ctf-trace-table tr[data-selected="true"] td { background: rgba(90, 169, 255, .12); }
  .ctf-trace-table tr[data-error="true"] td { color: var(--red); }
  .ctf-trace-table .mono { font-family: var(--mono); color: var(--text-faint); }
  .ctf-trace-text {
    display: block; max-width: 100%; overflow: hidden;
    text-overflow: ellipsis; white-space: nowrap;
  }
  .ctf-trace-kind {
    display: inline-block; padding: 0 6px; border-radius: 4px;
    background: var(--panel-3); color: var(--text-dim); font-size: 11px;
  }
  .ctf-trace-detail {
    margin: 0; padding: 10px 14px; max-height: 220px; overflow: auto;
    border-top: 1px solid var(--border-soft); background: var(--bg-soft);
    color: var(--text-dim); font: 12px/1.5 var(--mono);
  }
  .ctf-trace-empty { padding: 18px; text-align: center; color: var(--text-faint); }
  .ctf-trace-flow {
    display: flex; flex-direction: column; gap: 8px; padding: 10px 14px 12px;
    max-height: 460px; overflow: auto; border-top: 1px solid var(--border-soft);
  }
  .ctf-flow-cycle {
    border: 1px solid var(--border-soft); border-radius: 8px;
    background: var(--panel-2); overflow: hidden;
  }
  .ctf-flow-cycle > summary {
    padding: 7px 10px; cursor: pointer; color: var(--text-dim);
    font-size: 12px; font-weight: 600; list-style: none;
  }
  .ctf-flow-cycle > summary::-webkit-details-marker { display: none; }
  .ctf-flow-cycle > summary::before { content: "▸ "; color: var(--text-faint); }
  .ctf-flow-cycle[open] > summary::before { content: "▾ "; }
  .ctf-flow-cycle[data-error="true"] { border-color: var(--red); }
  .ctf-flow-section { padding: 8px 10px; border-top: 1px solid var(--border-soft); }
  .ctf-flow-label {
    display: block; margin-bottom: 4px; color: var(--text-faint);
    font-size: 10px; letter-spacing: .08em; text-transform: uppercase;
  }
  .ctf-flow-text {
    white-space: pre-wrap; word-break: break-word; font-size: 12px;
    line-height: 1.55; color: var(--text-dim);
  }
  .ctf-flow-thought { color: var(--text); }
  .ctf-flow-line {
    display: flex; flex-wrap: wrap; align-items: baseline; gap: 6px;
    padding: 4px 0; border-top: 1px dashed var(--border-soft);
    font-size: 12px; line-height: 1.5;
  }
  .ctf-flow-line:first-of-type { border-top: 0; }
  .ctf-flow-line time { color: var(--text-faint); font-family: var(--mono); font-size: 11px; }
  .ctf-flow-badge {
    display: inline-block; padding: 0 6px; border-radius: 4px;
    background: var(--panel-3); color: var(--text-dim); font-size: 10px;
  }
  .ctf-flow-badge[data-lane="0"] { color: var(--purple); }
  .ctf-flow-badge[data-lane="1"] { color: var(--accent); }
  .ctf-flow-badge[data-lane="2"] { color: var(--orange); }
  .ctf-flow-worker {
    border: 1px solid var(--border-soft); border-radius: 4px;
    padding: 0 5px; background: var(--panel-3); color: var(--accent);
    font: inherit; font-size: 11px; cursor: pointer;
  }
  .ctf-flow-worker:hover { border-color: var(--accent); }
  .ctf-flow-chip {
    display: inline-block; margin: 2px 4px 2px 0; padding: 1px 6px;
    border: 1px solid var(--border-soft); border-radius: 999px;
    background: var(--panel-3); color: var(--text-dim); font-size: 11px;
  }
  .ctf-flow-json { margin-top: 4px; }
  .ctf-flow-json > summary {
    cursor: pointer; color: var(--text-faint); font-size: 11px;
  }
  .ctf-flow-json pre {
    margin: 4px 0 0; padding: 8px; max-height: 220px; overflow: auto;
    background: var(--bg-soft); border: 1px solid var(--border-soft);
    border-radius: 6px; color: var(--text-dim); font: 11px/1.45 var(--mono);
    white-space: pre-wrap; word-break: break-word;
  }
"""

CTF_TRACE_HTML = r"""
        <section class="ctf-card ctf-trace-card">
          <div class="ctf-card-head ctf-trace-head">
            <strong>轨迹流</strong>
            <span id="ctfTraceMeta" class="muted">等待数据</span>
            <div class="ctf-trace-controls">
              <select id="ctfTraceSource" class="ctf-trace-select" title="事件来源">
                <option value="router">Router</option>
                <option value="commander">Commander</option>
                <option value="dispatch">调度</option>
                <option value="worker">Worker</option>
              </select>
              <button type="button" id="ctfTraceMode" class="ghost" title="切换语义/原始视图">语义</button>
              <button type="button" id="ctfTraceFollow" class="ghost active" title="跟随最新事件">跟随</button>
            </div>
          </div>
          <div id="ctfTraceSummary" class="ctf-trace-summary"></div>
          <div id="ctfTraceBars" class="ctf-trace-bars"></div>
          <div class="ctf-trace-legend">
            <span><i data-lane="0"></i><b id="ctfTraceLane0">上下文</b></span>
            <span><i data-lane="1"></i><b id="ctfTraceLane1">模型</b></span>
            <span><i data-lane="2"></i><b id="ctfTraceLane2">工具</b></span>
          </div>
          <div id="ctfTraceFlow" class="ctf-trace-flow" hidden></div>
          <div id="ctfTraceTableWrap" class="ctf-trace-table-wrap">
            <table class="ctf-trace-table">
              <thead><tr>
                <th>#</th><th>类型</th><th>T/S</th><th>时间 (UTC)</th><th>耗时</th><th>数据</th>
              </tr></thead>
              <tbody id="ctfTraceBody"></tbody>
            </table>
          </div>
          <pre id="ctfTraceDetail" class="ctf-trace-detail" hidden></pre>
        </section>
"""
