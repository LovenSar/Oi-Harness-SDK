"""Recovery and reconcile buttons unlock even when the request itself fails."""
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.skipif(not shutil.which('node'), reason='requires Node.js')
def test_network_failure_reenables_recovery_and_reconcile_buttons():
    page = Path(__file__).parents[2] / 'tools/web_chat/page.py'
    source = page.read_text(encoding='utf-8')
    recover = source[source.index('async function recoverSession()'):
                     source.index('function openReconcile()')]
    reconcile = source[source.index('async function submitReconcile('):
                        source.index('if (recoveryAction) recoveryAction.onclick')]
    script = '''const assert = require('node:assert/strict');
const logs = [];
const recoveryAction = {disabled: false, dataset: {action: 'recover'}};
function addLog(level, message) { logs.push(level + ':' + message); }
async function refresh() {}
globalThis.fetch = async () => { throw new TypeError('Failed to fetch'); };
''' + recover + '\n' + reconcile + '''
(async () => {
  await recoverSession();
  assert.equal(recoveryAction.disabled, false);
  assert.match(logs[0], /恢复失败：Failed to fetch/);

  const fields = {
    '.op-outcome': {value: 'completed'},
    '.op-evidence': {value: 'verified by hand'},
    '.op-confirm': {checked: true},
  };
  const form = {querySelector: (selector) => fields[selector]};
  const button = {disabled: false};
  await submitReconcile({run_id: 'r1', call_id: 'c1'}, form, button);
  assert.equal(button.disabled, false);
  assert.match(logs[1], /对账失败：Failed to fetch/);
  console.log('ok');
})().catch((error) => {
  console.error(error && error.stack ? error.stack : String(error));
  process.exitCode = 1;
});
'''
    subprocess.run(['node', '-'], input=script.encode(), check=True, timeout=10)
