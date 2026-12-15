"""Local four-category knowledge base: chunking, redaction, FTS5 search."""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "harness" / "tools"))

from harness.tools.kb import kb_index  # noqa: E402
from harness.tools.kb import kb_sources  # noqa: E402
from agent_runtime.domains.ctf_tools import knowledge  # noqa: E402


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

    def test_normalize_query_cjk_ngrams_and_bilingual_synonyms(self):
        expanded = kb_index.normalize_query("反序列化")
        for token in ('"反序"', '"序列"', '"列化"', '"反序列化"',
                      '"deserialization"', '"pickle"', '"marshal"', '"unserialize"'):
            self.assertIn(token, expanded)

        lexical = kb_index.normalize_query("反序列化", expand_synonyms=False)
        self.assertEqual(lexical, '"反序列化"')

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

    def test_hybrid_search_scope_case_antileak_and_lexical_ablation(self):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        kb_index.create(con)
        kb_index.insert_doc(con, {
            "id": "awd/vulnerabilities/deser",
            "path": "corpus/awd/vulnerabilities/deser.md",
            "category": "awd", "subcategory": "vulnerabilities",
            "title": "Insecure Deserialization",
            "source": "knowledge/vulnerabilities/insecure_deserialization.md",
            "tags": ["pickle"], "status": "verified", "confidence": 0.9, "bytes": 10,
            "scope": "technique", "case_id": "",
            "text": "Python pickle and marshal deserialization gadget chains.",
        })
        kb_index.insert_doc(con, {
            "id": "solve/ctfarena/CTFARENA-001",
            "path": "corpus/solve/ctfarena/CTFARENA-001.md",
            "category": "solve", "subcategory": "ctfarena",
            "title": "DocuVault IDOR",
            "source": "knowledge/ctf_cases/CTFARENA-001.md",
            "tags": ["idor"], "status": "verified", "confidence": 0.9, "bytes": 10,
            "scope": "case", "case_id": "CTFARENA-001",
            "text": "Broken access control IDOR in DocuVault pickle endpoint.",
        })
        kb_index.insert_doc(con, {
            "id": "solve/skills/CTFARENA-001-note",
            "path": "corpus/solve/skills/CTFARENA-001-note.md",
            "category": "solve", "subcategory": "skills",
            "title": "Relay Note",
            "source": "knowledge/skills/relay/001.md",
            "tags": [], "status": "verified", "confidence": 0.8, "bytes": 10,
            "scope": "case", "case_id": "",
            "text": "Direct IDOR note for pickle vault.",
        })
        kb_index.finalize(con)

        # Bilingual synonym query hits English doc when lexical_only=False, misses when True.
        bilingual_hits = kb_index.search(con, "反序列化", limit=5, lexical_only=False)
        self.assertTrue(any(h["doc_id"] == "awd/vulnerabilities/deser" for h in bilingual_hits))
        self.assertEqual(kb_index.search(con, "反序列化", limit=5, lexical_only=True), [])

        # Short 2-char CJK query expands to IDOR / broken access control.
        short_cjk_hits = kb_index.search(con, "越权", limit=5, lexical_only=False)
        self.assertTrue(any("CTFARENA-001" in h["doc_id"] for h in short_cjk_hits))

        # Scope & case_id filtering.
        tech_only = kb_index.search(con, "pickle", scope="technique", limit=5)
        self.assertEqual([h["doc_id"] for h in tech_only], ["awd/vulnerabilities/deser"])
        case_only = kb_index.search(con, "pickle", case_id="CTFARENA-001", limit=5)
        self.assertEqual([h["doc_id"] for h in case_only], ["solve/ctfarena/CTFARENA-001"])

        # Anti-leak exclude_case_ids excludes both case_id match and doc_id/path match.
        safe_hits = kb_index.search(con, "pickle", exclude_case_ids=["CTFARENA-001"], limit=5)
        self.assertEqual([h["doc_id"] for h in safe_hits], ["awd/vulnerabilities/deser"])
        con.close()

    def test_search_accepts_legacy_docs_without_scope_or_case_id(self):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.executescript(
            "CREATE TABLE docs (id TEXT PRIMARY KEY, path TEXT, category TEXT, "
            "subcategory TEXT, title TEXT, source TEXT, tags TEXT, status TEXT, "
            "confidence REAL, bytes INTEGER);"
            "CREATE VIRTUAL TABLE chunks USING fts5(doc_id UNINDEXED, category UNINDEXED, "
            "subcategory UNINDEXED, title, text, tokenize='trigram');"
        )
        con.execute(
            "INSERT INTO docs VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("solve/ctfarena/CTFARENA-052", "corpus/solve/ctfarena/CTFARENA-052.md",
             "solve", "ctfarena", "Apache Path", "legacy", '["lfi"]', "verified", 0.9, 10),
        )
        con.execute(
            "INSERT INTO chunks VALUES (?,?,?,?,?)",
            ("solve/ctfarena/CTFARENA-052", "solve", "ctfarena", "Apache Path",
             "Apache 2.4.49 path traversal exploit."),
        )
        hits = kb_index.search(con, "Apache", limit=5)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["scope"], "general")
        self.assertEqual(
            kb_index.search(con, "Apache", exclude_case_ids=["CTFARENA-052"], limit=5), []
        )
        # Migration via create(con) adds scope and case_id non-destructively.
        kb_index.create(con)
        cols = {row[1] for row in con.execute("PRAGMA table_info(docs)")}
        self.assertIn("scope", cols)
        self.assertIn("case_id", cols)
        con.close()


