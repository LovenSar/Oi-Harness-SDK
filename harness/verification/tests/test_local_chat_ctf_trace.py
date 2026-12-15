"""CTF Mode trace panel helpers, executed in a minimal Node context."""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness" / "tools"))
import local_chat_page  # noqa: E402

HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync('trace.js', 'utf8') + '\n'
  + fs.readFileSync('flow.js', 'utf8');
const context = vm.createContext({
  URLSearchParams,
  document: {querySelector: () => null},
  routerSelected: null,
  console,
});
vm.runInContext(source, context);
vm.runInContext(`
  ctfTraceState.source = 'router';
  ctfTraceMerge({
    events: [
      {seq: 1, type: 'worker_started', time: 1, lane: 0, summary: 'C1'},
      {seq: 2, type: 'router_decision', time: 2, lane: 0, summary: 'C1 · continue'},
    ],
    rows: [
      {rowId: 'router:1', index: 1, kind: 'worker', text: 'C1',
       turn: null, step: null, startedAt: 1, timeSeconds: null,
       isError: false, sourceSeq: 1, data: {challenge_code: 'C1'}},
      {rowId: 'router:2', index: 2, kind: 'decision', text: 'C1 · continue',
       turn: null, step: null, startedAt: 2, timeSeconds: null,
       isError: false, sourceSeq: 2, data: {action: 'continue'}},
    ],
    cursor: 2,
  });
  if (ctfTraceState.events.length !== 2) throw new Error('events merge');
  if (ctfTraceState.rows.length !== 2) throw new Error('rows merge');
  if (ctfTraceUrl() !== '/api/router/trace?after=2&limit=300') {
    throw new Error('router url ' + ctfTraceUrl());
  }
  ctfTraceState.source = 'worker';
  ctfTraceState.workerId = 'worker-1';
  const workerUrl = ctfTraceUrl();
  if (!workerUrl.startsWith('/api/router/worker/trace?')
      || !workerUrl.includes('worker_id=worker-1')) {
    throw new Error('worker url ' + workerUrl);
  }
  ctfTraceState.workerId = '';
  if (ctfTraceUrl() !== null) throw new Error('missing worker should not resolve');
  const cells = ctfTraceRowCells(ctfTraceState.rows[1], false, 1);
  if (cells[1][1] !== '决策') throw new Error('kind label ' + cells[1][1]);
  if (cells[4][1] !== '—') throw new Error('duration ' + cells[4][1]);
  const raw = ctfTraceRowCells(
    {seq: 7, type: 'tool/call', summary: 'bash', time: 3},
    true, 0);
  if (raw[0][1] !== '#7' || raw[1][1] !== 'tool/call') {
    throw new Error('raw cells ' + JSON.stringify(raw));
  }
  ctfTraceState.source = 'commander';
  ctfTraceMerge({
    events: [
      {seq: 10, type: 'commander_requested', time: 10, lane: 0,
       summary: '指挥官请求', data: {model: 'm1', challenge_codes: ['C1'],
         brief: {queue: ['C2']}}},
      {seq: 11, type: 'router_commander', time: 11, lane: 1,
       summary: 'try parser', data: {thought: 'try parser',
         reasoning: 'the error names it', duration_seconds: 0.5}},
      {seq: 12, type: 'router_directive', time: 12, lane: 0,
       summary: 'C1 · continue', data: {action: 'continue',
         challenge_code: 'C1', reason: 'pivot'}},
    ],
    rows: [],
    cursor: 12,
  });
  if (ctfTraceSourceLabel() !== '指挥官决策流') {
    throw new Error('commander label ' + ctfTraceSourceLabel());
  }
  if (ctfTraceUrl() !== '/api/router/trace?after=12&limit=300') {
    throw new Error('commander url ' + ctfTraceUrl());
  }
  const commanderRows = ctfTraceItems();
  if (commanderRows.length !== 3) {
    throw new Error('commander rows ' + commanderRows.length);
  }
  if (commanderRows[0].kind !== 'commander_input'
      || commanderRows[1].kind !== 'commander_thought'
      || commanderRows[2].kind !== 'commander_directive') {
    throw new Error('commander kinds ' + commanderRows.map((row) => row.kind));
  }
  if (!commanderRows[1].text.includes('the error names it')) {
    throw new Error('commander reasoning ' + commanderRows[1].text);
  }
  if (commanderRows[1].timeSeconds !== 0.5) {
    throw new Error('commander duration ' + commanderRows[1].timeSeconds);
  }
  if (ctfTraceLaneOf(commanderRows[1], false) !== 1
      || ctfTraceLaneOf({type: 'commander_requested'}, true) !== 0) {
    throw new Error('commander lanes');
  }
  ctfTraceState.rows = [];
  ctfTraceState.events = [];
  ctfTraceState.cursor = 0;
  ctfTraceMerge({events: [], cursor: 1, rows: [{
    rowId: 'tool:c1', index: 1, kind: 'tool', text: 'bash', phase: 'start',
    turn: 1, step: 1, startedAt: 100, timeSeconds: null, isError: false,
    sourceSeq: 1, data: {},
  }]});
  ctfTraceMerge({events: [], cursor: 2, rows: [{
    rowId: 'tool:c1', index: 1, kind: 'tool', text: 'bash · completed',
    phase: 'end', turn: null, step: null, startedAt: 200, timeSeconds: 1.5,
    isError: false, sourceSeq: 2, data: {},
  }]});
  const merged = ctfTraceState.rows[0];
  if (merged.startedAt !== 100 || merged.index !== 1
      || merged.timeSeconds !== 1.5 || merged.turn !== 1) {
    throw new Error('cross-page merge ' + JSON.stringify(merged));
  }
`, context);
"""


RENDER_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
class FakeElement {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.hidden = false;
    this.scrollTop = 0;
    this.scrollHeight = 0;
    this.clientHeight = 0;
    this.title = '';
    this.value = '';
    this.isFragment = tag === '#fragment';
    this._text = '';
    this._className = '';
    this.classList = {add() {}, remove() {}, toggle() {}};
  }
  set textContent(value) { this._text = String(value); if (!this.isFragment) this.children = []; }
  get textContent() { return this._text; }
  set className(value) { this._className = String(value); }
  get className() { return this._className; }
  append(...nodes) {
    for (const node of nodes) {
      if (node && node.isFragment) this.children.push(...node.children);
      else this.children.push(node);
    }
  }
  replaceChildren(...nodes) { this.children = []; this.append(...nodes); }
  querySelectorAll(selector) {
    const found = [];
    const visit = (node) => {
      for (const child of node.children || []) {
        if (selector === '.ctf-flow-json[data-flow-key]'
            && (child.className || '').split(' ').includes('ctf-flow-json')
            && child.dataset?.flowKey !== undefined) found.push(child);
        visit(child);
      }
    };
    visit(this);
    return found;
  }
  addEventListener() {}
  setAttribute() {}
}
const registry = new Map();
const document = {
  querySelector(selector) {
    if (!selector.startsWith('#')) return null;
    if (!registry.has(selector)) registry.set(selector, new FakeElement('div'));
    return registry.get(selector);
  },
  createElement(tag) { return new FakeElement(tag); },
  createDocumentFragment() { return new FakeElement('#fragment'); },
  createTextNode(text) {
    return {nodeType: 3, textContent: String(text), children: []};
  },
};
const context = vm.createContext({
  URLSearchParams, document, routerSelected: null, console,
});
vm.runInContext(fs.readFileSync('trace.js', 'utf8') + '\n'
  + fs.readFileSync('flow.js', 'utf8'), context);
vm.runInContext(`
  function textOf(node) {
    if (!node) return '';
    if (node.nodeType === 3) return String(node.textContent || '');
    let out = node.textContent && !(node.children || []).length
      ? String(node.textContent) : '';
    for (const child of node.children || []) out += textOf(child);
    return out;
  }
  ctfTraceMerge({
    events: [
      {seq: 1, type: 'worker_started', time: 1, lane: 0, summary: 'C1'},
      {seq: 2, type: 'router_decision', time: 2, lane: 0, summary: 'C1 · continue'},
    ],
    rows: [
      {rowId: 'router:1', index: 1, kind: 'worker', text: 'C1',
       turn: null, step: null, startedAt: 1, timeSeconds: null,
       isError: false, sourceSeq: 1, data: {challenge_code: 'C1'}},
      {rowId: 'router:2', index: 2, kind: 'decision', text: 'C1 · continue',
       turn: null, step: null, startedAt: 2, timeSeconds: null,
       isError: false, sourceSeq: 2, data: {action: 'continue'}},
    ],
    cursor: 2,
  });
  renderCtfTrace();
  const body = document.querySelector('#ctfTraceBody');
  if (body.children.length !== 2) throw new Error('rendered ' + body.children.length);
  if (document.querySelector('#ctfTraceSummary').children.length !== 6) {
    throw new Error('summary chips');
  }
  ctfTraceSelect('router:2');
  const detail = document.querySelector('#ctfTraceDetail');
  if (detail.hidden !== false || !detail.textContent.includes('continue')) {
    throw new Error('detail ' + detail.textContent);
  }
  ctfTraceToggleMode();
  if (ctfTraceState.mode !== 'raw') throw new Error('mode');
  if (body.children.length !== 2) throw new Error('raw rendered ' + body.children.length);
  ctfTraceState.mode = 'rows';
  ctfTraceState.source = 'commander';
  ctfTraceMerge({
    events: [{seq: 20, type: 'router_commander', time: 20, lane: 1,
              summary: 'try parser', data: {thought: 'try parser',
                reasoning: 'because the error names it',
                duration_seconds: 0.5}}],
    rows: [],
    cursor: 20,
  });
  renderCtfTrace();
  const flow = document.querySelector('#ctfTraceFlow');
  if (flow.hidden !== false || flow.children.length !== 1) {
    throw new Error('commander flow ' + flow.children.length);
  }
  if (document.querySelector('#ctfTraceTableWrap').hidden !== true) {
    throw new Error('commander table should hide');
  }
  if (!textOf(flow).includes('because the error names it')) {
    throw new Error('commander flow text ' + textOf(flow));
  }
  ctfTraceState.source = 'dispatch';
  ctfTraceState.events = [];
  ctfTraceState.rows = [];
  ctfTraceState.cursor = 0;
  ctfTraceMerge({
    events: [
      {seq: 30, type: 'challenge_assigned', time: 30, lane: 0,
       data: {challenge_code: 'C1', worker_id: 'worker-2',
              budget_seconds: 450, difficulty: 'easy', points: 100}},
      {seq: 31, type: 'worker_started', time: 31, lane: 1,
       data: {challenge_code: 'C1', worker_id: 'worker-2',
              hypothesis: 'upload bypass', technique: 'web', mode: 'solve'}},
      {seq: 32, type: 'worker_report', time: 32, lane: 2,
       data: {challenge_code: 'C1', worker_id: 'worker-2',
              status: 'progress', summary: 'found upload'}},
    ],
    rows: [],
    cursor: 32,
  });
  renderCtfTrace();
  const dispatchText = textOf(flow);
  if (flow.children.length !== 1) {
    throw new Error('dispatch flow ' + flow.children.length);
  }
  for (const needle of ['worker-2', 'upload bypass', 'found upload']) {
    if (!dispatchText.includes(needle)) {
      throw new Error('dispatch text missing ' + needle + ': ' + dispatchText);
    }
  }
  ctfTraceState.source = 'worker';
  ctfTraceState.workerId = 'worker-2';
  ctfTraceState.events = [];
  ctfTraceState.rows = [];
  ctfTraceState.cursor = 0;
  ctfTraceMerge({events: [], cursor: 40, rows: [
    {rowId: 'model:1', index: 1, kind: 'message', phase: 'end',
     turn: 1, step: 1, startedAt: 40, timeSeconds: 1.2, isError: false,
     sourceSeq: 1, data: {reasoning: 'check the upload parser',
       text: 'try a double extension', input_tokens: 100, output_tokens: 20}},
    {rowId: 'tool:c1', index: 2, kind: 'tool', phase: 'end',
     turn: 1, step: 1, startedAt: 41, timeSeconds: 0.3, isError: false,
     sourceSeq: 2, data: {name: 'bash', arguments: '{"command":"id"}',
       output_preview: 'uid=0(root)', status: 'completed'}},
  ]});
  renderCtfTrace();
  const workerText = textOf(flow);
  for (const needle of ['check the upload parser', 'double extension',
                        'uid=0(root)']) {
    if (!workerText.includes(needle)) {
      throw new Error('worker flow missing ' + needle + ': ' + workerText);
    }
  }
  if (flow.children.length !== 1) throw new Error('worker cards are duplicated');
  flow.children[0].open = false;
  const details = flow.children[0].querySelectorAll('.ctf-flow-json[data-flow-key]');
  if (!details.length) throw new Error('worker JSON details missing');
  details[0].open = true;
  for (let index = 0; index < 100; index += 1) renderCtfTrace();
  if (flow.children.length !== 1) throw new Error('worker cards grow on refresh');
  if (flow.children[0].open !== false) throw new Error('worker turn lost its state');
  if (!flow.children[0].querySelectorAll('.ctf-flow-json[data-flow-key]')[0].open)
    throw new Error('worker JSON detail lost its state');
  ctfTraceSyncWorkers([{worker_id: 'worker-2', state: 'running', challenge_code: 'C1'}]);
  if (ctfTraceState.workerId !== 'worker-2') throw new Error('worker default');
  ctfTraceState.workerId = '';
  ctfTraceState.rows = [];
  ctfTraceSyncWorkers([
    {worker_id: 'worker-1', state: 'reserve', challenge_code: ''},
    {worker_id: 'worker-2', state: 'running', challenge_code: 'C1',
     work_dir: '/tmp/worker-2'},
  ]);
  if (ctfTraceState.workerId !== 'worker-2')
    throw new Error('should prefer a worker with a runtime log');
  ctfTraceReset();
  if (document.querySelector('#ctfTraceDetail').hidden !== true) {
    throw new Error('reset detail');
  }
`, context);
"""


