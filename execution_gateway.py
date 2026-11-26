"""A fixed container execution API: callers cannot select mounts, image or network."""
import base64
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from brain.aovs.sandbox import run_python
from brain.aovs.util import safe_workspace_path


def execute(payload):
    if set(payload) - {"code", "timeout_seconds", "files"}:
        raise ValueError("unknown execution fields")
    files = payload.get("files", {})
    if not isinstance(files, dict) or len(files) > 200:
        raise ValueError("invalid workspace files")
    with tempfile.TemporaryDirectory(prefix="aovs-input-") as directory:
        root = Path(directory)
        total = 0
        entries = []
        for relative, encoded in files.items():
            target = safe_workspace_path(root, relative)
            raw = base64.b64decode(encoded, validate=True)
            total += len(raw)
            if total > 4 * 1024 * 1024:
                raise ValueError("execution workspace exceeds 4MB")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            entries.append({"path": relative})
        tools = SimpleNamespace(store=SimpleNamespace(run=lambda _: {"project_id": "snapshot"}),
                                workspace=SimpleNamespace(root=lambda _: root, files=lambda _: entries))
        return run_python(tools, "snapshot", payload.get("code"), payload.get("timeout_seconds", 60))
