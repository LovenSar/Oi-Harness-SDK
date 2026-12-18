"""The header status follows the session snapshot on load and session switch."""
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.skipif(not shutil.which('node'), reason='requires Node.js')
def test_snapshot_status_overrides_stale_idle_or_completed():
    page = Path(__file__).parents[2] / 'tools/web_chat/page.py'
    source = page.read_text(encoding='utf-8')
    start = source.index('function syncComposeAction()')
    end = source.index('async function stopRun()')
    body = source[start:end]
    script = '''const assert = require('node:assert/strict');
const window = {oiTarget: {role: 'root'}};
const send = {disabled: false, textContent: '', classList: {toggle() {}}};
const statusEl = {className: '', textContent: 'idle'};
let busy = false, stopping = false, clockStarts = 0, clockStops = 0, queueUpdates = 0;
function startRunClock() { clockStarts += 1; }
function stopRunClock() { clockStops += 1; }
function updateQueueStartButton() { queueUpdates += 1; }
''' + body + '''
applySnapshotStatus(false, 'model_error');
assert.equal(busy, false);
assert.equal(statusEl.textContent, 'model_error');
assert.equal(statusEl.className, 'status');
assert.equal(send.textContent, '发送');

applySnapshotStatus(true, 'running');
assert.equal(busy, true);
assert.equal(statusEl.textContent, 'running');
assert.equal(statusEl.className, 'status running');
assert.equal(send.textContent, '结束');
assert.equal(clockStarts, 1);

stopping = true;
applySnapshotStatus(true, 'running');
assert.equal(statusEl.textContent, 'running');
assert.equal(clockStarts, 1);

applySnapshotStatus(false, 'completed');
assert.equal(busy, false);
assert.equal(statusEl.textContent, 'completed');
assert.equal(send.textContent, '发送');
assert.ok(clockStops >= 1);

applySnapshotStatus(false, 'idle');
assert.equal(statusEl.textContent, 'idle');
assert.ok(queueUpdates >= 4);
console.log('ok');
'''
    subprocess.run(['node', '-'], input=script.encode(), check=True, timeout=10)
    assert 'applySnapshotStatus(data.busy, data.status);' in source
    reset_view = source[source.index('function resetView()'):source.index(
        'async function switchSession(')]
    assert "setBusy(false, 'idle');" in reset_view
    reset_event = source[source.index("else if (kind === 'reset')"):source.index(
        "// -- provider / model settings")]
    assert "setBusy(false, 'idle');" in reset_event