REFRESH_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
let nextPayload = {available: true, events: [], rows: [], cursor: 10};
const context = vm.createContext({
  URLSearchParams,
  document: {querySelector: () => null},
  routerSelected: null,
  console,
  fetch: async () => ({ok: true, json: async () => nextPayload}),
});
vm.runInContext(fs.readFileSync('trace.js', 'utf8'), context);
vm.runInContext(`
  ctfTraceState.source = 'worker';
  ctfTraceState.workerId = 'worker-1';
  ctfTraceState.cursor = 10;
  let renderCount = 0;
  renderCtfTrace = () => { renderCount += 1; };
`, context);
(async () => {
  await vm.runInContext('refreshCtfTrace()', context);
  if (vm.runInContext('renderCount', context) !== 0)
    throw new Error('unchanged trace should not be rendered again');
  nextPayload = {available: true, events: [], cursor: 11, rows: [
    {rowId: 'model:1', index: 1, kind: 'message', data: {text: 'new'}}
  ]};
  await vm.runInContext('refreshCtfTrace()', context);
  if (vm.runInContext('renderCount', context) !== 1)
    throw new Error('new trace data should be rendered');
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class CtfTraceScriptTests(unittest.TestCase):
    def test_merge_urls_and_rows(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "trace.js").write_text(
                local_chat_page.CTF_TRACE_JS, encoding="utf-8")
            (root / "flow.js").write_text(
                local_chat_page.CTF_FLOW_JS, encoding="utf-8")
            (root / "harness.js").write_text(HARNESS, encoding="utf-8")
            result = subprocess.run(
                ["node", "harness.js"], cwd=root,
                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_render_panel_select_and_toggle(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "trace.js").write_text(
                local_chat_page.CTF_TRACE_JS, encoding="utf-8")
            (root / "flow.js").write_text(
                local_chat_page.CTF_FLOW_JS, encoding="utf-8")
            (root / "render.js").write_text(RENDER_HARNESS, encoding="utf-8")
            result = subprocess.run(
                ["node", "render.js"], cwd=root,
                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_unchanged_worker_trace_does_not_rerender(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "trace.js").write_text(
                local_chat_page.CTF_TRACE_JS, encoding="utf-8")
            (root / "refresh.js").write_text(REFRESH_HARNESS, encoding="utf-8")
            result = subprocess.run(
                ["node", "refresh.js"], cwd=root,
                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_panel_is_embedded_in_the_ctf_mode_page(self):
        page = local_chat_page.PAGE
        for needle in ('id="ctfTraceSource"', 'value="commander"',
                       'value="dispatch"', 'id="ctfTraceFlow"',
                       'id="ctfTraceMode"', 'id="ctfTraceBars"',
                       'id="ctfTraceBody"', 'id="ctfTraceDetail"'):
            with self.subTest(needle=needle):
                self.assertIn(needle, page)


if __name__ == "__main__":
    unittest.main()
