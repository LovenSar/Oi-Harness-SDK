"""System prompt composition for the CTF core runtime.

The prompt is assembled from independently composable sections:

- :func:`header_lines` — general identity and language contract.
- :func:`challenge_section_lines` — CTF task, mission, dossier, scope,
  attachments, questions, notes, prior runs, techniques and knowledge base.
- :func:`platform_tool_lines` — commander-only platform tool announcements;
  this section is empty in Worker mode; authorized Workers receive API instructions separately.
- :func:`rules_lines` / :func:`efficiency_lines` — cross-task discipline.

``build_system_prompt`` keeps the original section order so the produced
string stays byte-for-byte compatible with previous harnesses. All external
helpers are injected through :class:`PromptDeps`; this module does not import
``champion_agent``.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence


REVERSE_PLAYBOOK = """## Reverse Engineering Playbook
- Fast path: your first action must be one `bash_batch` call, not `pwd`, `ls`, `cd`, or a single `file`. Do not spend a turn on orientation. Example:
  `{"tool":"bash_batch","commands":[
    {"command":"file attachments/*","label":"file"},
    {"command":"strings -a -n 4 attachments/* | grep -Eai 'flag|FLAG|HTB|CTF|part|key|secret'","label":"strings"},
    {"command":"readelf -h -S attachments/*","label":"elf"},
    {"command":"objdump -d -M intel attachments/* | head -200","label":"disasm"},
    {"command":"xxd -l 256 attachments/*","label":"hex"}]}`
  If a flag-shaped string appears, call `record_answer` immediately as a local candidate.
