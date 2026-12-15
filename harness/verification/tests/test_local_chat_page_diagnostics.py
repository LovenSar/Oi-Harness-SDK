"""Diagnostic surfaces rendered by the local chat trajectory view."""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness" / "tools"))
import local_chat_page
import local_chat_web


NAV_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const context = vm.createContext({
  fetch: async () => ({ok: true, json: async () => ({active: 'new', sessions: []})}),
  renderSessions: () => {},
  setComposerEnabled: () => {},
  updateSessionHint: () => {},
});
vm.runInContext(`
  let viewing = 'old';
  let activeSession = 'old';
  let lastActiveSession = 'old';
`, context);
vm.runInContext(fs.readFileSync('nav.js', 'utf8'), context);
vm.runInContext('renderSessions = () => {}; setComposerEnabled = () => {}; updateSessionHint = () => {};', context);
(async () => {
  await vm.runInContext('refreshSessions()', context);
  if (vm.runInContext('viewing', context) !== 'new')
    throw new Error('did not follow the restarted active session');
  vm.runInContext("viewing = 'history'; activeSession = 'new'; lastActiveSession = 'new'", context);
  await vm.runInContext('refreshSessions()', context);
  if (vm.runInContext('viewing', context) !== 'history')
    throw new Error('pulled the user out of a historical session');
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""


class LocalChatPageDiagnosticsTests(unittest.TestCase):
    def test_page_exposes_diagnostic_containers_and_filters(self):
        page = local_chat_web.PAGE
        for needle in ('id="diagSummary"', 'id="diagPanel"', 'id="diagList"',
                       'id="diagErrorsOnly"', 'data-filter="ctf"',
                       'data-filter="context"'):
            with self.subTest(needle=needle):
                self.assertIn(needle, page)

    def test_trajectory_script_defines_diagnostic_renderers(self):
        for name in ("function buildDiagnostics", "function renderDiagnostics",
                     "function renderDiagSummary", "function renderRunSummary",
                     "function renderRunTimebar"):
            with self.subTest(name=name):
                self.assertIn(name, local_chat_page.TRAJ_JS)
                self.assertIn(name, local_chat_web.PAGE)

    def test_raw_table_has_level_and_duration_columns(self):
        page = local_chat_web.PAGE
        self.assertIn("<th>级别</th><th>轮/步</th>", page)
        self.assertIn("<th>耗时</th>", page)
        self.assertIn("cell.colSpan = 7;", page)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_javascript_assets_parse(self):
        source = (local_chat_page.PAGE_JS + local_chat_page.NAV_JS
                  + local_chat_page.ROUTER_JS + local_chat_page.CTF_TRACE_JS
                  + local_chat_page.CTF_FLOW_JS + local_chat_page.TRAJ_JS)
        with tempfile.TemporaryDirectory() as temporary:
            script = Path(temporary) / "local_chat_page.js"
            script.write_text(source, encoding="utf-8")
            result = subprocess.run(
                ["node", "--check", str(script)],
                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_restarted_console_follows_the_new_active_session(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "nav.js").write_text(
                local_chat_page.NAV_JS, encoding="utf-8")
            (root / "nav_harness.js").write_text(NAV_HARNESS, encoding="utf-8")
            result = subprocess.run(
                ["node", "nav_harness.js"], cwd=root,
                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_command_of_recovers_truncated_argument_previews(self):
        source = local_chat_page.TRAJ_JS
        start = source.index("function commandOf")
        depth = 0
        end = None
        for index in range(source.index("{", start), len(source)):
            if source[index] == "{":
                depth += 1
            elif source[index] == "}":
                depth -= 1
                if depth == 0:
                    end = index + 1
                    break
        self.assertIsNotNone(end)
        harness = source[start:end] + """
const cases = [
  ['{"command": "ls -la"}', "ls -la"],
  ['{"command": "cd /tmp; curl -sS -o /tmp/x http://a… (+20 chars)',
   "cd /tmp; curl -sS -o /tmp/x http://a… (+20 chars)"],
  ['{"url": "http://x/y", "method": "GET"}', "http://x/y"],
  ['{"commands": [{"command": "id", "label": "one"}, "hostname"]}',
   "one: id; cmd2: hostname"]
];
for (const [preview, want] of cases) {
  const got = commandOf({arguments_preview: preview});
  if (got !== want) { console.error(JSON.stringify([preview, got, want])); process.exit(1); }
}
"""
        with tempfile.TemporaryDirectory() as temporary:
            script = Path(temporary) / "command_of.js"
            script.write_text(harness, encoding="utf-8")
            result = subprocess.run(
                ["node", str(script)],
                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
