"""Replay public skill evidence. Scope is co-occurrence, never causal attribution."""
from __future__ import annotations

from collections import defaultdict


def _new_card(p):
    ids = p.get("step_ids") or []
    steps = [{"id": key, "status": "unverified"} for key in ids]
    start = 0 if steps and not p.get("invalid_steps") else None
    return {**{k: p.get(k) for k in ("skill_id", "name", "version", "source", "digest",
            "spec_digest", "body_chars", "invalid_steps")},
            "active_turns": 0, "shared_turns": 0, "requests": 0, "partial": 0,
            "absent": 0, "compactions": 0, "steps": steps, "total": len(steps),
            "depth": start, "covered": start, "coverage": None, "depth_ratio": None}


def _scope(calls):
    """Count distinct targets across operations. Failed attempts have no proven effect."""
    successful = [c for c in calls if c["outcome"] == "completed"]
    targets = {}
    exceptions = {}
    for call in calls:
        if call["outcome"] != "completed":
            exceptions.setdefault(call["outcome"], {key: call[key] for key in (
                "turn_id", "call_id", "name")})
    for call in successful:
        if not call.get("object_id"):
            continue
        t = targets.setdefault(call["object_id"], {
            "name": call["object"], "ops": [], "count": 0,
            "turn_id": call["turn_id"], "call_id": call["call_id"]})
        t["count"] += 1
        if call["op"] not in t["ops"]:
            t["ops"].append(call["op"])
    return {
        "requested": sum(c["requested"] for c in calls),
        "dispatched": sum(c["dispatched"] for c in calls),
        "succeeded": len(successful), "first_exception": exceptions,
        **{kind: sum(c["outcome"] == kind for c in calls)
           for kind in ("rejected", "failed", "unknown", "pending", "unconfirmed")},
        "tool_types": sorted({c["name"] for c in successful}),
        "object_count": len(targets), "objects": list(targets.values()),
        "unmapped": sum(not c.get("object_id") for c in successful),
        **{op: sum(op in obj["ops"] for obj in targets.values())
           for op in ("read", "write", "list")},
    }


def _observe(card, proof, hits):
    """A later out-of-order match cannot fill a gap until it is witnessed again."""
    index = card["depth"]
    steps = card["steps"]
    if index is None or index >= len(steps):
        return
    if steps[index]["id"] in hits:
        steps[index].update(proof, status="verified")
        card["depth"] += 1
    else:
        for step in steps[index+1:]:
            if step["status"] == "unverified" and step["id"] in hits:
                step.update(proof, status="out_of_order")
                break


def _call(calls, tid, p, kind, active):
    key = (tid, p.get("call_id"))
    c = calls.setdefault(key, {"turn_id": tid, "call_id": key[1], "name": p.get("name", ""),
                               "owners": tuple(active), "requested": False,
                               "dispatched": False, "outcome": "pending"})
    if kind == "tool_started":
        c["requested"] = True
    elif kind == "tool_dispatched":
        c.update(dispatched=True, **{k: p[k] for k in ("op", "object", "object_id") if k in p})
    elif p.get("side_effect_unknown") or p.get("status") == "unknown":
        c["outcome"] = "unknown"
    elif p.get("status") == "completed":
        c["outcome"] = "completed" if c["dispatched"] else "unconfirmed"
    elif p.get("status") in ("rejected", "denied", "blocked"):
        c["outcome"] = "rejected"
    else:
        c["outcome"] = "failed"


def _replay(run, events):
    cards, calls = {}, {}
    turns = {t["turn_id"]: t for t in run["turns"]}
    visibility = defaultdict(dict)
    answered, seen = set(), set()
    for e in events:
        p = e.get("payload") or {}
        sid, tid, kind = p.get("skill_id"), e.get("turn_id"), e["kind"]
        if kind == "skill_selected" and sid:
            cards.setdefault(sid, _new_card(p))
            continue
        if not cards or tid not in turns:
            continue
        if kind == "skill_injected" and sid in cards:
            visibility[tid][sid] = {**p, "name": cards[sid]["name"]}
            continue
        active = [key for key, v in visibility[tid].items() if v.get("present")]
        if not active:
            continue
        if kind in ("tool_started", "tool_dispatched", "tool_completed"):
            _call(calls, tid, p, kind, active)
        elif kind == "answer":
            answered.add(tid)
            # Same bounded public preview already in the journal, no private model trace.
            turns[tid]["model_text"] = str(p.get("text") or "")[:1200]
        elif kind == "skill_evaluated" and sid in active:
            cid, via = p.get("call_id"), p.get("evidence")
            valid = ((via == "answer" and tid in answered and not cid)
                     or (via == "tool" and
                         calls.get((tid, cid), {}).get("outcome") == "completed"))
            key = (tid, sid, via, cid)
            if valid and key not in seen:
                seen.add(key)
                proof = {"turn_id": tid, "turn": turns[tid].get("turn"),
                         "sequence": e.get("sequence"), "shared": len(active) > 1,
                         "call_id": cid, "evidence": via}
                _observe(cards[sid], proof, p.get("matches") or [])
    for tid, turn in turns.items():
        views = turn["skills"] = list(visibility[tid].values())
        n = sum(bool(v.get("present")) for v in views)
        for v in views:
            card = cards[v["skill_id"]]
            card["requests"] += 1
            card["active_turns"] += int(bool(v.get("present")))
            card["shared_turns"] += int(n > 1 and v.get("present"))
            card["partial"] += int(v.get("state") == "partial")
            card["absent"] += int(not v.get("present"))
            card["compactions"] += int(bool(v.get("compacted")))
        for tool in turn.get("tools", ()):
            c = calls.get((tid, tool["call_id"]))
            if c:
                tool.update(dispatched=c["dispatched"], skill_outcome=c["outcome"])
    for sid, card in cards.items():
        card["scope"] = _scope([c for c in calls.values() if c["owners"] == (sid,)])
        if card["depth"] is not None:
            card["covered"] = sum(s["status"] != "unverified" for s in card["steps"])
            card["coverage"] = card["covered"] / card["total"]
            card["depth_ratio"] = card["depth"] / card["total"]
    run["skills"] = list(cards.values())
    shared = [c for c in calls.values() if len(c["owners"]) > 1]
    if shared:
        run["shared_scope"] = _scope(shared)
    else:
        run.pop("shared_scope", None)


def attach_skills(runs, events):
    """Enrich trajectory views in journal sequence order without any extra DB queries."""
    by_run = defaultdict(list)
    for event in events:
        kind = event["kind"]
        if kind.startswith("skill_") or kind in (
                "answer", "tool_started", "tool_dispatched", "tool_completed"):
            by_run[event.get("run_id")].append(event)
    for run in runs:
        _replay(run, by_run[run["run_id"]])
