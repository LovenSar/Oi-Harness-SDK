# 真模型冒烟与 2000 轮崩溃注入：实测报告（第三轮，覆盖第二轮）

- 日期：2026-11-26
- 仓库：`C:\work\Oi-CTF-Harness`
- 基线 HEAD：`58aafe9`（`recovery` 保留原 error 与历史字段、新增 `original_error/original_status/reclassified_reason`；`reconciliation_storage` 删掉 executed 兄弟无证据提升分支）
- 判据来源：`harness/docs/VERIFICATION_RUBRIC.md`（本轮不改判据、不改阈值；Binary，一条 0 如实记 0）
- 前两轮结论：第一轮（HEAD `6012840`）冒烟通过、长跑因 A/B/D 无续跑出口判不通过；第二轮（HEAD `b6b5b36`）四处修正后四类长跑 67/67 恢复、C1—C14 全 1；第三轮在两条补充修正落地后于 `58aafe9` 上重取全部证据，旧目录一律未复用。

## 0. 结论

| 步骤 | 结论 | 说明 |
|---|---|---|
| 第一步 真模型冒烟 S1—S10 | **通过 3/3** | 真实 HTTP → 真实 `read_file` → 结果回填 → 第二次请求 → COMPLETED；S9 按字面 kind 判定，四类阶段齐全且顺序正确。 |
| 第二步 2000 轮崩溃注入 C1—C14 | **通过** | 2000 轮跑完、67 次强杀全部恢复；四类 A/B/C/D 成功率均 100%；复位入口 A/B/D 共 50 次全部 `ok`，C 类 17 次走对账、复位调用 0 次；未出现会话被历史 `not_started` 钉回 `needs_reconciliation`。 |

一句话：两条补充修正落地后，第二轮已打通的四类续跑出口与对账通路本轮复跑仍然成立；67 次真实强杀下位置、预算、调用账三者仍对得上，终态会话 `idle`；`executed` 改判后的历史字段保留行为由专项探针 v2 逐字段验证。

## 1. 环境与方法

- 端点 `http://127.0.0.1:3425/v1`，模型 `group/auto-balance`（`GET /v1/models` 实测 200）。
- Python 3.13，PowerShell 7，Bash 禁用；内核存储 `SQLiteRuntimeStore`，WAL + `synchronous=FULL`，全程未关闭、未改动。
- 基线回归（本轮复跑）：`python -m pytest tests/atoms -q` → **419 passed**；`python -m pytest tests/test_runtime_storage.py tests/test_trace_stream.py -q` → **56 passed**；TLC 无不变量违反（内核侧已跑）。
- 长跑参数：`--rounds 2000 --crashes 67 --seed 20261126`；driver 跑独立子进程，父进程 `taskkill /F /PID` 强杀；未用 try/except、`os._exit` 或异常注入模拟崩溃；未重建库、未清表、未关 fsync、未直连 SQL 改会话状态、未 mock 假服务。
- 脚本：`tests/e2e/smoke_real_model.py`、`tests/e2e/soak_driver.py`、`tests/e2e/soak_crash.py`。

## 2. 第一步：真模型冒烟 S1—S10

原始产物：`_temp/smoke-v6-20261126-220344/`（`result.json` + `run-1..3/`，每次含 `runtime.sqlite3`、请求/响应原文、`messages.json`、`events.json`、`tool_invocations.json`、`answer_consistency.json`）。三次逐条实测如下。

