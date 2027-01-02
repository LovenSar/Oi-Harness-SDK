"""Web console smoke tests: page, session run, HTTP chat round-trip."""
from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from oi_core.contracts import ModelRequestContext, ModelResponse, PromptProfile, ToolCall
from oi_core.errors import ModelRequestError
from oi_core.storage import SQLiteRuntimeStore

from harness.tools.web_chat.model import OpenAIChatAdapter
from harness.tools.web_chat.page import PAGE
from harness.tools.web_chat.page_theme import THEME_CSS
from harness.tools.web_chat.server import (STATE_TOOL_PREVIEW_CHARS, SYSTEM_PROMPT,
                                   ChatSession, EventHub, HubLogHandler,
                                   SESSION_LOG_CONTEXT,
                                   build_system_prompt, serve)
from harness.tools.web_chat.tools import WebToolExecutor, _clip, _decode, _bash_executable


@contextmanager
def _temp_dir():
    """TemporaryDirectory with a short cleanup retry for Windows deletion lag."""
    holder = TemporaryDirectory()
    try:
        yield holder.name
    finally:
        for attempt in range(20):
            try:
                holder.cleanup()
                break
            except OSError:
                if attempt == 19:
                    raise
                time.sleep(0.05)


class FakeModel:
    output_token_limit = 4096

    def __init__(self, text: str = "你好，我是内核。") -> None:
        self.text = text
        self.calls = 0

    def complete(self, messages):
        return self._response()

    def complete_with_context(self, messages, request_context):
        return self._response()

    def _response(self) -> ModelResponse:
        self.calls += 1
        return ModelResponse(text=self.text,
                             history_items=({"role": "assistant", "content": self.text},))

    def estimate_request_tokens(self, messages, output_tokens: int = 0) -> int:
        return 16

    def format_tool_results(self, results):
        return []


class FakeExecutor:
    def execute(self, call):
        return "ok"


