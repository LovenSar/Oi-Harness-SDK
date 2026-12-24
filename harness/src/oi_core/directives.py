"""Operator directive sources for the kernel.

The router mailbox is a platform capability. A local run has no mailbox, so
the null source returns an empty list instead of raising.
"""
from __future__ import annotations

from typing import Any, Mapping, Protocol


class DirectiveSource(Protocol):
    def read(self) -> list[str]:
        ...


class NullDirectiveSource:
    def read(self) -> list[str]:
        return []


class MailboxDirectiveSource:
    """Read operator_directive payloads from one mailbox, once per message."""

    def __init__(self, store_factory: Any, db_path: str, mailbox_id: str,
                 cursor: dict[str, int], *, limit: int = 20):
        self._store_factory = store_factory
        self._db_path = db_path
        self._mailbox_id = mailbox_id
        self._cursor = cursor
        self._limit = limit

    def read(self) -> list[str]:
        cursor = int(self._cursor.get(self._mailbox_id, 0))
        try:
            store = self._store_factory(self._db_path)
            try:
                page = store.poll(self._mailbox_id, after=cursor,
                                  limit=self._limit)
            finally:
                store.close()
        except Exception:
            return []
        self._cursor[self._mailbox_id] = int(page.get("cursor") or cursor)
        texts = []
        for message in page.get("messages", ()):
            payload = message.get("payload")
            if not isinstance(payload, Mapping):
                continue
            if not str(payload.get("operator_directive") or "").strip():
                continue
            text = str(payload.get("text") or "").strip()
            if text:
                texts.append(text)
        return texts


class LocalFileDirectiveSource:
    """Local runs read and consume one directive per line from a work-dir file."""

    def __init__(self, path):
        self._path = path

    def read(self) -> list[str]:
        try:
            lines = self._path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        texts = [line.strip() for line in lines if line.strip()]
        if texts:
            try:
                self._path.write_text("", encoding="utf-8")
            except OSError:
                pass
        return texts


def select_directive_source(store_factory: Any, *,
                            db_path: str = "",
                            mailbox_id: str = "",
                            cursor: dict[str, int] | None = None) -> DirectiveSource:
    """Build a mailbox source from explicit adapter-supplied settings."""
    db_path = str(db_path or "").strip()
    mailbox_id = str(mailbox_id or "").strip()
    if not db_path or not mailbox_id or mailbox_id == "commander" or store_factory is None:
        return NullDirectiveSource()
    return MailboxDirectiveSource(store_factory, db_path, mailbox_id,
                                  cursor if cursor is not None else {})