| 编号 | 判据 | 实测值（run-1 / run-2 / run-3） | 判 | 证据位置 |
|---|---|---|---|---|
| S1 | 首次请求 HTTP 200 | 200 / 200 / 200 | 1 | `run-N/response-1.json`；HTTP 行 `smoke_real_model.py:198`（`urllib.request.urlopen`） |
| S2 | `tool_calls` 恰好 1 个，name=`read_file`，arguments 可反序列化为 dict | 1 个 / 1 个 / 1 个；均 `read_file`，`{"path":"secret.txt"}` | 1 | `run-N/response-1.json` → `choices[0].message.tool_calls` |
| S3 | 1 条调用账；state ∈ {`executed`,`result_committed`} 且 `result_json.status=completed`；`side_effect_unknown=false` | 均 1 条；`state=result_committed`、`status=completed`、`side_effect_unknown=false`、`spec_effect=read` | 1 | `run-N/tool_invocations.json`（库表 `tool_invocations`） |
| S4 | 库内 tool 消息含 `[tool_result call_id=…]` 且含文件内容 | 均 1 条 tool 行，ordinal=3，`tool_call_id` 与调用账一致，marker=true，含 secret 原文 | 1 | `run-N/messages.json`；库表 `messages` role=tool 行 |
| S5 | 终态 `RunStatus.COMPLETED` | 均 `completed`，`error=""`，turns=2 | 1 | `run-N/run_result.json`；库表 `runs.status` |
| S6 | input/output tokens 非 None 且 >0 | 1036/48、1036/48、1042/55；原始 usage 原样留存（500/584、500/584、507/590） | 1 | `run-N/response-*.json` 的 `usage` |
| S7 | `budget.tokens_used` 与 usage 累加值之差为 0 | 1084=1084、1084=1084、1097=1097，diff 全 0 | 1 | `run-N/run_result.json`（`accounted_model_tokens` vs `outcome.usage`） |
| S8 | 末条答复非空、含 secret 原文、与内存答复逐字一致 | 均 ordinal=4、`source=model`、含 `SMOKE-SECRET-20261126-7f3a9c21be44`，`consistent=true` | 1 | `run-N/messages.json` + `answer_consistency.json` |
| S9 | 字面四阶段齐全且顺序正确：`run_started` < 首个 `model_started` < `tool_started|tool_completed` < 末个 `model_started` < `run_finished` | 三次同构：`run_started[0] → model_started[1,8] → tool[3,7] → run_finished[12]`，`order_ok=true` | 1 | `run-N/events.json`（库表 `events` 按 `sequence` 升序） |
| S10 | 连跑 3 次全成功 | 3/3 | 1 | `result.json` → `summary.S10` |

口径（按规格 1.3，非推断）：`tool_invocations.state` 是状态机，不产出字面 `completed`；`completed` 落在 `result_json.status`。本轮 `run_started` / `run_finished` 已作为字面 kind 落库，S9 按字面判定，不再依赖阶段抽象映射。

## 3. 第二步：2000 轮崩溃注入 C1—C14

原始产物：`_temp/soak-v5-20261126-220413/`（`soak.sqlite3`、`evidence.json`、`crashes.jsonl`、`reset_log.jsonl`、`markers/fired.json`、`counter.txt`、`reconciliation_evidence.json`、`done.json`）。

