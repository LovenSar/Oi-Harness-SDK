"""The chat rail shows the current session and nothing else."""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness" / "tools"))
import local_chat_page  # noqa: E402

HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
function makeElement() {
  return {
    textContent: '', className: '', style: {}, children: [],
    classList: {add() {}, remove() {}, toggle() {}},
    append(...items) { this.children.push(...items); },
    replaceChildren() { this.children = []; },
    addEventListener() {},
  };
}
const box = makeElement();
const context = vm.createContext({
  console,
  document: {createElement: () => makeElement()},
  STATUS_COLORS: {idle: '#8b949e', running: '#d29922'},
  STATUS_LABELS: {idle: '空闲', running: '运行中', needs_reconciliation: '待核对'},
  sessionsBox: box,
  selectSession: () => {},
});
vm.runInContext(`
  let viewing = 'active-1';
  let activeSession = 'active-1';
  let lastActiveSession = 'active-1';
  let readOnly = false;
  let lastSessions = [];
`, context);
vm.runInContext(fs.readFileSync('nav.js', 'utf8'), context);
function textsOf(node) {
  let out = node.textContent || '';
  for (const child of node.children || []) out += ' ' + textsOf(child);
  return out;
}
vm.runInContext(`
  renderSessions([
    {session_id: 'active-1', status: 'idle'},
    {session_id: 'old-2', status: 'needs_reconciliation'},
    {session_id: 'old-3', status: 'idle'},
  ]);
`, context);
const texts = box.children.map((item) => textsOf(item));
if (box.children.length !== 2)
  throw new Error('only the current session and an interrupted one belong here');
if (!texts[0].includes('active-1'))
  throw new Error('the current session must be shown');
if (!texts[1].includes('old-2') || !texts[1].includes('--resume'))
  throw new Error('an interrupted session must say how to take it over');
if (texts.join(' ').includes('old-3'))
  throw new Error('a finished session must not be listed');
"""


class SessionSummaryTests(unittest.TestCase):
    def test_the_rail_has_no_session_card_list(self):
        page = local_chat_page.PAGE
        self.assertIn('id="sessions"', page)
        self.assertNotIn('session-list', page)
        self.assertNotIn("session-item", page)
        self.assertNotIn("refreshSessionsBtn", page)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_only_the_current_and_an_interrupted_session_are_shown(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "nav.js").write_text(
                local_chat_page.NAV_JS, encoding="utf-8")
            (root / "harness.js").write_text(HARNESS, encoding="utf-8")
            result = subprocess.run(
                ["node", "harness.js"], cwd=root,
                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
