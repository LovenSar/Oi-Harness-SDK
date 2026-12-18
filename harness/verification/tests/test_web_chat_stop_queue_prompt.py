"""Stopping a run with pending queued messages warns before auto-continuing."""
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.skipif(not shutil.which('node'), reason='requires Node.js')
def test_stop_with_pending_queue_asks_confirmation():
    page = Path(__file__).parents[2] / 'tools/web_chat/page.py'
    source = page.read_text(encoding='utf-8')
    body = source[source.index('async function stopRun()'):source.index(
        'function shortId(')]
    script = '''const assert = require('node:assert/strict');
let busy = true, stopping = false, queueData = {queue: [], steers: []};
const statusEl = {textContent: 'running'};
const logs = [], prompts = [];
let confirmAnswer = false, fetched = 0;
function syncComposeAction() {}
function addLog(level, message) { logs.push(level + ':' + message); }
globalThis.confirm = (message) => { prompts.push(message); return confirmAnswer; };
globalThis.fetch = async () => { fetched += 1; return {ok: true, json: async () => ({ok: true})}; };
''' + body + '''
(async () => {
  await stopRun();
  assert.equal(prompts.length, 0);
  assert.equal(fetched, 1);
  assert.equal(stopping, true);

  busy = true; stopping = false; statusEl.textContent = 'running';
  queueData = {queue: [{id: 'a'}], steers: [{id: 'b'}]};
  await stopRun();
  assert.equal(prompts.length, 1);
  assert.match(prompts[0], /还有 2 条排队或插入消息/);
  assert.equal(fetched, 1);
  assert.equal(stopping, false);
  assert.equal(statusEl.textContent, 'running');

  confirmAnswer = true;
  await stopRun();
  assert.equal(fetched, 2);
  assert.equal(stopping, true);
  assert.match(logs[0], /info:.*剩余 2 条/);
  console.log('ok');
})().catch((error) => {
  console.error(error && error.stack ? error.stack : String(error));
  process.exitCode = 1;
});
'''
    subprocess.run(['node', '-'], input=script.encode(), check=True, timeout=10)