def _wait_idle(session: ChatSession, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not session.busy:
            return
        time.sleep(0.01)
    raise AssertionError("session did not become idle")


def _tasklist_pids(image_name: str) -> set[int]:
    result = subprocess.run(
        ["tasklist", "/FI", f"IMAGENAME eq {image_name}", "/FO", "CSV", "/NH"],
        capture_output=True, text=True, timeout=5, check=False,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"tasklist exited {result.returncode}: {result.stderr or result.stdout}"
        )
    return {
        int(row[1])
        for row in csv.reader(io.StringIO(result.stdout))
        if len(row) > 1 and row[0].casefold() == image_name.casefold()
        and row[1].isdigit()
    }


PAGE_JS_HARNESS = r"""
class FakeElement {
  constructor(tag) {
    this.tagName = String(tag || 'div').toUpperCase();
    this.children = [];
    this.parentNode = null;
    this._className = '';
    this._text = '';
    this._html = '';
    this.dataset = {};
    this.style = {};
    this.attributes = {};
    this.value = '';
    this.title = '';
    this.disabled = false;
    this.open = false;
    this.checked = false;
    this.hidden = false;
    this.scrollTop = 0;
    this.scrollHeight = 100;
    this.clientHeight = 100;
    this.clientWidth = 600;
    this.offsetHeight = 0;
    this.classList = {
      add: (...names) => {
        const set = new Set(this._className.split(/\s+/).filter(Boolean));
        names.forEach((name) => set.add(name));
        this._className = Array.from(set).join(' ');
      },
      remove: (...names) => {
        const set = new Set(this._className.split(/\s+/).filter(Boolean));
        names.forEach((name) => set.delete(name));
        this._className = Array.from(set).join(' ');
      },
      contains: (name) => this._className.split(/\s+/).includes(name),
      toggle: (name, force) => {
        const add = force === undefined ? !this.classList.contains(name) : !!force;
        if (add) this.classList.add(name); else this.classList.remove(name);
        return add;
      }
    };
  }
  get className() { return this._className; }
  set className(value) { this._className = String(value || ''); }
  get textContent() {
    return this._text + this.children.map((child) => child.textContent).join('');
  }
  set textContent(value) {
    this._text = String(value === undefined || value === null ? '' : value);
    this.children.forEach((child) => { child.parentNode = null; });
    this.children = [];
  }
  get innerHTML() { return this._html; }
  set innerHTML(value) {
    this._html = String(value === undefined || value === null ? '' : value);
    this._text = '';
    this.children.forEach((child) => { child.parentNode = null; });
    this.children = [];
  }
  get childElementCount() { return this.children.length; }
  get firstChild() { return this.children[0] || null; }
  get firstElementChild() { return this.children[0] || null; }
  get options() {
    return this.children.filter((child) => child.tagName === 'OPTION');
  }
  get selectedOptions() {
    const options = this.options;
    return options.filter((item) => item.value === this.value).slice(0, 1);
  }
  appendChild(child) {
    if (child.parentNode) child.remove();
    child.parentNode = this;
    this.children.push(child);
    return child;
  }
  insertBefore(child, reference) {
    if (child.parentNode) child.remove();
    const index = this.children.indexOf(reference);
    child.parentNode = this;
    if (index < 0) this.children.push(child);
    else this.children.splice(index, 0, child);
    return child;
  }
  remove() {
    if (!this.parentNode) return;
    const index = this.parentNode.children.indexOf(this);
    if (index >= 0) this.parentNode.children.splice(index, 1);
    this.parentNode = null;
  }
  replaceChildren(...items) {
    this.children.forEach((child) => { child.parentNode = null; });
    this.children = [];
    this._text = '';
    items.forEach((item) => this.appendChild(item));
  }
  contains(node) {
    let current = node;
    while (current) {
      if (current === this) return true;
      current = current.parentNode;
    }
    return false;
  }
  addEventListener(type, handler) {
    (this.listeners = this.listeners || {})[type] = handler;
  }
  removeEventListener() {}
  setAttribute(name, value) { this.attributes[name] = String(value); }
  getAttribute(name) { return this.attributes[name] || null; }
  focus() {}
  select() {}
  scrollTo() {}
  querySelectorAll(selector) {
    return __allElements.filter((node) =>
      node !== this && this.contains(node) && __matches(node, selector));
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  closest(selector) {
    let current = this;
    while (current) {
      if (__matches(current, selector)) return current;
      current = current.parentNode;
    }
    return null;
  }
}
const __allElements = [];
const __byId = new Map();
function __matches(node, selector) {
  const text = String(selector || '').trim();
  if (text.startsWith('.')) return node.classList.contains(text.slice(1));
  if (text.startsWith('#')) return node.id === text.slice(1);
  if (text.startsWith('[') && text.endsWith(']')) {
    const name = text.slice(1, -1).replace(/^data-/, '');
    return Object.prototype.hasOwnProperty.call(node.dataset, name);
  }
  return node.tagName === text.toUpperCase();
}
function __create(tag) {
  const node = new FakeElement(tag);
  __allElements.push(node);
  return node;
}
const document = {
  body: new FakeElement('body'),
  createElement: (tag) => __create(tag),
  createTextNode: (text) => { const node = __create('#text'); node.textContent = text; return node; },
  getElementById: (id) => {
    if (!__byId.has(id)) {
      const node = __create('div');
      node.id = id;
      __byId.set(id, node);
    }
    return __byId.get(id);
  },
  querySelectorAll: (selector) => __allElements.filter((node) => __matches(node, selector)),
  querySelector: (selector) => __allElements.find((node) => __matches(node, selector)) || null,
  addEventListener: () => {},
  removeEventListener: () => {},
  execCommand: () => true
};
const __storage = new Map();
globalThis.document = document;
globalThis.window = globalThis;
globalThis.navigator = {};
globalThis.addEventListener = () => {};
globalThis.removeEventListener = () => {};
globalThis.localStorage = {
  getItem: (key) => __storage.has(key) ? __storage.get(key) : null,
  setItem: (key, value) => { __storage.set(key, String(value)); }
};
globalThis.confirm = () => true;
globalThis.prompt = () => '';
// Worker polling and the run clock reschedule forever; timer handles must not
// keep the Node test process alive after the action script finishes.
for (const name of ['setTimeout', 'setInterval']) {
  const original = globalThis[name];
  globalThis[name] = (fn, delay, ...rest) => {
    const handle = original(fn, delay, ...rest);
    if (Number(delay) >= 500 && handle && typeof handle.unref === 'function') {
      handle.unref();
    }
    return handle;
  };
}
const __sources = [];
globalThis.EventSource = class FakeEventSource {
  constructor(url) {
    this.url = url;
    this.closed = false;
    this.onopen = null;
    this.onerror = null;
    this.onmessage = null;
    this.listeners = {};
    __sources.push(this);
  }
  addEventListener(type, handler) { this.listeners[type] = handler; }
  close() { this.closed = true; }
};
globalThis.fetch = async (url) => {
  throw new Error('unexpected fetch: ' + url);
};
const __pageTestActions = [];
function __pageTest(action) { __pageTestActions.push(action); }
"""

PAGE_JS_RUNNER = r"""
(async () => {
  for (const action of __pageTestActions) await action();
  console.log('PAGE_WEB_CHAT_OK');
})().catch((error) => {
  console.error(error && error.stack ? error.stack : String(error));
  process.exitCode = 1;
});
"""


def _run_page_actions(actions: str) -> subprocess.CompletedProcess[str]:
    node = shutil.which("node")
    if node is None:
        raise unittest.SkipTest("node is not installed")
    match = re.search(r"<script>(.*?)</script>", PAGE, re.S)
    if match is None:
        raise AssertionError("page script is missing")
    script = re.sub(r"\ninit\(\);\s*$", "\n", match.group(1))
    source = PAGE_JS_HARNESS + script + "\n" + actions + "\n" + PAGE_JS_RUNNER
    with _temp_dir() as tmp:
        path = Path(tmp) / "page_behavior.js"
        path.write_text(source, encoding="utf-8")
        return subprocess.run(
            [node, str(path)], capture_output=True, text=True, timeout=15,
            encoding="utf-8")


class ScriptedStream(OpenAIChatAdapter):
    def __init__(self) -> None:
        super().__init__(stream=True, base_url="http://unused", model="fake")
        self.deltas: list[tuple[str, str]] = []

    def _stream_chunks(self, payload, cancel_event=None, attempt_guard=None):
        yield {"choices": [{"delta": {"reasoning_content": "think "}}]}
        yield {"choices": [{"delta": {"content": "he"}}]}
        yield {"choices": [{"delta": {"content": "llo"}, "finish_reason": "stop"}]}
        yield {"usage": {"prompt_tokens": 10, "completion_tokens": 3}}


class FakeToolModel(FakeModel):
    """First response asks for one bash call, later responses answer in text."""

    def __init__(self) -> None:
        super().__init__("done")
        self.step = 0

    def _response(self) -> ModelResponse:
        self.calls += 1
        if self.step == 0:
            self.step = 1
            call = ToolCall("c1", "bash", {"command": "echo hi"})
            return ModelResponse(
                text="", tool_calls=(call,),
                history_items=({"role": "assistant", "content": "", "tool_calls": [
                    {"id": "c1", "type": "function",
                     "function": {"name": "bash", "arguments": "{\"command\":\"echo hi\"}"}}]},),
                finish_reason="tool_calls")
        return super()._response()


class PageScriptTests(unittest.TestCase):
    def test_page_script_is_valid_javascript(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        match = re.search(r"<script>(.*?)</script>", PAGE, re.S)
        self.assertIsNotNone(match)
        with _temp_dir() as tmp:
            path = Path(tmp) / "page.js"
            path.write_text(match.group(1), encoding="utf-8")
            result = subprocess.run([node, "--check", str(path)],
                                    capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr[:800])

    def _assert_page_action(self, action: str) -> None:
        result = _run_page_actions("__pageTest(async () => {\n" + action + "\n});")
        self.assertEqual(result.returncode, 0, result.stderr[:1200])
        self.assertIn("PAGE_WEB_CHAT_OK", result.stdout)

    def test_page_script_preserves_raw_arguments_and_error_status(self):
        self._assert_page_action(r"""
  const raw = '{"n":1.00,"dup":"first","dup":"second","esc":"'
    + String.fromCharCode(92) + 'u0041","ctrl":"'
    + String.fromCharCode(92) + 'u0000"}';
  if (formatToolArguments(raw) !== raw) {
    throw new Error('tool arguments were reformatted');
  }
  if (formatToolArguments('') !== '') {
    throw new Error('empty raw arguments were replaced');
  }
  const call = historyToolCall({
    id: 'call-1',
    function: {name: 'bash', arguments: raw}
  });
  if (!call.querySelectorAll('pre').some((node) => node.textContent === raw)) {
    throw new Error('raw arguments were not rendered verbatim');
  }
  const unsafe = '<img src=x onerror=alert(1)>\n{"x":1.00}';
  const result = historyToolResult({
    role: 'tool', tool_call_id: 'call-1', content: unsafe, is_error: true
  });
  if (result.dataset.isError !== 'true'
      || !result.classList.contains('is-error')
      || result.innerHTML !== '') {
    throw new Error('tool error state or text-only rendering was lost');
  }
  if (result.querySelector('.tool-status').textContent !== '错误') {
    throw new Error('error badge was not restored');
  }
  const values = result.querySelectorAll('pre').map((node) => node.textContent);
  if (!values.includes('true') || !values.includes(unsafe)) {
    throw new Error('is_error or raw output was not rendered');
  }
""")

    def test_page_provider_changed_updates_model_picker_and_event_log(self):
        self._assert_page_action(r"""
  providerData = {active: 'p1', providers: [{id: 'p1', models: [
    {id: 'old', display_name: '旧'}
  ]}, {id: 'p2', models: [{id: 'new', display_name: '新'}]}]};
  currentModel = 'old';
  syncModelPicker(currentModel);
  onEvent({data: JSON.stringify({kind: 'provider_changed', provider: 'p2',
    base_url: 'https://example.invalid/v1', model: 'new', ts: 100})});
  if (providerData.active !== 'p2' || currentModel !== 'new' || modelPicker.value !== 'new'
      || !eventsPane.textContent.includes('provider_changed')
      || !eventsPane.textContent.includes('p2')
      || !eventsPane.textContent.includes('new')) {
    throw new Error('provider_changed did not update provider, picker and event log');
  }
""")

    def test_page_engineer_batch_events_are_visible_with_reconciliation_fields(self):
        self._assert_page_action(r"""
  onEvent({data: JSON.stringify({kind: 'engineer_batch_started',
    batch_id: 'batch-1', status: 'running', classification: 'parallel',
    children: [{child_id: 'child-1', status: 'running'}], ts: 101})});
  onEvent({data: JSON.stringify({kind: 'engineer_batch_reconciled',
    batch_id: 'batch-1', status: 'recovery_required',
    classification: 'MISSING_AUTHORIZATION', reason: 'receipt missing',
    recovery_scope: 'metadata_discovery_only', ts: 102})});
  const text = eventsPane.textContent;
  if (!text.includes('engineer_batch_started')
      || !text.includes('engineer_batch_reconciled')
      || !text.includes('batch-1')
      || !text.includes('recovery_required')
      || !text.includes('MISSING_AUTHORIZATION')) {
    throw new Error('engineer batch events did not expose batch status and classification');
  }
""")

    def test_page_engineer_tool_projection_is_visible_and_run_scoped(self):
        self._assert_page_action(r"""
  const emit = (payload) => onEvent({data: JSON.stringify(payload)});
  emit({kind: 'run_started', run_id: 'run-a', messages: 1});
  emit({kind: 'engineer_tool_projection', child_id: 'child-a',
    removed_tools: ['bash', 'job'], effective_tools: ['read_file'],
    reason: 'path_allowlist_shell_restriction', ts: 103});
  const text = eventsPane.textContent;
  if (!text.includes('engineer_tool_projection')
      || !text.includes('bash') || !text.includes('job')
      || !text.includes('read_file')
      || !text.includes('path_allowlist_shell_restriction')) {
    throw new Error('engineer tool projection was not rendered safely');
  }
  const rowsBeforeOtherRun = eventsPane.querySelectorAll('details').length;
  emit({kind: 'engineer_tool_projection', run_id: 'run-b', child_id: 'child-b',
    removed_tools: ['other_run_tool'], effective_tools: ['other_run_effective'],
    reason: 'path_allowlist_shell_restriction', ts: 104});
  if (eventsPane.querySelectorAll('details').length !== rowsBeforeOtherRun
      || eventsPane.textContent.includes('other_run_tool')
      || eventsPane.textContent.includes('other_run_effective')) {
    throw new Error('engineer tool projection from another run was not dropped');
  }
""")

    def test_page_provider_changed_refreshes_model_roles(self):
        self._assert_page_action(r"""
  activeHistorySession = 'roles-session';
  globalThis.fetch = async (url) => {
    if (url === '/api/state') return {ok: true, status: 200, json: async () => ({
      session_id: 'roles-session', busy: false, status: 'idle', messages: [],
      message_count: 0, events: [], event_cursor: 'roles:2',
      model: 'engineer-new', advisor_model: 'advisor-new', engineer_model: 'engineer-new',
      advisor_profile: {prompt_id: 'model_prompt.deepseek.structured', prompt_version: '5'},
      engineer_profile: {prompt_id: 'model_prompt.astra.authorization_first', prompt_version: '2'},
      sessions: {active: 'roles-session', sessions: [{id: 'roles-session', name: 'roles',
        workspace: 'work/roles', status: 'idle', busy: false, messages: 0}]}
    })};
    throw new Error('unexpected fetch: ' + url);
  };
  modelRolesEl.textContent = '顾问：旧顾问 · 旧档案 ｜ 工程师：旧工程师 · 旧档案';
  onEvent({data: JSON.stringify({kind: 'provider_changed', provider: 'p2',
    base_url: 'https://example.invalid/v1', model: 'engineer-new', ts: 103})});
  await new Promise((resolve) => setTimeout(resolve, 20));
  if (!modelRolesEl.textContent.includes('advisor-new')
      || !modelRolesEl.textContent.includes('engineer-new')
      || modelRolesEl.textContent.includes('旧顾问')) {
    throw new Error('provider_changed did not refresh advisor and engineer roles');
  }
""")

    def test_page_goal_plan_proposed_route_is_visible_without_retry(self):
        self._assert_page_action(r"""
  const fetchUrls = [];
  globalThis.fetch = async (url) => {
    fetchUrls.push(String(url));
    return {ok: true, status: 200, json: async () => ({})};
  };
  onEvent({data: JSON.stringify({
    kind: 'goal_plan_proposed', status: 'blocked',
    classification: 'INCOMPLETE_REASONING', phase: 'incomplete',
    next_action: 'review_or_retry', route_action: 'review_or_retry',
    reason: 'plan_incomplete', review_required: true,
    execution_started: false, ts: 101
  })});
  const text = eventsPane.textContent;
  const expected = [
    ['status', 'blocked'],
    ['classification', 'INCOMPLETE_REASONING'],
    ['phase', 'incomplete'],
    ['next_action', 'review_or_retry'],
    ['route_action', 'review_or_retry'],
    ['reason', 'plan_incomplete'],
    ['review_required', 'true'],
    ['execution_started', 'false']
  ];
  if (statusEl.textContent !== '顾问计划未完整 · 复核后重试'
      || !text.includes('goal_plan_proposed')
      || expected.some(([key, value]) => !text.includes(key) || !text.includes(value))
      || fetchUrls.filter((url) => url.includes('/api/goal')).length !== 0) {
    throw new Error('goal_plan_proposed route was not shown safely without retry');
  }
""")

    def test_page_goal_state_shows_event_observation_degradation(self):
        self._assert_page_action(r"""
  onEvent({data: JSON.stringify({
    kind: 'goal_state',
    goal: {
      goal_id: 'goal-observation', status: 'completed', phase: 'done',
      reason: 'verified', can_resume: false,
      execution: {event_publish_failed: true, event_kind: 'goal_runner_result'}
    }, ts: 105
  })});
  if (!goalStatusEl.textContent.includes('Goal · completed · 观测降级')
      || !goalStatusEl.title.includes('事件观测暂不可用')
      || !goalStatusEl.title.includes('verified')) {
    throw new Error('Goal event observation degradation was not shown safely');
  }
""")

    def test_page_goal_plan_proposed_shows_safe_advisor_budget_projection(self):
        self._assert_page_action(r"""
  onEvent({data: JSON.stringify({
    kind: 'goal_plan_proposed', status: 'needs_review',
    classification: 'accepted', review_required: true,
    advisor_budget: {
      max_tokens: 5000, max_attempts: 2,
      attempts_used: 1, tokens_used: 2106, enforced: true
    }, ts: 102
  })});
  const text = eventsPane.textContent;
  const expected = ['advisor_budget', 'max_tokens', '5000', 'max_attempts',
    'attempts_used', 'tokens_used', '2106', 'enforced', 'true'];
  if (expected.some((value) => !text.includes(value))) {
    throw new Error('advisor budget projection was not visible in Goal event');
  }
""")

    def test_page_goal_plan_proposed_shows_safe_retry_telemetry(self):
        self._assert_page_action(r"""
  onEvent({data: JSON.stringify({
    kind: 'goal_plan_proposed', status: 'blocked',
    classification: 'INCOMPLETE_REASONING', review_required: true,
    plan_retry: {
      attempted: true, reason: 'INCOMPLETE_REASONING',
      initial_max_output_tokens: 512, retry_max_output_tokens: 1024,
      initial_input_tokens: 100, initial_output_tokens: 512,
      retry_input_tokens: 100, retry_output_tokens: 700,
      cumulative_input_tokens: 200, cumulative_output_tokens: 1212,
      cumulative_total_tokens: 1412,
      initial_duration_seconds: 1.25, retry_duration_seconds: 2.5,
      cumulative_duration_seconds: 3.75,
      duration_complete: true, usage_complete: true,
      secret_response_text: 'must not appear'
    }, ts: 103
  })});
  const text = eventsPane.textContent;
  const expected = ['plan_retry', 'attempted', 'retry_max_output_tokens',
    '1024', 'cumulative_total_tokens', '1412',
    'cumulative_duration_seconds', '3.75'];
  if (expected.some((value) => !text.includes(value))) {
    throw new Error('safe retry telemetry was not visible in Goal event');
  }
  if (text.includes('secret_response_text') || text.includes('must not appear')) {
    throw new Error('raw retry response leaked into Goal event');
  }
""")

    def test_page_goal_plan_proposed_shows_safe_handoff_modes(self):
        self._assert_page_action(r"""
  onEvent({data: JSON.stringify({
    kind: 'goal_plan_proposed', status: 'needs_review',
    classification: 'accepted', review_required: true,
    handoff_modes: ['replay_prefix', 'sparse_projection'],
    context_digest_text: 'must not appear',
    cache_handle: 'must not appear', ts: 104
  })});
  const text = eventsPane.textContent;
  const expected = ['handoff_modes', 'replay_prefix', 'sparse_projection'];
  if (expected.some((value) => !text.includes(value))) {
    throw new Error('safe handoff modes were not visible in Goal event');
  }
  if (text.includes('context_digest_text') || text.includes('cache_handle')) {
    throw new Error('handoff secrets leaked into Goal event');
  }
""")

    def test_page_projects_goal_block_and_close_deferred_events(self):
        self._assert_page_action(r"""
  onEvent({data: JSON.stringify({
    kind: 'goal_start_blocked', classification: 'CAPABILITY_GAP',
    error_code: 'svip_configuration_required', phase: 'capability',
    next_action: 'resolve_capability_gap',
    route_action: 'resolve_capability_gap', reason: 'missing SVIP', ts: 102
  })});
  if (statusEl.textContent !== 'Goal能力缺口 · 需要处理配置'
      || !eventsPane.textContent.includes('goal_start_blocked')
      || !eventsPane.textContent.includes('CAPABILITY_GAP')
      || !eventsPane.textContent.includes('resolve_capability_gap')) {
    throw new Error('goal_start_blocked was not projected');
  }
  onEvent({data: JSON.stringify({
    kind: 'close_deferred', reason: 'goal_worker_did_not_stop',
    timeout_seconds: 10, session_id: 'session-1', ts: 103
  })});
  if (statusEl.textContent !== '关闭等待中 · Journal仍受保护'
      || !eventsPane.textContent.includes('close_deferred')
      || !eventsPane.textContent.includes('goal_worker_did_not_stop')) {
    throw new Error('close_deferred was not projected');
  }
""")

    def test_page_model_selection_failure_is_visible(self):
        self._assert_page_action(r"""
  globalThis.fetch = async () => ({ok: true, status: 200,
    json: async () => ({ok: false, error: 'model offline'})});
  await pickModel('bad');
  await selectModel('bad');
  if (!eventsPane.textContent.includes('模型选择失败')
      || !eventsPane.textContent.includes('model offline')
      || !pvStatus.textContent.includes('选择失败')
      || !pvStatus.textContent.includes('model offline')) {
    throw new Error('model selection failure was not visible');
  }
""")

    def test_page_refresh_uses_live_metrics_only_while_busy(self):
        self._assert_page_action(r"""
  let calls = 0;
  globalThis.fetch = async (url) => {
    if (url !== '/api/state') throw new Error('unexpected fetch: ' + url);
    calls += 1;
    const busy = calls === 1;
    return {ok: true, status: 200, json: async () => ({
      session_id: 'live-session', busy: busy, status: busy ? 'running' : 'completed',
      messages: [], message_count: 0, events: [], event_cursor: 'live:' + calls,
      live: {tok_per_s: busy ? 12.3 : 0, est_tokens: busy ? 17.6 : 0},
      sessions: {active: 'live-session', sessions: [{
        id: 'live-session', name: 'live', workspace: 'work/live',
        status: busy ? 'running' : 'completed', busy: busy, messages: 0
      }]}
    })};
  };
  await refresh();
  if (tpsEl.textContent !== '12.3' || taskTokEl.textContent !== '18') {
    throw new Error('busy live metrics were not projected to the status bar');
  }
  await refresh();
  if (tpsEl.textContent !== '12.3' || taskTokEl.textContent !== '18') {
    throw new Error('completed refresh overwrote live metrics');
  }
""")

    def test_page_refresh_keeps_operational_state_diagnostics_visible(self):
        self._assert_page_action(r"""
  globalThis.fetch = async (url) => {
    if (url !== '/api/state') throw new Error('unexpected fetch: ' + url);
    return {ok: true, status: 200, json: async () => ({
      session_id: 'diagnostic-session', busy: false, status: 'interrupted',
      model: 'bound-model', default_model: 'fallback-model', messages: [],
      message_count: 0, events: [], event_cursor: 'diagnostic:1',
      store_status: 'interrupted',
      queue_state: {code: 'needs_recovery', reason: '需先恢复'},
      recovery: {kind: 'interrupted', status: 'interrupted', can_recover: true},
      sessions: {active: 'diagnostic-session', sessions: [{
        id: 'diagnostic-session', name: 'diagnostic', workspace: 'work/diagnostic',
        status: 'interrupted', busy: false, messages: 0
      }]}
    })};
  };
  await refresh();
  for (const key of ['default_model', 'fallback-model', 'store_status',
                     'queue_state', 'needs_recovery', 'recovery', 'interrupted']) {
    if (!stateEl.innerHTML.includes(key)) {
      throw new Error('state diagnostics missing: ' + key);
    }
  }
""")

    def test_page_refresh_projects_advisor_and_engineer_profiles(self):
        self._assert_page_action(r"""
  globalThis.fetch = async (url) => {
    if (url !== '/api/state') throw new Error('unexpected fetch: ' + url);
    return {ok: true, status: 200, json: async () => ({
      session_id: 'profiles-session', busy: false, status: 'idle',
      model: 'engineer-model', messages: [], message_count: 0, events: [],
      event_cursor: 'profiles:1', advisor_model: 'advisor-model',
      engineer_model: 'engineer-model',
      advisor_profile: {prompt_id: 'advisor', prompt_version: 'v1'},
      engineer_profile: {prompt_id: 'engineer', prompt_version: 'v2'},
      sessions: {active: 'profiles-session', sessions: [{
        id: 'profiles-session', name: 'profiles', workspace: 'work/profiles',
        status: 'idle', busy: false, messages: 0
      }]}
    })};
  };
  await refresh();
  if (!modelRolesEl.textContent.includes('顾问：advisor-model · advisor@v1')
      || !modelRolesEl.textContent.includes('工程师：engineer-model · engineer@v2')) {
    throw new Error('advisor/engineer model profile display missing');
  }
""")

    def test_page_model_wait_events_show_wait_ms_and_clear_on_finish(self):
        self._assert_page_action(r"""
  globalThis.fetch = async () => ({ok: true, status: 200, json: async () => ({
    session_id: 'wait-session', busy: false, status: 'idle', messages: [],
    message_count: 0, events: [], event_cursor: 'wait:1',
    sessions: {active: 'wait-session', sessions: []}
  })});
  onEvent({data: JSON.stringify({kind: 'run_started', run_id: 'run-1',
    messages: 1, ts: 99})});
  onEvent({data: JSON.stringify({kind: 'model_request_started', run_id: 'run-1',
    attempt: 2, count: 3, ts: 100})});
  if (statusEl.textContent !== 'waiting for model'
      || !eventsPane.textContent.includes('attempt 2')
      || !eventsPane.textContent.includes('"count": 3')) {
    throw new Error('model request start was not rendered as waiting');
  }
  onEvent({data: JSON.stringify({kind: 'model_response', finish_reason: 'stop',
    text: '', ts: 101.25})});
  const responses = eventsPane.querySelectorAll('details').filter((row) =>
    row.textContent.includes('model_response'));
  if (responses.length !== 1 || !responses[0].textContent.includes('"wait_ms": 1250')) {
    throw new Error('model response wait_ms was not calculated from event timestamps');
  }
  onEvent({data: JSON.stringify({kind: 'model_request_started', run_id: 'run-1',
    attempt: 3, count: 3, ts: 200})});
  onEvent({data: JSON.stringify({kind: 'run_finished', run_id: 'run-1',
    status: 'completed', error_kind: 'budget_exceeded', messages: 7, ts: 201})});
  const finished = eventsPane.querySelectorAll('details').filter((row) =>
    row.textContent.includes('run_finished'));
  if (finished.length !== 1 || !finished[0].textContent.includes('budget_exceeded')
      || !finished[0].textContent.includes('7')) {
    throw new Error('run_finished error_kind or messages was not rendered');
  }
  onEvent({data: JSON.stringify({kind: 'model_response', finish_reason: 'stop',
    text: '', ts: 202})});
  const finishedResponses = eventsPane.querySelectorAll('details').filter((row) =>
    row.textContent.includes('model_response'));
  if (finishedResponses.length !== 2 || finishedResponses[1].textContent.includes('wait_ms')) {
    throw new Error('run_finished did not clear the pending model wait');
  }
""")

    def test_page_model_outcome_events_are_visible_without_completing_busy_run(self):
        self._assert_page_action(r"""
  onEvent({data: JSON.stringify({kind: 'run_started', run_id: 'run-outcome',
    messages: 1, ts: 300})});
  onEvent({data: JSON.stringify({kind: 'model_request_started', run_id: 'run-outcome',
    attempt: 1, count: 1, ts: 301})});
  const outcomes = [
    ['model_refusal', 'MODEL_REFUSAL'],
    ['provider_content_filter', 'PROVIDER_CONTENT_FILTER'],
    ['incomplete_reasoning', 'INCOMPLETE_REASONING'],
    ['model_error', 'MISSING_AUTHORIZATION']
  ];
  outcomes.forEach(([kind, classification], index) => {
    onEvent({data: JSON.stringify({kind, classification, error_kind: classification,
      finish_reason: 'finish-' + index, blocked: index < 2, run_id: 'run-outcome',
      route_action: 'review', next_action: 'inspect', reason: 'raw-' + index,
      ts: 302 + index})});
  });
  addEvent('unknown_model_outcome', '', {classification: 'AMBIGUOUS_REQUEST'}, 306);
  for (const [kind, classification] of outcomes) {
    if (!eventsPane.textContent.includes(kind)
        || !eventsPane.textContent.includes(classification)) {
      throw new Error('model outcome was not visible: ' + kind);
    }
  }
  const rows = eventsPane.querySelectorAll('details');
  const outcomeRows = rows.filter((row) => outcomes.some(([kind]) =>
    row.textContent.includes(kind)));
  const classifications = outcomeRows.map((row) =>
    outcomes.find(([kind]) => row.textContent.includes(kind))[1]);
  if (new Set(classifications).size !== outcomes.length) {
    throw new Error('raw model outcome classifications were not distinct');
  }
  const labels = [
    'refusal recorded', 'provider filter recorded',
    'incomplete reasoning recorded', 'action required'
  ];
  for (const label of labels) {
    if (!eventsPane.textContent.includes(label)) {
      throw new Error('model outcome label was not visible: ' + label);
    }
  }
  if (statusEl.textContent !== 'model error · action required') {
    throw new Error('model error status was not preserved');
  }
  const unknown = rows.find((row) => row.textContent.includes('unknown_model_outcome'));
  if (!unknown || unknown.classList.contains('error')) {
    throw new Error('unknown model outcome was incorrectly classified as an error');
  }
  if (!busy || runFinished || statusEl.textContent.includes('completed')
      || modelWaiting || !statusEl.textContent.includes('action required')) {
    throw new Error('model outcome changed busy run state or status incorrectly');
  }
""")

    def test_page_script_skips_unchanged_history_and_keeps_collapsed_state(self):
        self._assert_page_action(r"""
  resetView();
  const messages = [
    {role: 'assistant', content: '', reasoning_content: 'keep me',
     tool_calls: [{id: 'c1', function: {name: 'bash', arguments: '{"x":1.00}'}}]},
    {role: 'tool', tool_call_id: 'c1', content: 'complete output', is_error: true}
  ];
  const options = {
    full: true, persistent: true, source: 'journal', sessionId: 'session-1'
  };
  if (renderHistory(messages, 2, options) !== true) {
    throw new Error('initial history was not rendered');
  }
  const firstNode = chat.firstChild;
  const thinking = chat.querySelector('.history-think');
  thinking.open = true;
  if (renderHistory(messages, 2, options) !== false
      || chat.firstChild !== firstNode || !thinking.open) {
    throw new Error('unchanged history was re-rendered or lost details state');
  }
  const changed = JSON.parse(JSON.stringify(messages));
  changed[1].content = 'changed output';
  if (renderHistory(changed, 2, options) !== true || chat.firstChild === firstNode) {
    throw new Error('changed history was not refreshed');
  }
""")

    def test_page_script_aborts_stale_requests_and_rejects_session_mismatch(self):
        self._assert_page_action(r"""
  const pending = [];
  const fetchUrls = [];
  function statePayload(sessionId, count) {
    return {
      session_id: sessionId,
      busy: false,
      status: 'idle',
      messages: [{role: 'user', content: sessionId}],
      message_count: count,
      events: [],
      event_cursor: 'generation:' + count,
      sessions: {
        active: sessionId,
        sessions: [{
          id: sessionId, name: sessionId, workspace: 'work/' + sessionId,
          status: 'idle', busy: false, messages: count
        }]
      }
    };
  }
  globalThis.fetch = (url, options) => {
    fetchUrls.push(url);
    return new Promise((resolve) => {
      pending.push({url, options, resolve});
    });
  };
  const oldState = refresh({expectedSession: 'session-a'});
  const oldStateCall = pending.shift();
  const newState = refresh({expectedSession: 'session-b'});
  const newStateCall = pending.shift();
  if (!oldStateCall.options.signal.aborted) {
    throw new Error('superseded state request was not aborted');
  }
  oldStateCall.resolve({
    ok: true, status: 200, json: async () => statePayload('session-a', 1)
  });
  newStateCall.resolve({
    ok: true, status: 200, json: async () => statePayload('session-b', 2)
  });
  if (await oldState !== null || !(await newState)
      || activeHistorySession !== 'session-b'
      || sessionsData.active !== 'session-b') {
    throw new Error('stale state response overwrote the newer session');
  }

  const oldHistory = loadFullHistory([], 0, 'session-b');
  const oldHistoryCall = pending.shift();
  const newHistory = loadFullHistory([], 0, 'session-b');
  const newHistoryCall = pending.shift();
  if (!oldHistoryCall.options.signal.aborted) {
    throw new Error('superseded history request was not aborted');
  }
  oldHistoryCall.resolve({
    ok: true, status: 200,
    json: async () => ({
      session_id: 'session-b',
      messages: [{role: 'user', content: 'STALE_HISTORY'}],
      message_count: 1,
      event_cursor: 'generation:1'
    })
  });
  newHistoryCall.resolve({
    ok: true, status: 200,
    json: async () => ({
      session_id: 'session-b',
      messages: [{role: 'user', content: 'FRESH_HISTORY'}],
      message_count: 1,
      event_cursor: 'generation:2'
    })
  });
  await Promise.all([oldHistory, newHistory]);
  if (chat.textContent.includes('STALE_HISTORY')
      || !chat.textContent.includes('FRESH_HISTORY')) {
    throw new Error('stale history render was applied');
  }

  const mismatch = refresh({expectedSession: 'expected-session'});
  const mismatchCall = pending.shift();
  mismatchCall.resolve({
    ok: true, status: 200, json: async () => statePayload('actual-session', 1)
  });
  if (await mismatch !== null || metaEl.textContent !== 'session mismatch') {
    throw new Error('session mismatch was not rejected explicitly');
  }
  const inconsistent = refresh();
  const inconsistentCall = pending.shift();
  const bad = statePayload('actual-session', 1);
  bad.sessions.active = 'other-session';
  inconsistentCall.resolve({ok: true, status: 200, json: async () => bad});
  if (await inconsistent !== null || metaEl.textContent !== 'session mismatch') {
    throw new Error('inconsistent state snapshot was accepted');
  }
  const countBad = statePayload('actual-session', 1);
  countBad.sessions.sessions[0].messages = 99;
  metaEl.textContent = '';
  const countMismatch = refresh();
  const countMismatchCall = pending.shift();
  countMismatchCall.resolve({
    ok: true, status: 200, json: async () => countBad
  });
  if (await countMismatch !== null
      || metaEl.textContent !== 'session mismatch'
      || sessionsData.active !== 'session-b') {
    throw new Error('inconsistent session message count was accepted');
  }
""")

    def test_page_script_files_use_session_abort_and_conflict_safe_save(self):
        self._assert_page_action(r"""
  activeHistorySession = 'files-session';
  const calls = [];
  globalThis.fetch = (url, options) => {
    calls.push({url, options});
    if (url.startsWith('/api/files?')) return Promise.resolve({ok: true, status: 200,
      json: async () => ({session_id: 'files-session', items: [{path: 'src/main.py', type: 'file'}]})});
    if (url.startsWith('/api/file?')) return Promise.resolve({ok: true, status: 200,
      json: async () => ({session_id: 'files-session', path: 'src/main.py', content: 'local', sha256: 'sha-old'})});
    if (url === '/api/file') return Promise.resolve({ok: true, status: 200,
      json: async () => ({session_id: 'files-session', path: 'src/main.py', sha256: 'sha-new'})});
    throw new Error('unexpected fetch: ' + url);
  };
  await loadFileTree('.', 1);
  if (!calls[0].url.includes('session_id=files-session') || !fileRequestSeq
      || !document.getElementById('file-tree').textContent.includes('src/main.py')) {
    throw new Error('file tree did not use the active session or render relative items');
  }
  await loadFile('src/main.py');
  const editor = document.getElementById('file-editor');
  if (editor.value !== 'local' || currentFileSha !== 'sha-old'
      || !calls[1].url.includes('session_id=files-session')) throw new Error('file read failed');
  editor.value = 'edited';
  await saveFile();
  if (currentFileSha !== 'sha-new' || !calls[2].options.body.includes('expected_sha256')
      || !calls[2].options.body.includes('"session_id":"files-session"')) throw new Error('save payload failed');
  onEvent({data: JSON.stringify({kind: 'file_saved', session_id: 'other',
    path: 'src/main.py', sha256: 'wrong'})});
  if (currentFileSha !== 'sha-new') throw new Error('foreign file_saved event changed sha');
  onEvent({data: JSON.stringify({kind: 'file_saved', session_id: 'files-session',
    path: 'src/main.py', sha256: 'sha-event'})});
  if (currentFileSha !== 'sha-event') throw new Error('matching file_saved event did not update sha');
  globalThis.fetch = async (url) => {
    if (url === '/api/file') return {ok: false, status: 409, json: async () => ({
      code: 'file_conflict', session_id: 'files-session', current_sha256: 'sha-external'})};
    throw new Error('unexpected conflict fetch: ' + url);
  };
  editor.value = 'keep-local';
  await saveFile();
  if (editor.value !== 'keep-local' || !document.getElementById('file-conflict').textContent.includes('外部修改')) {
    throw new Error('conflict overwrote local text or omitted reload guidance');
  }
  const pending = [];
  globalThis.fetch = (url, options) => new Promise((resolve) => pending.push({url, options, resolve}));
  const first = loadFile('src/old.py');
  const firstCall = pending.shift();
  const second = loadFile('src/new.py');
  const secondCall = pending.shift();
  if (!firstCall.options.signal.aborted) throw new Error('stale file request was not aborted');
  firstCall.resolve({ok: true, status: 200, json: async () => ({
    session_id: 'files-session', path: 'src/old.py', content: 'stale', sha256: 'stale'})});
  secondCall.resolve({ok: true, status: 200, json: async () => ({
    session_id: 'files-session', path: 'src/new.py', content: 'fresh', sha256: 'fresh'})});
  await Promise.all([first, second]);
  if (editor.value !== 'fresh' || currentFilePath !== 'src/new.py') throw new Error('stale response won');
""")

    def test_page_script_sse_reconnect_keeps_prefix_and_resumes_cursor(self):
        self._assert_page_action(r"""
  const urls = [];
  globalThis.fetch = async (url) => {
    urls.push(url);
    if (url === '/api/state') {
      return {
        ok: true, status: 200,
        json: async () => ({
          session_id: 'session-sse', busy: false, status: 'running',
          messages: [], message_count: 0, events: [],
          event_cursor: 'generation-sse:7',
          sessions: {
            active: 'session-sse',
            sessions: [{
              id: 'session-sse', name: 'sse', workspace: 'work/sse',
              status: 'running', busy: false, messages: 0
            }]
          }
        })
      };
    }
    if (url === '/api/queue') {
      return {ok: true, status: 200, json: async () => ({queue: [], steers: []})};
    }
    throw new Error('unexpected fetch: ' + url);
  };
  resetView();
  activeHistorySession = 'session-sse';
  const prefix = el('div', 'bubble', 'STREAM_PREFIX');
  chat.replaceChildren(prefix);
  connectEvents('generation-sse:7');
  const stream = __sources[__sources.length - 1];
  if (stream.url !== '/api/events?cursor=generation-sse%3A7') {
    throw new Error('SSE did not use the snapshot cursor: ' + stream.url);
  }
  stream.onerror();
  stream.onopen();
  await new Promise((resolve) => setTimeout(resolve, 10));
  stream.onopen();
  await new Promise((resolve) => setTimeout(resolve, 10));
  if (stream.closed || chat.firstChild !== prefix
      || !chat.textContent.includes('STREAM_PREFIX')) {
    throw new Error('reconnect cleared the live streaming prefix');
  }
  if (urls.some((url) => url.startsWith('/api/history'))) {
    throw new Error('reconnect reloaded history instead of resuming SSE');
  }
  closeEvents();
""")

    def test_page_script_sse_onopen_same_generation_keeps_stream_identity(self):
        self._assert_page_action(r"""
  const state = {
    session_id: 'session-sse-reconnect', busy: false, status: 'idle',
    messages: [], message_count: 0, events: [],
    event_cursor: 'generation-sse-reconnect:7',
    sessions: {active: 'session-sse-reconnect', sessions: [{
      id: 'session-sse-reconnect', name: 'sse', workspace: 'work/sse',
      status: 'idle', busy: false, messages: 0
    }]}
  };
  globalThis.fetch = async (url) => {
    if (url === '/api/state') {
      return {ok: true, status: 200, json: async () => state};
    }
    throw new Error('unexpected fetch: ' + url);
  };
  resetView();
  activeHistorySession = 'session-sse-reconnect';
  connectEvents('generation-sse-reconnect:7');
  const stream = __sources[__sources.length - 1];
  stream.onerror();
  stream.onopen();
  await new Promise((resolve) => setTimeout(resolve, 20));
  if (__sources.length !== 1 || source !== stream || stream.closed
      || sseGeneration !== 'generation-sse-reconnect' || lastSseSeq !== 7
      || streamCursor !== 'generation-sse-reconnect:7') {
    throw new Error('same-generation onopen replaced or regressed the stream');
  }
  stream.onmessage({data: JSON.stringify({seq: 8, kind: 'log', level: 'info',
    message: 'SAME_GENERATION_NEXT'}), lastEventId: 'generation-sse-reconnect:8'});
  if (lastSseSeq !== 8 || streamCursor !== 'generation-sse-reconnect:8'
      || !eventsPane.textContent.includes('SAME_GENERATION_NEXT')) {
    throw new Error('same-generation event lost monotonic acceptance after onopen');
  }
  closeEvents();
""")

    def test_page_script_sse_onopen_bare_cursor_reconnects_to_new_generation(self):
        self._assert_page_action(r"""
  const state = {
    session_id: 'session-sse-bare', busy: false, status: 'idle',
    messages: [], message_count: 0, events: [], event_cursor: 'newgen:1',
    sessions: {active: 'session-sse-bare', sessions: [{
      id: 'session-sse-bare', name: 'sse', workspace: 'work/sse',
      status: 'idle', busy: false, messages: 0
    }]}
  };
  globalThis.fetch = async (url) => {
    if (url === '/api/state') {
      return {ok: true, status: 200, json: async () => state};
    }
    throw new Error('unexpected fetch: ' + url);
  };
  resetView();
  activeHistorySession = 'session-sse-bare';
  connectEvents('100');
  const old = __sources[__sources.length - 1];
  if (old.url !== '/api/events?cursor=100' || sseGeneration !== '' || lastSseSeq !== 100) {
    throw new Error('bare numeric cursor was not established as the initial stream');
  }
  old.onopen();
  await new Promise((resolve) => setTimeout(resolve, 20));
  const fresh = __sources[__sources.length - 1];
  if (__sources.length !== 2 || !old.closed || source !== fresh || fresh.closed
      || fresh.url !== '/api/events?cursor=newgen%3A1'
      || sseGeneration !== 'newgen' || lastSseSeq !== 1
      || streamCursor !== 'newgen:1') {
    throw new Error('bare cursor did not reset to the new generation');
  }
  fresh.onmessage({data: JSON.stringify({seq: 2, kind: 'log', level: 'info',
    message: 'BARE_CURSOR_FRESH'}), lastEventId: 'newgen:2'});
  if (lastSseSeq !== 2 || streamCursor !== 'newgen:2'
      || !eventsPane.textContent.includes('BARE_CURSOR_FRESH')) {
    throw new Error('new-generation events were not accepted after bare-cursor reconnect');
  }
  closeEvents();
""")

    def test_page_script_sse_onopen_new_generation_reconnects_with_fresh_cursor(self):
        self._assert_page_action(r"""
  const state = {
    session_id: 'session-sse-restart', busy: false, status: 'idle',
    messages: [], message_count: 0, events: [],
    event_cursor: 'generation-sse-old:7',
    sessions: {active: 'session-sse-restart', sessions: [{
      id: 'session-sse-restart', name: 'sse', workspace: 'work/sse',
      status: 'idle', busy: false, messages: 0
    }]}
  };
  globalThis.fetch = async (url) => {
    if (url === '/api/state') {
      return {ok: true, status: 200, json: async () => state};
    }
    throw new Error('unexpected fetch: ' + url);
  };
  resetView();
  activeHistorySession = 'session-sse-restart';
  connectEvents('generation-sse-old:7');
  const old = __sources[__sources.length - 1];
  const staleMessage = old.onmessage;
  old.onopen();
  await new Promise((resolve) => setTimeout(resolve, 20));
  if (__sources.length !== 1 || source !== old || old.closed
      || sseGeneration !== 'generation-sse-old' || lastSseSeq !== 7) {
    throw new Error('initial generation did not establish the live stream');
  }
  state.event_cursor = 'generation-sse-new:1';
  old.onerror();
  old.onopen();
  await new Promise((resolve) => setTimeout(resolve, 20));
  const fresh = __sources[__sources.length - 1];
  if (__sources.length !== 2 || !old.closed || source !== fresh || fresh.closed
      || fresh.url !== '/api/events?cursor=generation-sse-new%3A1'
      || sseGeneration !== 'generation-sse-new' || lastSseSeq !== 1
      || streamCursor !== 'generation-sse-new:1') {
    throw new Error('new-generation onopen did not replace the stale stream');
  }
  // 输入：旧连接回调在新连接建立后迟到；失败判据：旧 generation 污染游标或事件面板。
  staleMessage({data: JSON.stringify({seq: 99, kind: 'log', level: 'error',
    message: 'STALE_GENERATION'})});
  if (lastSseSeq !== 1 || eventsPane.textContent.includes('STALE_GENERATION')) {
    throw new Error('stale connection callback bypassed connection identity guard');
  }
  fresh.onmessage({data: JSON.stringify({seq: 2, kind: 'log', level: 'info',
    message: 'FRESH_GENERATION'}), lastEventId: 'generation-sse-new:2'});
  if (lastSseSeq !== 2 || streamCursor !== 'generation-sse-new:2'
      || !eventsPane.textContent.includes('FRESH_GENERATION')) {
    throw new Error('new-generation events were not accepted after reconnect');
  }
  closeEvents();
""")

    def test_page_script_sse_sequence_filter_accepts_order_and_legacy_events(self):
        self._assert_page_action(r"""
  resetView();
  // 输入：同一 generation 的 seq 10、11、9，9 迟到；失败判据：9 被渲染或游标回退。
  onEvent({data: JSON.stringify({seq: 10, kind: 'log', level: 'info', message: 'TEN'}),
    lastEventId: 'generation-order:10'});
  onEvent({data: JSON.stringify({seq: 11, kind: 'log', level: 'info', message: 'ELEVEN'})});
  onEvent({data: JSON.stringify({seq: 9, kind: 'log', level: 'info', message: 'NINE'}),
    lastEventId: 'generation-order:9'});
  const ordered = eventsPane.querySelectorAll('details');
  if (ordered.length !== 2 || eventsPane.textContent.includes('NINE')
      || streamCursor !== 'generation-order:11'
      || sseGeneration !== 'generation-order' || lastSseSeq !== 11) {
    throw new Error('same-generation SSE sequence order was not enforced');
  }
  // 输入：没有 data.seq 和 lastEventId 的旧离线事件；失败判据：兼容事件被误丢弃。
  onEvent({data: JSON.stringify({kind: 'log', level: 'info', message: 'LEGACY'})});
  if (eventsPane.querySelectorAll('details').length !== 3
      || !eventsPane.textContent.includes('LEGACY')) {
    throw new Error('legacy sequence-less SSE event was not accepted');
  }
  // 输入：只有 lastEventId 提供 generation:seq；失败判据：序号未被解析或游标未推进。
  onEvent({data: JSON.stringify({kind: 'log', level: 'info', message: 'ID_ONLY'}),
    lastEventId: 'generation-order:12'});
  if (eventsPane.querySelectorAll('details').length !== 4
      || !eventsPane.textContent.includes('ID_ONLY')
      || streamCursor !== 'generation-order:12' || lastSseSeq !== 12) {
    throw new Error('lastEventId generation:seq was not consumed');
  }
""")

    def test_page_script_sse_run_filter_rejects_late_prior_and_completed_events(self):
        self._assert_page_action(r"""
  resetView();
  const emit = (payload) => onEvent({data: JSON.stringify(payload)});
  emit({seq: 1, kind: 'run_started', run_id: 'r1', messages: 1});
  emit({seq: 2, kind: 'run_finished', run_id: 'r1', status: 'completed'});
  emit({seq: 3, kind: 'run_started', run_id: 'r2', messages: 2});
  emit({seq: 4, kind: 'model_request_started', run_id: 'r2', attempt: 1, count: 2});
  // 输入：r2 活动期间迟到的无 run_id state{busy:false,status:'idle'}；失败判据：页面被置为空闲或丢失等待提示。
  emit({seq: 5, kind: 'state', busy: false, status: 'idle'});
  if (!busy || statusEl.textContent !== 'waiting for model') {
    throw new Error('late run-less state polluted the active run');
  }
  // 输入：r2 运行期间迟到的 r1 开始、响应和结束，序号仍递增；失败判据：页面切回 r1、出现 OLD 或被置为空闲。
  emit({seq: 6, kind: 'run_started', run_id: 'r1', messages: 1});
  emit({seq: 7, kind: 'model_response', run_id: 'r1', finish_reason: 'stop', text: 'OLD'});
  emit({seq: 8, kind: 'run_finished', run_id: 'r1', status: 'completed'});
  if (!busy || currentRunId !== 'r2' || chat.textContent.includes('OLD')
      || statusEl.textContent !== 'waiting for model') {
    throw new Error('late prior-run events polluted the active run');
  }
  emit({seq: 9, kind: 'run_finished', run_id: 'r2', status: 'completed'});
  const finishedBeforeLate = eventsPane.querySelectorAll('details').filter((row) =>
    row.textContent.includes('run_finished')).length;
  // 输入：r2 完成后迟到的同 run_id 响应、结束和无 run_id busy 状态；失败判据：任一项改变完成页面。
  emit({seq: 10, kind: 'model_response', run_id: 'r2', finish_reason: 'stop', text: 'LATE'});
  emit({seq: 11, kind: 'run_finished', run_id: 'r2', status: 'completed'});
  emit({seq: 12, kind: 'state', busy: true, status: 'running'});
  const finishedAfterLate = eventsPane.querySelectorAll('details').filter((row) =>
    row.textContent.includes('run_finished')).length;
  if (busy || chat.textContent.includes('LATE') || statusEl.textContent === 'running'
      || finishedBeforeLate !== 2 || finishedAfterLate !== 2) {
    throw new Error('completed-run late events or busy state regressed the page');
  }
""")

    def test_page_script_stream_cursor_ignores_older_refresh_and_history(self):
        self._assert_page_action(r"""
  resetView();
  activeHistorySession = 'cursor-session';
  onEvent({data: JSON.stringify({seq: 10, kind: 'log', level: 'info', message: 'LIVE'}),
    lastEventId: 'generation-cursor:10'});
  globalThis.fetch = async (url) => {
    if (url === '/api/state') return {ok: true, status: 200, json: async () => ({
      session_id: 'cursor-session', busy: false, status: 'idle', messages: [],
      message_count: 0, events: [], event_cursor: 'generation-cursor:9',
      sessions: {active: 'cursor-session', sessions: [{
        id: 'cursor-session', name: 'cursor', workspace: 'work/cursor',
        status: 'idle', busy: false, messages: 0
      }]}
    })};
    if (url.startsWith('/api/history')) return {ok: true, status: 200, json: async () => ({
      session_id: 'cursor-session', messages: [], message_count: 0,
      event_cursor: 'generation-cursor:8', persistent: true, source: 'journal'
    })};
    throw new Error('unexpected fetch: ' + url);
  };
  // 输入：refresh/history 返回比已接受 seq 10 更小的 9、8；失败判据：streamCursor 回退。
  await refresh();
  await loadFullHistory([], 0, 'cursor-session');
  if (streamCursor !== 'generation-cursor:10' || lastSseSeq !== 10) {
    throw new Error('refresh or history regressed the SSE cursor');
  }
""")

    def test_page_script_recovers_event_gap_once_from_history(self):
        self._assert_page_action(r"""
  let historyCalls = 0;
  globalThis.fetch = async (url) => {
    if (url.startsWith('/api/history')) {
      historyCalls += 1;
      return {ok: true, status: 200, json: async () => ({
        session_id: 'gap-session', messages: [{role: 'user', content: 'RESTORED'}],
        message_count: 1, event_cursor: 'generation-gap:9', persistent: true,
        source: 'journal'
      })};
    }
    throw new Error('unexpected fetch: ' + url);
  };
  activeHistorySession = 'gap-session';
  connectEvents('generation-gap:1');
  const old = __sources[__sources.length - 1];
  const onGap = old.onmessage;
  const payload = JSON.stringify({kind: 'event_gap', event_gap: true,
    requested_cursor: 1,
    oldest_sequence: 2, current_sequence: 9, recovery: 'history_reload'});
  onGap({data: payload});
  onGap({data: payload});
  await new Promise((resolve) => setTimeout(resolve, 20));
  if (historyCalls !== 1 || __sources.length !== 2
      || !source || source.url !== '/api/events?cursor=generation-gap%3A9'
      || !chat.textContent.includes('RESTORED')) {
    throw new Error('event gap did not trigger exactly one history recovery');
  }
  closeEvents();
""")

    def test_page_script_event_gap_recovery_failure_is_visible(self):
        self._assert_page_action(r"""
  globalThis.fetch = async (url) => {
    if (url.startsWith('/api/history')) {
      return {ok: false, status: 503, json: async () => ({error: 'history offline'})};
    }
    throw new Error('unexpected fetch: ' + url);
  };
  activeHistorySession = 'gap-session';
  connectEvents('generation-gap:1');
  const stream = __sources[__sources.length - 1];
  stream.onmessage({data: JSON.stringify({kind: 'event_gap', event_gap: true,
    requested_cursor: 1,
    oldest_sequence: 2, current_sequence: 9, recovery: 'history_reload'})});
  await new Promise((resolve) => setTimeout(resolve, 20));
  if (!statusEl.textContent.includes('history')) {
    throw new Error('event gap recovery failure did not update the status bar');
  }
  if (!eventsPane.textContent.includes('历史')
      && !eventsPane.textContent.includes('history')) {
    throw new Error('event gap recovery failure was not visible');
  }
  closeEvents();
""")

    def test_page_script_failed_switch_keeps_existing_event_stream(self):
        self._assert_page_action(r"""
  resetView();
  connectEvents('generation:1');
  const original = __sources[__sources.length - 1];
  globalThis.fetch = async () => ({
    ok: false, status: 503, json: async () => ({error: 'switch unavailable'})
  });
  const result = await switchSession({
    path: '/api/sessions/select', body: {session_id: 'other'}
  });
  if (result !== false || original.closed || source !== original
      || __sources.length !== 1) {
    throw new Error('failed switch closed or replaced the live event stream');
  }
  closeEvents();
""")

    def test_page_script_restores_stream_when_switch_refresh_fails(self):
        self._assert_page_action(r"""
  resetView();
  connectEvents('generation:1');
  const original = __sources[__sources.length - 1];
  globalThis.fetch = async (url) => {
    if (url === '/api/sessions/select') {
      return {ok: true, status: 200, json: async () => ({session_id: 'next'})};
    }
    if (url === '/api/state') {
      return {ok: false, status: 503, json: async () => ({error: 'offline'})};
    }
    throw new Error('unexpected fetch: ' + url);
  };
  const result = await switchSession({
    path: '/api/sessions/select', body: {session_id: 'next'}
  });
  if (result !== false || !original.closed || __sources.length !== 2
      || !source || source.closed) {
    throw new Error('failed refresh did not reconnect the event stream');
  }
  closeEvents();
""")


class PageTests(unittest.TestCase):
    def test_page_has_chat_events_logs_and_sse(self):
        for marker in ("事件", "日志", "发送", "EventSource", "/api/chat", "思考过程",
                       'id="target-btn"', 'id="view-tabs"', "/api/subagent/cancel",
                       "session-path", "sessionCopyText", "复制 session", 'data-view="files"',
                       'id="file-tree"', 'id="file-editor"', '/api/files', '/api/file'):
            self.assertIn(marker, PAGE)

    def test_page_projects_goal_state_and_recovery_events(self):
        for marker in ('id="goal-status"', 'renderGoalState', 'goal_state',
                       'goal_runner_result', 'goal_recovery_result',
                       'budget_exceeded', 'needs_reconciliation'):
            self.assertIn(marker, PAGE)

    def test_mobile_css_keeps_goal_status_visible(self):
        self.assertIn('.header-actions > .status:not(.goal-status) { display: none; }', THEME_CSS)
        self.assertNotIn('  .status { display: none; }', THEME_CSS)

    def test_model_roles_can_shrink_on_narrow_statusbar(self):
        self.assertIn(
            '.model-roles { flex: 1 1 auto; min-width: 0; overflow: hidden; '
            'text-overflow: ellipsis; }', THEME_CSS)

    def test_page_restores_full_history_without_dropping_raw_parts(self):
        for marker in ("/api/history", "loadFullHistory", "renderHistory",
                       "reasoning_content", "tool_calls", "historyToolCall",
                       "historyToolResult", "输出原文", "formatToolArguments",
                       "historyRequestSeq", "history-raw"):
            self.assertIn(marker, PAGE)

    def test_page_provider_placeholders_use_opencode_defaults(self):
        self.assertNotIn("http://127.0.0.1:3425/v1", PAGE)
        self.assertNotIn("group/auto-balance", PAGE)
        self.assertIn("https://opencode.ai/inference/go/openai/v1", PAGE)
        self.assertIn("deepseek-v4.1-flash", PAGE)

    def test_page_has_stop_button_header_run_time_and_folding(self):
        for marker in ("/api/stop", "last-run", "上次运行", "已深度思考",
                       "展开全部", "clampBubble", "工作过程", "finishActivity"):
            self.assertIn(marker, PAGE)

    def test_page_has_trajectory_tab(self):
        for marker in ("轨迹", "/api/trajectory", "trajectoryRefresh",
                       "trajectoryOnKernelEvent", "Step "):
            self.assertIn(marker, PAGE)

    def test_page_has_queue_and_steer_controls(self):
        for marker in ("queue-dock", "/api/queue", "steerLastQueued",
                       "queue_updated", "steer_injected", "Ctrl+Enter Steer",
                       "/api/queue/start", "继续", "recovery",
                       "/api/session/recover", "/api/session/reconcile",
                       "reconcile-modal"):
            self.assertIn(marker, PAGE)


class SessionTests(unittest.TestCase):
    def test_callback_events_include_active_run_id(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(), executor=FakeExecutor())
            try:
                session.active_run_id = "run-test"
                session.adapter.last_request_messages = [
                    {"role": "user", "content": "hello"}]
                context = type("Context", (), {
                    "summary": "summary",
                    "trigger": "test",
                    "message_count": 1,
                    "estimated_tokens": 2,
                    "status": "completed",
                    "reason": "",
                })()

                session._on_delta("assistant", "hi", "message-1")
                session._on_response(ModelResponse(text="answer"))
                session._on_compact("after", context)
                session._on_stop(context)

                events = session.hub.snapshot()
                for kind in ("token", "model_request", "model_response", "compaction"):
                    event = next(item for item in events if item["kind"] == kind)
                    self.assertEqual(event["run_id"], "run-test")
                stopped = next(item for item in events
                               if item["kind"] == "log"
                               and item["message"].startswith("run stopped:"))
                self.assertEqual(stopped["run_id"], "run-test")
            finally:
                session.close()

    def test_hub_log_handler_adds_run_id_only_when_active(self):
        hub = EventHub()
        active_run_id = ""
        handler = HubLogHandler(hub, run_id_getter=lambda: active_run_id)
        record = logging.LogRecord("web_chat", logging.INFO, "", 1,
                                   "test log", (), None)

        handler.emit(record)
        self.assertNotIn("run_id", hub.snapshot()[-1])

        active_run_id = "run-test"
        handler.emit(record)
        self.assertEqual(hub.snapshot()[-1]["run_id"], "run-test")

    def test_hub_log_handler_filters_session_context_before_run_id(self):
        hub = EventHub()
        run_id_calls = 0

        def run_id_getter():
            nonlocal run_id_calls
            run_id_calls += 1
            return "run-test"

        context_value = "other-session"
        handler = HubLogHandler(
            hub,
            run_id_getter=run_id_getter,
            session_id="session-test",
            session_context_getter=lambda: context_value,
        )
        record = logging.LogRecord("web_chat", logging.INFO, "", 1,
                                   "test log", (), None)

        handler.emit(record)
        self.assertEqual(hub.snapshot(), [])
        self.assertEqual(run_id_calls, 0)

        def raising_context():
            raise RuntimeError("context unavailable")

        handler.session_context_getter = raising_context
        handler.emit(record)
        self.assertEqual(hub.snapshot(), [])
        self.assertEqual(run_id_calls, 0)

        context_value = "session-test"
        handler.session_context_getter = lambda: context_value
        handler.emit(record)
        self.assertEqual(run_id_calls, 1)
        self.assertEqual(hub.snapshot()[-1]["run_id"], "run-test")
        handler.close()

    def test_log_callback_reenters_session_lock_without_deadlock(self):
        with _temp_dir() as tmp:
            session = ChatSession(
                Path(tmp), adapter=FakeModel(), executor=FakeExecutor(),
                use_journal=False, session_id="session-lock")
            try:
                handler = session._log_handler
                self.assertIsNotNone(handler)
                session.active_run_id = "run-lock"
                lock_held = threading.Event()
                completed = threading.Event()

                def emit_while_locked() -> None:
                    token = SESSION_LOG_CONTEXT.set(session.session_id)
                    try:
                        with session.lock:
                            lock_held.set()
                            handler.emit(logging.LogRecord(
                                "oi_core", logging.INFO, __file__, 1,
                                "locked log", (), None))
                    finally:
                        SESSION_LOG_CONTEXT.reset(token)
                        completed.set()

                thread = threading.Thread(
                    target=emit_while_locked, daemon=True)
                thread.start()
                self.assertTrue(lock_held.wait(0.5))
                self.assertTrue(
                    completed.wait(0.5),
                    "log callback blocked while ChatSession.lock was held")
                thread.join(0.5)
                self.assertFalse(thread.is_alive())
                logs = [event for event in session.hub.snapshot()
                        if event["kind"] == "log"]
                self.assertTrue(
                    any(event.get("message") == "oi_core: locked log"
                        and event.get("run_id") == "run-lock"
                        for event in logs),
                    logs)
            finally:
                session.close()

    def test_session_log_handlers_are_isolated_and_detached_on_close(self):
        with _temp_dir() as tmp:
            first = ChatSession(Path(tmp) / "first", adapter=FakeModel(),
                                executor=FakeExecutor(), session_id="session-first")
            second = ChatSession(Path(tmp) / "second", adapter=FakeModel(),
                                 executor=FakeExecutor(), session_id="session-second")
            logger = logging.getLogger("oi_core")

            def log_in_context(session_id: str, message: str) -> None:
                token = SESSION_LOG_CONTEXT.set(session_id)
                try:
                    logger.warning(message)
                finally:
                    SESSION_LOG_CONTEXT.reset(token)

            def messages(session: ChatSession) -> list[str]:
                return [event["message"] for event in session.hub.snapshot()
                        if event["kind"] == "log"]

            try:
                log_in_context(first.session_id, "first log")
                log_in_context(second.session_id, "second log")
                self.assertEqual(messages(first), ["oi_core: first log"])
                self.assertEqual(messages(second), ["oi_core: second log"])

                first.close()
                first.close()
                log_in_context(first.session_id, "after first close")
                log_in_context(second.session_id, "second after close")
                self.assertEqual(messages(first), ["oi_core: first log"])
                self.assertEqual(messages(second), [
                    "oi_core: second log", "oi_core: second after close"])
            finally:
                first.close()
                second.close()

    def test_start_run_propagates_session_log_context_to_thread(self):
        with _temp_dir() as tmp:
            session = ChatSession(
                Path(tmp) / "thread", adapter=FakeModel(),
                executor=FakeExecutor(), use_journal=False,
                session_id="session-thread")
            other = ChatSession(
                Path(tmp) / "other", adapter=FakeModel(),
                executor=FakeExecutor(), use_journal=False,
                session_id="session-other")
            observed_context: list[str] = []
            finished = threading.Event()
            logger = logging.getLogger("oi_core")

            def short_run(user_text, input_id, skills):
                observed_context.append(SESSION_LOG_CONTEXT.get())
                logger.warning("thread context log")
                finished.set()

            try:
                caller_token = SESSION_LOG_CONTEXT.set("caller-context")
                try:
                    session._run_once = short_run
                    self.assertTrue(session.start_run("hello"))
                finally:
                    SESSION_LOG_CONTEXT.reset(caller_token)
                self.assertTrue(finished.wait(2))
                thread = session.thread
                self.assertIsNotNone(thread)
                thread.join(2)
                self.assertFalse(thread.is_alive())
                self.assertEqual(observed_context, [session.session_id])
                session_logs = [
                    event["message"] for event in session.hub.snapshot()
                    if event["kind"] == "log"]
                other_logs = [
                    event["message"] for event in other.hub.snapshot()
                    if event["kind"] == "log"]
                self.assertEqual(session_logs, ["oi_core: thread context log"])
                self.assertEqual(other_logs, [])
            finally:
                thread = session.thread
                if thread is not None:
                    thread.join(2)
                with session.lock:
                    session.busy = False
                session.close()
                other.close()

    def test_reset_updates_session_log_handler_id(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(),
                                  executor=FakeExecutor(), session_id="before-reset")
            try:
                handler = session._log_handler
                self.assertIsNotNone(handler)
                old_session_id = session.session_id
                session.reset()
                self.assertNotEqual(session.session_id, old_session_id)
                self.assertEqual(handler.session_id, session.session_id)
            finally:
                session.close()

    def test_run_clears_active_run_id_after_completion(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(), executor=FakeExecutor())
            try:
                self.assertTrue(session.start_run("hello"))
                _wait_idle(session)
                self.assertEqual(session.active_run_id, "")
            finally:
                session.close()

    def test_reopened_session_restores_durable_status_and_recovery(self):
        expected = {
            "interrupted": "interrupted",
            "running": "stale_running",
            "waiting_approval": "waiting_approval",
            "needs_reconciliation": "needs_reconciliation",
        }
        for durable_status, recovery_kind in expected.items():
            with self.subTest(status=durable_status):
                with _temp_dir() as tmp:
                    workspace = Path(tmp)
                    session = ChatSession(
                        workspace, adapter=FakeModel(), executor=FakeExecutor())
                    try:
                        session_id = session.session_id
                    finally:
                        session.close()
                    store = SQLiteRuntimeStore(workspace / "journal" / "runtime.db")
                    try:
                        with store._transaction() as db:
                            db.execute(
                                "UPDATE sessions SET status=? WHERE id=?",
                                (durable_status, session_id))
                    finally:
                        store.close()
                    reopened = ChatSession(
                        workspace, adapter=FakeModel(), executor=FakeExecutor())
                    try:
                        snapshot = reopened.snapshot()
                        self.assertEqual(snapshot["status"], durable_status)
                        self.assertFalse(snapshot["busy"])
                        self.assertEqual(reopened.recovery_state()["kind"], recovery_kind)
                    finally:
                        reopened.close()

    def test_one_turn_appends_assistant_and_emits_events(self):
        with _temp_dir() as tmp:
            model = FakeModel()
            session = ChatSession(Path(tmp), adapter=model, executor=FakeExecutor())
            try:
                self.assertTrue(session.start_run("hello"))
                _wait_idle(session)

                self.assertEqual(model.calls, 1)
                roles = [message["role"] for message in session.messages]
                self.assertEqual(roles, ["system", "user", "assistant"])
                self.assertEqual(session.messages[-1]["content"], "你好，我是内核。")

                events = session.hub.snapshot()
                kinds = [event["kind"] for event in events]
                for expected in ("user_message", "run_started",
                                 "model_request_started", "model_response",
                                 "run_finished"):
                    self.assertIn(expected, kinds)
                positions = {kind: kinds.index(kind) for kind in (
                    "run_started", "model_request_started", "model_response",
                    "run_finished")}
                self.assertLess(positions["run_started"],
                                positions["model_request_started"])
                self.assertLess(positions["model_request_started"],
                                positions["model_response"])
                self.assertLess(positions["model_response"],
                                positions["run_finished"])
                started = next(event for event in events
                               if event["kind"] == "model_request_started")
                self.assertTrue(started["run_id"])
                self.assertEqual(started["attempt"], 1)
                self.assertIsInstance(started["count"], int)
                self.assertNotIn("messages", started)
                finished = [event for event in events
                            if event["kind"] == "run_finished"][-1]
                self.assertEqual(finished["status"], "completed")
                self.assertEqual(session.snapshot()["live"]["run_seconds"], 0.0)
            finally:
                session.close()

    def test_run_finished_event_failure_does_not_rewrite_completed_run(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(),
                                  executor=FakeExecutor())
            try:
                original_publish = session.hub.publish

                def fail_finished_event(kind, **payload):
                    if kind == "run_finished":
                        raise RuntimeError("event ledger unavailable")
                    return original_publish(kind, **payload)

                with patch.object(session.hub, "publish",
                                  side_effect=fail_finished_event):
                    self.assertTrue(session.start_run("hello"))
                    _wait_idle(session)
                self.assertEqual(session.status, "completed")
                self.assertEqual(session.last_run["status"], "completed")
                self.assertTrue(session.last_run["event_publish_failed"])
                self.assertEqual(session.messages[-1]["role"], "assistant")
            finally:
                session.close()

    def test_exception_run_still_converges_when_error_events_fail(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(),
                                  executor=FakeExecutor())
            try:
                class _FailingRuntime:
                    run_id = "run-error-events"
                    request_budget = None

                    def run(self):
                        raise RuntimeError("model runtime failed")

                original_publish = session.hub.publish

                def fail_error_events(kind, **payload):
                    if kind in {"log", "run_finished"}:
                        raise RuntimeError("event ledger unavailable")
                    return original_publish(kind, **payload)

                with patch.object(session, "_runtime",
                                  return_value=_FailingRuntime()), \
                        patch.object(session.hub, "publish",
                                     side_effect=fail_error_events):
                    session._run_once("hello")
                self.assertEqual(session.status, "exception")
                self.assertEqual(session.last_run["status"], "exception")
                self.assertTrue(session.last_run["error_event_publish_failed"])
                self.assertTrue(session.last_run["event_publish_failed"])
            finally:
                session.close()

    def test_snapshot_exposes_secret_free_advisor_and_engineer_profiles(self):
        with _temp_dir() as tmp:
            advisor = PromptProfile(
                prompt_id="advisor", prompt_version="v1",
                model_id="deepseek-advisor", task_types=("goal_advisor",),
                template_sha256="a" * 64)
            engineer = PromptProfile(
                prompt_id="engineer", prompt_version="v2",
                model_id="astra-engineer", task_types=("goal_engineer",),
                template_sha256="b" * 64)
            session = ChatSession(
                Path(tmp), adapter=FakeModel(), executor=FakeExecutor(),
                prompt_profile=advisor, engineer_prompt_profile=engineer)
            try:
                snapshot = session.snapshot()
                self.assertEqual(snapshot["advisor_model"], "deepseek-advisor")
                self.assertEqual(snapshot["engineer_model"], "astra-engineer")
                self.assertEqual(snapshot["advisor_profile"]["prompt_id"], "advisor")
                self.assertEqual(snapshot["engineer_profile"]["prompt_version"], "v2")
                serialized = json.dumps(snapshot, ensure_ascii=False)
                self.assertNotIn("deepseek-advisor-secret", serialized)
                self.assertNotIn("astra-engineer-secret", serialized)
            finally:
                session.close()

    def test_subagent_cancel_without_a_dispatch_returns_false(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(), executor=FakeExecutor())
            try:
                self.assertFalse(session.cancel_subagent("ghost"))
                self.assertEqual(session.snapshot()["subagents"], [])
            finally:
                session.close()

    def test_intent_arbitration_configuration_reaches_the_runtime(self):
        class Judge:
            def arbitrate(self, evidence):
                return None

        with _temp_dir() as tmp:
            judge = Judge()
            session = ChatSession(
                Path(tmp), adapter=FakeModel(), executor=FakeExecutor(),
                intent_arbitrator=judge, max_arbitrations=2)
            try:
                runtime = session._runtime([])
                self.assertIs(runtime._intent_arbitrator, judge)
                self.assertEqual(runtime._max_arbitrations, 2)
            finally:
                session.close()

    def test_target_runtime_keeps_explicit_context_window_without_catalog(self):
        with _temp_dir() as tmp:
            parent = FakeModel()
            target = FakeModel()
            session = ChatSession(
                Path(tmp), adapter=parent, executor=FakeExecutor(),
                context_window=1234, compact_budget=900)
            try:
                runtime = session._runtime([], adapter=target)
                self.assertEqual(runtime.context_window_tokens, 1234)
                self.assertEqual(runtime.compact_budget_tokens, 900)
            finally:
                session.close()

    def test_target_runtime_without_explicit_window_does_not_inherit_catalog(self):
        with _temp_dir() as tmp:
            parent = FakeModel()
            target = FakeModel()
            session = ChatSession(
                Path(tmp), adapter=parent, executor=FakeExecutor())
            try:
                runtime = session._runtime([], adapter=target)
                self.assertIsNone(runtime.context_window_tokens)
                self.assertIsNone(runtime.compact_budget_tokens)
            finally:
                session.close()

    def test_second_message_is_rejected_while_busy(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(), executor=FakeExecutor())
            try:
                session.busy = True
                self.assertFalse(session.start_run("again"))
            finally:
                session.close()


class HistoryPreviewTests(unittest.TestCase):
    def test_preview_starts_at_a_user_turn_and_trims_tool_text(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(), executor=FakeExecutor())
            try:
                session.messages = [
                    {"role": "system", "content": "s"},
                    {"role": "user", "content": "the prompt"},
                ]
                for index in range(60):
                    session.messages.append({
                        "role": "assistant", "content": "",
                        "tool_calls": [{"id": f"c{index}", "type": "function",
                                        "function": {"name": "bash",
                                                     "arguments": "{}"}}]})
                    session.messages.append({
                        "role": "tool", "tool_call_id": f"c{index}",
                        "content": "x" * 1000})
                session.messages.append({"role": "assistant", "content": "final"})

                preview = session.snapshot()["messages"]

                self.assertEqual(preview[0]["role"], "user")
                self.assertEqual(preview[0]["content"], "the prompt")
                tool = next(item for item in preview if item["role"] == "tool")
                self.assertLessEqual(len(tool["content"]),
                                     STATE_TOOL_PREVIEW_CHARS + 20)
                self.assertIn("预览已截断", tool["content"])
                self.assertEqual(session.snapshot()["message_count"],
                                 len(session.messages))
            finally:
                session.close()


class FullHistoryTests(unittest.TestCase):
    def test_history_snapshot_returns_complete_transcript_after_reopen(self):
        with _temp_dir() as tmp:
            workspace = Path(tmp)
            first_prompt = "FIRST_PROMPT_SENTINEL\n" + "p" * 1600
            reasoning = "REASONING_SENTINEL\n" + "r" * 5000
            tool_output = "TOOL_OUTPUT_SENTINEL\n" + "t" * 1400
            arguments = json.dumps({
                "command": "printf " + "a" * 900,
                "timeout": 30,
            })
            payload = [{"role": "user", "content": first_prompt}]
            for index in range(110):
                call_id = f"call-{index}-full-id-sentinel"
                payload.append({
                    "role": "assistant",
                    "content": "",
                    "reasoning_content": reasoning if index == 0 else f"think {index}",
                    "tool_calls": [{
                        "id": call_id, "type": "function",
                        "function": {"name": "bash", "arguments": arguments},
                    }],
                })
                payload.append({
                    "role": "tool", "tool_call_id": call_id,
                    "content": tool_output if index == 0 else f"output {index}",
                })
            payload.append({
                "role": "assistant",
                "content": "FINAL_ANSWER_SENTINEL",
            })

            first = ChatSession(
                workspace, adapter=FakeModel(), executor=FakeExecutor())
            try:
                first.store.append_messages(first.session_id, payload)
                session_id = first.session_id
            finally:
                first.close()

            reopened = ChatSession(
                workspace, adapter=FakeModel(), executor=FakeExecutor())
            try:
                history = reopened.history_snapshot()
                messages = history["messages"]

                self.assertEqual(history["session_id"], session_id)
                self.assertTrue(history["persistent"])
                self.assertEqual(history["source"], "journal")
                self.assertRegex(history["event_cursor"], r"^[0-9a-f]{32}:\d+$")
                self.assertEqual(history["message_count"], len(payload) + 1)
                self.assertEqual(len(messages), len(payload) + 1)
                self.assertEqual(messages, reopened.messages)
                self.assertEqual(messages[0], {
                    "role": "system", "content": SYSTEM_PROMPT})
                self.assertEqual(messages[1]["content"], first_prompt)
                assistant = messages[2]
                self.assertEqual(assistant["reasoning_content"], reasoning)
                call = assistant["tool_calls"][0]
                self.assertEqual(call["id"], "call-0-full-id-sentinel")
                self.assertEqual(call["function"]["arguments"], arguments)
                tool = messages[3]
                self.assertEqual(tool["content"], tool_output)
                self.assertNotIn("预览已截断", tool["content"])
                self.assertEqual(messages[-1]["content"],
                                 "FINAL_ANSWER_SENTINEL")

                preview = reopened.snapshot()["messages"]
                self.assertLess(len(preview), len(messages))
                self.assertNotIn(first_prompt,
                                 [item.get("content") for item in preview])
            finally:
                reopened.close()

    def test_custom_system_prompt_is_used_for_fresh_and_reopened_journal_session(self):
        with _temp_dir() as tmp:
            workspace = Path(tmp)
            session = ChatSession(
                workspace, adapter=FakeModel(), executor=FakeExecutor(),
                system_prompt="custom competition system prompt",
                session_id="custom-system-prompt")
            try:
                self.assertEqual(session.messages[0], {
                    "role": "system",
                    "content": "custom competition system prompt"})
                self.assertEqual(session.system_prompt,
                                 "custom competition system prompt")
            finally:
                session.close()
            reopened = ChatSession(
                workspace, adapter=FakeModel(), executor=FakeExecutor(),
                session_id="custom-system-prompt")
            try:
                self.assertEqual(reopened.messages[0]["content"],
                                 "custom competition system prompt")
            finally:
                reopened.close()

    def test_history_snapshot_reports_memory_only_when_journal_is_disabled(self):
        with _temp_dir() as tmp:
            session = ChatSession(
                Path(tmp), adapter=FakeModel(), executor=FakeExecutor(),
                use_journal=False)
            try:
                session.messages = [
                    {"role": "system", "content": "raw system"},
                    {"role": "user", "content": "raw prompt"},
                ]
                history = session.history_snapshot()
                self.assertFalse(history["persistent"])
                self.assertEqual(history["source"], "memory")
                self.assertEqual(history["messages"], session.messages)
                self.assertIs(history["messages"][0], session.messages[0])
                self.assertRegex(history["event_cursor"], r"^[0-9a-f]{32}:\d+$")
            finally:
                session.close()


class StateSnapshotTests(unittest.TestCase):
    def test_state_snapshot_serializes_session_switch_and_message_counts(self):
        with _temp_dir() as tmp:
            first = ChatSession(
                Path(tmp) / "first", adapter=FakeModel(), executor=FakeExecutor(),
                use_journal=False, session_id="session-first")
            second = ChatSession(
                Path(tmp) / "second", adapter=FakeModel(), executor=FakeExecutor(),
                use_journal=False, session_id="session-second")

            class SwitchingManager:
                def __init__(self):
                    self._lock = threading.RLock()
                    self._sessions = {
                        first.session_id: first,
                        second.session_id: second,
                    }
                    self._order = [first.session_id, second.session_id]
                    self.active_id = first.session_id

                @property
                def active(self):
                    with self._lock:
                        return self._sessions[self.active_id]

                def select(self, session_id):
                    with self._lock:
                        self.active_id = session_id
                        return self._sessions[session_id]

                def snapshot(self):
                    with self._lock:
                        return {
                            "active": self.active_id,
                            "sessions": [{
                                "id": session_id,
                                "name": session_id,
                                "workspace": str(self._sessions[session_id].workspace),
                                "status": self._sessions[session_id].status,
                                "busy": self._sessions[session_id].busy,
                                "messages": len(self._sessions[session_id].messages),
                            } for session_id in self._order],
                        }

            first.messages = [
                {"role": "system", "content": "s1"},
                {"role": "user", "content": "first prompt"},
            ]
            second.messages = [
                {"role": "system", "content": "s2"},
                {"role": "user", "content": "second prompt"},
                {"role": "assistant", "content": "second answer"},
            ]
            manager = SwitchingManager()
            entered = threading.Event()
            release = threading.Event()
            original_snapshot = first.snapshot

            def slow_snapshot(*args, **kwargs):
                entered.set()
                if not release.wait(3):
                    raise AssertionError("test did not release state snapshot")
                return original_snapshot(*args, **kwargs)

            first.snapshot = slow_snapshot
            server = serve(manager, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            result: dict[str, object] = {}
            errors: list[BaseException] = []

            def request_state():
                try:
                    raw = urllib.request.urlopen(
                        base + "/api/state", timeout=5).read()
                    result["payload"] = json.loads(raw)
                except BaseException as exc:
                    errors.append(exc)

            request_thread = threading.Thread(target=request_state, daemon=True)
            request_thread.start()
            try:
                self.assertTrue(entered.wait(2))
                switch_started = threading.Event()
                switch_done = threading.Event()

                def switch():
                    switch_started.set()
                    try:
                        manager.select(second.session_id)
                    finally:
                        switch_done.set()

                switch_thread = threading.Thread(target=switch, daemon=True)
                switch_thread.start()
                self.assertTrue(switch_started.wait(2))
                self.assertFalse(
                    switch_done.wait(0.15),
                    "session switch entered between snapshot fields")
                release.set()
                request_thread.join(3)
                switch_thread.join(3)
                self.assertFalse(request_thread.is_alive())
                self.assertFalse(switch_thread.is_alive())
                self.assertEqual(errors, [])

                payload = result["payload"]
                self.assertEqual(payload["session_id"], first.session_id)
                self.assertEqual(payload["sessions"]["active"], first.session_id)
                active_record = next(
                    item for item in payload["sessions"]["sessions"]
                    if item["id"] == first.session_id)
                self.assertEqual(active_record["messages"],
                                 payload["message_count"])
                self.assertEqual(active_record["messages"], 2)
            finally:
                release.set()
                server.shutdown()
                server.server_close()
                first.close()
                second.close()


class EventHubTests(unittest.TestCase):
    def test_event_hub_does_not_reuse_sequence_after_store_failure(self):
        class FlakyStore:
            def __init__(self):
                self.calls = 0

            def append_ui_event(self, _session_id, _event):
                self.calls += 1
                raise OSError("ledger unavailable")

        store = FlakyStore()
        hub = EventHub(store=store, session_id="session-1")
        hub.publish("goal_state", status="running")
        hub.publish("goal_checkpoint", checkpoint_ref="cp-1")

        self.assertEqual([item["seq"] for item in hub.snapshot()], [1, 2])
        self.assertEqual(store.calls, 1)

    def test_event_hub_recovers_commit_then_raise_and_keeps_persisting(self):
        class CommitThenRaiseStore:
            def __init__(self):
                self.events = []
                self.calls = 0

            def latest_ui_event_sequence(self, _session_id):
                return max((event["sequence"] for event in self.events), default=0)

            def ui_events_after(self, _session_id, *, after, limit):
                return {"events": [
                    event for event in self.events if event["sequence"] > after
                ][:limit]}

            def append_ui_event(self, _session_id, event):
                self.calls += 1
                stored = {**event, "sequence": len(self.events) + 1}
                self.events.append(stored)
                if self.calls == 1:
                    raise OSError("committed before reporting failure")
                return stored

        store = CommitThenRaiseStore()
        hub = EventHub(store=store, session_id="session-1")
        first = hub.publish("goal_state", status="running")
        second = hub.publish("goal_checkpoint", checkpoint_ref="cp-1")

        self.assertEqual(first["seq"], 1)
        self.assertEqual(second["seq"], 2)
        self.assertEqual([event["sequence"] for event in store.events], [1, 2])
        restarted = EventHub()
        restarted.bind_store(store, "session-1")
        self.assertEqual([item["seq"] for item in restarted.snapshot()], [1, 2])

    def test_event_hub_rehydrates_from_durable_ui_event_tail(self):
        with _temp_dir() as tmp:
            store = SQLiteRuntimeStore(Path(tmp) / "runtime.db")
            store.create_session("session-1", {"kind": "web-chat"})
            hub = EventHub(limit=3)
            hub.bind_store(store, "session-1")
            hub.publish("goal_state", status="running")
            hub.publish("goal_checkpoint", checkpoint_ref="cp-1")

            restarted = EventHub(limit=3)
            restarted.bind_store(store, "session-1")

            self.assertEqual(restarted.current_sequence(), 2)
            self.assertEqual([item["kind"] for item in restarted.snapshot()],
                             ["goal_state", "goal_checkpoint"])
            self.assertEqual(restarted.snapshot()[1]["checkpoint_ref"], "cp-1")
            store.close()

    def test_event_hub_wait_hydrates_events_from_another_store_connection(self):
        """A live hub observes a UI event committed by a separate connection."""
        with _temp_dir() as tmp:
            db_path = Path(tmp) / "runtime.db"
            writer_store = SQLiteRuntimeStore(db_path)
            writer_store.create_session("session-1", {"kind": "web-chat"})
            reader_store = SQLiteRuntimeStore(db_path)
            writer = EventHub(store=writer_store, session_id="session-1")
            reader = EventHub(store=reader_store, session_id="session-1")
            try:
                writer.publish("goal_state", status="running")
                first = reader.wait(0, timeout=0.5)
                self.assertEqual([item["seq"] for item in first], [1])
                self.assertEqual(reader.current_sequence(), 1)

                writer.publish("goal_checkpoint", checkpoint_ref="cp-2")
                second = reader.wait(1, timeout=0.5)
                self.assertEqual([item["seq"] for item in second], [2])
                self.assertEqual(reader.snapshot()[-1]["checkpoint_ref"], "cp-2")
            finally:
                reader_store.close()
                writer_store.close()

    def test_event_hub_wait_hydrates_event_from_another_process(self):
        """A live hub observes a durable event committed by another process."""
        with _temp_dir() as tmp:
            db_path = Path(tmp) / "runtime.db"
            store = SQLiteRuntimeStore(db_path)
            store.create_session("session-1", {"kind": "web-chat"})
            reader = EventHub(store=store, session_id="session-1")
            script = (
                "from oi_core.storage import SQLiteRuntimeStore\n"
                "import sys\n"
                "store = SQLiteRuntimeStore(sys.argv[1])\n"
                "store.append_ui_event('session-1', "
                "{'kind': 'cross_process_ui', 'marker': 'writer-process'})\n"
                "store.close()\n"
            )
            env = dict(os.environ)
            env["PYTHONPATH"] = os.pathsep.join(
                [str(Path(__file__).parents[2] / "src"),
                 env.get("PYTHONPATH", "")]
            ).rstrip(os.pathsep)
            writer = None
            try:
                writer = subprocess.Popen(
                    [sys.executable, "-c", script, str(db_path)],
                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True,
                )
                events = reader.wait(0, timeout=2.0)
                stdout, stderr = writer.communicate(timeout=5.0)
                self.assertEqual(writer.returncode, 0, stderr or stdout)
                self.assertEqual(
                    [(item["seq"], item["marker"]) for item in events],
                    [(1, "writer-process")],
                )
                self.assertEqual(reader.current_sequence(), 1)
            finally:
                if writer.poll() is None:
                    writer.kill()
                    writer.wait(timeout=5.0)
                store.close()

    def test_event_hub_external_poll_paginates_beyond_two_thousand_events(self):
        """External polling drains durable events in ordered pages."""
        with _temp_dir() as tmp:
            db_path = Path(tmp) / "runtime.db"
            writer_store = SQLiteRuntimeStore(db_path)
            writer_store.create_session("session-1", {"kind": "web-chat"})
            reader_store = SQLiteRuntimeStore(db_path)
            writer = EventHub(store=writer_store, session_id="session-1")
            reader = EventHub(store=reader_store, session_id="session-1")
            try:
                for index in range(2505):
                    writer.publish("bulk_ui", index=index)

                first = reader.wait(0, timeout=1.0)
                second = reader.wait(2000, timeout=1.0)
                events = first + second

                self.assertEqual(len(first), 2000)
                self.assertEqual(len(second), 505)
                self.assertEqual([item["seq"] for item in events],
                                 list(range(1, 2506)))
                self.assertEqual(
                    [item["index"] for item in events], list(range(2505)))
            finally:
                reader_store.close()
                writer_store.close()

    def test_event_hub_publish_hydrates_external_tail_before_local_append(self):
        with _temp_dir() as tmp:
            db_path = Path(tmp) / "runtime.db"
            writer_store = SQLiteRuntimeStore(db_path)
            writer_store.create_session("session-1", {"kind": "web-chat"})
            reader_store = SQLiteRuntimeStore(db_path)
            writer = EventHub(store=writer_store, session_id="session-1")
            reader = EventHub(store=reader_store, session_id="session-1")
            try:
                writer.publish("external_ui", index=0)
                local = reader.publish("local_ui", index=1)
                delivered = reader.wait(0, timeout=0)
                snapshot = reader.snapshot()

                self.assertEqual(local["seq"], 2)
                self.assertEqual([item["seq"] for item in delivered], [1, 2])
                self.assertEqual([item["seq"] for item in snapshot], [1, 2])
                self.assertEqual([item["kind"] for item in snapshot],
                                 ["external_ui", "local_ui"])
                self.assertEqual([item["index"] for item in snapshot], [0, 1])
            finally:
                reader_store.close()
                writer_store.close()

    def test_event_hub_publish_hydrates_racing_external_gap(self):
        class RacingStore:
            def __init__(self):
                self.events = []

            def latest_ui_event_sequence(self, _session_id):
                return max((event["sequence"] for event in self.events), default=0)

            def ui_events_after(self, _session_id, *, after, limit):
                events = [event for event in self.events
                          if event["sequence"] > after]
                return {"events": events[:limit]}

            def append_ui_event(self, _session_id, event):
                self.events.append({"sequence": 1, "kind": "external_ui"})
                stored = {**event, "sequence": 2}
                self.events.append(stored)
                return stored

        hub = EventHub(store=RacingStore(), session_id="session-1")

        returned = hub.publish("local_ui", index=1)
        snapshot = hub.snapshot()
        waited = hub.wait(0, timeout=0)
        sequences = [item["seq"] for item in snapshot]

        self.assertEqual(sequences, [1, 2])
        self.assertEqual([item["seq"] for item in waited], [1, 2])
        self.assertEqual(len(sequences), len(set(sequences)))
        self.assertEqual(sequences, sorted(sequences))
        self.assertEqual(returned["seq"], 2)

    def test_event_hub_bind_store_uses_hydrated_tail_after_interleaved_commit(self):
        with _temp_dir() as tmp:
            db_path = Path(tmp) / "runtime.db"
            writer_store = SQLiteRuntimeStore(db_path)
            writer_store.create_session("session-1", {"kind": "web-chat"})
            reader_store = SQLiteRuntimeStore(db_path)

            class InterleavedStore:
                def latest_ui_event_sequence(self, session_id):
                    return reader_store.latest_ui_event_sequence(session_id)

                def ui_events_after(self, session_id, *, after, limit):
                    writer_store.append_ui_event(
                        session_id, {"kind": "interleaved_ui"})
                    return reader_store.ui_events_after(
                        session_id, after=after, limit=limit)

            try:
                hub = EventHub()
                hub.bind_store(InterleavedStore(), "session-1")

                self.assertEqual([item["seq"] for item in hub.snapshot()], [1])
                self.assertEqual(hub.current_sequence(), 1)
                self.assertEqual(hub.wait(1, timeout=0), [])
            finally:
                reader_store.close()
                writer_store.close()

    def test_sse_receives_event_committed_by_another_process_connection(self):
        """SSE wakes from durable UI events written through another connection."""
        with _temp_dir() as tmp:
            session = ChatSession(
                Path(tmp), adapter=FakeModel(), executor=FakeExecutor())
            writer_store = SQLiteRuntimeStore(session.journal_dir / "runtime.db")
            writer_hub = EventHub(store=writer_store, session_id=session.session_id)
            server = serve(session, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            response = None
            try:
                response = urllib.request.urlopen(
                    f"http://127.0.0.1:{server.server_address[1]}/api/events?cursor="
                    + urllib.parse.quote(session.hub.event_id(0)), timeout=3)
                writer_hub.publish("goal_checkpoint", checkpoint_ref="cross-process")
                event_id = data = None
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    line = response.readline().decode("utf-8").rstrip("\r\n")
                    if line.startswith("id: "):
                        event_id = line[4:]
                    elif line.startswith("data: "):
                        data = json.loads(line[6:])
                    elif not line and data is not None:
                        break
                self.assertIsNotNone(data)
                self.assertEqual(data["kind"], "goal_checkpoint")
                self.assertEqual(data["checkpoint_ref"], "cross-process")
                self.assertEqual(event_id, session.hub.event_id(data["seq"]))
            finally:
                if response is not None:
                    response.close()
                server.shutdown()
                server.server_close()
                writer_store.close()
                session.close()

    def test_engineer_approval_card_is_recovered_without_resuming_old_worker(self):
        with _temp_dir() as tmp:
            workspace = Path(tmp)
            first = ChatSession(
                workspace, adapter=FakeModel(), executor=FakeExecutor(),
                session_id="engineer-approval-recovery")
            try:
                first.store.append_ui_event(first.session_id, {
                    "kind": "engineer_approval_pending",
                    "engineer": True,
                    "child_id": "child-1",
                    "run_id": "old-run",
                    "call_id": "old-call",
                    "tool_name": "write_file",
                    "arguments_sha256": "a" * 64,
                    "status": "pending",
                })
            finally:
                first.close()

            reopened = ChatSession(
                workspace, adapter=FakeModel(), executor=FakeExecutor(),
                session_id="engineer-approval-recovery")
            try:
                pending = reopened.pending_approvals
                self.assertEqual(len(pending), 1)
                self.assertTrue(pending[0]["engineer"])
                self.assertTrue(pending[0]["recovery_required"])
                self.assertEqual(
                    reopened.approve("old-run", "old-call")["error_code"],
                    "engineer_approval_recovery_required")
                self.assertEqual(
                    reopened.reject("old-run", "old-call")["error_code"],
                    "engineer_approval_recovery_required")
                reopened.store.append_ui_event(reopened.session_id, {
                    "kind": "engineer_approval_resolved",
                    "engineer": True,
                    "child_id": "child-1",
                    "run_id": "old-run",
                    "call_id": "old-call",
                    "tool_name": "write_file",
                    "arguments_sha256": "a" * 64,
                    "status": "rejected",
                    "approved": False,
                })
                self.assertEqual(
                    [item for item in reopened._pending_approval_records()
                     if item.get("engineer")], [])
            finally:
                reopened.close()

    def test_live_engineer_approval_replaces_recovered_duplicate_card(self):
        with _temp_dir() as tmp:
            session = ChatSession(
                Path(tmp), adapter=FakeModel(), executor=FakeExecutor(),
                session_id="engineer-approval-dedup")
            try:
                session.store.append_ui_event(session.session_id, {
                    "kind": "engineer_approval_pending",
                    "engineer": True,
                    "child_id": "child-1",
                    "run_id": "same-run",
                    "call_id": "same-call",
                    "tool_name": "write_file",
                    "arguments_sha256": "b" * 64,
                    "status": "pending",
                })
                session.subagent_bridge.pending_engineer_approvals = lambda: [{
                    "engineer": True,
                    "child_id": "child-1",
                    "run_id": "same-run",
                    "call_id": "same-call",
                    "tool_name": "write_file",
                    "arguments_sha256": "b" * 64,
                }]
                cards = [item for item in session._pending_approval_records()
                         if item.get("engineer")]
                self.assertEqual(len(cards), 1)
                self.assertFalse(cards[0].get("recovery_required", False))
            finally:
                session.close()

    def test_sse_receives_three_ui_events_from_real_subprocess(self):
        with _temp_dir() as tmp:
            workspace = Path(tmp)
            session = ChatSession(
                workspace, adapter=FakeModel(), executor=FakeExecutor(),
                session_id="cross-process-sse")
            server = serve(session, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            response = None
            child = None
            reader = None
            read_result = {"blocks": [], "error": None}
            try:
                response = urllib.request.urlopen(
                    f"http://127.0.0.1:{server.server_address[1]}/api/events?cursor="
                    + urllib.parse.quote(session.hub.event_id(0)), timeout=3)

                child_source = """
from pathlib import Path
import sys

from oi_core.storage import SQLiteRuntimeStore
from harness.tools.web_chat.server import EventHub

store = SQLiteRuntimeStore(Path(sys.argv[1]))
try:
    hub = EventHub(store=store, session_id=sys.argv[2])
    for index in range(3):
        hub.publish("subprocess_ui", index=index)
finally:
    store.close()
"""
                repo_root = Path(__file__).resolve().parents[3]
                child_env = os.environ.copy()
                source_path = str(repo_root / "harness" / "src")
                inherited_path = child_env.get("PYTHONPATH", "")
                child_env["PYTHONPATH"] = os.pathsep.join(
                    path for path in (source_path, inherited_path) if path)
                child = subprocess.Popen(
                    [sys.executable, "-c", child_source,
                     str(session.journal_dir / "runtime.db"), session.session_id],
                    cwd=repo_root, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, encoding="utf-8", env=child_env)

                def read_blocks() -> None:
                    event_id = None
                    data = None
                    deadline = time.monotonic() + 6.0
                    try:
                        while len(read_result["blocks"]) < 3:
                            if time.monotonic() >= deadline:
                                raise AssertionError(
                                    "SSE did not deliver three complete data blocks")
                            line = response.readline()
                            if not line:
                                raise AssertionError(
                                    "SSE stream closed before three data blocks")
                            text = line.decode("utf-8").rstrip("\r\n")
                            if text.startswith("id: "):
                                event_id = text[4:]
                            elif text.startswith("data: "):
                                data = json.loads(text[6:])
                            elif not text:
                                if event_id is None or data is None:
                                    continue
                                read_result["blocks"].append((event_id, data))
                                event_id = None
                                data = None
                    except BaseException as exc:
                        read_result["error"] = exc

                reader = threading.Thread(target=read_blocks, daemon=True)
                reader.start()
                try:
                    stdout, stderr = child.communicate(timeout=5)
                except subprocess.TimeoutExpired as exc:
                    child.kill()
                    stdout, stderr = child.communicate(timeout=2)
                    raise AssertionError(
                        f"event writer subprocess timed out; stdout={stdout!r}; "
                        f"stderr={stderr!r}") from exc
                self.assertEqual(
                    child.returncode, 0,
                    f"event writer subprocess failed; stdout={stdout!r}; "
                    f"stderr={stderr!r}")

                reader.join(7)
                self.assertFalse(reader.is_alive(),
                                 "SSE reader exceeded its bounded wait")
                if read_result["error"] is not None:
                    raise read_result["error"]
                blocks = read_result["blocks"]
                self.assertEqual(len(blocks), 3)
                sequences = [int(data["seq"]) for _, data in blocks]
                self.assertEqual(sequences, [1, 2, 3])
                self.assertEqual(len(set(sequences)), 3)
                self.assertEqual(sequences, sorted(sequences))
                for index, (event_id, data) in enumerate(blocks):
                    sequence = index + 1
                    self.assertEqual(event_id, session.hub.event_id(sequence))
                    self.assertEqual(data["seq"], sequence)
                    self.assertEqual(data["kind"], "subprocess_ui")
                    self.assertEqual(data["index"], index)
            finally:
                if child is not None and child.poll() is None:
                    child.kill()
                    try:
                        child.communicate(timeout=2)
                    except subprocess.TimeoutExpired:
                        pass
                if response is not None:
                    response.close()
                if reader is not None:
                    reader.join(1)
                server.shutdown()
                server.server_close()
                session.close()

    def test_chat_session_rebinds_hub_from_ui_events_after_restart(self):
        with _temp_dir() as tmp:
            workspace = Path(tmp)
            first = ChatSession(
                workspace, adapter=FakeModel(), executor=FakeExecutor(),
                session_id="session-1")
            first.hub.publish("goal_checkpoint", checkpoint_ref="cp-restart")
            first.close()

            reopened = ChatSession(
                workspace, adapter=FakeModel(), executor=FakeExecutor(),
                session_id="session-1")
            try:
                checkpoints = [item for item in reopened.hub.snapshot()
                               if item.get("kind") == "goal_checkpoint"]
                self.assertEqual(len(checkpoints), 1)
                self.assertEqual(checkpoints[0]["checkpoint_ref"], "cp-restart")
            finally:
                reopened.close()

    def test_bounded_hub_reports_only_real_replay_gaps(self):
        hub = EventHub(limit=2)
        hub.publish("token", stream="content", text="one")
        hub.publish("token", stream="content", text="two")
        hub.publish("token", stream="content", text="three")

        gap = hub.gap_info(0)
        self.assertEqual(gap["requested_cursor"], 0)
        self.assertEqual(gap["oldest_sequence"], 2)
        self.assertEqual(gap["current_sequence"], 3)
        self.assertIsNone(hub.gap_info(1))
        self.assertIsNone(hub.gap_info(2))
        self.assertIsNone(hub.gap_info(hub.resolve_cursor(hub.cursor())))
        self.assertIsNone(EventHub(limit=2).gap_info(0))

        restarted = EventHub(limit=2)
        restarted.publish("token", stream="content", text="after restart")
        self.assertIsNone(restarted.gap_info(restarted.resolve_cursor(
            hub.cursor())))

    def test_sse_emits_event_gap_then_oldest_retained_event(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(), executor=FakeExecutor(),
                                  use_journal=False)
            session.hub = EventHub(limit=2)
            session.hub.publish("token", stream="content", text="one")
            oldest = session.hub.publish("token", stream="content", text="two")
            session.hub.publish("token", stream="content", text="three")
            server = serve(session, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            response = None
            try:
                response = urllib.request.urlopen(
                    f"http://127.0.0.1:{server.server_address[1]}/api/events?cursor="
                    + urllib.parse.quote(session.hub.event_id(0)), timeout=5)
                def read_event():
                    event_id = data = None
                    while True:
                        line = response.readline().decode("utf-8").rstrip("\r\n")
                        if line.startswith("id: "): event_id = line[4:]
                        elif line.startswith("data: "): data = json.loads(line[6:])
                        elif not line: return event_id, data
                event_id, gap = read_event()
                self.assertRegex(event_id, r"^[0-9a-f]{32}:\d+$")
                self.assertEqual(gap["kind"], "event_gap")
                self.assertTrue(gap["event_gap"])
                self.assertEqual(gap["requested_cursor"], 0)
                self.assertEqual(gap["oldest_sequence"], 2)
                self.assertEqual(gap["current_sequence"], 3)
                self.assertEqual(gap["recovery"], "history_reload")
                event_id, data = read_event()
                self.assertEqual(event_id, session.hub.event_id(oldest["seq"]))
                self.assertEqual(data["seq"], oldest["seq"])
            finally:
                if response: response.close()
                server.shutdown(); server.server_close(); session.close()
    def test_generation_cursor_recovers_from_restart_and_numeric_wrap(self):
        first = EventHub()
        first.publish("token", stream="content", text="a")
        first.publish("token", stream="content", text="b")
        saved = first.cursor()

        self.assertEqual(first.resolve_cursor(saved), 2)
        self.assertEqual(first.resolve_cursor("2"), 2)
        self.assertEqual(first.resolve_cursor("9"), 0)
        self.assertEqual(
            first.resolve_cursor("latest", allow_latest=True), 2)
        self.assertEqual(first.event_id(2), f"{first.generation}:2")

        restarted = EventHub()
        restarted.publish("token", stream="content", text="after restart")
        self.assertNotEqual(first.generation, restarted.generation)
        self.assertEqual(restarted.resolve_cursor(saved), 0)
        self.assertEqual(restarted.resolve_cursor(restarted.cursor()), 1)

    def test_sse_replays_snapshot_window_and_restart_cursor(self):
        with _temp_dir() as tmp:
            session = ChatSession(
                Path(tmp), adapter=FakeModel(), executor=FakeExecutor(),
                use_journal=False)
            session.hub.publish("token", stream="content", text="one")
            snapshot_cursor = session.snapshot()["event_cursor"]
            second_event = session.hub.publish(
                "token", stream="content", text="two")
            server = serve(session, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"

            def read_event(response):
                event_id = None
                data = None
                while True:
                    line = response.readline()
                    if not line:
                        raise AssertionError("SSE stream closed before an event")
                    text = line.decode("utf-8").rstrip("\r\n")
                    if text.startswith("id: "):
                        event_id = text[4:]
                    elif text.startswith("data: "):
                        data = json.loads(text[6:])
                    elif text == "":
                        return event_id, data

            try:
                with self.assertRaises(urllib.error.HTTPError) as mismatch:
                    urllib.request.urlopen(
                        base + "/api/history?session_id=stale-session",
                        timeout=5).read()
                self.assertEqual(mismatch.exception.code, 409)
                try:
                    mismatch_body = json.loads(mismatch.exception.read())
                finally:
                    mismatch.exception.close()
                self.assertEqual(mismatch_body["code"], "session_mismatch")
                self.assertEqual(mismatch_body["session_id"], session.session_id)

                url = (base + "/api/events?cursor="
                       + urllib.parse.quote(snapshot_cursor))
                response = urllib.request.urlopen(url, timeout=5)
                try:
                    event_id, data = read_event(response)
                finally:
                    response.close()
                self.assertEqual(event_id, session.hub.event_id(2))
                self.assertEqual(data["seq"], second_event["seq"])
                self.assertEqual(data["text"], "two")
                session.hub.publish("log", level="info", message="wake-one")

                stale_restart_cursor = "00000000000000000000000000000000:999"
                request = urllib.request.Request(
                    base + "/api/events",
                    headers={"Last-Event-ID": stale_restart_cursor})
                response = urllib.request.urlopen(request, timeout=5)
                try:
                    event_id, data = read_event(response)
                finally:
                    response.close()
                self.assertEqual(event_id, session.hub.event_id(1))
                self.assertEqual(data["seq"], 1)
                self.assertEqual(data["text"], "one")
                session.hub.publish("log", level="info", message="wake-two")
            finally:
                server.shutdown()
                server.server_close()
                session.close()


class ToolSchemaTests(unittest.TestCase):
    def test_default_system_prompt_describes_host_shell(self):
        self.assertIn("Git Bash", build_system_prompt(windows=True))
        linux = build_system_prompt(windows=False)
        self.assertIn("host system bash", linux)
        self.assertNotIn("Git Bash", linux)
        self.assertIn("[exit N]", linux)

    def test_bash_timeout_is_declared_as_integer(self):
        from oi_core.tools import TOOL_SPECS
        from harness.tools.web_chat.model import tool_schemas

        schema = {item["function"]["name"]: item for item in tool_schemas(TOOL_SPECS)}
        properties = schema["bash"]["function"]["parameters"]["properties"]

        # The kernel also accepts fractional seconds, so each branch describes its own range.
        variants = properties["timeout"]["anyOf"]
        self.assertCountEqual([item["type"] for item in variants], ["integer", "number"])
        for item in variants:
            self.assertIn("from 1 to 600", item["description"])
        self.assertEqual(properties["command"]["type"], "string")

    def test_bash_command_description_does_not_teach_polling_or_masking(self):
        from harness.tools.web_chat.model import tool_schemas
        from harness.tools.web_chat.server import WEB_TOOL_SPECS

        schema = {item["function"]["name"]: item
                  for item in tool_schemas(WEB_TOOL_SPECS)}
        description = schema["bash"]["function"]["parameters"][
            "properties"]["command"]["description"]

        self.assertIn("Preserve real exit codes", description)
        self.assertNotIn("log polling", description)
        self.assertNotIn("|| true", description)
        self.assertNotIn("timeout 240-600", description)

    def test_job_tool_schema_describes_actions_and_integer_wait_args(self):
        from harness.tools.web_chat.model import tool_schemas
        from harness.tools.web_chat.server import WEB_TOOL_SPECS

        schema = {item["function"]["name"]: item
                  for item in tool_schemas(WEB_TOOL_SPECS)}
        function = schema["job"]["function"]
        properties = function["parameters"]["properties"]

        self.assertIn("background job", function["description"])
        self.assertIn("wait_seconds", function["description"])
        self.assertEqual(properties["wait_seconds"]["type"], "integer")
        self.assertEqual(properties["tail_lines"]["type"], "integer")
        self.assertIn("max 600", properties["wait_seconds"]["description"])


class BashToolTests(unittest.TestCase):
    def _run(self, command: str):
        with _temp_dir() as tmp:
            executor = WebToolExecutor(Path(tmp))
            return executor.execute(ToolCall("c1", "bash", {"command": command}))

    def test_runs_posix_syntax_instead_of_cmd(self):
        if os.name == "nt" and _bash_executable() is None:
            self.skipTest("no bash installed, cannot verify POSIX semantics")
        result = self._run('for i in 1 2; do echo "$i"; done')
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.output.strip(), "1\n2")

    def test_single_quotes_are_shell_quotes(self):
        if os.name == "nt" and _bash_executable() is None:
            self.skipTest("no bash installed, cannot verify POSIX semantics")
        result = self._run("echo 'hello world'")
        self.assertEqual(result.output.strip(), "hello world")

    def test_nonzero_exit_appends_exit_marker_after_output(self):
        if os.name == "nt" and _bash_executable() is None:
            self.skipTest("no bash installed, cannot verify POSIX semantics")
        result = self._run("echo visible; echo problem >&2; exit 3")
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.exit_code, 3)
        self.assertIn("visible", result.output)
        self.assertIn("problem", result.output)
        self.assertTrue(result.output.endswith("[exit 3]"))
        # The marker must be part of the model-visible content too.
        self.assertIn("[exit 3]", result.model_content)

    def test_command_text_is_not_visible_in_shell_cmdline(self):
        if os.name == "nt" or shutil.which("bash") is None:
            self.skipTest("POSIX bash is required for cmdline inspection")
        result = self._run(
            "pkill -f oi_selfkill_probe_9f3a_never_matches || true; echo alive")
        self.assertEqual(result.status, "completed")
        self.assertIn("alive", result.output)

    @unittest.skipIf(os.name == "nt", "POSIX bash argv only")
    def test_bash_uses_non_login_shell_to_preserve_path(self):
        with _temp_dir() as tmp, patch(
                "harness.tools.web_chat.tools._run_process_argv",
                return_value=(b"ok", b"", 0, False, False)) as run:
            executor = WebToolExecutor(Path(tmp))
            result = executor.execute(ToolCall("c1", "bash", {"command": "echo ok"}))
        self.assertEqual(result.status, "completed")
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], _bash_executable())
        self.assertNotIn("-l", argv)

    def test_bash_preserves_custom_path_marker(self):
        if os.name == "nt" and _bash_executable() is None:
            self.skipTest("no bash installed, cannot verify PATH semantics")
        marker = "oi_path_probe_7c1f"
        with _temp_dir() as tmp:
            bin_dir = Path(tmp) / marker
            bin_dir.mkdir()
            env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
            with patch.dict(os.environ, env, clear=False):
                executor = WebToolExecutor(Path(tmp))
                result = executor.execute(ToolCall(
                    "c1", "bash", {"command":
                        'case "$PATH" in *oi_path_probe_7c1f*) '
                        'echo PATH_HAS_MARKER;; *) echo PATH_MISSING;; esac'}))
        self.assertEqual(result.status, "completed", result.error)
        self.assertIn("PATH_HAS_MARKER", result.output)

    def test_timeout_appends_timeout_marker_after_partial_output(self):
        if os.name == "nt" and _bash_executable() is None:
            self.skipTest("no bash installed, cannot verify POSIX semantics")
        with _temp_dir() as tmp:
            executor = WebToolExecutor(Path(tmp))
            result = executor.execute(ToolCall(
                "c1", "bash", {"command": "echo partial; sleep 5", "timeout": 1}))
        self.assertEqual(result.status, "failed")
        self.assertIn("partial", result.output)
        self.assertTrue(result.output.endswith("[TIMEOUT 1s]"))
        self.assertIn("[TIMEOUT 1s]", result.model_content)

    def test_default_timeout_is_300_seconds(self):
        with _temp_dir() as tmp, patch(
                "harness.tools.web_chat.tools._run_process",
                return_value=(b"ok", b"", 0, False, False)) as run:
            executor = WebToolExecutor(Path(tmp))
            result = executor.execute(ToolCall("c1", "bash", {"command": "echo ok"}))
        self.assertEqual(result.status, "completed")
        self.assertEqual(run.call_args.args[2], 300)

    def test_min_timeout_floor_overrides_short_model_timeout(self):
        with _temp_dir() as tmp, patch.dict(
                os.environ, {"OI_BASH_MIN_TIMEOUT": "240"}), patch(
                "harness.tools.web_chat.tools._run_process",
                return_value=(b"ok", b"", 0, False, False)) as run:
            executor = WebToolExecutor(Path(tmp))
            result = executor.execute(ToolCall(
                "c1", "bash", {"command": "echo ok", "timeout": 30}))
        self.assertEqual(result.status, "completed")
        self.assertEqual(run.call_args.args[2], 240)

    def test_budget_note_shows_clock_and_remaining_seconds(self):
        with _temp_dir() as tmp, patch.dict(
                os.environ, {"OI_RUN_DEADLINE_EPOCH": str(time.time() + 900)}), patch(
                "harness.tools.web_chat.tools._run_process",
                return_value=(b"ok", b"", 0, False, False)):
            executor = WebToolExecutor(Path(tmp))
            result = executor.execute(ToolCall("c1", "bash", {"command": "echo ok"}))
        self.assertEqual(result.status, "completed")
        self.assertTrue(result.output.startswith("[clock "))
        self.assertRegex(result.model_content, r"\[clock \d\d:\d\d:\d\d, \d+s left\]")
        self.assertNotIn("[phase:", result.output)

    def test_budget_note_does_not_embed_domain_phase_schedule(self):
        env = {"OI_RUN_DEADLINE_EPOCH": str(time.time() + 120),
               "OI_RUN_BUDGET_SECONDS": "1800"}
        with _temp_dir() as tmp, patch.dict(os.environ, env), patch(
                "harness.tools.web_chat.tools._run_process",
                return_value=(b"ok", b"", 0, False, False)):
            executor = WebToolExecutor(Path(tmp))
            result = executor.execute(ToolCall("c1", "bash", {"command": "echo ok"}))
        self.assertEqual(result.status, "completed")
        self.assertIn("[clock ", result.output)
        self.assertNotIn("[phase:", result.output)

    def test_output_clip_preserves_head_and_tail(self):
        text = "HEAD-" + ("x" * 500) + "-TAIL"
        clipped = _clip(text, limit=120, tail=40)
        self.assertIn("HEAD-", clipped)
        self.assertIn("-TAIL", clipped)
        self.assertIn("truncated", clipped)
        self.assertNotIn("x" * 200, clipped)

    def test_bash_child_environment_excludes_model_and_platform_secrets(self):
        if os.name == "nt" and _bash_executable() is None:
            self.skipTest("no bash installed, cannot verify POSIX semantics")
        injected = {
            "LLM_API_KEY": "unit-test-model-key",
            "CTFY_TOKEN": "unit-test-platform-token",
            "BENCHMARK_TOKEN": "unit-test-benchmark-token",
            "SAFE_VISIBLE_VAR": "visible",
        }
        with patch.dict(os.environ, injected, clear=False), \
                _temp_dir() as tmp:
            executor = WebToolExecutor(Path(tmp))
            result = executor.execute(ToolCall("c1", "bash", {
                "command": 'printf "%s|%s|%s|%s" "${LLM_API_KEY-}" '
                           '"${CTFY_TOKEN-}" "${BENCHMARK_TOKEN-}" '
                           '"${SAFE_VISIBLE_VAR-}"',
            }))
        self.assertEqual(result.status, "completed", result.error)
        self.assertEqual(result.output.strip(), "|||visible")

    def test_gbk_output_is_decoded(self):
        self.assertEqual(_decode("中文".encode("gbk")), "中文")

    def test_timeout_kills_child_processes(self):
        if os.name == "nt" and _bash_executable() is None:
            self.skipTest("no bash installed, cannot verify POSIX semantics")
        with _temp_dir() as tmp:
            executor = WebToolExecutor(Path(tmp))
            existing_sleep_pids = _tasklist_pids("sleep.exe") if os.name == "nt" else set()
            result = executor.execute(ToolCall("c1", "bash", {
                "command": "(sleep 1.2; echo leaked > leaked.txt) & sleep 10",
                "timeout": 1}))
            self.assertEqual(result.status, "failed")
            self.assertIn("timeout", result.error)
            if os.name == "nt":
                remaining_sleep_pids = _tasklist_pids("sleep.exe") - existing_sleep_pids
                self.assertFalse(
                    remaining_sleep_pids,
                    "execute returned while new sleep.exe processes were alive; "
                    f"tasklist PIDs: {sorted(remaining_sleep_pids)}",
                )
            time.sleep(1.4)
            self.assertFalse((Path(tmp) / "leaked.txt").exists())

    @unittest.skipUnless(os.name == "nt", "Windows process jobs only")
    def test_bash_fails_closed_when_windows_job_attach_fails(self):
        with _temp_dir() as tmp:
            executor = WebToolExecutor(Path(tmp))
            with patch("harness.tools.web_chat.tools.WindowsProcessJob.attach", return_value=None):
                result = executor.execute(ToolCall("c1", "bash", {
                    "command": "echo started > started.txt",
                    "timeout": 1,
                }))

            self.assertEqual(result.status, "failed")
            self.assertIn("unable to attach Windows process cleanup job", result.error)
            self.assertFalse((Path(tmp) / "started.txt").exists())

    @unittest.skipUnless(os.name == "nt", "Windows process jobs only")
    def test_bash_closes_windows_job_after_normal_shell_exit(self):
        with _temp_dir() as tmp:
            existing_sleep_pids = _tasklist_pids("sleep.exe")
            executor = WebToolExecutor(Path(tmp))
            result = executor.execute(ToolCall("c1", "bash", {
                "command": "(sleep 10) & sleep 0.2; echo complete",
                "timeout": 3,
            }))
            remaining_sleep_pids = _tasklist_pids("sleep.exe") - existing_sleep_pids

            self.assertEqual(result.status, "completed", result.error)
            self.assertEqual(result.output.strip(), "complete")
            self.assertFalse(
                remaining_sleep_pids,
                "normal shell exit left sleep.exe processes alive; "
                f"tasklist PIDs: {sorted(remaining_sleep_pids)}",
            )

    @unittest.skipUnless(os.name == "nt", "Windows process jobs only")
    def test_bash_exception_closes_windows_job(self):
        with _temp_dir() as tmp:
            started_path = Path(tmp) / "started.txt"
            existing_sleep_pids = _tasklist_pids("sleep.exe")
            executor = WebToolExecutor(Path(tmp))

            class RaiseAfterChildStarts:
                def is_set(self):
                    if started_path.exists():
                        raise RuntimeError("cancel check failed")
                    return False

            result = executor.execute_with_cancel(ToolCall("c1", "bash", {
                "command": "sleep 10 & echo started > started.txt; wait",
                "timeout": 3,
            }), RaiseAfterChildStarts())
            remaining_sleep_pids = _tasklist_pids("sleep.exe") - existing_sleep_pids

            self.assertEqual(result.status, "failed")
            self.assertIn("cancel check failed", result.error)
            self.assertTrue(started_path.exists())
            self.assertFalse(
                remaining_sleep_pids,
                "exception path left sleep.exe processes alive; "
                f"tasklist PIDs: {sorted(remaining_sleep_pids)}",
            )

    def test_execute_with_cancel_kills_a_running_command(self):
        if os.name == "nt" and _bash_executable() is None:
            self.skipTest("no bash installed, cannot verify POSIX semantics")

        class CancelAfter:
            def __init__(self, seconds):
                self.deadline = time.monotonic() + seconds

            def is_set(self):
                return time.monotonic() >= self.deadline

        with _temp_dir() as tmp:
            existing_sleep_pids = _tasklist_pids("sleep.exe") if os.name == "nt" else set()
            executor = WebToolExecutor(Path(tmp))
            started = time.monotonic()
            result = executor.execute_with_cancel(
                ToolCall("c1", "bash", {"command": "sleep 10"}),
                CancelAfter(0.3))
            elapsed = time.monotonic() - started

            self.assertEqual(result.status, "cancelled")
            self.assertLess(elapsed, 3.0)
            if os.name == "nt":
                remaining_sleep_pids = _tasklist_pids("sleep.exe") - existing_sleep_pids
                self.assertFalse(
                    remaining_sleep_pids,
                    "cancel path left sleep.exe processes alive; "
                    f"tasklist PIDs: {sorted(remaining_sleep_pids)}",
                )


class ToolEventTests(unittest.TestCase):
    def test_tool_started_creates_a_card_event(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeToolModel(),
                                  executor=FakeExecutor(), approval=False)
            try:
                session.start_run("run echo")
                _wait_idle(session)

                events = session.hub.snapshot()
                calls = [event for event in events if event["kind"] == "tool_call"]
                self.assertTrue(calls)
                self.assertEqual(calls[0]["name"], "bash")
                self.assertIn("echo hi", str(calls[0]["arguments"]))
                completed = [event for event in events
                             if event["kind"] == "kernel_event"
                             and event.get("event_kind") == "tool_completed"]
                self.assertTrue(completed)
                self.assertEqual(completed[0]["payload"]["output_preview"], "ok")
                responses = [event for event in events
                             if event["kind"] == "model_response"]
                self.assertEqual(responses[0]["tool_calls"], 1)
                self.assertEqual(responses[-1]["tool_calls"], 0)
            finally:
                session.close()


class StopTests(unittest.TestCase):
    def test_stop_cancels_the_active_run(self):
        class SlowModel(FakeModel):
            def complete_with_context(self, messages, request_context):
                time.sleep(0.3)
                return self._response()

        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=SlowModel(),
                                  executor=FakeExecutor())
            try:
                self.assertTrue(session.start_run("hello"))
                time.sleep(0.05)
                outcome = session.stop_run()

                self.assertTrue(outcome.get("ok"))
                self.assertEqual(session.status, "cancelling")
                _wait_idle(session)
                self.assertEqual(session.status, "cancelled")
            finally:
                session.close()

    def test_stop_interrupts_the_model_adapter(self):
        class BlockingModel(FakeModel):
            def __init__(self):
                super().__init__()
                self.interrupted = False
                self.release = threading.Event()

            def complete_with_context(self, messages, request_context):
                self.calls += 1
                self.release.wait(3)
                return self._response()

            def interrupt(self):
                self.interrupted = True
                self.release.set()
                return True

        with _temp_dir() as tmp:
            model = BlockingModel()
            session = ChatSession(Path(tmp), adapter=model,
                                  executor=FakeExecutor())
            try:
                self.assertTrue(session.start_run("hello"))
                time.sleep(0.05)
                self.assertTrue(session.stop_run().get("ok"))
                self.assertTrue(model.interrupted)
                _wait_idle(session)
                self.assertEqual(session.status, "cancelled")
            finally:
                session.close()

    def test_stop_without_a_run_is_rejected(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(),
                                  executor=FakeExecutor())
            try:
                self.assertFalse(session.stop_run().get("ok"))
            finally:
                session.close()


class StreamInterruptTests(unittest.TestCase):
    def test_interrupt_unblocks_a_stalled_stream(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class StallHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(
                    b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n')
                self.wfile.flush()
                time.sleep(5)

            def log_message(self, *args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), StallHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        adapter = OpenAIChatAdapter(
            base_url=f"http://127.0.0.1:{server.server_address[1]}/v1",
            model="fake", stream=True, timeout=10)
        cancel = threading.Event()
        errors = []

        def consume():
            try:
                adapter.complete_with_context(
                    [{"role": "user", "content": "x"}],
                    ModelRequestContext(cancel, None))
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=consume, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 3
            while adapter._active_response is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertIsNotNone(adapter._active_response)

            cancel.set()
            started = time.monotonic()
            self.assertTrue(adapter.interrupt())
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertLess(time.monotonic() - started, 2.0)
        finally:
            server.shutdown()
            server.server_close()


class StreamingTests(unittest.TestCase):
    def test_streamed_deltas_assemble_one_response(self):
        adapter = ScriptedStream()
        response = adapter._complete([{"role": "user", "content": "x"}], None)

        self.assertEqual(response.text, "hello")
        self.assertEqual(response.reasoning, "think ")
        self.assertEqual(response.finish_reason, "stop")
        self.assertEqual(response.input_tokens, 10)
        self.assertEqual(response.output_tokens, 3)
        self.assertTrue(response.metrics["stream"])
        self.assertTrue(adapter.last_streamed)

    def test_request_context_effort_reaches_the_payload(self):
        adapter = ScriptedStream()
        adapter.captured = {}

        def capture(payload, cancel_event=None):
            adapter.captured = dict(payload)
            yield {"choices": [{"delta": {"content": "x"}, "finish_reason": "stop"}]}
            yield {"usage": {"prompt_tokens": 1, "completion_tokens": 1}}

        adapter._stream_chunks = capture
        context = ModelRequestContext(None, None, reasoning_effort="high")
        adapter.complete_with_context([{"role": "user", "content": "x"}], context)

        self.assertEqual(adapter.captured.get("reasoning_effort"), "high")

    def test_request_context_json_object_reaches_the_payload(self):
        adapter = ScriptedStream()
        adapter.captured = {}

        def capture(payload, cancel_event=None):
            adapter.captured = dict(payload)
            yield {"choices": [{"delta": {"content": "{}"},
                                 "finish_reason": "stop"}]}
            yield {"usage": {"prompt_tokens": 1, "completion_tokens": 1}}

        adapter._stream_chunks = capture
        context = ModelRequestContext(None, None, response_format="json_object")
        adapter.complete_with_context([{"role": "user", "content": "x"}], context)

        self.assertEqual(adapter.captured.get("response_format"),
                         {"type": "json_object"})

    def test_auto_effort_is_not_sent(self):
        adapter = ScriptedStream()
        adapter.reasoning_effort = "auto"
        adapter.captured = {}

        def stream(payload, cancel_event=None):
            adapter.captured = dict(payload)
            yield {"choices": [{"delta": {"content": "x"}, "finish_reason": "stop"}]}
            yield {"usage": {}}

        adapter._stream_chunks = stream
        adapter.complete([{"role": "user", "content": "x"}])

        self.assertNotIn("reasoning_effort", adapter.captured)

    def test_delta_callback_sees_reasoning_and_content(self):
        adapter = ScriptedStream()
        adapter.on_delta = lambda stream, text: adapter.deltas.append((stream, text))
        adapter._complete([{"role": "user", "content": "x"}], None)

        self.assertEqual(adapter.deltas,
                         [("reasoning", "think "), ("content", "he"), ("content", "llo")])

    def test_interrupt_closes_the_active_response(self):
        class StubResponse:
            closed = False

            def close(self):
                self.closed = True

        adapter = ScriptedStream()
        response = StubResponse()
        adapter._active_response = response

        self.assertTrue(adapter.interrupt())
        self.assertTrue(response.closed)
        self.assertFalse(adapter.interrupt())

    def test_cancel_stops_a_stream_between_chunks(self):
        adapter = ScriptedStream()
        cancel = threading.Event()

        def chunks(payload, cancel_event=None):
            yield {"choices": [{"delta": {"content": "a"}}]}
            cancel.set()
            yield {"choices": [{"delta": {"content": "b"}}]}

        adapter._stream_chunks = chunks
        context = ModelRequestContext(cancel, None)
        with self.assertRaises(ModelRequestError):
            adapter.complete_with_context([{"role": "user", "content": "x"}], context)


class JournalTests(unittest.TestCase):
    def test_last_run_survives_a_new_session_object(self):
        with _temp_dir() as tmp:
            first = ChatSession(Path(tmp), adapter=FakeModel(), executor=FakeExecutor())
            try:
                first.start_run("hello")
                _wait_idle(first)
                self.assertEqual(first.snapshot()["last_run"]["status"], "completed")
            finally:
                first.close()

            second = ChatSession(Path(tmp), adapter=FakeModel(), executor=FakeExecutor())
            try:
                last = second.snapshot()["last_run"]
                self.assertEqual(last["status"], "completed")
                self.assertIsNotNone(last["seconds"])
            finally:
                second.close()

    def test_messages_survive_a_new_session_object(self):
        with _temp_dir() as tmp:
            first = ChatSession(Path(tmp), adapter=FakeModel(), executor=FakeExecutor())
            try:
                first.start_run("hello")
                _wait_idle(first)
            finally:
                first.close()

            second = ChatSession(Path(tmp), adapter=FakeModel(), executor=FakeExecutor())
            try:
                roles = [message["role"] for message in second.messages]
                self.assertEqual(roles, ["system", "user", "assistant"])
                self.assertTrue((Path(tmp) / "journal" / "events.jsonl").is_file())
            finally:
                second.close()


class ApprovalTests(unittest.TestCase):
    def test_bash_stops_for_approval_and_approve_executes_once(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeToolModel(),
                                  executor=FakeExecutor())
            try:
                session.start_run("run echo")
                _wait_idle(session)

                self.assertEqual(session.status, "waiting_approval")
                self.assertEqual(len(session.pending_approvals), 1)
                pending = session.pending_approvals[0]
                self.assertEqual(pending["tool_name"], "bash")

                outcome = session.approve(pending["run_id"], pending["call_id"])

                self.assertTrue(outcome.get("ok"))
                self.assertEqual(session.status, "completed")
                self.assertEqual(session.pending_approvals, [])
            finally:
                session.close()

    def test_settings_change_reasoning_effort(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(), executor=FakeExecutor())
            try:
                self.assertEqual(session.set_settings({"reasoning_effort": "high"}),
                                 {"ok": True, "reasoning_effort": "high"})
                self.assertIn("reasoning_effort",
                              session.set_settings({"reasoning_effort": "bogus"}).get("error", ""))
            finally:
                session.close()


class QueueTests(unittest.TestCase):
    def test_queue_edit_take_and_remove(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(),
                                  executor=FakeExecutor())
            try:
                item = session.enqueue("later")["item"]
                self.assertEqual(session.queue_snapshot()["queue"][0]["text"], "later")
                edited = session.edit_queued(item["id"], "edited")
                self.assertTrue(edited["ok"])
                taken = session.take_queued(item["id"])
                self.assertTrue(taken["ok"])
                self.assertEqual(taken["item"]["text"], "edited")
                self.assertEqual(session.queue_snapshot()["queue"], [])
                self.assertFalse(session.remove_queued(item["id"])["ok"])
            finally:
                session.close()

    def test_steers_are_spliced_before_the_next_model_request(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(),
                                  executor=FakeExecutor())
            try:
                session.add_steer("go left")
                messages = []
                session._splice_steers(messages)
                self.assertEqual(messages[-1],
                                 {"role": "user", "content": "go left"})
                self.assertIn({"role": "user", "content": "go left"},
                              session.messages)
                self.assertEqual(session.queue_snapshot()["steers"], [])
            finally:
                session.close()

    def test_before_model_attempts_increment_and_keep_steer_splicing(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(),
                                  executor=FakeExecutor())
            try:
                session.active_run_id = "run-test"
                session.add_steer("go left")
                first_messages = []
                session._before_model(first_messages)
                second_messages = []
                session._before_model(second_messages)

                self.assertEqual(first_messages[-1],
                                 {"role": "user", "content": "go left"})
                started = [event for event in session.hub.snapshot()
                           if event["kind"] == "model_request_started"]
                self.assertEqual([event["attempt"] for event in started], [1, 2])
                self.assertEqual([event["run_id"] for event in started],
                                 ["run-test", "run-test"])
                self.assertEqual([event["count"] for event in started], [1, 0])
            finally:
                session.close()

    def test_queued_message_starts_after_the_current_run(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel("ok"),
                                  executor=FakeExecutor())
            try:
                queued = session.enqueue("second")["item"]
                session.start_run("first")
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if not session.busy and not session.queue_snapshot()["queue"]:
                        break
                    time.sleep(0.01)
                self.assertFalse(session.busy)
                self.assertEqual(session.queue_snapshot()["queue"], [])
                contents = [message.get("content") for message in session.messages
                            if message.get("role") == "user"]
                self.assertIn("first", contents)
                self.assertIn("second", contents)
                saved = session.store.get_session_input(
                    session.session_id, queued["id"])
                self.assertEqual(saved["status"], "consumed")
            finally:
                session.close()

    def test_queue_item_remains_visible_while_next_run_is_reserved(self):
        """The queue must not look empty before the worker is marked busy."""
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel("ok"),
                                  executor=FakeExecutor())
            try:
                queued = session.enqueue("second")["item"]
                entered = threading.Event()
                release = threading.Event()
                original_start_run = session.start_run

                def delayed_start_run(text, *, input_id=""):
                    entered.set()
                    self.assertTrue(release.wait(2))
                    return original_start_run(text, input_id=input_id)

                with patch.object(session, "start_run",
                                  side_effect=delayed_start_run):
                    worker = threading.Thread(target=session._start_next_queued)
                    worker.start()
                    self.assertTrue(entered.wait(2))
                    self.assertFalse(session.busy)
                    self.assertEqual(session.queue_snapshot()["queue"], [queued])
                    release.set()
                    worker.join(2)
                    self.assertFalse(worker.is_alive())
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if not session.busy and not session.queue_snapshot()["queue"]:
                        break
                    time.sleep(0.01)
                self.assertFalse(session.busy)
                self.assertEqual(session.queue_snapshot()["queue"], [])
            finally:
                session.close()

    def test_starting_queue_item_cannot_be_removed_concurrently(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel("ok"),
                                  executor=FakeExecutor())
            try:
                queued = session.enqueue("second")["item"]
                entered = threading.Event()
                release = threading.Event()
                original_start_run = session.start_run

                def delayed_start_run(text, *, input_id=""):
                    entered.set()
                    self.assertTrue(release.wait(2))
                    return original_start_run(text, input_id=input_id)

                with patch.object(session, "start_run",
                                  side_effect=delayed_start_run):
                    worker = threading.Thread(target=session._start_next_queued)
                    worker.start()
                    self.assertTrue(entered.wait(2))
                    removed = session.remove_queued(queued["id"])
                    self.assertFalse(removed["ok"])
                    self.assertEqual(removed["error"],
                                     "queued input is starting")
                    self.assertEqual(session.queue_snapshot()["queue"], [queued])
                    release.set()
                    worker.join(2)
                    self.assertFalse(worker.is_alive())
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if not session.busy and not session.queue_snapshot()["queue"]:
                        break
                    time.sleep(0.01)
                self.assertFalse(session.busy)
                self.assertEqual(session.queue_snapshot()["queue"], [])
            finally:
                session.close()

    def test_queue_state_reflects_busy_and_ready(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel("ok"),
                                  executor=FakeExecutor())
            try:
                self.assertFalse(session.queue_state()["can_start"])
                item = session.enqueue("later")["item"]
                self.assertTrue(session.queue_state()["can_start"])
                self.assertTrue(session.snapshot()["queue_state"]["can_start"])

                session.busy = True
                try:
                    paused = session.start_next_queued()
                finally:
                    session.busy = False
                self.assertFalse(paused["ok"])
                self.assertEqual(paused["queue_state"]["code"], "running")
                self.assertEqual(session.queue_snapshot()["queue"][0]["id"],
                                 item["id"])

                self.assertTrue(session.start_next_queued()["ok"])
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if not session.busy and not session.queue_snapshot()["queue"]:
                        break
                    time.sleep(0.01)
                self.assertFalse(session.busy)
                self.assertEqual(session.queue_snapshot()["queue"], [])
            finally:
                session.close()

    def test_recover_session_resets_interrupted_and_releases_queue(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(),
                                  executor=FakeExecutor())
            try:
                session.store.begin_run(
                    session.session_id, "r1",
                    [{"role": "user", "content": "go"}])
                session.enqueue("later")
                session.store._leases.release(session.session_id)
                session.store.recover_interrupted(session.session_id)

                state = session.recovery_state()
                self.assertEqual(state["kind"], "interrupted")
                self.assertTrue(state["can_recover"])

                result = session.recover_session()
                self.assertTrue(result["ok"])
                self.assertEqual(
                    session.store.get_session(session.session_id)["status"],
                    "idle")
                self.assertTrue(result["queue_state"]["can_start"])
            finally:
                session.close()

    def test_reconcile_session_resolves_unknown_call(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(),
                                  executor=FakeExecutor())
            try:
                sid = session.session_id
                session.store.begin_run(sid, "r1")
                call = ToolCall("c1", "bash", {"command": "echo hi"})
                session.store.commit_model_response(
                    sid, "r1", "t1",
                    ModelResponse(tool_calls=(call,),
                                  history_items=({"role": "assistant"},)))
                session.store.start_tool_calls("r1", [call])
                session.store._leases.release(sid)
                session.store.recover_interrupted(sid)

                state = session.recovery_state()
                self.assertEqual(state["kind"], "needs_reconciliation")
                self.assertEqual(len(state["operations"]), 1)
                operation = state["operations"][0]
                result = session.reconcile_session(
                    operation["run_id"], operation["call_id"],
                    "completed", "checked by the console test", True)
                self.assertTrue(result["ok"])
                self.assertEqual(
                    session.store.get_session(sid)["status"], "idle")
                self.assertEqual(session.recovery_state()["kind"], "none")
                self.assertFalse(result["result"]["event"]["automatic_replay"])
                self.assertEqual(session.status, "idle")
            finally:
                session.close()

    def test_reconcile_session_rejects_busy_without_changing_unknown_call(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(),
                                  executor=FakeExecutor())
            try:
                sid = session.session_id
                session.store.begin_run(sid, "r1")
                call = ToolCall("c1", "bash", {"command": "echo hi"})
                session.store.commit_model_response(
                    sid, "r1", "t1",
                    ModelResponse(tool_calls=(call,),
                                  history_items=({"role": "assistant"},)))
                session.store.start_tool_calls("r1", [call])
                session.store._leases.release(sid)
                session.store.recover_interrupted(sid)
                operation = session.recovery_state()["operations"][0]

                session.busy = True
                result = session.reconcile_session(
                    operation["run_id"], operation["call_id"],
                    "completed", "busy rejection test", True)

                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], "busy")
                self.assertEqual(
                    session.store.get_session(sid)["status"],
                    "needs_reconciliation")
                self.assertEqual(
                    session.store.list_reconciliation_operations(sid)[0]["state"],
                    "unknown")
            finally:
                session.busy = False
                session.close()

    def test_reconcile_session_rejects_closing_without_changing_unknown_call(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(),
                                  executor=FakeExecutor())
            try:
                sid = session.session_id
                session.store.begin_run(sid, "r1")
                call = ToolCall("c1", "bash", {"command": "echo hi"})
                session.store.commit_model_response(
                    sid, "r1", "t1",
                    ModelResponse(tool_calls=(call,),
                                  history_items=({"role": "assistant"},)))
                session.store.start_tool_calls("r1", [call])
                session.store._leases.release(sid)
                session.store.recover_interrupted(sid)
                operation = session.recovery_state()["operations"][0]

                session._closing = True
                result = session.reconcile_session(
                    operation["run_id"], operation["call_id"],
                    "completed", "closing rejection test", True)

                self.assertFalse(result["ok"])
                self.assertEqual(result["error_code"], "closing")
                self.assertEqual(
                    session.store.get_session(sid)["status"],
                    "needs_reconciliation")
                self.assertEqual(
                    session.store.list_reconciliation_operations(sid)[0]["state"],
                    "unknown")
            finally:
                session._closing = False
                session.close()

    def test_queue_and_steer_survive_a_new_session_instance(self):
        with _temp_dir() as tmp:
            first = ChatSession(Path(tmp), adapter=FakeModel(),
                                executor=FakeExecutor())
            try:
                self.assertTrue(first.enqueue("later")["ok"])
                self.assertTrue(first.add_steer("shift")["ok"])
            finally:
                first.close()
            second = ChatSession(Path(tmp), adapter=FakeModel(),
                                 executor=FakeExecutor())
            try:
                snapshot = second.queue_snapshot()
                self.assertEqual([item["text"] for item in snapshot["queue"]],
                                 ["later"])
                self.assertEqual([item["text"] for item in snapshot["steers"]],
                                 ["shift"])
                steer_id = snapshot["steers"][0]["id"]

                started = second.start_next_queued()
                self.assertTrue(started["ok"])
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if not second.busy and not second.queue_snapshot()["queue"]:
                        break
                    time.sleep(0.01)
                self.assertFalse(second.busy)
                self.assertEqual(second.queue_snapshot()["queue"], [])
                self.assertEqual(
                    second.store.get_session_input(
                        second.session_id, steer_id)["status"],
                    "consumed")
            finally:
                second.close()


class HttpTests(unittest.TestCase):
    def test_chat_round_trip_over_http(self):
        with _temp_dir() as tmp:
            model = FakeModel("pong")
            session = ChatSession(Path(tmp), adapter=model, executor=FakeExecutor())
            server = serve(session, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                page = urllib.request.urlopen(base + "/", timeout=5).read().decode("utf-8")
                self.assertIn("Oi Kernel Console", page)

                request = urllib.request.Request(
                    base + "/api/chat", method="POST",
                    data=json.dumps({"message": "ping"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"})
                accepted = json.loads(urllib.request.urlopen(request, timeout=5).read())
                self.assertTrue(accepted["accepted"])

                _wait_idle(session)
                state = json.loads(urllib.request.urlopen(base + "/api/state", timeout=5).read())
                self.assertEqual(state["status"], "completed")
                self.assertEqual(state["session_id"], session.session_id)
                contents = [item.get("content") for item in state["messages"]]
                self.assertIn("pong", contents)
                history = json.loads(
                    urllib.request.urlopen(base + "/api/history", timeout=5).read())
                self.assertEqual(history["session_id"], session.session_id)
                self.assertTrue(history["persistent"])
                self.assertEqual(history["messages"][0]["role"], "system")
                self.assertEqual(history["messages"][-1]["content"], "pong")
            finally:
                server.shutdown()
                server.server_close()
                session.close()

    def test_trajectory_endpoint_serves_runs_turns_and_tools(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeToolModel(),
                                  executor=FakeExecutor())
            server = serve(session, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                request = urllib.request.Request(
                    base + "/api/chat", method="POST",
                    data=json.dumps({"message": "run echo"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"})
                urllib.request.urlopen(request, timeout=5).read()
                _wait_idle(session)

                payload = json.loads(
                    urllib.request.urlopen(base + "/api/trajectory", timeout=5).read())
                self.assertEqual(len(payload["runs"]), 1)
                turns = payload["runs"][0]["turns"]
                self.assertEqual(len(turns), 1)
                tools = turns[0]["tools"]
                self.assertEqual(len(tools), 1)
                self.assertEqual(tools[0]["name"], "bash")
                self.assertIn(tools[0]["status"], {"approval_required", "completed"})
            finally:
                server.shutdown()
                server.server_close()
                session.close()

    def test_queue_endpoint_lists_and_takes_items(self):
        with _temp_dir() as tmp:
            session = ChatSession(Path(tmp), adapter=FakeModel(),
                                  executor=FakeExecutor())
            server = serve(session, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                item = session.enqueue("later")["item"]
                payload = json.loads(
                    urllib.request.urlopen(base + "/api/queue", timeout=5).read())
                self.assertEqual(payload["queue"][0]["text"], "later")

                request = urllib.request.Request(
                    base + "/api/queue/take", method="POST",
                    data=json.dumps({"id": item["id"]}).encode("utf-8"),
                    headers={"Content-Type": "application/json"})
                taken = json.loads(urllib.request.urlopen(request, timeout=5).read())
                self.assertTrue(taken["ok"])
                self.assertEqual(taken["item"]["text"], "later")
                self.assertEqual(taken["queue"], [])
            finally:
                server.shutdown()
                server.server_close()
                session.close()


if __name__ == "__main__":
    unittest.main()
