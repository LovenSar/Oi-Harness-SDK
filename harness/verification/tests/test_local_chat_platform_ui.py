"""The CTF Mode panel asks for platform settings and starts the router."""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "harness" / "tools"))

import local_chat_page  # noqa: E402

HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const elements = new Map();
function makeElement(id) {
  return {
    id, value: '', hidden: false, textContent: '', listeners: {}, dataset: {},
    addEventListener(name, fn) { this.listeners[name] = fn; },
    classList: {
      _set: new Set(),
      toggle(name, force) {
        const on = force === undefined ? !this._set.has(name) : !!force;
        if (on) this._set.add(name); else this._set.delete(name);
        return on;
      },
      contains(name) { return this._set.has(name); },
      add(name) { this._set.add(name); },
      remove(name) { this._set.delete(name); },
    },
    replaceChildren() {}, append() {}, appendChild() {},
  };
}
const context = vm.createContext({
  URLSearchParams,
  console,
  document: {
    querySelector(selector) {
      const id = String(selector).replace('#', '');
      if (!elements.has(id)) elements.set(id, makeElement(id));
      return elements.get(id);
    },
    createElement() { return makeElement('created'); },
  },
  fetch: async () => ({ok: true, json: async () => ({ok: true})}),
  setInterval: () => 0,
  clearInterval: () => {},
  setTimeout: () => 0,
});
vm.runInContext(fs.readFileSync('router.js', 'utf8'), context);
vm.runInContext(`
  renderRouterPlatform({configured: false, missing: ['CTFY_TOKEN'],
                         base_url: 'https://ctfy.example'}, {});
  if (document.querySelector('#routerPlatformSetup').hidden)
    throw new Error('the setup form must show when the platform is unconfigured');
  if (document.querySelector('#routerPlatformUrl').value !== 'https://ctfy.example')
    throw new Error('the platform url must be prefilled');
  if (!document.querySelector('#routerPlatformMissing').textContent.includes('CTFY_TOKEN'))
    throw new Error('the missing settings must be named');
  if (document.querySelector('#routerStart').hidden !== true)
    throw new Error('the start button stays hidden without a configuration');
  if (document.querySelector('#routerEnvEditor').hidden !== false)
    throw new Error('the environment editor must be reachable');

  renderRouterPlatform({configured: true}, {running: false});
  if (document.querySelector('#routerEnvEditor').hidden !== false)
    throw new Error('the environment editor stays reachable once configured');
  if (document.querySelector('#routerPlatformSetup').hidden !== true)
    throw new Error('the setup form must hide once the platform is configured');
  if (document.querySelector('#routerStart').hidden !== false)
    throw new Error('the start button must show while the router is stopped');

  renderRouterPlatform({configured: true}, {running: true});
  if (document.querySelector('#routerStart').hidden !== true)
    throw new Error('the start button must hide while the router runs');
  if (!document.querySelector('[data-view=router]').classList.contains('live'))
    throw new Error('the CTF Mode tab must pulse while the router runs');
`, context);
(async () => {
  let posted = null;
  context.fetch = async (url, options) => {
    posted = {url, options};
    return {ok: true, json: async () => ({ok: true})};
  };
  vm.runInContext('refreshRouter = async () => {};', context);
  const result = await vm.runInContext(`(async () => {
    document.querySelector('#routerPlatformToken').value = 'secret-token';
    document.querySelector('#routerCompetitionId').value = 'comp-1';
    document.querySelector('#routerPlatformUrl').value = 'https://ctfy.example';
    await submitRouterPlatform();
    return {
      token: document.querySelector('#routerPlatformToken').value,
      message: document.querySelector('#routerPlatformMessage').textContent,
    };
  })()`, context);
  if (!posted || posted.url !== '/api/router/platform')
    throw new Error('the settings must be posted to the platform endpoint');
  const body = JSON.parse(posted.options.body);
  if (body.token !== 'secret-token' || body.competition !== 'comp-1')
    throw new Error('the form must post the entered settings');
  if (result.token !== '')
    throw new Error('the token field must be cleared after saving');
  if (!result.message.includes('已保存'))
    throw new Error('the operator must see that the settings were saved');
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""


class PlatformSetupPanelTests(unittest.TestCase):
    def test_page_offers_the_platform_form(self):
        page = local_chat_page.PAGE
        self.assertIn('id="routerPlatformSetup"', page)
        self.assertIn('id="routerPlatformToken"', page)
        self.assertIn('id="routerPlatformUrl"', page)
        self.assertIn('id="routerCompetitionId"', page)
        self.assertIn('id="routerPlatformSave"', page)
        self.assertIn('id="routerStart"', page)
        self.assertIn('id="routerEnvEditor"', page)
        self.assertIn('id="routerEnvList"', page)
        self.assertIn('id="routerEnvSave"', page)
        self.assertIn('<details id="routerEnvEditor"', page)
        self.assertIn("比赛链接或赛事 ID", page)

    def test_router_script_posts_to_the_platform_endpoints(self):
        script = local_chat_page.ROUTER_JS
        self.assertIn('"/api/router/platform"', script)
        self.assertIn('"/api/router/start"', script)
        self.assertIn('"/api/env"', script)
        self.assertIn("renderRouterPlatform", script)

    def test_the_ctf_mode_tab_pulses_while_the_router_runs(self):
        page = local_chat_page.PAGE
        self.assertIn("@keyframes ctfLivePulse", page)
        self.assertIn(".view-tab.live", page)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_panel_shows_the_form_and_saves_the_settings(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "router.js").write_text(
                local_chat_page.ROUTER_JS, encoding="utf-8")
            (root / "harness.js").write_text(HARNESS, encoding="utf-8")
            result = subprocess.run(
                ["node", "harness.js"], cwd=root,
                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
