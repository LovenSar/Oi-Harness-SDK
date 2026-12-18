"""Removing a provider asks for confirmation before calling the API."""
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.skipif(not shutil.which('node'), reason='requires Node.js')
def test_remove_provider_requires_confirmation():
    page = Path(__file__).parents[2] / 'tools/web_chat/page.py'
    source = page.read_text(encoding='utf-8')
    body = source[source.index('async function removeProvider()'):
                   source.index('async function saveProvider()')]
    script = '''const assert = require('node:assert/strict');
let provider = {id: 'p2', name: '测试供应商'};
let answer = false, calls = [], prompts = [];
function currentProvider() { return provider; }
globalThis.confirm = (message) => { prompts.push(message); return answer; };
globalThis.fetch = async (url, options) => { calls.push([url, options.body]); return {ok: true, json: async () => ({ok: true})}; };
function loadProviders() {}
function refresh() {}
''' + body + '''
(async () => {
  await removeProvider();
  assert.equal(prompts.length, 1);
  assert.match(prompts[0], /测试供应商/);
  assert.equal(calls.length, 0);

  answer = true;
  await removeProvider();
  assert.equal(prompts.length, 2);
  assert.equal(calls.length, 1);
  assert.deepEqual(JSON.parse(calls[0][1]), {action: 'remove', provider_id: 'p2'});

  provider = {id: 'default', name: '默认'};
  await removeProvider();
  assert.equal(prompts.length, 2);
  assert.equal(calls.length, 1);
  console.log('ok');
})().catch((error) => {
  console.error(error && error.stack ? error.stack : String(error));
  process.exitCode = 1;
});
'''
    subprocess.run(['node', '-'], input=script.encode(), check=True, timeout=10)
