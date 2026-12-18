"""Console provider requests against a local store and simulated transport."""
from concurrent.futures import ThreadPoolExecutor
import shutil
import subprocess
from threading import Event
from unittest.mock import patch

import pytest

from harness.tools.web_chat.page import PAGE
from harness.tools.web_chat.sessions import SessionManager


def test_slow_catalog_does_not_block_add_or_change_limits(tmp_path):
    started, release = Event(), Event()

    def catalog(*args):
        started.set()
        assert release.wait(5)
        return [{'id': 'a', 'context_window': 8192}], 1.0

    manager = SessionManager(tmp_path, base_url='http://mock.invalid/v1', model='a',
                             context_window=None, compact_budget=None)
    with patch('harness.tools.web_chat.server.adapter_capabilities') as discover, \
            patch('harness.tools.web_chat.server.fetch_catalog', side_effect=catalog) as fetch, \
            ThreadPoolExecutor(max_workers=6) as pool:
        chat = manager.active
        discover.assert_not_called()
        fetch.assert_not_called()
        pending = pool.submit(chat.provider_action, {'action': 'refresh', 'provider_id': 'default'})
        try:
            assert started.wait(2)
            payload = {'action': 'add', 'name': '123', 'base_url': 'http://second.invalid/v1/', 'model': 'b'}
            adds = [pool.submit(chat.provider_action, payload) for _ in range(5)]
            ids = {future.result(timeout=2)['provider']['id'] for future in adds}
            assert len(ids) == 1
            assert len(pool.submit(chat.snapshot).result(timeout=2)['providers']['providers']) == 2
            assert not pending.done()
            release.set()
            assert pending.result()['ok']
            assert chat.context_window == 32000
            assert chat.apply_provider('default')['context_window_tokens'] == 8192
            assert fetch.call_count == 1
            discover.assert_not_called()
        finally:
            release.set()
            manager.close_all()


@pytest.mark.skipif(not shutil.which('node'), reason='requires Node.js')
def test_form_double_click_and_late_catalog():
    save = PAGE[PAGE.index('async function saveProvider()'):PAGE.index('settingsBtn.onclick')]
    sync = PAGE[PAGE.index('async function refreshProvider('):PAGE.index('function testProvider()')]
    script = save + sync + '''
const assert = require('node:assert/strict');
const fields = {}, document = {getElementById: id => fields[id] ??= {value: '123'}};
const providerForm = {classList: {add(){}}}, providerView = {classList: {remove(){}}};
const syncingProviders = new Set(), pvStatus = {};
const refresh = () => {}, loadProviders = () => {}, renderProviderView = () => {};
let calls = 0, resolve, active = {id:'default', models:[]};
const currentProvider = () => active;
function fetch() { calls++; return new Promise(done => { resolve = data => done({ok:true,json:async()=>data}); }); }
(async () => {
  const saves = Array.from({length:5}, () => saveProvider());
  assert.equal(calls, 1);
  resolve({ok:true}); await Promise.all(saves);
  assert.equal(fields['pf-save'].disabled, false);
  const pending = refreshProvider('default');
  await refreshProvider('default');
  assert.equal(calls, 2);
  active = {id:'other',models:[]};
  resolve({ok:true,provider:{models:[{id:'old'}]}}); await pending;
  assert.deepEqual(active.models, []);
  const retry = saveProvider(); resolve({error:'failed'}); await retry;
  assert.equal(fields['pf-save'].disabled, false);
  assert.match(fields['pf-error'].textContent, /failed/);
})();
'''
    subprocess.run(['node', '-'], input=script.encode(), check=True, timeout=10)
