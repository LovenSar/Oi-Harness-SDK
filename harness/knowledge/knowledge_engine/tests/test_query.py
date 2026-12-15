"""KnowledgePacket、read、coverage 测试。"""

from __future__ import annotations

from knowledge_engine import KnowledgeQuery, Node, coverage, read, search
from knowledge_engine.query import KnowledgePacket, to_packet
from knowledge_engine.tests._support import built_store  # noqa: F401


def _node(**overrides) -> Node:
    data = {
        "id": "K-TECH-T1190",
        "type": "technique",
        "domain": "engineering",
        "title": "Exploit Public-Facing Application",
        "summary": "摘要",
        "status": "verified",
        "confidence": 0.8,
        "tags": ("web", "rce"),
        "taxonomy": {"attack": ["T1190"], "cwe": ["CWE-22"]},
        "evidence_refs": ({"path": "a"}, {"path": "b"}),
    }
    data.update(overrides)
    return Node(**data)


def test_to_packet_fields():
    packet = to_packet(_node())
    assert isinstance(packet, KnowledgePacket)
    assert packet.id == "K-TECH-T1190"
    assert packet.tags == ("web", "rce")
    assert packet.evidence_count == 2
    assert packet.taxonomy == {"attack": ["T1190"], "cwe": ["CWE-22"]}


def test_packet_render_single_line_format():
    line = to_packet(_node()).render()
    assert line == (
        "- [K-TECH-T1190] (technique, verified) Exploit Public-Facing Application"
        " | ATT&CK T1190 | CWE-22 | evidence 2"
    )
    assert "\n" not in line


def test_packet_render_matches_contract_example():
    node = _node(
        taxonomy={"attack": ["T1190"]},
        evidence_refs=tuple({"path": str(index)} for index in range(12)),
    )
    assert to_packet(node).render() == (
        "- [K-TECH-T1190] (technique, verified) Exploit Public-Facing Application"
        " | ATT&CK T1190 | evidence 12"
    )


def test_packet_render_descriptor_order():
    node = _node(
        taxonomy={
            "attack": ["T1190"],
            "cwe": ["CWE-22"],
            "cve": ["CVE-2017-9841"],
            "osv": ["OSV-2020-1"],
        }
    )
    line = to_packet(node).render()
    assert line.index("ATT&CK") < line.index("CWE-22")
    assert line.index("CWE-22") < line.index("CVE-2017-9841")
    assert line.index("CVE-2017-9841") < line.index("OSV-2020-1")


def test_packet_render_budget():
    line = to_packet(_node()).render(max_chars=20)
    assert len(line) <= 20
    assert to_packet(_node()).render(max_chars=0) == ""


def test_to_packet_accepts_dict():
    packet = to_packet(_node().to_dict())
    assert packet.id == "K-TECH-T1190"


def test_query_search_returns_packets(built_store):
    store, _ = built_store
    packets = search(store, KnowledgeQuery(text="injection", limit=2))
    assert len(packets) == 2
    assert all(isinstance(packet, KnowledgePacket) for packet in packets)


def test_read_full_and_missing(built_store):
    store, _ = built_store
    text = read(store, "K-TECH-T1190")
    assert "# [K-TECH-T1190] Exploit Public-Facing Application" in text
    assert "ATT&CK T1190 的实战要点" in text
    assert "ids: attack:T1190 cwe:CWE-22" in text
    assert "observed_in -> K-CASE-CN1" in text
    assert read(store, "K-NOPE") == ""


def test_read_truncates(built_store):
    store, _ = built_store
    text = read(store, "K-TECH-T1190", max_chars=40)
    assert 0 < len(text) <= 40
    assert read(store, "K-TECH-T1190", max_chars=0) == ""


def test_coverage_axes(built_store):
    store, _ = built_store
    assert coverage(store, "attack") == {"T1190": 1}
    assert coverage(store, "cwe") == {"CWE-22": 1, "CWE-502": 1, "CWE-89": 1}
    assert coverage(store, "type")["technique"] == 1
    assert coverage(store, "domain")["engineering"] == 2
    assert coverage(store, "status")["verified"] == 2
    assert coverage(store, "unknown") == {}


def test_coverage_none_store():
    assert coverage(None, "attack") == {}
