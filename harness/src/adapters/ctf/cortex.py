"""AOVS-Cortex 图谱层（L3，唯一真相层）——纯库，无网络无进程。

依据 DESIGN_fusion.md v3.2 实现：
- §1.1 DDL + 触发器：I1 append-only、lesson 唯一合法 UPDATE=sample_count 增加
- §1.3 状态机：CAS 转换（claim/complete/fail/cancel/supersede）
- §3.1 投影：类型感知过滤 + eTLD+1 域名迁移 + 信息素衰减 + 预算裁剪
- §3.2 ΔK：knowledge_version 哈希覆盖集
- §24 R1：lesson.assignment_mechanism ∈ uct|model，投影因果折扣 0.7
- §25 R2：pattern 写入端规范词汇表归一
- §2.4 冲突检测：tool 级 flag 声明与 platform 判定矛盾 → anomaly
- §1.2 幂等：challenge+type+provenance+data_digest 唯一索引
"""
from __future__ import annotations
import hashlib
import ipaddress
import json
import re
import sqlite3
import threading
import time

from .vocabulary import normalize, is_canonical
from oi_core.storage.atomic import redact, trial_records, read_artifact

SCHEMA = """
CREATE TABLE IF NOT EXISTS cortex_fact (
  id INTEGER PRIMARY KEY,
  challenge_id TEXT NOT NULL,
  type TEXT NOT NULL,
  data TEXT NOT NULL,
  data_digest TEXT NOT NULL,
  provenance TEXT NOT NULL,
  supersedes INTEGER,
  scope TEXT NOT NULL,
  created_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_fact_idem
  ON cortex_fact(challenge_id, type, provenance, data_digest);
CREATE INDEX IF NOT EXISTS idx_fact_chal
  ON cortex_fact(challenge_id, type, id DESC);

CREATE TRIGGER IF NOT EXISTS forbid_fact_update
BEFORE UPDATE ON cortex_fact FOR EACH ROW
BEGIN SELECT RAISE(ABORT, 'I1: cortex_fact is append-only'); END;
CREATE TRIGGER IF NOT EXISTS forbid_fact_delete
BEFORE DELETE ON cortex_fact FOR EACH ROW
BEGIN SELECT RAISE(ABORT, 'I1: cortex_fact is append-only'); END;

CREATE TABLE IF NOT EXISTS cortex_intent (
  id INTEGER PRIMARY KEY,
  challenge_id TEXT NOT NULL,
  from_facts TEXT NOT NULL,
  tier INTEGER NOT NULL DEFAULT 0,
  state TEXT NOT NULL,
  state_at REAL NOT NULL,
  budget_steps INTEGER NOT NULL,
  budget_used INTEGER NOT NULL DEFAULT 0,
  knowledge_version TEXT,
  outcome TEXT
);
CREATE INDEX IF NOT EXISTS idx_intent_chal ON cortex_intent(challenge_id, state);

CREATE TABLE IF NOT EXISTS cortex_lesson (
  id INTEGER PRIMARY KEY,
  pattern TEXT NOT NULL,
  worked TEXT NOT NULL,
  source TEXT NOT NULL,
  challenge_id TEXT,
  assignment_mechanism TEXT NOT NULL DEFAULT 'model',
  pheromone_base REAL NOT NULL,
  half_life_h REAL NOT NULL DEFAULT 48,
  sample_count INTEGER NOT NULL DEFAULT 1,
  created_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_lesson_sig
  ON cortex_lesson(pattern, worked);

DROP TRIGGER IF EXISTS forbid_lesson_mutate;
CREATE TRIGGER forbid_lesson_mutate
BEFORE UPDATE ON cortex_lesson FOR EACH ROW
WHEN NEW.id IS NOT OLD.id OR NEW.pattern IS NOT OLD.pattern
  OR NEW.worked IS NOT OLD.worked OR NEW.half_life_h IS NOT OLD.half_life_h
  OR NEW.source IS NOT OLD.source OR NEW.challenge_id IS NOT OLD.challenge_id
  OR NEW.assignment_mechanism IS NOT OLD.assignment_mechanism
  OR NEW.created_at IS NOT OLD.created_at
  OR NOT ((NEW.sample_count > OLD.sample_count AND NEW.pheromone_base = OLD.pheromone_base)
      OR (NEW.sample_count = OLD.sample_count AND NEW.pheromone_base >= 0
          AND NEW.pheromone_base < OLD.pheromone_base))
BEGIN SELECT RAISE(ABORT, 'lesson: only sample_count may increase, base may only decay by revise'); END;

CREATE TRIGGER IF NOT EXISTS forbid_lesson_delete
BEFORE DELETE ON cortex_lesson FOR EACH ROW
BEGIN SELECT RAISE(ABORT, 'lesson_delete is commander-only via explicit API'); END;

CREATE TABLE IF NOT EXISTS cortex_audit (
  id INTEGER PRIMARY KEY, at REAL NOT NULL, actor TEXT NOT NULL,
  op TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cortex_harvest (
  intent_id INTEGER PRIMARY KEY, summary TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cortex_lesson_evidence (
  lesson_id INTEGER NOT NULL, evidence_key TEXT NOT NULL,
  PRIMARY KEY (lesson_id, evidence_key)
);
INSERT OR IGNORE INTO cortex_lesson_evidence
  SELECT id, source || ':' || COALESCE(challenge_id, '-') FROM cortex_lesson;
"""

