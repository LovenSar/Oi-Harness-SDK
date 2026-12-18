"""Exercise the actual worker renderer and both sets of controls."""
import shutil
import subprocess

import pytest

from harness.tools.web_chat.page import PAGE


@pytest.mark.skipif(not shutil.which('node'), reason='requires Node.js')
def test_worker_markdown_and_independent_stop_controls():
    def fragment(start, end):
        offset = PAGE.index(start)
        return PAGE[offset:PAGE.index(end, offset)]

    script = '\n'.join([
        fragment('function escapeHtml(', 'function scheduleMarkdown('),
        fragment('function workerBody(', 'function renderLogs('),
        fragment('function syncComposeAction()', 'function setBusy('),
        fragment('function syncTargetChrome()', 'function applyTarget('),
    ])
    script += r'''
const assert = require('node:assert/strict');
const raw = ' M page.py\n--- diff page.py ---\n+  let x = `<tag>`;\n-  **literal**';
const diff = workerBody('tool', raw);
assert.ok(diff.includes('data-copy-code'));
assert.ok(diff.includes(raw.replace('<tag>', '&lt;tag&gt;')));
assert.ok(!diff.includes('<strong>'));
assert.match(workerBody('assistant', '## 标题'), /<h2>标题/);
assert.match(workerBody('tool', '**结果**'), /<strong>结果/);
assert.match(workerBody('tool', '```diff\n@@ a @@\n+<tag>\n```'), /<code>@@ a @@\n\+&lt;tag&gt;<\/code>/);
assert.ok(!workerBody('tool', '## 内容\n<img src=x>').includes('<img'));
const window = {}, send = {classList:{toggle(){}}}, stop = {}, hint = {};
const box = {appendChild(child){ this.last = child; }};
const document = {createElement: () => ({appendChild: box.appendChild})};
const $ = id => ({'target-stop':stop,'compose-hint':hint,'worker-chat':box})[id];
const stateText = state => state;
const target = {child:'c',role:'child',label:'worker',status:'completed'};
const conversation = [{role:'tool',content:raw,chars:raw.length}];
renderWorkerChat();
const article = box.last;
assert.equal(article.last.innerHTML, diff);
renderWorkerChat();
assert.equal(box.last, article);
let busy = true, stopping = false;
for (busy of [true,false]) {
  for (const state of ['running','cancelling','completed','failed','unknown','cancelled']) {
    target.status = state;
    syncTargetChrome();
    assert.equal(!stop.hidden && !stop.disabled, state === 'running');
    assert.equal(send.textContent, busy ? '结束主会话' : '发送至主会话');
    assert.ok(hint.textContent.includes(state));
  }
}
target.role = 'root';
syncTargetChrome();
assert.ok(stop.hidden);
assert.equal(send.textContent, '发送');
'''
    subprocess.run(['node', '-'], input=script.encode(), check=True, timeout=10)
