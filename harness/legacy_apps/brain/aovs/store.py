from __future__ import annotations
import heapq
import json
import operator
import re
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from .util import AppError, digest, dumps, now, uid, require_text, integer
from .operation_ledger import OperationLedgerMixin

CITATION_RE = re.compile(r"\[(S[a-f0-9]{12}):L(\d+)(?:-L?(\d+))?\]")
SOURCE_MARKER_RE = re.compile(r"\[(S[a-f0-9]+)[^\]]*\]")

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS projects(
 id TEXT PRIMARY KEY,title TEXT NOT NULL,constraints_text TEXT NOT NULL,created TEXT NOT NULL,
 revision INTEGER NOT NULL DEFAULT 1,allow_network INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS sources(
 id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES projects(id),logical_key TEXT NOT NULL,
 title TEXT NOT NULL,uri TEXT NOT NULL,text TEXT NOT NULL,sha TEXT NOT NULL,created TEXT NOT NULL,
 active INTEGER NOT NULL DEFAULT 1,previous_id TEXT,raw BLOB,media_type TEXT NOT NULL DEFAULT 'text/plain');
CREATE INDEX IF NOT EXISTS source_project ON sources(project_id,active);
CREATE TABLE IF NOT EXISTS chunks(
 id INTEGER PRIMARY KEY,source_id TEXT NOT NULL REFERENCES sources(id),start_line INTEGER NOT NULL,
 end_line INTEGER NOT NULL,text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs(
 id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES projects(id),goal TEXT NOT NULL,
 status TEXT NOT NULL,profile_ids TEXT NOT NULL,reviewer_id TEXT NOT NULL DEFAULT '',rotate_every INTEGER NOT NULL,
 max_calls INTEGER NOT NULL,max_budget INTEGER NOT NULL,max_seconds INTEGER NOT NULL,
 calls INTEGER NOT NULL DEFAULT 0,accounted_tokens INTEGER NOT NULL DEFAULT 0,
 elapsed REAL NOT NULL DEFAULT 0,step INTEGER NOT NULL DEFAULT 0,created TEXT NOT NULL,updated TEXT NOT NULL,
 checkpoint TEXT NOT NULL DEFAULT '{}',plan TEXT NOT NULL DEFAULT '',open_questions TEXT NOT NULL DEFAULT '',
 error TEXT NOT NULL DEFAULT '',report TEXT NOT NULL DEFAULT '',report_title TEXT NOT NULL DEFAULT '',
 report_dependencies TEXT NOT NULL DEFAULT '{}',review TEXT NOT NULL DEFAULT '',verification TEXT NOT NULL DEFAULT '{}',
 accepted_at TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS runs_project ON runs(project_id,created);
CREATE INDEX IF NOT EXISTS runs_project_page ON runs(project_id,created DESC,id DESC);
CREATE TABLE IF NOT EXISTS events(
 id INTEGER PRIMARY KEY AUTOINCREMENT,run_id TEXT NOT NULL REFERENCES runs(id),time TEXT NOT NULL,
 kind TEXT NOT NULL,data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS calls(
 id TEXT PRIMARY KEY,run_id TEXT NOT NULL REFERENCES runs(id),profile_id TEXT NOT NULL,model TEXT NOT NULL,
 protocol TEXT NOT NULL,created TEXT NOT NULL,status TEXT NOT NULL,reserved INTEGER NOT NULL,
 input_tokens INTEGER,output_tokens INTEGER,latency REAL,request_hash TEXT NOT NULL,
 finish_reason TEXT NOT NULL DEFAULT '',error TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS observations(
 run_id TEXT NOT NULL REFERENCES runs(id),source_id TEXT NOT NULL REFERENCES sources(id),
 start_line INTEGER NOT NULL,end_line INTEGER NOT NULL,sha TEXT NOT NULL,
 PRIMARY KEY(run_id,source_id,start_line,end_line));
CREATE TABLE IF NOT EXISTS claims(
 id TEXT PRIMARY KEY,project_id TEXT NOT NULL REFERENCES projects(id),run_id TEXT REFERENCES runs(id),
 statement TEXT NOT NULL,kind TEXT NOT NULL,scope TEXT NOT NULL,limitations TEXT NOT NULL,
 citations TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'proposed',created TEXT NOT NULL,
 operation_id TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS operations(
 id TEXT PRIMARY KEY,run_id TEXT NOT NULL REFERENCES runs(id),name TEXT NOT NULL,args_hash TEXT NOT NULL,
 status TEXT NOT NULL,result TEXT NOT NULL DEFAULT '',created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS approvals(
 id TEXT PRIMARY KEY,run_id TEXT NOT NULL REFERENCES runs(id),project_id TEXT NOT NULL REFERENCES projects(id),
 kind TEXT NOT NULL,payload TEXT NOT NULL,status TEXT NOT NULL,created TEXT NOT NULL,result TEXT NOT NULL DEFAULT '',
 operation_id TEXT UNIQUE);
CREATE INDEX IF NOT EXISTS events_run_id ON events(run_id,id);
CREATE INDEX IF NOT EXISTS calls_run_id ON calls(run_id,created,id);
CREATE INDEX IF NOT EXISTS claims_project ON claims(project_id,created,id);
CREATE INDEX IF NOT EXISTS approvals_project ON approvals(project_id,status);
CREATE INDEX IF NOT EXISTS chunks_source ON chunks(source_id,start_line);
"""

RUN_JSON = {"profile_ids","checkpoint","report_dependencies","verification"}
CLAIM_JSON = {"citations"}


def decode_row(row: sqlite3.Row | None, fields: set[str] = set()) -> dict | None:
    if row is None:
        return None
    value = dict(row)
    for key in fields:
        if key in value:
            value[key] = json.loads(value[key])
    return value


class Store(OperationLedgerMixin):
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True,exist_ok=True)
        self.lock = threading.RLock()
        with self.connect() as c:
            c.executescript(SCHEMA)
            run_columns = {row["name"] for row in c.execute("PRAGMA table_info(runs)")}
            if "request_id" not in run_columns:
                c.execute("ALTER TABLE runs ADD COLUMN request_id TEXT NOT NULL DEFAULT ''")
            if "request_fingerprint" not in run_columns:
                c.execute("ALTER TABLE runs ADD COLUMN request_fingerprint TEXT NOT NULL DEFAULT ''")
            c.execute("CREATE UNIQUE INDEX IF NOT EXISTS runs_request_id "
                      "ON runs(request_id) WHERE request_id!=''")
            row = c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if row and row[0] != "1":
                raise AppError("数据库版本不兼容；请先备份")
            c.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('schema_version','1')")

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        c = sqlite3.connect(self.path,timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("PRAGMA busy_timeout=30000")
        try:
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:
            c.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        # All writes that need a snapshot use the same SQLite transaction.
        with self.lock, self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            yield c

    def project(self, project_id: str) -> dict:
        with self.connect() as c:
            row = decode_row(c.execute("SELECT * FROM projects WHERE id=?",(project_id,)).fetchone())
        if row is None:
            raise AppError("项目不存在",404)
        return row

    def projects(self) -> list[dict]:
        with self.connect() as c:
            return [dict(x) for x in c.execute("""SELECT p.*,
              (SELECT COUNT(*) FROM sources s WHERE s.project_id=p.id AND active=1) source_count,
              (SELECT COUNT(*) FROM runs r WHERE r.project_id=p.id) run_count
              FROM projects p ORDER BY created DESC,id DESC""")]

    def create_project(self, title: str, constraints: str = "", allow_network: bool = False) -> dict:
        require_text(title,"项目名称",160)
        require_text(constraints,"约束",12000,True)
        pid = uid("P")
        with self.transaction() as c:
            c.execute("INSERT INTO projects VALUES(?,?,?,?,?,?)",(pid,title,constraints,now(),1,int(bool(allow_network))))
        return self.project(pid)

    def update_project(self, pid: str, title: str, constraints: str, allow_network: bool) -> dict:
        self.project(pid)
        require_text(title,"项目名称",160)
        require_text(constraints,"约束",12000,True)
        with self.transaction() as c:
            c.execute("UPDATE projects SET title=?,constraints_text=?,allow_network=?,revision=revision+1 WHERE id=?",
                      (title,constraints,int(bool(allow_network)),pid))
            c.execute("UPDATE runs SET status='stale',accepted_at='' WHERE project_id=? AND status='accepted'",(pid,))
        return self.project(pid)

    def add_source(self, pid: str, title: str, text: str, uri: str = "", logical_key: str | None = None,
                   raw: bytes | None = None, media_type: str = "text/plain") -> dict:
        self.project(pid)
        require_text(title,"资料标题",300)
        require_text(text,"资料正文",2_000_000)
        require_text(uri,"来源地址",3000,True)
        text = text.replace("\r\n","\n").replace("\r","\n")
        key = logical_key or uri or "manual:" + title
        sha = digest(text)
        with self.transaction() as c:
            old = c.execute("SELECT id,sha FROM sources WHERE project_id=? AND logical_key=? AND active=1",(pid,key)).fetchone()
            if old and old["sha"] == sha:
                sid = old["id"]
            else:
                sid = uid("S")
                if old:
                    c.execute("UPDATE sources SET active=0 WHERE id=?",(old["id"],))
                    for claim in c.execute("SELECT id,citations FROM claims WHERE project_id=? AND status!='rejected'",(pid,)).fetchall():
                        if any(x["source_id"] == old["id"] for x in json.loads(claim["citations"])):
                            c.execute("UPDATE claims SET status='stale' WHERE id=?",(claim["id"],))
                    for run in c.execute("SELECT id,report_dependencies,status FROM runs WHERE project_id=? AND report!=''",(pid,)).fetchall():
                        if old["id"] in json.loads(run["report_dependencies"]):
                            c.execute("UPDATE runs SET status=CASE WHEN status IN ('accepted','needs_review') THEN 'stale' ELSE status END,accepted_at='' WHERE id=?",(run["id"],))
                c.execute("INSERT INTO sources VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",(sid,pid,key,title,uri,text,sha,now(),1,old["id"] if old else None,raw,media_type))
                # The column count above is checked by the test suite; see source table definition.
                lines = text.splitlines() or [text]
                start = 0
                while start < len(lines):
                    end, length = start,0
                    while end < len(lines) and (length < 1800 or end == start) and end-start < 80:
                        length += len(lines[end])+1
                        end += 1
                    c.execute("INSERT INTO chunks(source_id,start_line,end_line,text) VALUES(?,?,?,?)",(sid,start+1,end,"\n".join(lines[start:end])))
                    start = end if end-start <= 2 else end-2
                    if end == len(lines):
                        break
                if hasattr(self,"_source_update_tx"):
                    self._source_update_tx(c,pid,sid,sha,title,uri,old["id"] if old else None)
        return self.source(pid,sid)

    def sources(self, pid: str, include_inactive: bool = False) -> list[dict]:
        self.project(pid)
        with self.connect() as c:
            rows = c.execute("SELECT id,title,uri,sha,created,active,previous_id,media_type,length(text) chars FROM sources WHERE project_id=? " + ("" if include_inactive else "AND active=1 ") + "ORDER BY created DESC,id DESC",(pid,))
            return [dict(r) for r in rows]

    def source(self, pid: str, sid: str) -> dict:
        with self.connect() as c:
            row = c.execute("SELECT * FROM sources WHERE id=? AND project_id=?",(sid,pid)).fetchone()
        if row is None:
            raise AppError("资料不存在或不属于当前项目",404)
        result = dict(row)
        result.pop("raw",None)
        return result

    def read_source(self, pid: str, sid: str, start: int = 1, lines: int = 80, run_id: str | None = None) -> dict:
        s = self.source(pid,sid)
        all_lines = s["text"].splitlines() or [s["text"]]
        if start < 1 or start > len(all_lines):
            raise AppError("起始行超出资料范围")
        end = min(start+max(1,min(lines,120))-1,len(all_lines))
        # Limit pathological single lines without pretending the omitted portion was observed.
        selected = all_lines[start-1:end]
        if sum(len(x) for x in selected) > 16000:
            while len(selected)>1 and sum(len(x) for x in selected)>16000:
                selected.pop()
            if len(selected[0])>16000:
                raise AppError("单行超过16000字符；请按换行拆分资料后重新导入")
            end = start+len(selected)-1
        if run_id:
            self.observe(run_id,sid,start,end,s["sha"])
        return {"source_id":sid,"title":s["title"],"uri":s["uri"],"sha":s["sha"],"active":bool(s["active"]),
                "citation":f"[{sid}:L{start}-L{end}]","start_line":start,"end_line":end,"total_lines":len(all_lines),
                "next_line":end+1 if end < len(all_lines) else None,
                "text":"\n".join(f"L{i}: {v}" for i,v in enumerate(selected,start))}

    @staticmethod
    def terms(query: str) -> list[str]:
        terms = re.findall(r"[a-z0-9_]{2,}",query.lower())
        for segment in re.findall(r"[\u3400-\u9fff]+",query):
            terms.extend(segment[i:i+2] for i in range(max(1,len(segment)-1)))
        return list(dict.fromkeys(terms))[:80]

    def search(self,pid: str,query: str,limit: int = 6,run_id: str | None = None) -> list[dict]:
        require_text(query,"查询",1000)
        terms = self.terms(query)
        capacity = operator.index(max(1,min(limit,12)))
        best = []
        with self.connect() as c:
            # Ranking includes the chunk ID, so SQL needs no full-text sort and
            # Python retains only the bounded winning metadata, not source bodies.
            rows = c.execute("""SELECT ch.id,ch.source_id,ch.start_line,ch.end_line,ch.text,s.title
                        FROM chunks ch JOIN sources s ON s.id=ch.source_id
                        WHERE s.project_id=? AND s.active=1""",(pid,))
            for r in rows:
                body = r["text"].lower()
                title = r["title"].lower()
                score = sum(min(body.count(t),4)+3*int(t in title) for t in terms)
                if score or not terms:
                    candidate = (score,r["id"],r["source_id"],r["start_line"],r["end_line"],len(r["text"]))
                    if len(best) < capacity:
                        heapq.heappush(best,candidate)
                    elif candidate > best[0]:
                        heapq.heapreplace(best,candidate)
        results=[]
        for score,_,sid,start,end,length in sorted(best,reverse=True):
            # Keep legacy top-k semantics: oversized winners are omitted, not
            # replaced by a lower-ranked result that was outside the requested k.
            if length>16000:
                continue
            result = self.read_source(pid,sid,start,end-start+1,run_id)
            result["score"] = score
            results.append(result)
        return results

    def observe(self,rid: str,sid: str,start: int,end: int,sha: str) -> None:
        with self.transaction() as c:
            row = c.execute("SELECT s.project_id sp,r.project_id rp,s.sha FROM sources s,runs r WHERE s.id=? AND r.id=?",(sid,rid)).fetchone()
            if not row or row["sp"] != row["rp"] or row["sha"] != sha:
                raise AppError("无效的证据读取记录")
            c.execute("INSERT OR IGNORE INTO observations VALUES(?,?,?,?,?)",(rid,sid,start,end,sha))

    def validate_citations(self, c: sqlite3.Connection, rid: str, markdown: str, require_observed: bool = True) -> tuple[list[dict],list[str]]:
        run = c.execute("SELECT project_id FROM runs WHERE id=?",(rid,)).fetchone()
        if not run:
            raise AppError("任务不存在",404)
        refs, errors = [],[]
        matches = list(CITATION_RE.finditer(markdown))
        canonical = {m.group(0) for m in matches}
        for marker in SOURCE_MARKER_RE.finditer(markdown):
            if marker.group(0) not in canonical:
                errors.append("引用格式无效: "+marker.group(0))
        for m in matches:
            sid,start,end = m.group(1),int(m.group(2)),int(m.group(3) or m.group(2))
            row=c.execute("SELECT * FROM sources WHERE id=? AND project_id=?",(sid,run["project_id"])).fetchone()
            if not row:
                errors.append(f"未知资料 {sid}"); continue
            count = len(row["text"].splitlines()) or 1
            if not 1 <= start <= end <= count:
                errors.append(f"引用行超出范围 {m.group(0)}"); continue
            if not row["active"]:
                errors.append(f"资料已被更新替代 {sid}"); continue
            if require_observed:
                observed=c.execute("SELECT start_line,end_line FROM observations WHERE run_id=? AND source_id=? AND sha=? ORDER BY start_line",(rid,sid,row["sha"])).fetchall()
                cursor=start
                for span in observed:
                    if span["start_line"] <= cursor <= span["end_line"]:
                        cursor=span["end_line"]+1
                    if cursor>end: break
                if cursor<=end:
                    errors.append(f"引用包含本任务尚未读取的行 {m.group(0)}"); continue
            refs.append({"source_id":sid,"start":start,"end":end,"sha":row["sha"]})
        # Deduplicate while preserving order.
        refs=list({(r["source_id"],r["start"],r["end"]):r for r in refs}.values())
        return refs,errors

    def create_run(self,pid: str,goal: str,profiles: list[str],reviewer: str = "",rotate_every: int = 4,
                   max_calls: int = 20,max_budget: int = 400000,max_seconds: int = 7200) -> dict:
        run, _created = self._create_run(
            pid, goal, profiles, reviewer, rotate_every, max_calls, max_budget, max_seconds,
        )
        return run

    def create_run_idempotent(self,pid: str,goal: str,profiles: list[str],reviewer: str,
                              rotate_every: int,max_calls: int,max_budget: int,max_seconds: int,
                              request_id: str,request_fingerprint: str) -> tuple[dict,bool]:
        return self._create_run(
            pid, goal, profiles, reviewer, rotate_every, max_calls, max_budget, max_seconds,
            request_id, request_fingerprint,
        )

    def _create_run(self,pid: str,goal: str,profiles: list[str],reviewer: str,
                    rotate_every: int,max_calls: int,max_budget: int,max_seconds: int,
                    request_id: str = "",request_fingerprint: str = "") -> tuple[dict,bool]:
        self.project(pid)
        require_text(goal,"研究目标",16000)
        if request_id:
            require_text(request_id,"请求标识",128)
            if any(char.isspace() for char in request_id):
                raise AppError("请求标识不能包含空白字符")
            if (not isinstance(request_fingerprint,str) or len(request_fingerprint)!=64 or
                    any(char not in "0123456789abcdef" for char in request_fingerprint)):
                raise AppError("请求内容摘要无效")
        elif request_fingerprint:
            raise AppError("请求内容摘要需要对应的请求标识")
        rid = uid("R")
        created = True
        with self.transaction() as c:
            if request_id:
                existing = c.execute(
                    "SELECT id,request_fingerprint FROM runs WHERE request_id=?", (request_id,),
                ).fetchone()
                if existing:
                    if existing["request_fingerprint"] != request_fingerprint:
                        raise AppError("请求标识已用于不同任务内容",409,"request_id_conflict")
                    rid = existing["id"]
                    created = False
            if created:
                c.execute("""INSERT INTO runs(id,project_id,goal,status,profile_ids,reviewer_id,rotate_every,
                max_calls,max_budget,max_seconds,created,updated,request_id,request_fingerprint)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (rid,pid,goal,"queued",dumps(profiles),reviewer,rotate_every,max_calls,max_budget,
                 max_seconds,now(),now(),request_id,request_fingerprint))
                self.event_tx(c,rid,"created",{"goal":goal,"profiles":profiles,"reviewer":reviewer})
        return self.run(rid),created

    def run_for_request(self,request_id: str) -> dict | None:
        require_text(request_id,"请求标识",128)
        with self.connect() as c:
            row = c.execute("SELECT id FROM runs WHERE request_id=?",(request_id,)).fetchone()
        return self.run(row["id"]) if row else None

    def run(self,rid: str) -> dict:
        with self.connect() as c:
            result=decode_row(c.execute("SELECT * FROM runs WHERE id=?",(rid,)).fetchone(),RUN_JSON)
        if result is None:
            raise AppError("任务不存在",404)
        return result

    def runs(self,pid: str) -> list[dict]:
        self.project(pid)
        with self.connect() as c:
            return [decode_row(r,RUN_JSON) for r in c.execute("SELECT * FROM runs WHERE project_id=? ORDER BY created DESC,id DESC",(pid,))]

    def core_outcome_run_ids(self) -> list[str]:
        """List core-bound runs with report or recovery events needing replay."""
        with self.connect() as c:
            rows=c.execute("""SELECT id,checkpoint FROM runs
                WHERE report!='' OR id IN (
                    SELECT DISTINCT run_id FROM events WHERE kind IN
                    ('needs_reconciliation','operation_reconciled')
                ) ORDER BY created,id""").fetchall()
        run_ids=[]
        for row in rows:
            try:
                checkpoint=json.loads(row["checkpoint"])
            except (TypeError,ValueError) as exc:
                raise AppError("研究任务检查点损坏；停止领域事件恢复",409,
                               "runtime_checkpoint_invalid") from exc
            if not isinstance(checkpoint,dict):
                raise AppError("研究任务检查点结构无效；停止领域事件恢复",409,
                               "runtime_checkpoint_invalid")
            if checkpoint.get("runtime_mode")=="core-v1":run_ids.append(row["id"])
        return run_ids

    def run_summaries(self,pid: str,limit: int = 50,before: str | None = None) -> dict:
        """Page metadata without loading historical model checkpoints or reports."""
        self.project(pid)
        integer(limit,'limit',1,100)
        if before is not None:require_text(before,'before',100)
        columns=('id,project_id,goal,status,profile_ids,reviewer_id,rotate_every,'
                 'max_calls,max_budget,max_seconds,calls,accounted_tokens,elapsed,step,'
                 'created,updated,error,report_title,accepted_at')
        params=[pid];where='project_id=?'
        with self.connect() as c:
            if before is not None:
                anchor=c.execute('SELECT created,id FROM runs WHERE project_id=? AND id=?',(pid,before)).fetchone()
                if anchor is None:raise AppError('分页游标不存在或不属于该项目')
                where+=' AND (created,id)<(?,?)';params.extend((anchor['created'],anchor['id']))
            rows=[decode_row(row,{'profile_ids'}) for row in c.execute(
                'SELECT '+columns+' FROM runs WHERE '+where+' ORDER BY created DESC,id DESC LIMIT ?',(*params,limit+1))]
        more=len(rows)>limit;rows=rows[:limit]
        return {'runs':rows,'runs_page':{'limit':limit,'has_more':more,'next_before':rows[-1]['id'] if more else None}}

    def recent_report_cards(self,pid: str,limit: int = 10) -> list[dict]:
        """Preserve the latest-run window while returning only report references."""
        self.project(pid)
        integer(limit,'limit',1,100)
        with self.connect() as c:
            return [dict(row) for row in c.execute('''SELECT id,report_title,status FROM
                (SELECT id,report_title,status,created,report!='' AS has_report FROM runs WHERE project_id=?
                 ORDER BY created DESC,id DESC LIMIT ?) WHERE has_report ORDER BY created DESC,id DESC''',(pid,limit))]

    def update_run(self,rid: str,**values: Any) -> None:
        allowed={"status","checkpoint","plan","open_questions","error","report","report_title","report_dependencies","verification","review",
                 "step","elapsed","max_calls","max_budget","max_seconds","profile_ids","reviewer_id","accepted_at"}
        if not set(values)<=allowed:
            raise ValueError("Unexpected run field")
        encoded={k:dumps(v) if k in RUN_JSON else v for k,v in values.items()}
        encoded["updated"]=now()
        with self.transaction() as c:
            c.execute("UPDATE runs SET "+",".join(f"{k}=?" for k in encoded)+" WHERE id=?",(*encoded.values(),rid))

    @staticmethod
    def event_tx(c: sqlite3.Connection,rid: str,kind: str,data: dict) -> None:
        c.execute("INSERT INTO events(run_id,time,kind,data) VALUES(?,?,?,?)",(rid,now(),kind,dumps(data)))

    def event(self,rid: str,kind: str,data: dict) -> None:
        with self.transaction() as c:
            self.event_tx(c,rid,kind,data)

    def events(self,rid: str,after: int = 0,limit: int = 500) -> list[dict]:
        self.run(rid)
        with self.connect() as c:
            return [decode_row(row,{"data"}) for row in c.execute("SELECT * FROM events WHERE run_id=? AND id>? ORDER BY id LIMIT ?",(rid,after,limit))]

    def reserve_call(self,rid: str,profile: dict,reserved: int,request_hash: str) -> str:
        cid=uid("K")
        with self.transaction() as c:
            row=c.execute("SELECT * FROM runs WHERE id=?",(rid,)).fetchone()
            if row["status"] not in {"running","reviewing"}:
                raise AppError("任务不在执行状态",409,"stopped")
            if row["calls"]>=row["max_calls"] or (row["max_budget"]>0 and row["accounted_tokens"]+reserved>row["max_budget"]):
                raise AppError("调用数或计费上界预算不足；可增加预算后继续",409,"budget")
            c.execute("UPDATE runs SET calls=calls+1,accounted_tokens=accounted_tokens+?,updated=? WHERE id=?",(reserved,now(),rid))
            c.execute("INSERT INTO calls(id,run_id,profile_id,model,protocol,created,status,reserved,request_hash) VALUES(?,?,?,?,?,?,?,?,?)",
                      (cid,rid,profile["id"],profile["model"],profile["protocol"],now(),"inflight",reserved,request_hash))
            if hasattr(self,"authorize_call_tx"):self.authorize_call_tx(c,rid,profile,reserved,cid)
        return cid

    def complete_call(self,cid: str,status: str,input_tokens: int | None,output_tokens: int | None,latency: float,finish: str,error: str = "") -> None:
        with self.transaction() as c:
            row=c.execute("SELECT * FROM calls WHERE id=?",(cid,)).fetchone()
            if row is None or row["status"] != "inflight": return
            actual = input_tokens+output_tokens if input_tokens is not None and output_tokens is not None else row["reserved"]
            c.execute("UPDATE runs SET accounted_tokens=accounted_tokens+? WHERE id=?",(actual-row["reserved"],row["run_id"]))
            c.execute("UPDATE calls SET status=?,input_tokens=?,output_tokens=?,latency=?,finish_reason=?,error=? WHERE id=?",
                      (status,input_tokens,output_tokens,latency,finish,error,cid))
            if hasattr(self,"settle_mission_call_tx"):self.settle_mission_call_tx(c,cid,input_tokens,output_tokens)

    def call_log(self,rid: str) -> list[dict]:
        with self.connect() as c:
            return [dict(r) for r in c.execute("SELECT * FROM calls WHERE run_id=? ORDER BY created,id",(rid,))]

    def create_claim(self,rid: str,statement: str,kind: str,scope: str,limitations: str,citations: list[str],operation_id: str) -> dict:
        require_text(statement,"陈述",6000)
        if kind not in {"reported","inference","hypothesis"}:
            raise AppError("模型只能记录来源报告、推断或假设；不能自封已复现")
        require_text(scope,"适用条件",6000,True)
        require_text(limitations,"限制",6000,True)
        if not isinstance(citations,list) or not all(isinstance(x,str) for x in citations):
            raise AppError("citations 必须是引用字符串数组")
        with self.transaction() as c:
            old=c.execute("SELECT * FROM claims WHERE operation_id=?",(operation_id,)).fetchone()
            if old: return decode_row(old,CLAIM_JSON)
            refs,errors=self.validate_citations(c,rid," ".join(citations))
            if errors: raise AppError("；".join(errors))
            if kind=="reported" and not refs:
                raise AppError("来源报告必须引用已读取资料")
            pid=c.execute("SELECT project_id FROM runs WHERE id=?",(rid,)).fetchone()[0]
            claim_id=uid("C")
            c.execute("INSERT INTO claims VALUES(?,?,?,?,?,?,?,?,?,?,?)",(claim_id,pid,rid,statement,kind,scope,limitations,dumps(refs),"proposed",now(),operation_id))
            row=c.execute("SELECT * FROM claims WHERE id=?",(claim_id,)).fetchone()
        return decode_row(row,CLAIM_JSON)

    def claims(self,pid: str) -> list[dict]:
        with self.connect() as c:
            return [decode_row(r,CLAIM_JSON) for r in c.execute("SELECT * FROM claims WHERE project_id=? ORDER BY created,id",(pid,))]

    def decide_claim(self,pid: str,cid: str,accept: bool) -> None:
        with self.transaction() as c:
            row=c.execute("SELECT * FROM claims WHERE id=? AND project_id=?",(cid,pid)).fetchone()
            if not row: raise AppError("记录不存在",404)
            if accept:
                for ref in json.loads(row["citations"]):
                    s=c.execute("SELECT sha,active FROM sources WHERE id=?",(ref["source_id"],)).fetchone()
                    if not s or not s["active"] or s["sha"]!=ref["sha"]:
                        raise AppError("引用资料已失效，不能接受",409)
            if accept and hasattr(self,"_extra_claim_accept_tx"):self._extra_claim_accept_tx(c,row)
            c.execute("UPDATE claims SET status=? WHERE id=?",("accepted" if accept else "rejected",cid))

    def submit_report(self,rid: str,title: str,text: str,project_revision: int) -> dict:
        require_text(title,"报告标题",200)
        require_text(text,"报告",200000)
        with self.transaction() as c:
            row=c.execute("SELECT r.*,p.revision FROM runs r JOIN projects p ON p.id=r.project_id WHERE r.id=?",(rid,)).fetchone()
            if row["status"] not in {"running","reviewing"}:
                raise AppError("任务已经暂停或取消，不能提交",409,"stopped")
            if row["revision"] != project_revision:
                raise AppError("项目目标、权限或约束已变化；必须重建上下文",409,"stale")
            refs,errors=self.validate_citations(c,rid,text)
            if errors: raise AppError("引用校验未通过："+"；".join(errors[:12]),409,"citation")
            dependencies={r["source_id"]:r["sha"] for r in refs}
            if hasattr(self,"_report_dependencies_tx"):
                dependencies=self._report_dependencies_tx(c,rid,dependencies)
            verification={"reference_check":"passed","semantics":"not_verified","citation_count":len(refs),
                          "project_revision":project_revision,"warnings":[] if refs else ["报告没有资料引用；内容尚未获得来源支持"]}
            if hasattr(self,"workspace_snapshot"):
                verification["workspace_sha"]=self.workspace_snapshot(row["project_id"])
            if hasattr(self,"_report_record_tx"):
                self._report_record_tx(c,rid,row["project_id"],dependencies,verification)
            c.execute("UPDATE runs SET report=?,report_title=?,report_dependencies=?,verification=?,accepted_at='',updated=? WHERE id=?",
                      (text,title,dumps(dependencies),dumps(verification),now(),rid))
            self.event_tx(c,rid,"report_draft",{
                "title":title,"citation_count":len(refs),"semantic_verified":False,
                "report_sha256":digest(text),
                "verification_sha256":digest(dumps(verification)),
                "project_revision":project_revision,
            })
        return verification

    def accept_report(self,rid: str) -> None:
        with self.transaction() as c:
            r=c.execute("SELECT r.*,p.revision FROM runs r JOIN projects p ON r.project_id=p.id WHERE r.id=?",(rid,)).fetchone()
            if not r or r["status"] not in {"needs_review","stale"} or not r["report"]:
                raise AppError("任务没有待确认报告",409)
            v=json.loads(r["verification"])
            if v.get("workspace_sha") and hasattr(self,"workspace_snapshot"):
                if v["workspace_sha"]!=self.workspace_snapshot(r["project_id"]):
                    raise AppError("报告生成后的工作区已变化，请创建后续验证任务；旧报告不能确认当前代码。",409)
            if v.get("project_revision") != r["revision"]:
                raise AppError("报告所依赖的项目约束已变化",409)
            for sid,sha in json.loads(r["report_dependencies"]).items():
                s=c.execute("SELECT sha,active FROM sources WHERE id=?",(sid,)).fetchone()
                if not s or not s["active"] or s["sha"]!=sha:
                    raise AppError("报告引用了失效资料，需重新研究",409)
            if hasattr(self,"_extra_accept_tx"):self._extra_accept_tx(c,r)
            accepted_at=now()
            c.execute("UPDATE runs SET status='accepted',accepted_at=?,updated=? WHERE id=?",
                      (accepted_at,accepted_at,rid))
            self.event_tx(c,rid,"human_accept",{
                "accepted":True,"accepted_at":accepted_at,
                "report_sha256":digest(r["report"]),
                "verification_sha256":digest(dumps(v)),
                "project_revision":r["revision"],
                "note":"用户确认接收；不等同于机器证明所有内容正确",
            })

    def request_approval(self,rid: str,kind: str,payload: dict,opid: str) -> dict:
        with self.transaction() as c:
            run=c.execute("SELECT project_id,status FROM runs WHERE id=?",(rid,)).fetchone()
            if run is None:raise AppError("任务不存在",404)
            if run['status']=='cancelled':raise AppError("任务已取消，不能再申请审批",409,'stopped')
            row=c.execute("SELECT * FROM approvals WHERE operation_id=?",(opid,)).fetchone()
            if row:return decode_row(row,{"payload"})
            pid=run['project_id']
            aid=uid("A")
            c.execute("INSERT INTO approvals VALUES(?,?,?,?,?,?,?,?,?)",(aid,rid,pid,kind,dumps(payload),"pending",now(),"",opid))
            row=c.execute("SELECT * FROM approvals WHERE id=?",(aid,)).fetchone()
        return decode_row(row,{"payload"})

    def approvals(self,pid: str) -> list[dict]:
        with self.connect() as c:
            return [decode_row(r,{"payload"}) for r in c.execute("SELECT * FROM approvals WHERE project_id=? ORDER BY created,id",(pid,))]

    def recovery(self) -> None:
        with self.transaction() as c:
            uncertain=c.execute("SELECT id,run_id,name,status FROM operations WHERE status IN ('started','unknown') ORDER BY created,id").fetchall()
            by_run={}
            for operation in uncertain:
                by_run.setdefault(operation['run_id'],[]).append(dict(operation))
                if operation['status']=='started':
                    c.execute("UPDATE operations SET status='unknown',result=? WHERE id=? AND status='started'",
                              (dumps({"status":"outcome_unknown","error":"进程中断；操作副作用结果未知。",
                                      "side_effect_unknown":True}),operation['id']))
            for rid,operations in by_run.items():
                run=c.execute("SELECT status FROM runs WHERE id=?",(rid,)).fetchone()
                if run and run['status']!='needs_reconciliation':
                    message='进程中断，研究操作副作用结果未知；核对前不会重放。'
                    c.execute("UPDATE runs SET status='needs_reconciliation',error=?,accepted_at='',updated=? WHERE id=?",
                              (message,now(),rid))
                    self.event_tx(c,rid,"needs_reconciliation",{
                        "operation_ids":[item['id'] for item in operations],
                        "operations":[item['name'] for item in operations],
                        "note":"进程中断时操作仍未完成；副作用结果未知，不自动重放。",
                    })
            rows=c.execute("SELECT id FROM runs WHERE status IN ('running','reviewing','queued','pause_requested')").fetchall()
            for r in rows:
                # _invoke can persist a transport failure before _worker commits its
                # run error/event. A crash in that gap must not turn an ambiguous
                # billed request into an implicitly authorized recovered retry.
                c.execute("""UPDATE calls SET status='unknown',error='进程在失败调用登记后中断，提供方执行/计费状态未知'
                             WHERE run_id=? AND status='error_or_unknown'
                             AND rowid=(SELECT MAX(rowid) FROM calls WHERE run_id=?)""",(r['id'],r['id']))
                c.execute("UPDATE runs SET status='interrupted',error='进程重启；已保存检查点，请明确继续。',updated=? WHERE id=?",(now(),r["id"]))
                self.event_tx(c,r["id"],"recovered",{"note":"无自动重试；未确认账单调用保留预算预留"})
            c.execute("UPDATE calls SET status='unknown',error='进程中断，提供方执行/计费状态未知' WHERE status='inflight'")
            c.execute("UPDATE approvals SET status='unknown',result='进程中断，需核对实际效果，不自动重放' WHERE status='executing'")

    def backup(self,target: Path) -> None:
        with self.lock,self.connect() as src:
            dest=sqlite3.connect(target)
            try: src.backup(dest)
            finally: dest.close()