FACT_TYPES = ("flag_submitted", "service_found", "credential", "technique_used",
              "failed_approach", "anomaly")
PROVENANCE = ("platform", "tool", "model")
LESSON_SOURCES = ("harvested", "curated")
ASSIGNMENT = ("uct", "model")

DEFAULT_HALF_LIFE_H = 48.0
PROJECTION_THRESHOLD = 0.3
CAUSAL_DISCOUNT_MODEL = 0.7
SEED_BUDGET = 1500


def _digest(data: dict) -> str:
    blob = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:16]


def _etld1(host: str) -> str | None:
    """注册域（简化 eTLD+1）：非 IP 取末两标签；IP/单标签返回 None（不可证同源）。"""
    host = (host or "").strip().lower().rstrip(".")
    if not host:
        return None
    try:
        ipaddress.ip_address(host)
        return None                      # IP：按 §3.1 一律不迁移
    except ValueError:
        pass
    labels = host.split(".")
    if len(labels) < 2:
        return None
    if any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels):
        return None
    # No public suffix database is bundled. Unknown public hosts require exact
    # host agreement; guessing the last two labels would merge unrelated co.uk
    # tenants or github.io sites. The private CTF namespace is explicitly known.
    return ".".join(labels[-2:]) if labels[-1] == "internal" else host


def _locked(fn):
    """跨线程串行化：HTTP 处理线程/worker/主线程共用一个连接（单写者语义）。"""
    def wrapper(self, *a, **k):
        with self.lock:
            return fn(self, *a, **k)
    return wrapper


def _transaction(fn):
    def wrapper(self, *args, **kwargs):
        with self.lock:
            name = "op_" + fn.__name__
            before = dict(self.metrics)
            self.conn.execute("SAVEPOINT " + name)
            try:
                result = fn(self, *args, **kwargs)
                self.conn.execute("RELEASE " + name)
                return result
            except BaseException:
                self.conn.execute("ROLLBACK TO " + name)
                self.conn.execute("RELEASE " + name)
                self.metrics = before
                raise
    return wrapper