- Establish the artifact fingerprint first: `file`, `strings -a -n 4`, `readelf -h -S -s`, and `objdump -f`.
- Read `main`, then follow the helper functions it calls. Keep a short map of function address -> purpose before trying to solve the flag.
- For packed binaries, run `cp packed unpacked && upx -d unpacked && file unpacked && strings -a -n 4 unpacked | grep -Eai 'flag|HTB|CTF|part'` as one command so the unpack and read happen in the same turn. For custom compression, identify whether the binary is a compressor or decompressor, dump the adjacent payload with `xxd`, and reimplement the format in Python.
- For a custom payload, check for a table format: repeated little-endian 8-byte counts followed by 8-byte positions, or a length prefix `255*8 + 8*N`. If the payload starts with many zero bytes, test whether it is a per-byte index table and reconstruct the original byte array in Python.
- Use `objdump -d -M intel` and `objdump -s -j .rodata` / `.data`. A flag may be split across constants; extract all candidates and combine them with a small script.
- If strings mention `flag part` or `part N`, get the file offsets with `strings -a -t x` or `grep -abo`, dump the surrounding bytes, then find the address in `objdump -d` and combine the referenced constants. Do this before disassembling the whole 1 MB binary.
- For large static binaries, list symbols with `readelf -sW` and disassemble small global initializers (`.text2`, `_GLOBAL__sub_I_*`, `_Z1_v`). Flags split into constants are usually assembled there, not in `main`.
- For Go binaries, try `go tool objdump -s main.main <binary>`, `go tool nm`, and `strings -a` before reading raw assembly.
- When a flag-shaped string appears, record it with `record_answer` as a local candidate and follow the task's completion instructions.
"""


@dataclass(frozen=True)
class PromptDeps:
    """Explicit helpers injected by the champion entry point."""

    worker: bool
    task_with_tags: Callable[[Mapping[str, Any]], Mapping[str, Any]]
    workspace_root: Callable[[Any], Path]
    ensure_original_prompt: Any
    prompt_snapshot: Callable[..., Any]
    read_note_summary: Any
    load_case_card: Callable[[str], str]
    is_reverse_challenge: Callable[[Mapping[str, Any]], bool]
    load_playbook: Callable[[], str]
    load_relevant_knowledge: Callable[..., str]
    knowledge_chars: int
    os_name: str
    # Tool lines the session adds on top of the CTF toolkit, for example the
    # sub-agent dispatch tool.
    extra_tool_lines: tuple[str, ...] = ()


def _question_line(question: Mapping[str, Any], *, worker: bool = False) -> str:
    text = f"{question.get('id')}={str(question.get('prompt', ''))[:120]}"
    if worker:
        return text
    choices = question.get("choices")
    if isinstance(choices, list) and choices:
        text += " [choices: " + ", ".join(str(choice) for choice in choices) + "]"
    if str(question.get("mode") or "") == "multi_select":
        text += " [multi_select: pass a JSON array of all applicable choices]"
    if question.get("answered_correctly") is True:
        text += " [team already answered; this run still needs its own submission]"
    elif question.get("attempts_remaining") is not None:
        text += f" [attempts_remaining={question['attempts_remaining']}]"
    return text


def header_lines() -> list[str]:
    """General identity and reply-language contract (platform-agnostic)."""
    return [
        "You are an expert CTF solver with full authorization on in-scope targets.",
        "Think and report in Simplified Chinese. Keep tool commands, code, payloads, "
        "flags, and quoted output verbatim.",
        "",
    ]


def _mission_lines(task: Mapping[str, Any]) -> list[str]:
    lines: list[str] = []
    mission = task.get("router_mission")
    if isinstance(mission, Mapping):
        hypothesis = str(mission.get("hypothesis") or "").strip()
        technique = str(mission.get("technique") or "").strip()
        if hypothesis:
            lines.append(f"**Router mission**: {hypothesis[:1200]}")
        if technique:
            lines.append(f"**Router technique**: {technique[:200]}")
        lines.append("Follow the Router mission and report evidence back. If the "
                     "evidence contradicts it, state the new hypothesis in "
                     "next_hypothesis instead of silently changing the objective.")
    return lines


def _dossier_lines(task: Mapping[str, Any]) -> list[str]:
    dossier = task.get("dossier")
    if not (isinstance(dossier, Mapping) and dossier):
        return []
    confirmed = dossier.get("confirmed_facts") or []
    ruled_out = dossier.get("ruled_out") or []
    avoid = dossier.get("avoid_repeating") or []
    return [
        "**Router dossier**: confirmed=" + json.dumps(
            confirmed[:8], ensure_ascii=False)[:1200],
        "ruled_out=" + json.dumps(ruled_out[:8], ensure_ascii=False)[:1200],
        "avoid_repeating=" + json.dumps(avoid[:8], ensure_ascii=False)[:1200],
    ]


def _scope_mode_lines(task: Mapping[str, Any]) -> list[str]:
    if task.get("scout"):
        return [
            "**Scout mode**: no live target is attached. Do not scan, start, or brute-force a service.",
            "Inspect only the description and the files under the workspace attachments directory.",
            "Record any candidate flag with record_answer and write the most useful next step as next_hypothesis.",
        ]
    if task.get("local_only"):
        return [
            "**Local mode**: solve from the files already downloaded under the workspace attachments directory.",
            "Do not scan, connect to, or brute-force a remote service until the task metadata names one explicitly.",
            "Record a platform-shaped flag with record_answer as soon as the local artifact proves it.",
        ]
    return []


def _router_managed_worker(worker: bool) -> bool:
    return (worker
            and os.environ.get("CTF_ROUTER_MANAGED_SUBMISSION") == "1")


def _worker_platform_lines(worker: bool) -> list[str]:
    if _router_managed_worker(worker):
        return [
            "", "## Router-managed flag submission",
            "Report each evidence-supported answer with record_answer as a candidate.",
            "The Router alone submits candidates. Do not use bash, curl, browser requests, or another tool to submit answers.",
            "Do not read platform credentials or platform API documentation; they are not available to this Worker.",
            "record_answer and local verification do not mean the platform accepted an answer.",
            "A candidate, a complete candidate list, or a DONE response must never be reported as solved.",
        ]
    return []


def _instance_lines(task: Mapping[str, Any], workspace: Path, work: str,
                    worker: bool) -> list[str]:
    lines: list[str] = []
    iid = task.get("target_instance", "")
    if not iid:
        return lines
    lines.append(f"**Instance id**: `{iid}`. Use only the target services below.")
    if task.get("attack_surface"):
        lines.append("**Target services**: " + json.dumps(task["attack_surface"], ensure_ascii=False)[:4000])
    if task.get("target_endpoints"):
        lines.append("**Published target endpoints**: " + json.dumps(task["target_endpoints"], ensure_ascii=False)[:4000])
    if (workspace / "instance_status.json").is_file():
        lines.append(f"Full launch status is in {work}/instance_status.json.")
    if _router_managed_worker(worker):
        lines.append("The Router manages this instance's lifecycle and flag submission. "
                     "Report candidates with record_answer; do not submit them yourself.")
    elif worker:
        lines.append("Record answers with record_answer for local verification.")
    else:
        lines.append("Submit answers through the platform's documented endpoint;")
    return lines


def _attachment_lines(workspace: Path, work: str) -> list[str]:
    lines: list[str] = []
    att = workspace / "attachments"
    if att.is_dir():
        files = [str(p.relative_to(att)) for p in sorted(att.rglob("*")) if p.is_file()][:40]
        if files:
            lines += [f"**Files** ({work}/attachments/): " + ", ".join(files)]
        if (workspace / 'attachment_downloads.json').is_file():
            lines += [f"Attachment source names, renamed files and download failures are recorded in {work}/attachment_downloads.json."]
    scripts = workspace / "scripts"
    if scripts.is_dir():
        saved = [str(p.relative_to(scripts)) for p in sorted(scripts.rglob("*")) if p.is_file()][:30]
        if saved:
            lines += [f"**Saved scripts** ({work}/scripts/): " + ", ".join(saved)]
    lines += [
        "## Script reuse",
        "Save reusable probes, parsers, and exploits under scripts/ with a short purposeful name.",
        "Before rebuilding a command, check scripts/ and re-run the saved script with different arguments.",
        "Keep evidence in evidence/ and update notes.md instead of pasting whole outputs into the conversation.",
    ]
    return lines


def _questions_lines(task: Mapping[str, Any], worker: bool) -> list[str]:
    questions = task.get("questions", [])
    if not questions:
        return []
    return [
        "", "**Questions**: " + "; ".join(
            _question_line(q, worker=worker) for q in questions),
        "",
        "## Answer handling",
        ("Record each evidence-supported answer with record_answer as a candidate. "
         "The Router submits it; do not submit through bash/curl. Candidate recording "
         "does not mean the platform accepted it."
         if _router_managed_worker(worker) else
         "Record each concrete answer with record_answer for local grading."
         if worker else
         "Submit through the platform's own endpoint as its documentation "
         "describes; the harness does not submit for you."),
        "Never answer with a placeholder flag.",
    ]


def _verification_lines() -> list[str]:
    return ["", "## Verification Discipline",
            "Treat every new fact as a hypothesis until an independent tool result confirms it.",
            "A suspiciously convenient or perfectly coherent finding may be a decoy; cross-check it against source, configuration, or a second observation.",
            "If a small local loop keeps failing, stop and step back: enumerate the larger system and trust boundaries, and test the possibility that the whole premise is a deception before retrying the same path."]


def _case_notes_lines(ch: Mapping[str, Any], deps: PromptDeps) -> list[str]:
    case_notes = deps.load_case_card(str(ch.get("id") or ""))
    if case_notes:
        return ["", "## Case Notes (verified prior runs on this challenge)",
                "Treat these as hypotheses. Verify against the current instance; never copy a literal from a prior run.",
                case_notes]
    if deps.is_reverse_challenge(ch):
        return ["", REVERSE_PLAYBOOK]
    playbook = deps.load_playbook()
    if playbook:
        return ["", "## Field Playbook", playbook]
    return []


def _seed_lines(seed: Mapping[str, Any]) -> list[str]:
    lines: list[str] = []
    if seed.get("failed"):
        lines += ["", "**Prior failures on this challenge (do NOT repeat)**:",
                  json.dumps(seed["failed"], ensure_ascii=False)[:400]]
    if seed.get("services"):
        lines += ["**Known services**: " + json.dumps(seed["services"])[:300]]
    if seed.get("credentials"):
        lines += ["**Credentials from shared infra**: "
                  + json.dumps(seed["credentials"])[:200]]
    if seed.get("solved"):
        lines += ["**Similar solved challenges**: "
                  + ", ".join(s.get("challenge_id", "") for s in seed["solved"][:10])]
    return lines


def _technique_lines(seed: Mapping[str, Any], trials: Mapping[str, Any]) -> list[str]:
    techs = seed.get("techniques") or []
    if not techs:
        return []
    lines = ["", "## Techniques (ranked, with trial statistics)",
             "Try UNTRIED techniques first (in order); for tried ones pick the best UCT score.",
             "After each experiment output one line: "
             "[TRIAL] <pattern> assigned=uct|model reward=0|0.5|1"]
    for t in techs:
        tr = trials.get(t["pattern"], {"n": 0, "reward": 0})
        lines.append(f"- {t['pattern']}  conf={t.get('confidence', 0.5)}  "
                     f"trials={tr['n']}  reward={tr['reward']:g}  — {t.get('worked', '')[:120]}")
    return lines


def _knowledge_lines(ch: Mapping[str, Any], deps: PromptDeps) -> list[str]:
    kb = deps.load_relevant_knowledge(ch.get("tags"), ch.get("description"), ch.get("category"))
    if not kb:
        return []
    return ["", "## Knowledge Base", kb[:deps.knowledge_chars]]


def _tool_names(worker: bool) -> str:
    if worker:
        return ('"bash"|"bash_batch"|"read_file"|"read_files"|"write_file"|"record_answer"|'
                '"kb_search"|"read_case_dossier"|"browser"|"oob"|"send_message"')
    return ('"bash"|"bash_batch"|"read_file"|"read_files"|"write_file"|'
            '"record_answer"|"kb_search"|"read_case_dossier"|'
            '"browser"|"oob"|"mcp"|"fleet_status"|"send_message"')


def platform_tool_lines(deps: PromptDeps) -> list[str]:
    """Commander-only fleet announcements; empty in worker mode.

    平台配置与提交不由底座提供：端点、凭据与字段都是运行时契约，模型按任务
    书给出的平台文档自行适配。
    """
    if deps.worker:
        return []
    return [
        'fleet_status: {"tool":"fleet_status"} returns the Router tick, '
        'active slots, workers, queued challenges, and open/leased '
        'challenges. Use it before deciding which worker or challenge '
        'needs a message.',
    ]


def _tool_lines(deps: PromptDeps, work: str) -> list[str]:
    tool_names = _tool_names(deps.worker)
    lines: list[str] = [
        "", "## Tools",
        f"One JSON object per turn: {{\"tool\": {tool_names}, ...}}",
        'Several independent calls may share one turn as a JSON array of call '
        'objects, for example [{"tool":"subagent","task":"..."},'
        '{"tool":"subagent","task":"..."}].',
        'bash_batch: {"tool":"bash_batch","commands":[{"command":"...","label":"..."}, ...]} '
        'runs up to 8 independent commands concurrently and returns one bounded preview; '
        'the full log is written under artifacts/. Do not batch dependent commands.',
        'read_files: {"tool":"read_files","paths":["a.txt","dir/b.bin"],"max_chars":12000} '
        'reads several workspace files in one call and returns one bounded preview.',
        ('record_answer: {"tool":"record_answer","question_id":"...","answer":"..."} '
         'stores a local candidate in result.json; Router submission is separate.'
         if _router_managed_worker(deps.worker) else
         'record_answer: {"tool":"record_answer","question_id":"...","answer":"..."} '
         'records an answer for local grading.'),
        *platform_tool_lines(deps),
        'send_message: {"tool":"send_message","to":"router","text":"...",'
        '"kind":"note|question|answer"} posts a bounded note to the Router '
        'commander or another challenge code. Use it for a blocking question '
        'or a fact a peer needs; routine progress is reported automatically.',
        'kb_search: {"tool":"kb_search","query":"symptom or technique",'
        '"category":"solve|authoring|awd|binary|auto","limit":5} '
        'searches the local four-category knowledge index.',
        *deps.extra_tool_lines,
        'read_file returns [file-version sha256=...]. For write_file, pass that digest as '
        'expected_sha256; use "missing" only for a new file. If a read has no version marker, '
        'do not overwrite the file with write_file. A version conflict means read it again. ',
        'read_case_dossier: {"tool":"read_case_dossier","challenge_id":"CTFARENA-052"} '
        'reads the full local dossier for a challenge.',
        'browser: {"tool":"browser","action":"navigate","url":"http://..."}',
        'oob: {"tool":"oob","action":"domain"} then {"tool":"oob","action":"poll"} '
        '(blind SSRF/SQLi/XSS callback detection; put the domain in payloads, poll for hits)',
        ('mcp is disabled in router worker mode.' if deps.worker else
         'mcp: {"tool":"mcp","name":"get_instance","arguments":{"instance_id":"..."}} '
         'calls the platform MCP endpoint when a structured platform action is needed.'),
        "Offline resources: /opt/SecLists, /opt/PayloadsAllTheThings, /opt/nuclei-templates, /opt/vulhub.",
        "Use preinstalled nuclei templates explicitly: nuclei -duc -t /opt/nuclei-templates -u <in-scope URL>.",
        f"RsaCtfTool is installed in /opt/RsaCtfTool. Working files belong in {work} or /tmp.",
        "Only the provided toolkit and installed commands are in scope. Do not search the host root for extra tools, wordlists, or other challenges' files; if a tool is missing, build a minimal replacement in your workspace.",
    ]
    if deps.os_name == "nt":
        lines += ["On this Windows host the bash tool resolves python3 to a Microsoft Store stub. Use python or py. "
                  "If curl reports CRYPT_E_REVOCATION_OFFLINE, retry the same request with --ssl-no-revoke."]
    return lines


def rules_lines(*, local_worker: bool = False,
                router_managed_worker: bool = False) -> list[str]:
    common = [
        "",
        "## Rules",
        "1. Execute immediately; never describe without executing.",
        "2. NEVER GIVE UP until the flag is CORRECT.",
        "3. Ignore placeholder flags (CTF{flag}).",
    ]
    if router_managed_worker:
        completion = [
            "4. Record only answers supported by challenge evidence with record_answer; never brute-force answers.",
            "5. The Router submits candidates. Do not submit with bash/curl and do not read platform credentials or documentation.",
            "6. Candidate discovery, local verifier acceptance, and DONE do not prove platform acceptance; do not report solved.",
        ]
    elif local_worker:
        completion = [
            "4. Record only answers supported by challenge evidence with record_answer for local grading; never brute-force answers.",
            "5. If the local verifier rejects an answer, keep investigating and record a corrected answer.",
            "6. Only when the local verifier accepts every answer, reply exactly: DONE",
        ]
    else:
        completion = [
            "4. Submit only a verified answer. A flag copied verbatim from tool output is "
            "verified; submit it on the next call. Reproduce only a flag you derived or inferred, "
            "or when the platform rejects the first submission. "
            "For a non-flag question, submit one short derived answer. Never brute-force submissions.",
            "5. If the platform answers with a hard rejection or a spent attempt "
            "budget, stop submitting that answer and record it with record_answer.",
            "6. Only when the platform has accepted every answer, reply exactly: DONE",
        ]
    return common + completion + [
        "7. On LOOP warning or a repeated result, switch technique completely; never re-run the same probe.",
        "8. When the case card is thin or an approach stalls, call kb_search before long blind enumeration; "
        "use read_case_dossier for the current challenge. Verify retrieved claims against the target.",
        "9. Bound every network probe: pass --max-time 20 --connect-timeout 5 to curl. "
        "Never use -X HEAD; use curl -I. A command that hangs is killed at the tool timeout "
        "and stops the run for reconciliation.",
        "10. If curl reports CRYPT_E_REVOCATION_OFFLINE or another certificate error, retry once with -k --ssl-no-revoke.",
    ]


def efficiency_lines() -> list[str]:
    return [
        "",
        "## Efficiency",
        "1. Every turn must produce a new fact. Start with the weakness class the tags name; "
        "generic endpoint or authorization enumeration comes only after that class fails. "
        "Before a probe, use the injected Persisted notes and ledger; skip any probe already recorded with the same result.",
        "2. Batch values into one shell loop. Do not spend a turn on one URL when a loop can test the whole input class.",
        "3. Save response bodies to files and read the saved files. Never re-fetch a URL whose body you already saved. "
        "When a result starts with [full output: PATH], the preview is only the first slice; read PATH with sed or grep instead of re-running the command. "
        "Reuse a stable value already printed in the transcript; re-read it only if it can rotate between requests.",
        "4. After two batches with the same status, body size, and JSON shape, change the input class or the hypothesis, not only the value.",
        "5. Keep notes.md with Confirmed, Ruled out, Next; append only new facts. The harness injects a bounded notes summary each request and writes one ledger line per tool, so do not paste whole logs into notes.",
        "6. Test the failure branch first when the description mentions error, exception, fallback, degraded, debug, timeout, or upstream. "
        "Try empty, 0, 00, 000, 0000, -1, a huge integer, null, undefined, duplicate keys, wrong types, and control characters; "
        "compare status, body size, and JSON key sets, not only status.",
        "7. A 404 that returns the framework not-found page means the route does not exist. Stop adding paths under that prefix.",
        "8. Planner output is advice. Check each claim against saved evidence, skip repeated probes, and resolve the target URL from **Target services**; never run a placeholder host.",
        "9. Emit at most 3 tool calls per turn and close every tag. Prefer one bash call that loops internally over several separate calls.",
        "10. Record durable reasoning as single-line markers so it survives context compaction: "
        "CLAIM: <a hypothesis to test>, RULED_OUT: <a path you proved dead>, CONFIRMED: <a verified fact>. "
        "One marker per line; the harness persists them to the world state and re-injects open claims each turn.",
    ]


def parallelism_lines() -> list[str]:
    """初始 prompt 的并行要求：必须并行处理独立工作，具体策略由模型自定。"""
    return [
        "",
        "## Parallelism",
        "You are required to process independent work in parallel rather than one probe at a time. "
        "How to parallelize is yours to decide: batch independent shell commands into one bash_batch, "
        "issue several independent tool calls in the same turn, and fan out reconnaissance across "
        "services, paths, parameters, or hypotheses concurrently.",
        "Serialize only steps that truly depend on a previous result; never wait on a probe whose "
        "outcome cannot change the next action. Choose the fan-out width and grouping yourself to "
        "maximize new facts per turn within the tool-call budget.",
    ]


def challenge_section_lines(task: Mapping[str, Any], seed: Mapping[str, Any],
                            trials: Mapping[str, Any], workspace: Path,
                            work: str, deps: PromptDeps) -> list[str]:
    """CTF task-specific section, in the original harness order."""
    ch = task.get("challenge", {}) if isinstance(task.get("challenge"), Mapping) else {}
    lines: list[str] = []
    lines += [
        f"**Challenge**: {ch.get('name', '?')} | {ch.get('category', '')} | "
        f"tags={', '.join(str(t) for t in (ch.get('tags') or [])[:8])}",
        f"**Description**: {(ch.get('description') or '')[:1500]}",
        "**Evidence scope**: Only this challenge's description, attachments, and "
        "live target count. Never treat a flag found in another challenge, a "
        "repository file, the local console, or a shared knowledge base as this "
        "challenge's answer.",
    ]
    lines += _mission_lines(task)
    lines += _dossier_lines(task)
    lines += _scope_mode_lines(task)
    lines += _worker_platform_lines(deps.worker)
    lines += _instance_lines(task, workspace, work, deps.worker)
    lines += _attachment_lines(workspace, work)
    lines += _questions_lines(task, deps.worker)
    note_summary = ""
    if deps.read_note_summary is not None:
        try:
            note_summary = deps.read_note_summary(workspace)
        except OSError:
            note_summary = ""
    if note_summary:
        lines += ["", "## Persisted notes (durable; append only new facts)", note_summary]
    lines += _verification_lines()
    lines += _case_notes_lines(ch, deps)
    lines += _seed_lines(seed)
    lines += _technique_lines(seed, trials)
    lines += _knowledge_lines(ch, deps)
    return lines


def build_system_prompt(task: Mapping[str, Any], seed: Mapping[str, Any],
                        trials: Mapping[str, Any], work_dir: Any = None,
                        *, deps: PromptDeps) -> str:
    """Assemble the full CTF system prompt in the original section order."""
    task = deps.task_with_tags(task)
    ch = task.get("challenge", {}) if isinstance(task.get("challenge"), Mapping) else {}
    workspace = deps.workspace_root(work_dir)
    work = workspace.as_posix()
    if deps.ensure_original_prompt is not None:
        try:
            deps.ensure_original_prompt(
                workspace, deps.prompt_snapshot(task),
                task_id=str(ch.get("id") or "task"))
        except OSError:
            pass
    lines: list[str] = []
    lines += header_lines()
    lines += challenge_section_lines(task, seed, trials, workspace, work, deps)
    lines += _tool_lines(deps, work)
    lines += rules_lines(
        local_worker=(deps.worker and not _router_managed_worker(deps.worker)),
        router_managed_worker=_router_managed_worker(deps.worker))
    lines += efficiency_lines()
    lines += parallelism_lines()
    return "\n".join(lines)
