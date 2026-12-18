"""Send failures keep the draft so the user can retry."""
import json
from pathlib import Path
import shutil
import subprocess

import pytest


def _run_send(text, kind):
    page = Path(__file__).parents[2] / 'tools/web_chat/page.py'
    source = page.read_text(encoding='utf-8')
    handler = source[source.index('async function postChat'):source.index(
        "send.addEventListener('click'")]
    script = f"""let busy = false, resets = 0, typed = null;
const input = {{value: {json.dumps(text)}, style: {{}}, focused: false,
  focus() {{ this.focused = true; }}, scrollHeight: 42}};
const logs = [], queued = [];
function addLog(level, message) {{ logs.push([level, message]); }}
function resetLive() {{ resets += 1; }}
function applyQueue(data) {{ queued.push(data); }}
function rememberDraft() {{}}
async function fetch(url, options) {{
  if (url !== '/api/chat') throw Error(url);
  const kind = {json.dumps(kind)};
  if (kind === 'offline') throw new TypeError('Failed to fetch');
  if (kind === 'rejected') return {{ok: false, status: 409,
    json: async () => ({{accepted: false, busy: false, mode: 'send'}})}};
  if (kind === 'success') return {{ok: true, status: 202,
    json: async () => ({{accepted: true, busy: true, mode: 'send'}})}};
  throw Error(kind);
}}
""" + handler + """
const promise = sendMessage('send');
promise.then(() => console.log(JSON.stringify({
  value: input.value, height: input.style.height, focused: input.focused,
  logs, resets, queued
})));
"""
    output = subprocess.check_output(['node', '-'], input=script.encode()).decode()
    lines = [json.loads(line) for line in output.splitlines()]
    return lines[-1]


@pytest.mark.skipif(not shutil.which('node'), reason='requires Node.js')
@pytest.mark.parametrize('kind, level', [('offline', 'error'), ('rejected', 'error')])
def test_failed_send_restores_draft(kind, level):
    result = _run_send('  QA-offline-draft  ', kind)
    assert result['value'] == 'QA-offline-draft'
    assert result['height'] == '42px'
    assert result['focused'] is True
    assert result['resets'] == 1
    assert len(result['logs']) == 1
    assert result['logs'][0][0] == level
    assert result['logs'][0][1]
    assert result['queued'] == []


@pytest.mark.skipif(not shutil.which('node'), reason='requires Node.js')
def test_successful_send_clears_input():
    result = _run_send('QA-online', 'success')
    assert result['value'] == ''
    assert result['height'] == 'auto'
    assert result['logs'] == []
    assert result['resets'] == 1