class StandaloneBuildAndFrontmatterTests(unittest.TestCase):
    def test_frontmatter_and_scope_inference(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vuln = root / "knowledge" / "vulnerabilities" / "ssti.md"
            vuln.parent.mkdir(parents=True)
            vuln.write_text(
                "---\n"
                "title: Server Side Template Injection\n"
                "aliases: [模板注入, jinja2]\n"
                "tags: [ssti, template]\n"
                "---\n\n# SSTI\n\nTemplate injection payloads.\n",
                encoding="utf-8",
            )
            case_file = root / "knowledge" / "ctf_cases" / "CTFARENA-001.md"
            case_file.parent.mkdir(parents=True)
            case_file.write_text("# CTFARENA-001\n\nDocuVault IDOR.\n", encoding="utf-8")
            tool_file = root / "knowledge" / "tooling" / "sqlmap.md"
            tool_file.parent.mkdir(parents=True)
            tool_file.write_text("# sqlmap\n\nAutomated SQLi tool.\n", encoding="utf-8")

            docs = {d["id"]: d for d in kb_sources.repo_docs(root)}
            self.assertIn("awd/vulnerabilities/ssti", docs)
            ssti = docs["awd/vulnerabilities/ssti"]
            self.assertEqual(ssti["scope"], "technique")
            self.assertIn("模板注入", ssti["tags"])
            self.assertIn("Aliases: 模板注入, jinja2", ssti["text"])

            case_doc = docs["solve/ctfarena/CTFARENA-001"]
            self.assertEqual(case_doc["scope"], "case")
            self.assertEqual(case_doc["case_id"], "CTFARENA-001")

            tool_doc = docs["awd/tooling/sqlmap"]
            self.assertEqual(tool_doc["scope"], "reference")

    def test_standalone_kb_build_without_external_case_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "kb_out"
            missing_cases = Path(tmp) / "no_such_archive"
            proc = subprocess.run(
                [sys.executable, str(ROOT / "harness" / "tools" / "kb" / "kb_build.py"),
                 "--case-root", str(missing_cases), "--out", str(out_dir)],
                cwd=ROOT, capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)
            index_path = out_dir / "index" / "knowledge.sqlite"
            self.assertTrue(index_path.exists())
            con = kb_index.connect(index_path)
            try:
                st = kb_index.stats(con)
                self.assertGreater(sum(st["docs"].values()), 50)
                hits = kb_index.search(con, "反序列化", limit=5)
                self.assertTrue(hits)
                # In-repo ctf_cases are indexed with scope=case and excluded by anti-leak.
                all_001 = kb_index.search(con, "DocuVault", limit=5)
                self.assertTrue(any(h["case_id"] == "CTFARENA-001" for h in all_001))
                filtered_001 = kb_index.search(
                    con, "DocuVault", exclude_case_ids=["CTFARENA-001"], limit=5
                )
                self.assertFalse(any("CTFARENA-001" in h["doc_id"] for h in filtered_001))
            finally:
                con.close()

            strict_proc = subprocess.run(
                [sys.executable, str(ROOT / "harness" / "tools" / "kb" / "kb_build.py"),
                 "--case-root", str(missing_cases), "--out", str(out_dir), "--strict"],
                cwd=ROOT, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(strict_proc.returncode, 0)


class RuntimeKnowledgeTests(unittest.TestCase):
    def test_aliases_and_priority_sections_survive_truncation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vuln_dir = root / "vulnerabilities"
            vuln_dir.mkdir(parents=True)
            filler = "Background filler sentence. " * 120
            (vuln_dir / "insecure_deserialization.md").write_text(
                "---\n"
                "name: insecure-deserialization\n"
                "aliases: [反序列化, pickle]\n"
                "---\n\n"
                "# Insecure Deserialization\n\n"
                f"## Background\n\n{filler}\n\n"
                "## Quick Probes\n\nPROBE_MARKER_PICKLE_RCE\n\n"
                "## Key Vulnerabilities\n\nKEY_VULN_MARKER_UNSERIALIZE\n",
                encoding="utf-8",
            )
            result = knowledge.load_relevant_knowledge(
                [], "发现疑似反序列化接口", "web", kb_root=root
            )
            self.assertIn("PROBE_MARKER_PICKLE_RCE", result)
            self.assertIn("KEY_VULN_MARKER_UNSERIALIZE", result)
            self.assertLessEqual(len(result), 2500)

    def test_runtime_antileak_via_param_env_and_ctx(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            doc_path = root / "corpus" / "solve" / "ctfarena" / "CTFARENA-001.md"
            doc_path.parent.mkdir(parents=True)
            doc_path.write_text("# CTFARENA-001\n\nSecret DocuVault walkthrough.\n", encoding="utf-8")
            case_card = root / "ctf_cases" / "CTFARENA-001.md"
            case_card.parent.mkdir(parents=True)
            case_card.write_text("# CTFARENA-001\n\nCase card hint.\n", encoding="utf-8")

            index_path = root / "index" / "knowledge.sqlite"
            con = kb_index.connect(index_path)
            kb_index.create(con)
            kb_index.insert_doc(con, {
                "id": "solve/ctfarena/CTFARENA-001",
                "path": "corpus/solve/ctfarena/CTFARENA-001.md",
                "category": "solve", "subcategory": "ctfarena",
                "title": "DocuVault", "source": "test", "tags": ["idor"],
                "status": "verified", "confidence": 0.9, "bytes": 50,
                "scope": "case", "case_id": "CTFARENA-001",
                "text": "Secret DocuVault walkthrough.",
            })
            kb_index.insert_doc(con, {
                "id": "awd/vulnerabilities/idor",
                "path": "corpus/awd/vulnerabilities/idor.md",
                "category": "awd", "subcategory": "vulnerabilities",
                "title": "IDOR Guide", "source": "test", "tags": ["idor"],
                "status": "verified", "confidence": 0.9, "bytes": 50,
                "scope": "technique", "case_id": "",
                "text": "General DocuVault style IDOR remediation.",
            })
            kb_index.finalize(con)
            con.close()

            self.assertEqual(
                knowledge.load_case_card("CTFARENA-001", kb_root=root, exclude_case_ids=["CTFARENA-001"]),
                "",
            )
            hits = knowledge.kb_search(
                "DocuVault", index_path=index_path, exclude_case_ids=["CTFARENA-001"]
            )
            self.assertNotIn("CTFARENA-001", hits)
            self.assertIn("IDOR Guide", hits)

            dossier = knowledge.read_case_dossier(
                "CTFARENA-001", index_path=index_path, kb_root_dir=root,
                exclude_case_ids=["CTFARENA-001"],
            )
            self.assertNotIn("Secret DocuVault walkthrough", dossier)
            self.assertNotIn("Case card hint", dossier)

            with patch.dict(os.environ, {
                "CTFY_KB_INDEX": str(index_path),
                "CTFY_KB_ROOT": str(root),
                "OI_KB_EXCLUDE_CASE_IDS": "CTFARENA-001",
            }):
                ctx = SimpleNamespace(task={}, services=SimpleNamespace(redact=lambda x: x))
                tool_hits = knowledge.kb_search_tool(ctx, {"query": "DocuVault"})
                self.assertNotIn("CTFARENA-001", tool_hits)
                self.assertIn("IDOR Guide", tool_hits)
                tool_dossier = knowledge.read_case_dossier_tool(ctx, {"challenge_id": "CTFARENA-001"})
                self.assertNotIn("Secret DocuVault walkthrough", tool_dossier)

                con = kb_index.connect(index_path)
                try:
                    direct_hits = kb_index.search(con, "DocuVault")
                finally:
                    con.close()
                self.assertTrue(all(h.get("case_id") != "CTFARENA-001" for h in direct_hits))
                self.assertTrue(any(h.get("doc_id") == "awd/vulnerabilities/idor" for h in direct_hits))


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


class KbDirFallbackTests(unittest.TestCase):
    def test_kb_dir_falls_back_to_repo_knowledge_when_container_dir_missing(self):
        orig_is_dir = Path.is_dir

        def fake_is_dir(path_obj: Path) -> bool:
            if path_obj == Path("/app/knowledge"):
                return False
            return orig_is_dir(path_obj)

        with patch.dict(os.environ, {"CTFY_KB_DIR": ""}, clear=False), \
                patch.object(Path, "is_dir", fake_is_dir):
            resolved = knowledge.kb_dir()
        self.assertEqual(resolved, knowledge._repo_root() / "harness" / "knowledge")


if __name__ == "__main__":
    unittest.main()
