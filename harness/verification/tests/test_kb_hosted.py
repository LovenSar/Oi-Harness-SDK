"""Hosted knowledge paths: index plus corpus under the image's KB root."""
from __future__ import annotations

import importlib.util
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "harness" / "tools"))

from harness.tools.kb import kb_index

spec = importlib.util.spec_from_file_location("champion_agent_hosted", ROOT / "harness" / "src" / "adapters" / "ctf" / "champion_agent.py")
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)


class HostedKnowledgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old_index = os.environ.get("CTFY_KB_INDEX")
        self.old_root = os.environ.get("CTFY_KB_ROOT")

    def tearDown(self):
        for key, value in (("CTFY_KB_INDEX", self.old_index),
                           ("CTFY_KB_ROOT", self.old_root)):
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def make_index(self):
        doc_path = self.root / "corpus" / "solve" / "test" / "CTFARENA-999.md"
        doc_path.parent.mkdir(parents=True)
        doc_path.write_text(
            "# CTFARENA-999\n\nUnique Zebra marker for hosted retrieval.\n",
            encoding="utf-8")
        index = self.root / "index" / "knowledge.sqlite"
        con = kb_index.connect(index)
        kb_index.create(con)
        kb_index.insert_doc(con, {
            "id": "solve/test/CTFARENA-999", "path": "corpus/solve/test/CTFARENA-999.md",
            "category": "solve", "subcategory": "test", "title": "Hosted Zebra",
            "source": "test", "tags": ["zebra"], "status": "verified",
            "confidence": 0.9, "bytes": 100,
            "text": "Unique Zebra marker for hosted retrieval.",
        })
        kb_index.finalize(con)
        con.close()
        return index

    def test_agent_searches_and_reads_relative_corpus_paths(self):
        index = self.make_index()
        with patch.dict(os.environ, {"CTFY_KB_INDEX": str(index),
                                     "CTFY_KB_ROOT": str(self.root)}):
            hits = agent.kb_search("Zebra")
            dossier = agent.read_case_dossier("CTFARENA-999")
        self.assertIn("CTFARENA-999", hits)
        self.assertIn("Zebra", hits)
        self.assertIn("Unique Zebra", dossier)

    def test_missing_index_is_reported_not_silently_empty(self):
        missing = self.root / "missing.sqlite"
        with patch.dict(os.environ, {"CTFY_KB_INDEX": str(missing)}):
            result = agent.kb_search("anything")
        self.assertIn("Knowledge index unavailable", result)

    def make_legacy_index(self):
        """旧镜像索引：docs(整数主键, body) + docs_fts 外部内容表，没有 chunks。"""
        doc = self.root / "corpus" / "solve" / "test" / "CTFARENA-998.md"
        doc.parent.mkdir(parents=True, exist_ok=True)
        doc.write_text("# CTFARENA-998\n\nLegacy corpus body.\n", encoding="utf-8")
        index = self.root / "legacy" / "knowledge.sqlite"
        index.parent.mkdir(parents=True)
        con = sqlite3.connect(index)
        con.executescript(
            "CREATE TABLE docs(id INTEGER PRIMARY KEY, path TEXT, title TEXT, "
            "category TEXT, sha TEXT, body TEXT);"
            "CREATE VIRTUAL TABLE docs_fts USING fts5(path, title, category, body, "
            "content='docs', content_rowid='id', tokenize='trigram');")
        row = ("corpus/solve/test/CTFARENA-998.md", "CTFARENA-998 Legacy Zebra",
               "solve", "sha1", "Unique Zebra marker inside the legacy schema.")
        con.execute("INSERT INTO docs(path,title,category,sha,body) VALUES(?,?,?,?,?)", row)
        con.execute("INSERT INTO docs_fts(rowid,path,title,category,body) "
                    "VALUES(1,?,?,?,?)", (row[0], row[1], row[2], row[4]))
        con.commit()
        con.close()
        return index

    def test_legacy_docs_fts_index_still_answers_searches(self):
        index = self.make_legacy_index()
        from agent_runtime.domains.ctf_tools import knowledge
        with patch.dict(os.environ, {"CTFY_KB_INDEX": str(index)}):
            hits = agent.kb_search("Zebra")
            status = []
            knowledge.log_kb_status(log=status.append)
        self.assertIn("Legacy Zebra", hits)
        self.assertIn("Zebra", hits)
        self.assertIn("legacy docs_fts", "".join(status))

    def test_legacy_index_dossier_read_does_not_require_status_column(self):
        index = self.make_legacy_index()
        with patch.dict(os.environ, {"CTFY_KB_INDEX": str(index),
                                     "CTFY_KB_ROOT": str(self.root)}):
            dossier = agent.read_case_dossier("CTFARENA-998")
        self.assertNotIn("no such column", dossier)
        self.assertNotIn("Dossier read failed", dossier)
        self.assertIn("Legacy corpus body", dossier)

    def test_dockerfile_copies_and_points_to_hosted_kb(self):
        text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("COPY knowledge_local/corpus/ /app/knowledge_local/corpus/", text)
        self.assertIn("COPY knowledge_local/index/knowledge.sqlite", text)
        self.assertIn("CTFY_KB_ROOT=/app/knowledge_local", text)
        self.assertIn("CTFY_KB_INDEX=/app/knowledge_local/index/knowledge.sqlite", text)
        self.assertIn("COPY harness/src/ /app/", text)
        self.assertIn("COPY harness/knowledge/skills/ /app/knowledge/skills/", text)
        self.assertIn("CHAMPION_RUNTIME=core", text)


if __name__ == "__main__":
    unittest.main()