| 编号 | 判据 | 实测值 | 判 | 证据字段 / 文件 |
|---|---|---|---|---|
| C1 | 2000 轮跑完，终态 COMPLETED，turn 到 2000 | 末 run `3dfd4053…` 状态 `completed`；checkpoint `turn=2000`（expected 2000）；会话 `idle`；`last_run_exists/last_run_completed/checkpoint_turn_matches` 均 true | 1 | `evidence.json` → `C1`；`done.json`（turn=2000） |
| C2 | 实测崩溃 = 计划 67±2，逐次记 PID 与轮次 | 计划 67 / 实测 67；每条 `crashes.jsonl` 有 PID、planned_round、fired_at_round；delay 全 0（min/max/mean=0，nonzero=0）；四类 A17 / B17 / C17 / D16，每类 ≥15 | 1 | `evidence.json` → `C2.kills[]`（`delay_rounds`、`point`）；`markers/fired.json` |
| C3 | 每次崩溃都恢复成功，100% | 67/67，blocked 0；四类成功率见第 4 节，均 100% | 1 | `evidence.json` → `C3.by_point`；`crashes.jsonl` 的 `recovery_checks` |
| C4 | 重启后 turn 与崩溃前一致或 +1，不回 0 | 67 条逐条核对：`after.turn ∈ {before.turn, before.turn+1}` 且 >0，违例 0 | 1 | `evidence.json` → `C4[].turn_before`、`C4[].after_restart_immediate.turn` |
| C5 | `message_position ≤` 已落盘消息条数 | messages=4037，越界违规 0 | 1 | `evidence.json` → `C5.violations`（空） |
| C6 | 位置跨重启单调不减 | 50 个 checkpoint 版本，position 单调，违规 0 | 1 | `evidence.json` → `C6.violations`（空） |
| C7 | 重启后无 `prepared` 残留 | `prepared` 0 条 | 1 | `evidence.json` → `C7.prepared_residual` |
| C8 | counter 行数 = 唯一 call_id 数，无重复执行 | counter 2000 行 / 2000 唯一；`counter 集合 == 调用账集合`，差集 0；对账 17 条全 `completed`，`not_executed` 0 | 1 | `evidence.json` → `C8`；`counter.txt`；`reconciliation_evidence.json` |
| C9 | `tokens_used` 单调不减、重启不归零 | 终值 196800，序列单调，违规 0 | 1 | `evidence.json` → `C9`；`done.json.tokens_used` |
| C10 | 结束时 DB ≤ 20MB（超出只记录） | 17,231,872 B = **16.434 MiB**（main 17,199,104 / wal 0 / shm 32,768） | 1（观察项） | `evidence.json` → `C10` |
| C11 | 不停在 `needs_reconciliation` 直到结束 | 终态会话 `idle`，`stuck_in_needs_reconciliation=false` | 1 | `evidence.json` → `C11` |
| C12 | 归档主键无重复，热表与归档无同一条 | 三归档表（messages/events/tool_invocations）`duplicate_keys` 空、`hot_archive_overlap` 空 | 1 | `evidence.json` → `C12` |
| C13 | `PRAGMA integrity_check` 返回 `ok` | `['ok']` | 1 | `evidence.json` → `C13` |
| C14 | 每次恢复在 events 留痕，无静默吞异常 | 2035 个 run 均有 `run_started`（缺 0）；50 条 `session_reset`（A17+B17+D16）；17 条对账 ui_event + 17 条对账消息（C 类） | 1 | `evidence.json` → `C14`；库表 `events`、`ui_events`、`messages` |

## 4. 四类恢复成功率（分列，不合并总数）

判据沿用三硬判据：有即刻快照 + 会话 `idle/running` + turn ∈ [before, before+1]。

| 崩溃点 | 成功数 / 该类崩溃数 | 百分比 | blocked |
|---|---|---|---|
| A 模型响应落盘前 | 17/17 | 100.0% | 0 |
| B 落盘后、工具执行前 | 17/17 | 100.0% | 0 |
| C 工具执行中途 | 17/17 | 100.0% | 0 |
| D 工具结果落盘后、下一轮请求前 | 16/16 | 100.0% | 0 |

证据：`evidence.json` → `C3.by_point[point].{fraction, success_percent, recovered, total, blocked}`。

## 5. 复位入口返回码分布（按类拆分）

复位入口 `reset_interrupted_session`；reason_code 七枚举：`session_not_found / not_interrupted / prepared_pending / blocking_invocation / lease_busy / state_unavailable / run_unavailable`。C 类走对账，不调复位入口。

| 类 | 复位调用次数 | `ok` 次数 | 拒绝 reason_code 计数 | `pending_not_started` 命中次数 | pending 清单长度累计 |
|---|---|---|---|---|---|
| A | 17 | 17 | 七枚举全 0 | 16 | 136 |
| B | 17 | 17 | 七枚举全 0 | 17 | 153 |
| C | **0**（`reconciliation` 17 次） | — | — | 0 | 0 |
| D | 16 | 16 | 七枚举全 0 | 16 | 136 |

- C 类复位调用观测 0，与预期对齐：`C_reset_invocations_expected=0`、`C_reset_invocations_observed=0`、`C_reset_invocations_ok=true`。
- 顶层分布：`reset` 50 次、`reconciliation` 17 次；`reset_ok=50`、`reset_rejected=0`，顶层 `reason_codes` 为空。
- 口径备注：`pending_not_started` 是复位入口按会话级汇总的未派发调用清单，随 B 类崩溃跨次累积；“清单长度累计”是各次返回清单长度之和，不等于本次崩溃新增的未派发行数。终态库内 17 条 `not_started` 为 B 类旧 run 残留，每条对应新 run 一行 `result_committed`，counter 仅落一行，无重复执行。

证据：`evidence.json` → `reset_distribution_by_point.by_point`、`reset_distribution`；逐条见 `reset_log.jsonl` 与 `C4[].reset`。

