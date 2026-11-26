"""events.event_id UNIQUE 冲突：重复插入拒绝、不覆盖已有事件。

实测现有行为：``append_event`` 直接 INSERT，SQLite 的 UNIQUE 约束由事务包装成
:class:`RuntimeStoreError` 抛出；热表保留首条，payload 不被第二条覆盖。本用例只
固化现有 fail-closed 行为，不改实现；若日后改为显式冲突处理，需同步更新本用例。
"""
import pytest

from oi_core.contracts import RuntimeEvent
from oi_core.storage import SQLiteRuntimeStore
from oi_core.storage_common import RuntimeStoreError


@pytest.fixture
def path(tmp_path):
    return tmp_path / "runtime.sqlite3"


def test_duplicate_event_id_rejected_without_overwriting(path):
    store = SQLiteRuntimeStore(path)
    try:
        store.create_session("s1", {"workspace": "/tmp"})
        store.begin_run("s1", "r1")
        first = RuntimeEvent(
            event_id="e1", session_id="s1", run_id="r1", turn_id="",
            sequence=0, kind="model_started", payload={"v": 1})
        store.append_event(first)

        duplicate = RuntimeEvent(
            event_id="e1", session_id="s1", run_id="r1", turn_id="",
            sequence=0, kind="model_started", payload={"v": 2})
        with pytest.raises(
                RuntimeStoreError,
                match="UNIQUE constraint failed: events.event_id"):
            store.append_event(duplicate)

        rows = store.list_events("s1")
        # run_started（begin_run 同事务）+ 首条探针；重复 event_id 被拒绝，不覆盖首条。
        assert len(rows) == 2
        probe = next(row for row in rows if row["event_id"] == "e1")
        assert probe["payload"] == {"v": 1}
    finally:
        store.close()
