"""Tests and negative mutation checks for `harness/tools/arch_guard.py`."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from harness.tools import arch_guard  # noqa: E402


def _write(root: Path, rel: str, content: str) -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _seed_valid_ci_and_docs(root: Path) -> None:
    """Create a minimal valid `.github/workflows/verify.yml` and `harness/tools/deployment/validate.py`."""
    (root / "harness" / "verification" / "tests").mkdir(parents=True, exist_ok=True)
    (root / "harness" / "legacy_apps" / "brain" / "tests").mkdir(parents=True, exist_ok=True)
    _write(root, "harness/verification/tests/frontend.test.cjs", "// test\n")
    _write(root, "harness/verification/tests/lab_frontend.test.cjs", "// test\n")
    for stem in ("app", "autonomy", "lab"):
        _write(root, f"harness/legacy_apps/brain/aovs/static/{stem}.js", "// static\n")
    _write(
        root,
        ".github/workflows/verify.yml",
        (
            "jobs:\n"
            "  test:\n"
            "    name: pytest on ${{ matrix.os }}\n"
            "    steps:\n"
            "      - run: python -m pytest harness/verification/tests/ harness/legacy_apps/brain/tests -q\n"
            "      - run: python -m unittest discover -s harness/legacy_apps/brain/tests -p test_ctfy.py -v\n"
        ),
    )
    _write(
        root,
        "harness/tools/deployment/validate.py",
        (
            "from pathlib import Path\n"
            "ROOT = Path(__file__).resolve().parents[1]\n"
            "TESTS = ['harness/verification/tests/frontend.test.cjs', 'harness/verification/tests/lab_frontend.test.cjs']\n"
            "for p in (ROOT / 'harness' / 'legacy_apps' / 'brain' / 'aovs' / 'static').glob('*.js'):\n"
            "    pass\n"
            "REQUIRED = {'syntax-app', 'syntax-autonomy', 'syntax-lab'}\n"
        ),
    )


class ArchGuardTests(unittest.TestCase):
    """Verify all 7 L2 architecture rules, ratchet behavior, and real repo status."""

    def make_repo(self) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        _seed_valid_ci_and_docs(root)
        return root

    def test_real_repository_passes_and_cli_json_is_valid(self) -> None:
        report = arch_guard.evaluate_repo(REPO_ROOT)
        self.assertTrue(report["passed"], msg=json.dumps(report["violations"], indent=2))
        self.assertEqual(report["violations"], [])
        self.assertEqual(set(report["rules_checked"]), set(arch_guard.RULES))

        # Every ratcheted file count must stay at or below its recorded cap.
        for rule_name, entries in report["ratcheted"].items():
            for rel, counts in entries.items():
                self.assertLessEqual(
                    counts["count"],
                    counts["max"],
                    msg=f"Ratchet exceeded in {rule_name} -> {rel}: {counts}",
                )

        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "harness" / "tools" / "arch_guard.py"), "--json"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)
        cli_report = json.loads(proc.stdout)
        self.assertTrue(cli_report["passed"])
        self.assertEqual(cli_report["violations"], [])

    def test_core_scans_fail_when_source_tree_is_missing_or_empty(self) -> None:
        root = self.make_repo()
        for empty_dir in (False, True):
            if empty_dir:
                (root / arch_guard.CORE_SOURCE_DIR).mkdir(parents=True)
            report = arch_guard.evaluate_repo(
                root, ratchet={}, rules=["oi_core_isolation", "oi_core_domain_leak"])
            self.assertFalse(report["passed"])
            self.assertEqual(len(report["violations"]), 2)
            self.assertTrue(all("missing or empty" in item["detail"]
                                for item in report["violations"]))

    def test_oi_core_isolation_catches_forbidden_imports_and_allows_relative(self) -> None:
        root = self.make_repo()
        _write(
            root,
            "harness/src/oi_core/clean.py",
            "import json\nfrom . import helper\nfrom ..other import item\n",
        )
        _write(
            root,
            "harness/src/oi_core/bad.py",
            "import json\nimport harness.tools.local_chat\nfrom harness.legacy_apps.brain.aovs import store\n",
        )
        report = arch_guard.evaluate_repo(root, ratchet={}, rules=["oi_core_isolation"])
        self.assertFalse(report["passed"])
        locs = [(v["location"], v["detail"]) for v in report["violations"]]
        self.assertEqual(
            locs,
            [
                ("harness/src/oi_core/bad.py:2", "forbidden import 'harness.tools.local_chat'"),
                ("harness/src/oi_core/bad.py:3", "forbidden from-import 'harness.legacy_apps.brain.aovs'"),
            ],
        )

    def test_oi_core_domain_leak_catches_all_tokens_without_trailing_boundary(self) -> None:
        root = self.make_repo()
        _write(
            root,
            "harness/src/oi_core/leaks.py",
            (
                "# clean line\n"
                "ENV_A = 'CHAMPION_TIMEOUT'\n"
                "ENV_B = 'CTFY_BASE_URL'\n"
                "ENV_C = 'CTF_REPLAN_MAX'\n"
                "PATH_D = 'TPCTF-Agent'\n"
            ),
        )
        report = arch_guard.evaluate_repo(root, ratchet={}, rules=["oi_core_domain_leak"])
        self.assertFalse(report["passed"])
        self.assertEqual(
            [v["location"] for v in report["violations"]],
            [
                "harness/src/oi_core/leaks.py:2",
                "harness/src/oi_core/leaks.py:3",
                "harness/src/oi_core/leaks.py:4",
                "harness/src/oi_core/leaks.py:5",
            ],
        )

    def test_agent_runtime_freeze_catches_new_defs_and_allows_shims(self) -> None:
        root = self.make_repo()
        _write(
            root,
            "harness/src/agent_runtime/shim.py",
            "from oi_core.engine import run_loop\nALIAS = run_loop\n",
        )
        _write(
            root,
            "harness/src/agent_runtime/added.py",
            (
                "def sync_fn():\n    pass\n\n"
                "async def async_fn():\n    pass\n\n"
                "class AddedCls:\n    pass\n"
            ),
        )
        report = arch_guard.evaluate_repo(root, ratchet={}, rules=["agent_runtime_freeze"])
        self.assertFalse(report["passed"])
        self.assertEqual(
            [v["location"] for v in report["violations"]],
            [
                "harness/src/agent_runtime/added.py:1",
                "harness/src/agent_runtime/added.py:4",
                "harness/src/agent_runtime/added.py:7",
            ],
        )

    def test_raw_urlopen_ban_catches_calls_and_skips_excluded_dirs(self) -> None:
        root = self.make_repo()
        _write(
            root,
            "prod/http_client.py",
            (
                "import urllib.request\n"
                "from urllib.request import urlopen as raw_open\n"
                "urllib.request.urlopen('http://example.com')\n"
                "client.urlopen('http://example.com')\n"
                "raw_open('http://example.com')\n"
            ),
        )
        for ignored in (
            "tests/test_http.py",
            "harness/legacy_apps/brain/tests/test_http.py",
            "knowledge/sample.py",
            "vendor/lib.py",
            "_temp/reindent.py",
            "backups/snapshot.py",
            ".imported/legacy.py",
            "docs/work/artifacts/sample.py",
            "docs/archive/sample.py",
            "harness/docs/work/artifacts/sample.py",
            "harness/docs/archive/sample.py",
            "harness/tools/arch_guard.py",
        ):
            _write(root, ignored, "import urllib.request\nurllib.request.urlopen('http://x')\n")
        # Ignored temporary scripts can be malformed and must not be parsed.
        _write(root, "_temp/reindent.py", "def broken(:\n")

        report = arch_guard.evaluate_repo(root, ratchet={}, rules=["raw_urlopen_ban"])
        self.assertFalse(report["passed"])
        self.assertEqual(
            [v["location"] for v in report["violations"]],
            [
                "prod/http_client.py:3",
                "prod/http_client.py:4",
                "prod/http_client.py:5",
            ],
        )

    def test_raw_sqlite_connect_ban_catches_calls_and_aliases(self) -> None:
        root = self.make_repo()
        _write(
            root,
            "prod/db.py",
            (
                "import sqlite3\n"
                "import sqlite3 as sq\n"
                "from sqlite3 import connect as sq_connect\n"
                "sqlite3.connect(':memory:')\n"
                "sq.connect(':memory:')\n"
                "sq_connect(':memory:')\n"
            ),
        )
        _write(root, "tests/test_db.py", "import sqlite3\nsqlite3.connect(':memory:')\n")
        _write(root, "harness/legacy_apps/brain/tests/test_db.py", "import sqlite3\nsqlite3.connect(':memory:')\n")
        _write(root, "harness/src/oi_core/storage/sqlite_util.py", "import sqlite3\nsqlite3.connect(':memory:')\n")

        report = arch_guard.evaluate_repo(root, ratchet={}, rules=["raw_sqlite_connect_ban"])
        self.assertFalse(report["passed"])
        self.assertEqual(
            [v["location"] for v in report["violations"]],
            [
                "prod/db.py:4",
                "prod/db.py:5",
                "prod/db.py:6",
            ],
        )

    def test_no_hardcoded_platform_submit_catches_endpoints(self) -> None:
        root = self.make_repo()
        _write(
            root,
            "prod/submit.py",
            (
                "URL_A = '/api/v1/submissions'\n"
                "URL_B = '/api/v1/qa/submissions'\n"
            ),
        )
        _write(root, "tests/test_submit.py", "URL = '/api/v1/submissions'\n")

        report = arch_guard.evaluate_repo(root, ratchet={}, rules=["no_hardcoded_platform_submit"])
        self.assertFalse(report["passed"])
        self.assertEqual(
            [v["location"] for v in report["violations"]],
            [
                "prod/submit.py:1",
                "prod/submit.py:2",
            ],
        )

    def test_ci_and_doc_refs_catches_missing_ci_dir_and_validate_assets(self) -> None:
        root = self.make_repo()
        clean = arch_guard.evaluate_repo(root, ratchet={}, rules=["ci_and_doc_refs"])
        self.assertTrue(clean["passed"], msg=clean)

        # Missing test dir in verify.yml
        _write(
            root,
            ".github/workflows/verify.yml",
            "jobs:\n  test:\n    steps:\n      - run: python -m pytest harness/verification/tests/ missing_suite/tests -q\n",
        )
        # Missing frontend test and static js asset referenced by validate.py
        (root / "harness" / "verification" / "tests" / "lab_frontend.test.cjs").unlink()
        (root / "harness" / "legacy_apps" / "brain" / "aovs" / "static" / "app.js").unlink()

        report = arch_guard.evaluate_repo(root, ratchet={}, rules=["ci_and_doc_refs"])
        self.assertFalse(report["passed"])
        locs = {v["location"]: v["detail"] for v in report["violations"]}
        self.assertIn(".github/workflows/verify.yml:4", locs)
        self.assertIn("missing_suite/tests", locs[".github/workflows/verify.yml:4"])
        self.assertIn("harness/verification/tests/lab_frontend.test.cjs", "\n".join(locs.values()))
        self.assertIn("harness/legacy_apps/brain/aovs/static/app.js", "\n".join(locs.values()))

    def test_ratchet_allows_shrinking_but_rejects_growth_and_new_files(self) -> None:
        root = self.make_repo()
        ratchet = {
            "oi_core_domain_leak": {
                "harness/src/oi_core/legacy.py": 2,
                "harness/src/oi_core/deleted.py": 1,
            }
        }
        # Shrunk from 2 -> 1 and deleted file 1 -> 0: should PASS.
        _write(root, "harness/src/oi_core/legacy.py", "X = 'CHAMPION_ONE'\n")
        shrunk = arch_guard.evaluate_repo(root, ratchet=ratchet, rules=["oi_core_domain_leak"])
        self.assertTrue(shrunk["passed"])

        # Growing legacy.py from 2 -> 3: should FAIL.
        _write(
            root,
            "harness/src/oi_core/legacy.py",
            "A = 'CHAMPION_1'\nB = 'CHAMPION_2'\nC = 'CHAMPION_3'\n",
        )
        grown = arch_guard.evaluate_repo(root, ratchet=ratchet, rules=["oi_core_domain_leak"])
        self.assertFalse(grown["passed"])
        self.assertEqual(len(grown["violations"]), 3)
        self.assertEqual(grown["violations"][0]["count"], 3)
        self.assertEqual(grown["violations"][0]["ratchet_max"], 2)

        # CLI exits non-zero when a brand-new unratcheted file violates a rule.
        _write(root, "harness/src/oi_core/brand_new.py", "import tools\n")
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "harness" / "tools" / "arch_guard.py"),
                "--root",
                str(root),
                "--rule",
                "oi_core_isolation",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("harness/src/oi_core/brand_new.py:1", proc.stdout)


if __name__ == "__main__":
    unittest.main()
