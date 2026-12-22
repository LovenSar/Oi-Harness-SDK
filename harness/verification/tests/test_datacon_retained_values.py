"""F3：DataCon 交付物关键值跨压缩存活；CTF 保留策略行为不回归。

守护行为：
- DataCon 策略从会话文本识别 ZIP 路径、镜像名、selfcheck 回执/标记、job id、
  交付阶段结论与触发证据，多轮折叠后仍出现在摘要保留行；
- CTF 的 ``FlagRetainedValuePolicy`` 只保留 flag，不把 DataCon 交付物当值；
- 识别模式收窄：随机长串、无 job 上下文的裸十六进制串不保留。
"""
from __future__ import annotations

from hypothesis import given, settings, strategies as st

from oi_core.context import compact_messages

from adapters.ctf.verifier import FlagRetainedValuePolicy
from adapters.datacon import DataConRetainedValuePolicy


CVE = st.builds(lambda year, num: f"CVE-{year}-{num}",
                 st.integers(2000, 2026), st.integers(1000, 99999))
JOB_ID = st.text(alphabet="0123456789abcdef", min_size=12, max_size=12)
IMAGE_TAG = st.builds(
    lambda head, tail: f"cve-{head}{tail}",
    st.sampled_from("abcdefghijklmnopqrstuvwxyz0123456789"),
    st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789.-", max_size=12))
TRIGGER = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyz0123456789 ",
    min_size=1, max_size=30)
STAGE = st.sampled_from(["selfcheck", "pack", "verify"])
VERDICT = st.sampled_from(["rc=0", "passed", "accepted",
                           "NOT_PASSED", "failed"])


def _transcript(datacon_message: str) -> list[dict]:
    messages = [
        {"role": "system", "content": "system constraints"},
        {"role": "user", "content": "DataCon reproduce task"},
        {"role": "user", "content": datacon_message},
    ]
    messages.extend({"role": "assistant" if index % 2 else "user",
                     "content": f"noise-{index} " + "x" * 120}
                    for index in range(24))
    return messages


@given(cve=CVE, job_id=JOB_ID, image_tag=IMAGE_TAG, trigger=TRIGGER,
       stage=STAGE, verdict=VERDICT)
@settings(max_examples=20, suppress_health_check=())
def test_datacon_values_survive_repeated_compaction(
        cve: str, job_id: str, image_tag: str, trigger: str,
        stage: str, verdict: str) -> None:
    trigger_clean = trigger.strip() or "service hit"
    zip_name = f"48888-{cve}.zip"
    image_name = f"48888:{image_tag}"
    receipt = f".final_pack_receipts/48888-{cve}.json"
    job_ref = f"job {job_id}"
    status = f"{stage} {verdict}"
    trigger_ref = f"TRIGGERED: {trigger_clean}"
    datacon_message = (
        f"{status}；最终 ZIP: {zip_name}；镜像 {image_name}；"
        f"回执 {receipt}；{job_ref}；{trigger_ref}")

    policy = DataConRetainedValuePolicy()
    current = _transcript(datacon_message)
    expected = (zip_name, image_name, receipt, job_ref, status, trigger_ref)
    for _ in range(3):
        current, summary = compact_messages(
            current, max_messages=5, keep_recent=3,
            summary_chars=1200, retained=policy)
        for value in expected:
            assert value in summary, f"{value} dropped by compaction"


def test_ctf_policy_keeps_flag_and_ignores_datacon_values():
    policy = FlagRetainedValuePolicy()
    messages = [{"role": "user", "content":
        "flag FLAG{cad5f52c4863291f}; ZIP 48888-CVE-2025-15208.zip; "
        "image 48888:cve-2025-15208; job 9f3c2a71b4d8"}]
    extracted = policy.extract(messages)
    assert extracted == ["FLAG{cad5f52c4863291f}"]
    rendered = policy.render(extracted)
    assert "FLAG{cad5f52c4863291f}" in rendered
    assert "48888-" not in rendered
    assert "9f3c2a71b4d8" not in rendered


def test_datacon_policy_does_not_treat_flag_as_deliverable():
    policy = DataConRetainedValuePolicy()
    messages = [{"role": "user", "content": "flag FLAG{cad5f52c4863291f}"}]
    assert policy.extract(messages) == []


def test_narrow_regex_skips_random_long_tokens():
    policy = DataConRetainedValuePolicy()
    messages = [{"role": "user", "content":
        "token a1b2c3d4e5f60718293a4b5c6d7e8f9 and bare 9f3c2a71b4d8"}]
    assert policy.extract(messages) == []


def test_selfcheck_fail_marker_is_retained():
    policy = DataConRetainedValuePolicy()
    messages = [{"role": "user", "content":
        "selfcheck NOT_PASSED；SELFCHECK_NOT_PASSED；未验证项待补"}]
    extracted = policy.extract(messages)
    assert "SELFCHECK_NOT_PASSED" in extracted
    assert "selfcheck NOT_PASSED" in extracted
