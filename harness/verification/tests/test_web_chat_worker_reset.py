"""Session switch must invalidate stale worker targets before the next poll."""
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.skipif(not shutil.which('node'), reason='requires Node.js')
def test_reset_worker_clears_targets_and_reloads():
    page = Path(__file__).parents[2] / 'tools/web_chat/page_worker.py'
    source = page.read_text(encoding='utf-8')
    body = source[source.index('function resetWorker()'):source.index(
        '  window.oiResetWorkerView = resetWorker;')]
    body += '\nwindow.oiResetWorkerView = resetWorker;\n'
    script = '''const assert = require('node:assert/strict');
let request = 4, timer = 9, nodes = [{id: 'old'}], conversation = [1], logs = [1];
let sessionState = {status: 'running'}, trajectory = {runs: [1]}, closed = 0, loaded = 0;
const calls = [], window = {oiRouterSlots: [{worker_id: 'old'}]};
const target = {node: 'old', child: 'c1', label: 'old-worker', status: 'running', seconds: 1, role: 'child'};
function closePopover() { closed += 1; }
function syncTargetChrome() { calls.push('chrome'); }
function renderPopover() { calls.push('popover'); }
function renderWorkerChat() { calls.push('chat'); }
function renderLogs() { calls.push('logs'); }
function renderState() { calls.push('state'); }
function renderMetrics() { calls.push('metrics'); }
function clearTimeout() { timer = null; }
function load() { loaded += 1; calls.push('load'); }
''' + body + '''
resetWorker();
assert.equal(request, 5);
assert.equal(timer, null);
assert.deepEqual(nodes, []);
assert.deepEqual(conversation, []);
assert.deepEqual(logs, []);
assert.equal(sessionState, null);
assert.deepEqual(trajectory, {runs: []});
assert.deepEqual(window.oiRouterSlots, []);
assert.deepEqual(target, {node: '', child: '', label: '主会话', status: '', seconds: null, role: 'root'});
assert.equal(closed, 1);
assert.equal(loaded, 1);
assert.deepEqual(calls, ['chrome', 'popover', 'chat', 'logs', 'state', 'metrics', 'load']);
assert.equal(typeof window.oiResetWorkerView, 'function');
'''
    subprocess.run(['node', '-'], input=script.encode(), check=True, timeout=10)