## 6. 两条守卫：not_started 残留是否钉回对账态

- 恢复后状态终值序列：67 条，A17 / B17 / C17 / D16，`immediate_status` 全部 `idle`，`final_status` 全部 `idle`，无非 idle 残留。
- `needs_reconciliation_residual_count = 0`；`resumable_count = 67`。
- 终态调用账分布（只读直查 `tool_invocations` 表）：`result_committed` 1983、`reconciled_result_committed` 17、`not_started` 17；无 `prepared / running / unknown / executed / unknown_result_committed` 残留。
- 结论：`not_started` 移出未决集合后，未出现「对账完成 / 复位完成后会话被历史 `not_started` 钉回 `needs_reconciliation`」的情况。17 条历史 `not_started` 行留在旧 run，不再进入对账未决判定，会话终态 `idle`。

证据：`evidence.json` → `recovery_status.sequence`、`recovery_status.needs_reconciliation_residual_count`；库表 `tool_invocations` 状态分布只读直查。

## 7. executed 改判留痕样例

### 7.1 长跑内取证结果：未命中

`evidence.json` → `recovery_reclassification`：**`found=false`**，`confirmed_count=0`，`candidate_count=0`。

- 本轮崩溃计划四类边界均未落在 `finish_tool_call` 之后、`commit_tool_results` 之前的 `executed` 窗口：A 在响应落盘前、B 在落盘后工具前、C 在 `finish_tool_call` 前、D 在 `commit_tool_results` 后。因此没有 `executed` 崩溃残余触发改判路径。
- 旁证：终态库内无 `executed`、无 `unknown_result_committed` 调用账行；`events` 表无改判类 kind（`session_reset` 50、对账 ui_event/消息 17，无 `reclassified` 留痕事件）。
- 按要求未拿 `run_started / run_finished / session_reset / model_started / tool_*` 等其他 kind 顶替。

### 7.2 专项探针 v2：真实内核 API 构造该窗口并逐字段验证保留行为

四类崩溃注入不落这个窗口，改用专项探针直接构造，不计入 67 次崩溃统计。脚本 `_temp/soak-probe/executed_reclass_sample-v2.py`，结果 `_temp/soak-probe/executed_reclass_sample-v2.json`（`ok=true`、`error=null`，22 条断言全过）。链路全部走内核公开 API：`create_session` → `begin_run` → `commit_model_response` → `start_tool_calls` → `finish_tool_call`（落 `executed`）→ 关库重开模拟进程死亡 → `recover_interrupted` → `reconcile_tool_call`。真实 sqlite，未 mock、未直连 SQL 改状态、未改 `oi_core`。

探针构造为「已执行但返回错误」的调用：`output` 非空、`exit_code=2`、`artifact_uri` 非空、`error` 非空、`side_effect_unknown=false`，用于验证改判后历史字段逐字段保留。

改判事件原文（`events` 表按 `sequence` 升序）：

```json
{
  "sequence": 2,
  "event_id": "60d257d27465465db71d628439ef921a",
  "run_id": "probe-run-v2-0001",
  "turn_id": "",
  "kind": "needs_reconciliation",
  "payload": {
    "calls": ["probe-call-v2-0001"],
    "reason": "interrupted before result batch committed",
    "run_id": "probe-run-v2-0001",
    "reclassified": [{
      "call_id": "probe-call-v2-0001",
      "name": "probe_echo",
      "original_state": "executed",
      "new_state": "unknown_result_committed",
      "reason": "process stopped before result batch committed; side effect unknown"
    }]
  }
}
```

调用账三次快照（`result` 字段原文）：

| 阶段 | state | result 关键字段 |
|---|---|---|
| `finish_tool_call` 后 | `executed` | `status=completed`、`error="probe tool reported a non-fatal failure during execution"`、`output="probe-output non-empty payload"`、`artifact_uri="artifact://probe/executed-reclass/0001"`、`exit_code=2`、`side_effect_unknown=false` |
| `recover_interrupted` 后 | `unknown_result_committed` | 当前 `status=unknown`；`output/artifact_uri/exit_code/side_effect_unknown` 与改判前一致；`original_state=executed`、`original_status=completed`、`original_error="probe tool reported a non-fatal failure during execution"`、`reclassified_reason="process stopped before result batch committed; side effect unknown"`；`error` 保留原 error，未被改判原因覆盖 |
| `reconcile_tool_call` 后 | `reconciled_result_committed` | `human_reconciliation=true`、`human_reported_outcome=completed`、`authoritative_receipt=false`、`previous_uncertain_result` 留存改判不确定结果、`status=completed` |

