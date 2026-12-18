"""Exercise the sidebar handler without touching the running console."""
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from harness.tools.web_chat.sessions import SessionManager


@pytest.mark.skipif(not shutil.which('node'), reason='requires Node.js')
@pytest.mark.parametrize('confirm, busy', [(False, False), (True, True), (True, False)])
def test_clear_history(tmp_path, confirm, busy):
    manager = SessionManager(tmp_path)
    manager.create('second')
    snapshot = manager.snapshot()
    snapshot['sessions'][0]['busy'] = busy
    page = Path(__file__).parents[2] / 'tools/web_chat/page.py'
    text = page.read_text(encoding='utf-8')
    handler = text[text.index('async function clearHistory'):text.index('function resetLive()')]
    script = f'const sessionsData = {json.dumps(snapshot)}, confirm = () => {json.dumps(confirm)};\n'
    script += handler + '''
const button = {}, document = {getElementById: () => button}, calls = [];
let switchRequestSeq = 0, switchAbortController, activeHistorySession, streamCursor = 0;
function noop() {}
const cancelPendingViewRequests = noop, closeEvents = noop, resetView = noop, connectEvents = noop;
const refresh = async () => ({}), loadFullHistory = async () => ({});
async function fetch(url, options) {
  if (url !== '/api/sessions/delete') throw Error(url);
  calls.push(JSON.parse(options.body));
  return {ok: true, json: async () => ({ok: true, active: 'next'})};
}
clearHistory().then(() => console.log(JSON.stringify(calls)));
'''
    calls = json.loads(subprocess.check_output(['node', '-'], input=script.encode()))
    targets = [s for s in snapshot['sessions'] if confirm and not s['busy']]
    assert calls == [{'session_id': s['id'], 'name': s['name']} for s in targets]
    for call in calls:
        assert manager.delete(call['session_id'], call['name'])['ok']
    manager.close_all()
    restored = SessionManager(tmp_path)
    try:
        items = restored.snapshot()['sessions']
        assert len(items) == (1 if confirm else 2)
        assert not {s['id'] for s in targets}.intersection(s['id'] for s in items)
        if busy:
            assert items[0]['id'] == snapshot['sessions'][0]['id']
        if confirm:
            assert len(list((tmp_path / 'trash').iterdir())) == len(targets)
    finally:
        restored.close_all()


@pytest.mark.skipif(not shutil.which('node'), reason='requires Node.js')
def test_clear_history_survives_non_json_reply():
    """A non-JSON reply counts as a failure; the batch and the view survive."""
    page = Path(__file__).parents[2] / 'tools/web_chat/page.py'
    text = page.read_text(encoding='utf-8')
    handler = text[text.index('async function clearHistory'):text.index('function resetLive()')]
    script = """const sessionsData = {active: 'a', sessions: [
  {id: 'a', name: 'a', busy: false}, {id: 'b', name: 'b', busy: false}]};
const confirm = () => true;
""" + handler + """
const button = {}, document = {getElementById: () => button}, calls = [], alerts = [];
let switchRequestSeq = 0, switchAbortController, activeHistorySession, streamCursor = 0;
let source = null, refreshes = 0;
function noop() {}
function alert(message) { alerts.push(message); }
const cancelPendingViewRequests = noop, closeEvents = noop, resetView = noop, connectEvents = noop;
const refresh = async () => { refreshes += 1; return {}; };
const loadFullHistory = async () => ({});
async function fetch(url, options) {
  if (url !== '/api/sessions/delete') throw Error(url);
  calls.push(JSON.parse(options.body));
  return {ok: false, status: 502, json: async () => { throw Error('not json'); }};
}
clearHistory().then(() => console.log(JSON.stringify({calls, alerts, refreshes})));
"""
    result = json.loads(subprocess.check_output(['node', '-'], input=script.encode()))
    # The active session is sent last, and every target is still attempted.
    assert result['calls'] == [{'session_id': 'b', 'name': 'b'},
                              {'session_id': 'a', 'name': 'a'}]
    assert result['alerts'] == ['2 个会话未移除。HTTP 502']
    # No active session came back, so the sidebar is resynced instead of left stale.
    assert result['refreshes'] == 1
