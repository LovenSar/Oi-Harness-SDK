"""Check the rendered target list as router slots change."""
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.skipif(not shutil.which('node'), reason='requires Node.js')
def test_router_menu_tracks_registered_workers():
    page = Path(__file__).parents[2] / 'tools/web_chat/page_worker.py'
    source = page.read_text(encoding='utf-8')
    render = source[source.index('function renderPopover()'):source.index('function openPopover()')]
    script = render + '''
const assert = require('node:assert/strict');
const nodes = [{id: 'root', role: 'root'}], target = {node: 'root'}, window = {};
let rows = [], selected;
const list = {set textContent(value) { rows = []; }, appendChild(row) { rows.push(row); }};
const $ = () => list, tone = String, seconds = String, stateText = String;
const document = {createElement: () => ({append(dot, label) { this.textContent = label.textContent; }})};
function selectTarget(node) { selected = node.id; }
function check(slots, extra) {
  window.oiRouterSlots = slots;
  renderPopover();
  assert.deepEqual(rows.map(row => row.textContent), ['本会话进程', '主会话', ...extra]);
}
const slots = Array.from({length: 5}, (_, i) => ({worker_id: `worker-${i+1}`, state: 'reserve'}));
check(undefined, []);
check(slots, []);
slots[0].state = 'not_started';
slots[2].state = 'running';
check(slots, ['Router Worker', 'worker-3']);
rows.at(-1).onclick();
assert.equal(selected, 'router:worker-3');
slots[2].state = 'reserve';
check(slots, []);
check([], []);
'''
    subprocess.run(['node', '-'], input=script.encode(), check=True, timeout=10)
