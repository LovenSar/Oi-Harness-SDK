"""Versioned SQLite search for the audit's synthetic Markdown manuals."""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
from contextlib import closing
from dataclasses import asdict, dataclass
from typing import Callable, Iterable


_SECTION = re.compile(r"^## +(.+)$")
_SYMBOL = re.compile(r"`([^`]+)`")
_FENCE = "```"


@dataclass(frozen=True)
class Manual:
    document: str
    version: str
    markdown: str


@dataclass(frozen=True)
class Fragment:
    document: str
    version: str
    section: str
    line: int
    text: str
    symbols: tuple[str, ...]

    @property
    def key(self) -> str:
        return f"{self.document}#{self.section}"


def sections(manual: Manual, max_chars: int = 1200) -> tuple[Fragment, ...]:
    fragments = []
    section, start, body = "", 0, []
    in_code = False

    def finish() -> None:
        text = "\n".join(body).strip()
        if len(text) > max_chars:
            raise ValueError(f"section exceeds budget: {section}")
        symbols = tuple(symbol for line in body if line.startswith("Symbols:")
                        for symbol in _SYMBOL.findall(line))
        fragments.append(Fragment(manual.document, manual.version, section, start, text, symbols))

    for number, line in enumerate(manual.markdown.splitlines(), 1):
        heading = _SECTION.match(line) if not in_code else None
        if heading:
            if section:
                finish()
            section, start, body = heading[1].strip(), number, [line]
        elif section:
            body.append(line)
        elif line.strip():
            raise ValueError("expected a level-two heading before section content")
        if line.startswith(_FENCE):
            in_code = not in_code
    if in_code or not section:
        raise ValueError("manual is empty or contains an open fence")
    finish()
    return tuple(fragments)


@dataclass(frozen=True)
class ManualSnapshot:
    build_id: str
    fragments: tuple[Fragment, ...]
    _image: bytes

    @classmethod
    def build(cls, manuals: Iterable[Manual], *,
              after_first: Callable[[], None] | None = None) -> ManualSnapshot:
        if not all(hasattr(sqlite3.Connection, method) for method in ("serialize", "deserialize")):
            raise RuntimeError("SQLite snapshot serialization is unavailable")
        fragments = tuple(sorted((piece for manual in manuals for piece in sections(manual)),
                                 key=lambda piece: (piece.document, piece.version, piece.line)))
        keys = {(piece.key, piece.version) for piece in fragments}
        if not fragments or len(keys) != len(fragments):
            raise ValueError("manual index requires unique, non-empty sections")
        encoded = json.dumps([asdict(piece) for piece in fragments], sort_keys=True).encode()
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE VIRTUAL TABLE fragments USING fts5(text, version UNINDEXED)")
            with db:
                for rowid, piece in enumerate(fragments, 1):
                    db.execute("INSERT INTO fragments(rowid, text, version) VALUES (?, ?, ?)",
                               (rowid, piece.text, piece.version))
                    if rowid == 1 and after_first is not None:
                        after_first()
            image = db.serialize()
        return cls(hashlib.sha256(encoded).hexdigest(), fragments, image)

    def exact(self, query: str, version: str, limit: int) -> tuple[Fragment, ...]:
        return tuple(piece for piece in self.fragments
                     if piece.version == version and query in piece.symbols)[:limit]

    def lexical(self, query: str, version: str, limit: int) -> tuple[Fragment, ...]:
        terms = re.findall(r"[^\W_]+", query, flags=re.UNICODE)
        if not terms:
            return ()
        expression = " OR ".join(f'"{term}"' for term in dict.fromkeys(terms))
        with closing(sqlite3.connect(":memory:")) as db:
            db.deserialize(self._image)
            db.execute("PRAGMA query_only = ON")
            rows = db.execute(
                "SELECT rowid FROM fragments WHERE fragments MATCH ? AND version = ? "
                "ORDER BY rank, rowid LIMIT ?", (expression, version, limit),
            )
            return tuple(self.fragments[rowid - 1] for (rowid,) in rows)

    def vector(self, query: tuple[float, ...], version: str, limit: int,
               vectors: dict[str, tuple[float, ...]]) -> tuple[Fragment, ...]:
        ranks = []
        for piece in self.fragments:
            if piece.version != version:
                continue
            distance = math.dist(query, vectors[piece.key])
            ranks.append((distance, piece.key, piece))
        return tuple(piece for _, _, piece in sorted(ranks)[:limit])

    def references(self, pieces: Iterable[Fragment]) -> list[dict]:
        references = []
        for piece in pieces:
            if piece not in self.fragments:
                raise ValueError("section does not belong to this build")
            references.append({"build_id": self.build_id, "document": piece.document,
                               "section": piece.section, "version": piece.version,
                               "line": piece.line})
        return references


class PublishedManuals:
    def __init__(self, first: ManualSnapshot):
        self._snapshot = first
        self._lock = threading.Lock()

    def read(self) -> ManualSnapshot:
        with self._lock:
            return self._snapshot

    def update(self, manuals: Iterable[Manual], *,
               after_first: Callable[[], None] | None = None) -> ManualSnapshot:
        with self._lock:
            base = self._snapshot
        successor = ManualSnapshot.build(manuals, after_first=after_first)
        with self._lock:
            if self._snapshot is not base:
                raise RuntimeError("another snapshot was published during update")
            self._snapshot = successor
        return successor