class Cortex:
    def __init__(self, db_path: str):
        self.conn = sqlite3.connect(db_path, isolation_level=None,
                                     check_same_thread=False)  # 显式事务；跨线程由 lock 串行
        self.lock = threading.RLock()
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.executescript(SCHEMA)
        self.metrics = {"facts_inserted": 0, "harvest_dedup": 0, "retry_rejected": 0,
                        "lessons_upserted": 0, "anomalies": 0}

    @_locked
    def close(self):
        self.conn.close()

    # ── 审计（§1.1 v3）────────────────────────────────────────────────────
    @_locked
    def audit(self, actor: str, op: str, detail: str):
        self.conn.execute("INSERT INTO cortex_audit(at,actor,op,detail) VALUES(?,?,?,?)",
                          (time.time(), actor, op, redact(detail)[:500]))

    # ── Fact：append-only + 幂等 ─────────────────────────────────────────
    @_locked
    def add_fact(self, challenge_id: str, type_: str, data: dict, provenance: str,
                 scope: str = "challenge", supersedes: int | None = None) -> int | None:
        if type_ not in FACT_TYPES or provenance not in PROVENANCE or not isinstance(data, dict):
            raise ValueError("invalid fact type, provenance or data")
        if scope not in {"challenge", "infra", "global"}:
            raise ValueError("invalid fact scope")
        data = redact(data)
        # I3：correct=true 的 flag 只允许 platform 溯源
        if type_ == "flag_submitted" and data.get("correct") is True and provenance != "platform":
            raise ValueError("I3 violation: correct flag requires platform provenance")
        # I2：置换约束——同题同型且 id 更小
        if supersedes is not None:
            old = self.conn.execute("SELECT challenge_id,type FROM cortex_fact WHERE id=?",
                                    (supersedes,)).fetchone()
            if not old or old["challenge_id"] != challenge_id or old["type"] != type_:
                raise ValueError("I2 violation: supersedes must target same (challenge, type)")
        try:
            cur = self.conn.execute(
                "INSERT INTO cortex_fact(challenge_id,type,data,data_digest,provenance,"
                "supersedes,scope,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (challenge_id, type_, json.dumps(data, ensure_ascii=False), _digest(data),
                 provenance, supersedes, scope, time.time()))
            self.metrics["facts_inserted"] += 1
            return cur.lastrowid
        except sqlite3.IntegrityError:
            self.metrics["harvest_dedup"] += 1
            return None                  # I4 幂等命中：静默跳过

    @_locked
    def chain_head(self, challenge_id: str, type_: str) -> dict | None:
        """活跃链头：未被置换的最新事实（同 type）。"""
        rows = self.conn.execute(
            "SELECT * FROM cortex_fact WHERE challenge_id=? AND type=? ORDER BY id DESC",
            (challenge_id, type_)).fetchall()
        superseded = {r["supersedes"] for r in rows if r["supersedes"]}
        for r in rows:
            if r["id"] not in superseded:
                return dict(r, data=json.loads(r["data"]))
        return None

    @_locked
    def facts(self, challenge_id: str, type_: str | None = None) -> list[dict]:
        q = "SELECT * FROM cortex_fact WHERE challenge_id=?" + (" AND type=?" if type_ else "")
        args = (challenge_id, type_) if type_ else (challenge_id,)
        return [dict(r, data=json.loads(r["data"])) for r in self.conn.execute(q, args)]

    @_locked
    def solved_challenges(self, category: str | None) -> list[dict]:
        rows = self.conn.execute(
            "SELECT challenge_id, data FROM cortex_fact WHERE type='flag_submitted' "
            "AND provenance='platform' ORDER BY id").fetchall()
        seen = {}
        for r in rows:
            d = json.loads(r["data"])
            if (d.get("correct") is True and d.get("fully_solved", True) is True
                    and (category is None or d.get("category") == category)):
                seen.setdefault(r["challenge_id"], d)
        return [{"challenge_id": k, "technique": v.get("technique", "")} for k, v in seen.items()]

    # ── Intent：CAS 状态机（§1.3）─────────────────────────────────────────
    def _cas(self, intent_id: int, expect: str, new: str) -> bool:
        cur = self.conn.execute(
            "UPDATE cortex_intent SET state=?, state_at=? WHERE id=? AND state=?",
            (new, time.time(), intent_id, expect))
        return cur.rowcount == 1

    @_transaction
    def open_intent(self, challenge_id: str, tier: int, budget_steps: int,
                    knowledge_version: str) -> int:
        fact_ids = [f["id"] for f in self.facts(challenge_id)]
        cur = self.conn.execute(
            "INSERT INTO cortex_intent(challenge_id,from_facts,tier,state,state_at,"
            "budget_steps,knowledge_version) VALUES(?,?,?,?,?,?,?)",
            (challenge_id, json.dumps(fact_ids), tier, "open", time.time(),
             budget_steps, knowledge_version))
        self.conn.execute(
            "UPDATE cortex_intent SET state='superseded', state_at=? "
            "WHERE challenge_id=? AND state IN ('failed','interrupted')",
            (time.time(), challenge_id))
        return cur.lastrowid

    @_locked
    def claim(self, intent_id: int) -> bool:
        return self._cas(intent_id, "open", "claimed")

    @_locked
    def complete(self, intent_id: int, outcome: dict, budget_used: int) -> bool:
        cur = self.conn.execute(
            "UPDATE cortex_intent SET state='done', state_at=?, outcome=?, budget_used=? "
            "WHERE id=? AND state='claimed'",
            (time.time(), json.dumps(outcome, ensure_ascii=False), budget_used, intent_id))
        return cur.rowcount == 1

    @_locked
    def fail(self, intent_id: int, budget_used: int, outcome: dict | None = None) -> bool:
        outcome_json = json.dumps(outcome, ensure_ascii=False) if outcome else None
        cur = self.conn.execute(
            "UPDATE cortex_intent SET state='failed', state_at=?, budget_used=?, "
            "outcome=COALESCE(?, outcome) WHERE id=? AND state='claimed'",
            (time.time(), budget_used, outcome_json, intent_id))
        return cur.rowcount == 1

    @_locked
    def cancel(self, intent_id: int) -> bool:
        return (self._cas(intent_id, "open", "archived")
                or self._cas(intent_id, "claimed", "archived"))

    @_locked
    def intent(self, intent_id: int) -> dict | None:
        r = self.conn.execute("SELECT * FROM cortex_intent WHERE id=?", (intent_id,)).fetchone()
        return dict(r, from_facts=json.loads(r["from_facts"]),
                    outcome=json.loads(r["outcome"]) if r["outcome"] else None) if r else None

    @_locked
    def intents(self, challenge_id: str | None = None) -> list[dict]:
        q = "SELECT * FROM cortex_intent" + (" WHERE challenge_id=?" if challenge_id else "")
        rows = self.conn.execute(q + " ORDER BY id", (challenge_id,) if challenge_id else ()).fetchall()
        return [dict(r, from_facts=json.loads(r["from_facts"])) for r in rows]

    # ── Lesson：R1 因果标记 + R2 词汇归一 + 幂等合并 ─────────────────────
    @_transaction
    def upsert_lesson(self, pattern: str, worked: str, source: str,
                      challenge_id: str | None = None,
                      assignment: str = "model") -> int:
        if source not in LESSON_SOURCES or assignment not in ASSIGNMENT:
            raise ValueError("invalid lesson provenance")
        if not isinstance(pattern, str) or not pattern.strip() or not isinstance(worked, str) or not worked.strip():
            raise ValueError("lesson requires nonempty pattern and worked")
        p = normalize(pattern)
        worked = redact(worked)[:200]
        evidence = f"{source}:{challenge_id or '-'}"
        base = 0.8 if source == "curated" else 0.7
        r = self.conn.execute("SELECT id,source,assignment_mechanism FROM cortex_lesson "
                              "WHERE pattern=? AND worked=?", (p, worked[:200])).fetchone()
        if r:
            inserted = self.conn.execute(
                "INSERT OR IGNORE INTO cortex_lesson_evidence VALUES(?,?)", (r["id"], evidence))
            if inserted.rowcount:
                self.conn.execute("UPDATE cortex_lesson SET sample_count=sample_count+1 "
                                  "WHERE id=?", (r["id"],))
            return r["id"]
        cur = self.conn.execute(
            "INSERT INTO cortex_lesson(pattern,worked,source,challenge_id,"
            "assignment_mechanism,pheromone_base,half_life_h,sample_count,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (p, worked[:200], source, challenge_id, assignment, base,
             DEFAULT_HALF_LIFE_H, 1, time.time()))
        self.metrics["lessons_upserted"] += 1
        self.conn.execute("INSERT INTO cortex_lesson_evidence VALUES(?,?)", (cur.lastrowid, evidence))
        return cur.lastrowid

    @_locked
    def lesson(self, lesson_id: int) -> dict:
        row = self.conn.execute("SELECT * FROM cortex_lesson WHERE id=?", (lesson_id,)).fetchone()
        if row is None:
            raise ValueError("unknown lesson")
        return dict(row)

    @_locked
    def lessons(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM cortex_lesson ORDER BY id")]

    @_transaction
    def revise_lesson(self, lesson_id: int, new_worked: str) -> int | None:
        """§23.2 修订 = append 式：插入新行（新 worked，base 重置），旧行毒化衰减。
        与 I1 精神一致（不原地改语义），历史保留。返回新行 id。"""
        old = self.lesson(lesson_id)
        if redact(new_worked)[:200] == old["worked"]:
            return lesson_id
        new_id = self.upsert_lesson(old["pattern"], new_worked, old["source"],
                                    old["challenge_id"], old["assignment_mechanism"])
        self.poison_lesson(lesson_id)
        self.audit("dispatcher", "lesson_revise",
                   f"{old['pattern']} #{lesson_id} -> #{new_id}: {new_worked[:80]}")
        return new_id

    @_transaction
    def poison_lesson(self, lesson_id: int) -> bool:
        """§23.2 收缩：base×0.3（保守收缩不删除，保留恢复路径）。"""
        old = self.lesson(lesson_id)
        self.audit("dispatcher", "lesson_contract",
                   f"{old['pattern']} base {old['pheromone_base']} -> {old['pheromone_base']*0.3:.2f}")
        self.conn.execute("UPDATE cortex_lesson SET pheromone_base=pheromone_base*0.3 "
                          "WHERE id=?", (lesson_id,))
        return True

    def pheromone(self, lesson: dict, now: float | None = None) -> float:
        now = time.time() if now is None else now
        age_h = max(0.0, (now - lesson["created_at"]) / 3600.0)
        return lesson["pheromone_base"] * (0.5 ** (age_h / lesson["half_life_h"]))

    def confidence(self, lesson: dict, now: float | None = None) -> float:
        sample_mod = min(1.0, 0.5 + 0.5 * lesson["sample_count"] / 3.0)
        causal = 1.0 if lesson["assignment_mechanism"] == "uct" else CAUSAL_DISCOUNT_MODEL
        return self.pheromone(lesson, now) * sample_mod * causal

    # ── 匹配（R2：词汇表精确运算）────────────────────────────────────────
    @staticmethod
    def challenge_tokens(meta: dict) -> set[str]:
        toks = set()
        for t in (meta.get("tags") or []):
            toks.add(normalize(str(t)))
        if meta.get("category"):
            toks.add(normalize(str(meta["category"])))
        desc = (meta.get("description") or "")[:500].lower()
        for w in re.findall(r"[a-z]{3,}", desc):
            toks.add(normalize(w))
        return {t for t in toks if is_canonical(t)}

    @_locked
    def matching_lessons(self, meta: dict) -> list[dict]:
        """AND 语义：lesson.pattern 必须精确 ∈ 题的规范 token 集。"""
        toks = self.challenge_tokens(meta)
        if not toks:
            return []
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM cortex_lesson WHERE pattern IN (" + ",".join("?" for _ in toks)
            + ") ORDER BY id", sorted(toks))]

    # ── ΔK（§3.2）───────────────────────────────────────────────────────
    @_locked
    def knowledge_version(self, challenge_id: str, meta: dict) -> str:
        items = []
        for f in self.facts(challenge_id):
            items.append(f"f:{f['id']}:{f['data_digest']}")
        for l in self.matching_lessons(meta):
            items.append(f"l:{l['id']}:{l['sample_count']}:{l['pheromone_base']}")
        for s in self.solved_challenges(meta.get("category") or ""):
            items.append(f"s:{s['challenge_id']}")
        blob = "|".join(sorted(items))
        return hashlib.sha256(blob.encode()).hexdigest()[:16]

    @_locked
    def retry_legal(self, challenge_id: str, meta: dict) -> tuple[bool, str]:
        """ΔK 检查：与最近 failed 意图的 knowledge_version 比较。"""
        intents = self.intents(challenge_id)
        failed = [i for i in intents if i["state"] == "failed"]
        if not failed:
            return True, "no-failed-history"
        last = self.intent(failed[-1]["id"])
        prev_version = (last.get("outcome") or {}).get("knowledge_version")
        if prev_version and prev_version == self.knowledge_version(challenge_id, meta):
            self.metrics["retry_rejected"] += 1
            return False, "knowledge_unchanged"
        return True, "knowledge_changed"

    # ── 投影（§3.1，类型感知 + 预算裁剪）────────────────────────────────
    @_locked
    def project(self, challenge_id: str, meta: dict, now: float | None = None,
                budget: int = SEED_BUDGET) -> dict:
        now = time.time() if now is None else now
        seed: dict = {"failed": [], "services": [], "credentials": [],
                      "techniques": [], "solved": []}

        head = self.chain_head(challenge_id, "failed_approach")
        if head:
            seed["failed"].append(head["data"])
        for f in self.facts(challenge_id, "service_found"):
            seed["services"].append(f["data"])
        for f in self.facts(challenge_id, "credential"):
            seed["credentials"].append(f["data"])

        # 凭据：仅同注册域迁移（§3.1 [2]）
        reg = {_etld1(s.get("host") or _host_of(s.get("url", "")))
               for s in seed["services"]}
        reg.discard(None)
        for f in self.conn.execute(
                "SELECT data FROM cortex_fact WHERE type='credential' AND scope='infra'"):
            d = json.loads(f["data"])
            if _etld1(d.get("host", "")) in reg:
                seed["credentials"].append({"value": d.get("value", "")})

        # 技术命中：conf ≥ 0.3，按置信排序（§3.1 [3] + R1 折扣在 confidence 内）
        hits = sorted(((self.confidence(l, now), l) for l in self.matching_lessons(meta)),
                      key=lambda x: -x[0])
        for conf, l in hits:
            if conf < PROJECTION_THRESHOLD:
                continue
            seed["techniques"].append({"pattern": l["pattern"], "worked": l["worked"],
                                       "confidence": round(conf, 2),
                                       "assigned": l["assignment_mechanism"]})

        # 同类已解（platform 级 only）
        seed["solved"] = self.solved_challenges(meta.get("category") or "")[:15]

        return _clip(seed, budget)

    # ── 收割（事务；I4 幂等；§2.4 冲突→anomaly；R1 试验分配）─────────────
    @_locked
    def harvest(self, run_dir: str, challenge_id: str, meta: dict,
                intent_id: int, result_override: dict | None = None) -> dict:
        import pathlib
        previous = self.conn.execute("SELECT summary FROM cortex_harvest WHERE intent_id=?",
                                     (intent_id,)).fetchone()
        if previous:
            self.metrics["harvest_dedup"] += 1
            return json.loads(previous["summary"])
        intent = self.intent(intent_id)
        if not intent or intent["challenge_id"] != challenge_id or intent["state"] != "claimed":
            raise ValueError("harvest requires a claimed intent for this challenge")
        p = pathlib.Path(run_dir)
        result = result_override if result_override is not None else _read_json(p / "result.json")
        try:
            bb = _read_json(p / "blackboard.json")
        except (ValueError, OSError):
            bb = {}
        # Solver annotations are untrusted hints, not a reason to discard platform receipts.
        for key in ("findings", "credentials", "failed_paths", "hints"):
            value = bb.get(key, [])
            bb[key] = [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []
        answers = result.get("answers") or {}
        if not isinstance(answers, dict) or not isinstance(result.get("solved", []), list):
            raise ValueError("invalid result schema")
        solved_qids = {str(q) for q in result.get("solved", []) if str(q) in answers}
        from adapters.ctf.platform_receipts import required_questions
        try:
            questions = required_questions(meta)
        except ValueError:
            questions = set()
        fully_solved = bool(questions) and questions <= solved_qids
        budget_used = int(result.get("tool_calls_made") or 0)
        before = dict(self.metrics)
        self.conn.execute("SAVEPOINT harvest_sp")
        try:
            # 1) 平台级事实：每 question 一条
            for qid, ans in (result.get("answers") or {}).items():
                self.add_fact(challenge_id, "flag_submitted",
                              {"question": qid, "answer": str(ans)[:120],
                               "correct": qid in solved_qids,
                               "fully_solved": fully_solved,
                               "category": meta.get("category", "")},
                              "platform", "challenge")
            # 2) tool 级：服务发现
            for f in (bb.get("findings") or [])[:20]:
                if f.get("type") == "port":
                    self.add_fact(challenge_id, "service_found",
                                  {"host": f.get("host", ""), "port": f.get("port"),
                                   "service": f.get("service", "unknown")}, "tool")
                elif f.get("type") == "url":
                    self.add_fact(challenge_id, "service_found",
                                  {"url": f.get("value", "")[:200]}, "tool")
            # 3) tool 级：凭据（保守 scope=challenge——host 不可证同源，H1）
            for c in (bb.get("credentials") or [])[:10]:
                self.add_fact(challenge_id, "credential",
                              {"value": str(c.get("value", ""))[:60], "host": ""},
                              "tool", "challenge")
            # 4) 失败路径（链头置换语义：新失败置换旧失败）
            old_failed = self.chain_head_id(challenge_id, "failed_approach")
            if not fully_solved:
                approaches = [str(a.get("approaches", ""))[:120]
                              for a in (bb.get("failed_paths") or [])[:3]]
                if approaches:
                    self.add_fact(challenge_id, "failed_approach",
                                  {"approaches": approaches}, "tool",
                                  supersedes=old_failed)
            # 5) R1：试验 → lesson（reward=1 的 uct/model 试验分别落账）
            for t in trial_records(bb.get("trials"))[:20]:
                if (solved_qids and type(t.get("reward")) in {int,float} and t["reward"] == 1
                    and type(t.get("n")) is int and t["n"] >= 1):
                    self.upsert_lesson(str(t.get("technique") or "unknown"),
                                       str(t.get("worked") or "见试验记录")[:200],
                                       "harvested", challenge_id,
                                       "uct" if t.get("assigned") == "uct" else "model")
            # 6) 冲突检测：tool 声称的 flag 候选 vs 平台判定
            for h in (bb.get("hints") or [])[:10]:
                val = str(h.get("value", ""))
                if val and val not in (result.get("answers") or {}).values() \
                        and val.startswith(("FLAG", "flag", "CTF", "ctf")) and "{" in val:
                    self.add_fact(challenge_id, "anomaly",
                                  {"conflict": "tool_flag_unconfirmed",
                                   "value": val[:100]}, "tool", "global")
                    self.metrics["anomalies"] += 1
            # 7) 意图终态（infra 失败不锁 ΔK——P2 只锁知识性失败：卷路径/启动类
            #    错误没消耗任何打法，重试合法；真打过的失败才记 knowledge_version）
            infra = (not questions or not result or result.get("state") in ("no_result", "launch_failed")
                     or result.get("stop_reason") in {"no_task", "llm_error", "dry_run", "interrupted"})
            if fully_solved:
                self.complete(intent_id,
                              {"solved": sorted(solved_qids),
                               "stop_reason": result.get("stop_reason")},
                              budget_used)
            else:
                outcome = {"stop_reason": result.get("stop_reason"),
                           "infra_failure": bool(infra)}
                if not infra:
                    outcome["knowledge_version"] = self.knowledge_version(
                        challenge_id, meta)
                self.fail(intent_id, budget_used, outcome)
            summary = {"facts": self.metrics["facts_inserted"] - before["facts_inserted"],
                       "solved": fully_solved, "partial_solved": sorted(solved_qids), "budget_used": budget_used,
                       "infra_failure": infra,
                       "dedup": self.metrics["harvest_dedup"] - before["harvest_dedup"]}
            self.conn.execute("INSERT INTO cortex_harvest VALUES(?,?)",
                              (intent_id, json.dumps(summary)))
            self.conn.execute("RELEASE harvest_sp")
        except BaseException:
            self.conn.execute("ROLLBACK TO harvest_sp")
            self.conn.execute("RELEASE harvest_sp")
            self.metrics = before
            raise
        return summary

    def chain_head_id(self, challenge_id: str, type_: str) -> int | None:
        head = self.chain_head(challenge_id, type_)
        return head["id"] if head else None

    @_locked
    def metrics_snapshot(self) -> dict:
        counts = {"facts": self.conn.execute("SELECT COUNT(*) c FROM cortex_fact").fetchone()["c"],
                  "lessons": self.conn.execute("SELECT COUNT(*) c FROM cortex_lesson").fetchone()["c"],
                  "intents": {s: self.conn.execute(
                      "SELECT COUNT(*) c FROM cortex_intent WHERE state=?", (s,)).fetchone()["c"]
                      for s in ("open", "claimed", "done", "failed", "superseded", "archived")}}
        return {"gauges": counts, "counters": dict(self.metrics)}


def _host_of(url: str) -> str:
    m = re.match(r"https?://([^/:]+)", url or "")
    return m.group(1) if m else ""


def _read_json(path):
    try:
        return read_artifact(path)
    except FileNotFoundError:
        return {}


def _clip(seed: dict, budget: int) -> dict:
    """§3.1 [5] 裁剪：牺牲顺序 solved尾→services尾→failed尾→credentials尾→techniques尾；
    永不牺牲 failed 全部与 techniques[0]。"""
    def size(s):
        return len(json.dumps(s, ensure_ascii=False))

    order = ["solved", "services", "failed", "credentials", "techniques"]
    protected = {"failed": 1, "techniques": 1}     # 至少保留 1 条
    total = size(seed)
    for key in order:
        while total > budget and len(seed[key]) > protected.get(key, 0):
            removed = seed[key].pop()
            total -= size(removed) + (2 if seed[key] else 0)
    def compact(value, limit):
        if isinstance(value, str):
            return value[:limit]
        if isinstance(value, list):
            return [compact(x, limit) for x in value[:3]]
        if isinstance(value, dict):
            return {k: compact(v, limit) for k, v in list(value.items())[:8]}
        return value
    limit = 128
    while size(seed) > budget and limit:
        for key in protected:
            seed[key] = [compact(v, limit) for v in seed[key]]
        limit //= 2
    if size(seed) > budget:
        # A tiny budget must fail explicitly instead of exceeding its contract.
        raise ValueError("projection budget cannot hold protected records")
    return seed
