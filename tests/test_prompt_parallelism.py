"""初始 prompt 必须包含并行要求，且策略由模型自定。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent_runtime.domains import ctf_prompt


def _deps(worker: bool) -> ctf_prompt.PromptDeps:
    return ctf_prompt.PromptDeps(
        worker=worker,
        task_with_tags=lambda task: task,
        workspace_root=lambda work_dir: Path(work_dir or "."),
        ensure_original_prompt=None,
        prompt_snapshot=lambda task: "",
        read_note_summary=None,
        load_case_card=lambda challenge_id: "",
        is_reverse_challenge=lambda challenge: False,
        load_playbook=lambda: "",
        load_relevant_knowledge=lambda tags, description, category: "",
        knowledge_chars=5200,
        os_name="posix",
    )


class ParallelismPromptTests(unittest.TestCase):
    def test_section_requires_parallel_and_self_decided_strategy(self):
        joined = "\n".join(ctf_prompt.parallelism_lines())
        self.assertIn("## Parallelism", joined)
        self.assertIn("required to process independent work in parallel", joined)
        self.assertIn("yours to decide", joined)

    def test_both_modes_carry_parallelism(self):
        for worker in (True, False):
            with tempfile.TemporaryDirectory() as temporary:
                prompt = ctf_prompt.build_system_prompt(
                    {"challenge": {"name": "C1", "category": "web"}}, {}, {},
                    work_dir=temporary, deps=_deps(worker=worker))
            self.assertIn("## Parallelism", prompt)
            self.assertIn("bash_batch", prompt)


if __name__ == "__main__":
    unittest.main()