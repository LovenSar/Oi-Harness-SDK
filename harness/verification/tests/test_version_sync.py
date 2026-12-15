"""Tests for three-track versioning sync across pyproject.toml, oi_core, and schemas."""
from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
import re
import sys
import tomllib

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import oi_core  # noqa: E402
from oi_core import (  # noqa: E402
    HARNESS_VERSION,
    SCHEMA_VERSIONS,
    SDK_VERSION,
    version_info,
)
from oi_core.budget import CheckpointedRequestBudget  # noqa: E402
from oi_core.contracts import (  # noqa: E402
    Checkpoint,
    DomainOutcome,
    RequestStatus,
    RunRequest,
    SessionSpec,
)
from oi_core.storage._core import SCHEMA_VERSION as RUNTIME_STORE_SCHEMA_VERSION  # noqa: E402
from oi_core.storage.checkpoints import CHECKPOINT_SCHEMA_VERSION  # noqa: E402
from oi_core.task_driver import checkpoint_document  # noqa: E402
from oi_core.tasks.protocol import SUBTASK_CONTRACT_VERSION  # noqa: E402
from oi_core.versions import (  # noqa: E402
    HARNESS_VERSION as VERSIONS_HARNESS_VERSION,
    SCHEMA_VERSIONS as VERSIONS_SCHEMA_VERSIONS,
    SDK_VERSION as VERSIONS_SDK_VERSION,
    version_info as versions_info,
)
from oi_core.worker import TASK_FILE_CONTRACT_VERSION  # noqa: E402
from harness.tools import arch_guard
from harness.tools.kb import kb_index  # noqa: E402

_SEMVER_RE = re.compile(
    r"^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)


def test_sdk_version_matches_pyproject_and_package_init() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["name"] == "oi-sdk"
    assert pyproject["project"]["version"] == VERSIONS_SDK_VERSION == oi_core.__version__
    assert SDK_VERSION == VERSIONS_SDK_VERSION == "0.2.0"
    assert _SEMVER_RE.match(SDK_VERSION)


def test_harness_version_and_exports_are_synced() -> None:
    assert HARNESS_VERSION == VERSIONS_HARNESS_VERSION == "1.0.0-rc2"
    assert _SEMVER_RE.match(HARNESS_VERSION)
    assert SCHEMA_VERSIONS is VERSIONS_SCHEMA_VERSIONS
    assert version_info is versions_info

    for symbol in (
        "__version__",
        "SDK_VERSION",
        "HARNESS_VERSION",
        "SCHEMA_VERSIONS",
        "version_info",
    ):
        assert symbol in oi_core.__all__
        assert hasattr(oi_core, symbol)

    info = version_info()
    assert info["sdk_version"] == SDK_VERSION
    assert info["harness_version"] == HARNESS_VERSION
    assert info["schema_versions"] == SCHEMA_VERSIONS
    info["schema_versions"]["__mutated__"] = 999
    assert "__mutated__" not in SCHEMA_VERSIONS


def test_schema_versions_match_real_code_constants() -> None:
    manifest = json.loads((REPO_ROOT / "MANIFEST.json").read_text(encoding="utf-8"))
    assert SCHEMA_VERSIONS["manifest"] == manifest["schema"]
    assert SCHEMA_VERSIONS["runtime_store"] == RUNTIME_STORE_SCHEMA_VERSION

    doc = checkpoint_document(None, None)
    chk = Checkpoint(schema_version=CHECKPOINT_SCHEMA_VERSION, message_position=0)
    assert SCHEMA_VERSIONS["checkpoint"] == CHECKPOINT_SCHEMA_VERSION
    assert SCHEMA_VERSIONS["checkpoint"] == doc["schema_version"]
    assert SCHEMA_VERSIONS["checkpoint"] == chk.schema_version

    assert SCHEMA_VERSIONS["subtask_contract"] == SUBTASK_CONTRACT_VERSION
    assert SCHEMA_VERSIONS["worker_task_file"] == TASK_FILE_CONTRACT_VERSION
    assert SCHEMA_VERSIONS["budget_accounting"] == CheckpointedRequestBudget.ACCOUNTING_VERSION

    outcome = DomainOutcome(
        domain="test",
        task_id="t1",
        status="not_evaluated",
        authority="runtime",
    )
    spec = SessionSpec(
        domain="test",
        workspace="/tmp",
        model_config_id="cfg",
        model_config_fingerprint=hashlib.sha256(b"cfg").hexdigest(),
        policy_version="1",
        capabilities=(),
        config_version="1",
    )
    req = RunRequest(
        request_id="req-1",
        session_id="sess-1",
        operation="send",
        input_text="hello",
    )
    status = RequestStatus(
        request_id="req-1",
        authority="runtime",
        owner_id="owner-1",
        phase="running",
    )
    assert SCHEMA_VERSIONS["domain_outcome"] == outcome.contract_version
    assert SCHEMA_VERSIONS["session_spec"] == spec.contract_version
    assert SCHEMA_VERSIONS["run_request"] == req.contract_version
    assert SCHEMA_VERSIONS["request_status"] == status.contract_version

    node_schema = json.loads(
        (REPO_ROOT / "harness" / "knowledge" / "schemas" / "node.schema.json").read_text(encoding="utf-8")
    )
    assert SCHEMA_VERSIONS["kb_index"] == node_schema["properties"]["schema_version"]["default"]
    assert "CREATE TABLE IF NOT EXISTS docs" in kb_index.SCHEMA
    assert "CREATE VIRTUAL TABLE IF NOT EXISTS chunks" in kb_index.SCHEMA
    assert SCHEMA_VERSIONS["trace_event"] == 1
    assert SCHEMA_VERSIONS["approval_receipt"] == 1


def test_versions_module_is_pure_stdlib_and_arch_clean() -> None:
    versions_path = REPO_ROOT / "harness" / "src" / "oi_core" / "versions.py"
    tree = ast.parse(versions_path.read_text(encoding="utf-8"), filename=str(versions_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".", 1)[0] in sys.stdlib_module_names
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0 and node.module is not None
            assert node.module.split(".", 1)[0] in sys.stdlib_module_names

    report = arch_guard.evaluate_repo(
        REPO_ROOT,
        rules=["oi_core_isolation", "oi_core_domain_leak"],
    )
    assert report["passed"], report["violations"]


def test_env_example_and_compose_match_version() -> None:
    expected = HARNESS_VERSION
    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    compose_yaml = (REPO_ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert f"VERSION={expected}" in env_example
    assert f"${{VERSION:-{expected}}}" in compose_yaml


def test_brain_aovs_util_imports_and_writes_without_oi_core(tmp_path) -> None:
    import os
    import subprocess

    brain_dir = REPO_ROOT / "harness" / "legacy_apps" / "brain"
    env = {
        k: v for k, v in os.environ.items()
        if k != "PYTHONPATH"
    }
    env["PYTHONPATH"] = str(brain_dir)
    out_file = tmp_path / "standalone.json"
    code = (
        "import json, sys, pathlib, builtins; "
        "orig_import = builtins.__import__; "
        "builtins.__import__ = lambda name, *a, **kw: (_ for _ in ()).throw(ImportError(name)) "
        "if name == 'oi_core' or name.startswith('oi_core.') else orig_import(name, *a, **kw); "
        "from aovs.util import atomic_json; "
        "p = pathlib.Path(sys.argv[1]); "
        "atomic_json(p, {'ok': True, 'count': 2}); "
        "print(json.dumps(json.loads(p.read_text(encoding='utf-8')), sort_keys=True))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code, str(out_file)],
        cwd=str(brain_dir),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == {"count": 2, "ok": True}
