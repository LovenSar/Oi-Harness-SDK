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
const classList = {add(){}, remove(){}};
const providerForm = {dataset: {}, classList}, providerView = {classList};
const syncingProviders = new Map(), pvStatus = {};
const refresh = () => {}, loadProviders = () => {}, renderProviderView = () => {};
let payload, calls = 0, resolve, active = {id:'default', models:[]};
const currentProvider = () => active;
function fetch(url, options) {
  payload = JSON.parse(options.body);
  calls++;
  return new Promise(done => { resolve = data => done({ok:true,json:async()=>data}); });
}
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
  const provider = {id:'p1',name:'123',model:'m',base_url:'https://mock.invalid',has_key:true};
  showProviderForm(provider);
  assert.equal(fields['pf-name'].value, '123');
  assert.equal(fields['pf-key'].value, '');
  fields['pf-key'].value = 'discard';
  hideProviderForm();
  assert.equal(calls, 3);
  assert.equal(fields['pf-key'].value, '');
  showProviderForm(provider);
  const edit = saveProvider();
  assert.equal(payload.action, 'update');
  assert.equal(payload.provider_id, 'p1');
  assert.ok(!('api_key' in payload));
  resolve({ok:true}); await edit;
  showProviderForm(null);
  assert.equal(fields['pf-name'].value, '');
  assert.equal(providerForm.dataset.providerId, '');
})();
'''
    subprocess.run(['node', '-'], input=script.encode(), check=True, timeout=10)


def test_provider_edit_preserves_identity_and_scopes_key(tmp_path):
    manager = SessionManager(tmp_path, base_url='https://mock.invalid/v1', model='a')
    try:
        chat = manager.active
        added = chat.provider_action(dict(action='add', name='123', model='a',
                                          base_url='https://second.invalid/v1'))
        provider_id = added['provider']['id']
        edit = dict(action='update', provider_id=provider_id)
        chat.provider_action(dict(edit, api_key='synthetic-test-value'))
        result = chat.provider_action(dict(edit, name='renamed', model='b',
                                           base_url='https://second.invalid/v1/'))
        assert result['provider']['id'] == provider_id
        assert result['provider']['has_key']
        assert len(manager.providers.snapshot()['providers']) == 2
        assert 'synthetic-test-value' not in manager.providers.path.read_text(encoding='utf-8')
        changed = chat.provider_action(dict(edit, base_url='https://third.invalid/v1'))
        assert not changed['provider']['has_key']
        assert not chat.adapter.api_key
    finally:
        manager.close_all()