保留行为核对（`preservation` 段）：

- `original_error` 与 `reclassified_reason` 是两个独立字段，各自非空且内容不同：`original_error="probe tool reported a non-fatal failure during execution"`；`reclassified_reason="process stopped before result batch committed; side effect unknown"`。
- `output`、`artifact_uri`、`exit_code`、`side_effect_unknown` 改判前后一致；`original_status=completed` 保留历史 status；改判后当前 `status=unknown`。

会话/run 状态序列：`idle → running（prepared）→ running（running）→ running（executed）→ 重开 running（executed）→ needs_reconciliation（unknown_result_committed）→ idle（reconciled）`。

探针 22 条断言全部通过：`prepared/running/executed` 逐级到位、`post_recover_state=unknown_result_committed`、`post_recover_session=needs_reconciliation`、`output/artifact_uri/exit_code/side_effect_unknown` 四字段保留、`original_status_kept`、`original_error_kept`、`current_status_unknown`、`original_error_nonempty`、`reclassified_reason_nonempty`、`reason_fields_distinct`、事件含 `original_state=executed`、`new_state=unknown_result_committed`、`reason` 非空、`post_reconcile_state=reconciled_result_committed`、`post_reconcile_session=idle`、`run_reconciled`。对账返回 `status=reconciled`、`idempotent=false`、`run_status=reconciled`、`session_status=idle`。

## 8. 三个规格问题

**1. 真模型这条链，哪一环第一次就错了？**
本轮没有哪一环错。三次首次请求均 200、`tool_calls` 解析出 1 个 `read_file`、工具真执行并落 `result_committed`、结果回填进第二次请求（库内 ordinal=3 tool 行）、终态 COMPLETED、usage 与账面差 0。

**2. 67 次崩溃，有没有一次没恢复回来？是哪一类崩溃点？**
没有。67/67 全部恢复：A 17/17、B 17/17、C 17/17、D 16/16，均 100%，blocked 0。

**3. 2000 轮之后，位置、预算、调用账三者还对得上吗？**
对得上：`message_position` 越界 0、跨重启单调；`tokens_used` 终值 196800，单调不减、重启不归零；counter 2000 行 = 调用账 2000 = 唯一 2000，17 条对账全部有计数器证据，重复执行 0 次。

## 9. 遗留与观察项

1. `checkpoint` 只保留最近 50 个版本，C6/C9 的序列覆盖是这 50 个版本，不是全部 2000 轮历史。
2. 长跑墙钟239.665s，119.833ms/轮，含故障注入和测试驱动的开销。旧报告的0.611由最后一个子进程的 journal 方法调用次数除以全程轮数得到。当前驱动用 `last_worker_journal_calls` 保留原始计数，SQLite 提交次数须另行实测。
3. 终态保留 17 条 B 类旧 run 的 `not_started` 行（未派发残留）；它们不阻塞会话、不进对账未决集合，是 B 类重跑口径下的预期留痕。
4. 本轮 `executed → unknown_result_committed` 改判路径未被 67 次崩溃命中（四类边界都不落该窗口）；端到端留痕样例由 7.2 节专项探针 v2 经真实内核 API 构造取证，该探针不计入 67 次崩溃统计。
5. 历史排练库与旧观察目录按规则保留在 `_temp/` 下，不入库；本轮未复用 `_temp/smoke-v4-20261126-195136/`、`_temp/smoke-v5-20261126-210539/`、`_temp/soak-v4-20261126-210706/`。

## 10. 复现

```powershell
cd C:\work\Oi-CTF-Harness
python tests\e2e\smoke_real_model.py
python tests\e2e\soak_crash.py --mode soak --run-dir "_temp\soak-v5-<时间戳>" --rounds 2000 --crashes 67 --seed 20261126
python _temp\soak-probe\executed_reclass_sample-v2.py
```
