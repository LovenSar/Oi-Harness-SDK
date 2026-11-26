"""Local four-category knowledge base: chunking, redaction, FTS5 search."""
from __future__ import annotations

import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "tools"))

import kb_index
import kb_sources


class KnowledgeIndexTests(unittest.TestCase):
    def test_chunk_text_handles_a_long_single_paragraph(self):
        chunks = kb_index.chunk_text("x" * 5000, max_chars=400, min_chars=40)
        self.assertGreaterEqual(len(chunks), 10)
        self.assertTrue(all(len(chunk) <= 400 for chunk in chunks))

    def test_chunk_text_always_returns_a_chunk_for_short_text(self):
        self.assertEqual(kb_index.chunk_text("CWE-502 Deserialization", min_chars=120),
                         ["CWE-502 Deserialization"])

    def test_normalize_query_keeps_bilingual_terms(self):
        normalized = kb_index.normalize_query("横向移动 TLS CVE-2021-41773")
        self.assertIn("横向移动", normalized)
        self.assertIn("TLS", normalized)
        self.assertIn("CVE-2021-41773", normalized)

    def test_fts5_round_trip_and_category_filter(self):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        kb_index.create(con)
        kb_index.insert_doc(con, {
            "id": "solve/test/one", "path": ".", "category": "solve",
            "subcategory": "test", "title": "Tomcat PUT JSP",
            "source": "test", "tags": ["tomcat"], "status": "verified",
            "confidence": 0.9, "bytes": 1,
            "text": "Tomcat accepts a PUT request with a trailing slash and executes the JSP.",
        })
        kb_index.insert_doc(con, {
            "id": "binary/test/two", "path": ".", "category": "binary",
            "subcategory": "test", "title": "AES CTR",
            "source": "test", "tags": ["crypto"], "status": "verified",
            "confidence": 0.9, "bytes": 1,
            "text": "A AES-CTR nonce reuse leaks the keystream.",
        })
        kb_index.finalize(con)
        hits = kb_index.search(con, "Tomcat PUT", "solve", 5)
        self.assertEqual(hits[0]["doc_id"], "solve/test/one")
        self.assertTrue(all(row["category"] == "solve"
                            for row in kb_index.search(con, "Tomcat", "solve", 5)))
        con.close()


class RedactionTests(unittest.TestCase):
    def test_flags_tokens_and_instance_hosts_are_redacted(self):
        text = ("FLAG{abc12345} pf_abcdefghijklmnop sk-abcdefghijklmnop "
                "https://abc12345def.node1.ctfy.run:443")
        cleaned = kb_sources._clean(text)
        self.assertNotIn("FLAG{abc12345}", cleaned)
        self.assertNotIn("pf_abcdefghijklmnop", cleaned)
        self.assertNotIn("sk-abcdefghijklmnop", cleaned)
        self.assertNotIn("abc12345def.node1", cleaned)
        self.assertIn("FLAG{redacted}", cleaned)


if __name__ == "__main__":
    unittest.main()
