"""Resolve the repository knowledge root without breaking standalone fixtures."""
from pathlib import Path


def knowledge_dir(root: Path) -> Path:
    migrated = root / "harness" / "knowledge"
    return migrated if migrated.is_dir() else root / "knowledge"


DEFAULT_KNOWLEDGE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_INDEX = DEFAULT_KNOWLEDGE_DIR / "index" / "knowledge.sqlite3"
