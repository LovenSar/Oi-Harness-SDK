from __future__ import annotations

import unittest

from agent_runtime.gateway_headers import gateway_session_headers


class GatewayHeaderTests(unittest.TestCase):
    SESSION = "session-abc"

    def test_opencode_root_host_gets_a_session_header(self):
        headers = gateway_session_headers(
            "https://opencode.ai/zen/go/v1", self.SESSION)
        self.assertEqual(headers, {"x-opencode-session": self.SESSION})

    def test_opencode_subdomain_gets_a_session_header(self):
        headers = gateway_session_headers(
            "https://api.opencode.ai/zen/go/v1", self.SESSION)
        self.assertEqual(headers, {"x-opencode-session": self.SESSION})

    def test_lookalike_host_is_not_treated_as_opencode(self):
        headers = gateway_session_headers(
            "https://notopencode.ai/v1", self.SESSION)
        self.assertEqual(headers, {})

    def test_deepseek_official_needs_no_extra_header(self):
        headers = gateway_session_headers(
            "https://api.deepseek.com/v1", self.SESSION)
        self.assertEqual(headers, {})

    def test_generic_openai_compatible_host_needs_no_extra_header(self):
        headers = gateway_session_headers(
            "https://api.openai.com/v1", self.SESSION)
        self.assertEqual(headers, {})

    def test_empty_session_id_returns_no_header(self):
        headers = gateway_session_headers("https://opencode.ai/v1", "")
        self.assertEqual(headers, {})

    def test_invalid_url_returns_no_header(self):
        headers = gateway_session_headers("not a url", self.SESSION)
        self.assertEqual(headers, {})


if __name__ == "__main__":
    unittest.main()
