# 真模型冒烟与 2000 轮崩溃注入：实测报告

- 日期：2026-11-26
- 仓库：`C:\work\Oi-CTF-Harness`
- 基线 HEAD：`6012840`（规格第 0 节写的 `6113b2b` 是过期引用，以 `6012840` 为准）
- 判据来源：`docs/VERIFICATION_RUBRIC.md`（本报告不改判据、不改阈值）

## 0. 结论

| 步骤 | 结论 | 说明 |
|---|---|---|
| 第一步 真模型冒烟 S1—S10 | **通过（附两项术语口径待拍板）** | 3/3 全成功；真实 HTTP → 真实 `read_file` → 结果回填 → 第二次请求 → COMPLETED。S3/S9 依赖「规格用词 ↔ 库内词汇」的映射，见第 5 节。 |
| 第二步 2000 轮崩溃注入 C1—C14 | **不通过** | 规格 2.1 要求的四类崩溃点（A/B/D）在崩溃后**没有续跑出口**，属内核缺陷（第 4 节）。因此 C3 判 0、四类分布判 0。补充观察（全部 C 类、2000 轮、67 次）已完成，长程不变量全绿，但不构成 C2/C3 通过。 |

一句话：冒烟证明了真模型链是通的；2000 轮证明了位置/预算/调用账在 67 次真实强杀下对得上；但**崩溃恢复只覆盖了「工具执行中途」一类**，另外三类卡在 `interrupted` 出不来。

## 1. 环境与方法

- 端点 `http://127.0.0.1:3425/v1`，模型 `group/auto-balance`（`GET /v1/models` 实测 200，`tool_call: true`）。
- Python 3.13.18（PATH），PowerShell 7，Bash 禁用。
- 内核存储 `SQLiteRuntimeStore`，WAL + `synchronous=FULL`（`oi_core/storage/_core.py:56-59`），全程未关闭、未改动。
- 基线回归：`python -m pytest tests/atoms -q` → **390 passed**（冒烟与长跑改动后各复跑一次，结果不变）。
- 脚本（本次新增，均未进 CI 主路径）：
  - `tests/e2e/smoke_real_model.py`（747 行）
  - `tests/e2e/soak_driver.py`（独立子进程 driver）
  - `tests/e2e/soak_crash.py`（父进程编排器，`taskkill /F /PID`）

## 2. 第一步：真模型冒烟 S1—S10

原始产物：`_temp/smoke-20261126-190610/`（`result.json` + `run-1..3/`，每次含 `runtime.sqlite3`、请求/响应原文、`messages.json`、`events.json`、`tool_invocations.json`、`answer_consistency.json`）。

| 编号 | 判据 | 实测值 | 判 | 证据 |
|---|---|---|---|---|
| S1 | 首次请求 HTTP 200 | 三次均 200 | 1 | `run-N/response-1.json`；HTTP 行 `smoke_real_model.py:198`（`urllib.request.urlopen`） |
| S2 | `tool_calls` 恰好 1 个，name=`read_file`，arguments 为 dict | 三次均为 1 个，`{"path":"secret.txt"}` | 1 | `response-1.json` → `choices[0].message.tool_calls` |
| S3 | `tool_invocations` 1 条、状态 completed、side_effect 非 unknown | 1 条；`state=result_committed`、`result.status=completed`、`side_effect_unknown=false`、`spec_effect=read` | 1（见 5.1） | `run-N/tool_invocations.json` 与库表直查 |
| S4 | 第二次请求含 `[tool_result call_id=…]` 且含文件内容 | 库内 `messages` 表 `role=tool`、ordinal=3、`tool_call_id` 与调用账一致、含 secret 原文 | 1 | `run-N/messages.json`；库内直查 |
| S5 | 终态 COMPLETED | 三次 `status=completed`、`error=""`、turns=2 | 1 | `run-N/run_result.json`；库表 `runs.status` |
| S6 | input/output tokens 非 None 且 >0 | run-1 1036/48、run-2 1035/48、run-3 1037/48；原始 usage 原样留存（`prompt_tokens`/`completion_tokens` + cache details） | 1 | `run-N/response-*.json` 的 `usage` |
| S7 | `budget.tokens_used` 与 usage 累加值之差为 0 | 1084=1084、1083=1083、1085=1085，diff 全 0 | 1 | `run-N/run_result.json`（`accounted_model_tokens` vs `outcome.usage`） |
| S8 | 最终答复非空且含 secret 原文 | 库内 ordinal=4、`source=model`、含 `SMOKE-SECRET-…`，与内存答复逐字一致 | 1 | `run-N/messages.json` + `answer_consistency.json` |
| S9 | 事件含四类且顺序正确 | `model_started(0) → tool(2) → run_summary(10)`；四类阶段全部命中 | 1（见 5.2） | `run-N/events.json`（库表 `events` 按 `sequence`） |
| S10 | 连跑 3 次全成功 | 3/3 | 1 | `result.json` → `summary.S10` |

口径说明（实测，非推断）：

- `tool_invocations.state` 的状态机词汇是 `prepared → executed → result_committed`，**不发生**字面 `completed`；`completed` 出现在 `result_json.status`。本报告按「工具结果成功提交」判 S3=1。
- 事件 kind 是 `model_started` / `tool_started` / `tool_completed` / `answer` / `run_summary`，规格写的四类是阶段抽象；映射见 5.2。
- 冒烟过程中唯一一次失败不在模型链上：脚本首次给 `AgentRuntime` 传了不存在的 `task_id`，`begin_run` 核对 `tasks` 表时报 `persistence_error`；去掉该参数后通过。内核零改动。

## 3. 第二步：2000 轮崩溃注入 C1—C14

### 3.1 规格场景未执行的原因

`docs/VERIFICATION_RUBRIC.md` 2.1 要求 A/B/C/D 四类崩溃各 ≥15 次、且「每次杀进程后重启 driver，从 checkpoint 续跑」。实测：**A/B/D 三类在崩溃后无法在同一会话续跑**，见第 4 节。因此规格场景（四类 67 次）没有跑，只跑了**明确标注的补充观察**：全部 C 类、2000 轮、67 次。

原始产物：`_temp/soak-c-only3-20261126-190638/`（`soak.sqlite3`、`evidence.json`、`crashes.jsonl`、`markers/fired.json`、`counter.txt`、`reconciliation_evidence.json`）。

### 3.2 实测表

| 编号 | 判据 | 实测值（补充观察·全 C 类） | 规格场景 | 判 |
|---|---|---|---|---|
| C1 | 终态 COMPLETED，turn 到 2000 | 末 run `41fb809b…` 状态 `completed`；checkpoint `turn=2000`；会话 `idle` | 未执行 | 1（观察） |
| C2 | 崩溃 67±2，逐次记 PID 与轮次 | 计划 67 / 实测 67；每条 `crashes.jsonl` 有 PID、planned_round、fired_at_round；种子 20261126 写死 | 四类分布：A/B/D 各 0 | **0**（四类分布未达成） |
| C3 | 每次崩溃都恢复，100% | 67/67，blocked 0；判据为「有即刻快照 + 会话可运行(idle/running) + turn 在 [before, before+1]」 | A/B/D 结构性不可恢复 | **0**（规格场景） |
| C4 | 重启后 turn 与崩溃前一致或 +1 | 67 条 `delta_immediate` 全 0；首条 before 256 / immediate 256，末条 1796 / 1796 | 同上 | 1（观察） |
| C5 | `message_position ≤` 已落盘消息条数 | messages=4070，max(position)=4070，越界 0 | 同上 | 1（观察） |
| C6 | 位置跨重启单调不减 | 50 个 checkpoint 版本，position 单调，违规 0 | 同上 | 1（观察） |
| C7 | 重启后无 `prepared` 残留 | `prepared` 0 条；1933 `result_committed` + 67 `reconciled_result_committed` | 同上 | 1（观察） |
| C8 | counter 行数 = 唯一 call_id 数 | 2000 行 / 2000 唯一；`counter 集合 == 调用账集合`，差集 0；对账 67 条全 `evidence_found=true` | 同上 | 1（观察） |
| C9 | `tokens_used` 单调不减、重启不归零 | 终值 193400，序列单调，违规 0 | 同上 | 1（观察） |
| C10 | 结束时 DB ≤ 20MB（超出只记录） | 15,134,720 B = **14.434 MiB**（main 15,101,952 / wal 0 / shm 32,768） | 同上 | 1（观察） |
| C11 | 不停在 `needs_reconciliation` 直到结束 | 67 条 `unknown` 全部经对账进入明确终态 `reconciled`；结束时会话 `idle` | 同上 | 1（观察） |
| C12 | 归档区间不重叠 | 三表无重复主键，热表与归档无同一条 | 同上 | 1（观察） |
| C13 | `PRAGMA integrity_check` = ok | `['ok']` | 同上 | 1（观察） |
| C14 | 每次恢复在 events 留痕 | 2001 个 run 均有 `model_started`；67 次对账各 1 条 ui_event + 1 条对账消息 | A/B/D 恢复无事件留痕 | 1（观察，见 4.3） |

成本与观察：墙钟 233.7s（2000 轮 + 67 次重启），116.85 ms/轮，事务 0.611/轮；恢复耗时（强杀→就绪哨兵）min 0.155s / mean 0.207s / max 0.231s。每轮耗时高于无崩溃基线的 18.25 ms，原因是 `_pending_crash` 每轮全量 `load_messages()`，属测试侧开销，不影响正确性。

## 4. 内核缺陷（C 组不通过的根因）

### 4.1 现象

| 崩溃点 | 被杀后状态 | 调用账 | 重启能否续跑 |
|---|---|---|---|
| A 模型响应落盘前 | run `interrupted`、session `interrupted` | 无调用 | **不能** |
| B 落盘后工具前 | 同上 | 1 条 `not_started` | **不能** |
| C 工具执行中途 | session `needs_reconciliation` | 1 条 `unknown` | **能**（对账后回 `idle`） |
| D 结果落盘后 | run `interrupted`、session `interrupted` | 1 条 `result_committed` | **不能** |

排练库实证：`_temp/soak-rehearsal-A-20261126-173456`、`-B-…-173520`、`-C-ok-…-174018`、`-D-…-173541`（各库 `sessions.status` 与 `tool_invocations.state` 如上表）。

### 4.2 证据链

1. `begin_run` 硬要求会话 `idle`：
   `oi_core/storage/message_ledger.py:252-253` → `if row[0] != "idle": raise RuntimeStoreError("session is not ready to run ...")`。
2. `recover_interrupted` 把会话写成三态之一，A/B/D 落到 `interrupted`：
   `oi_core/storage/recovery.py:90-100`（`has_unknown` → `needs_reconciliation`；`pending_approval` → `waiting_approval`；否则 `interrupted`），并同时 `UPDATE sessions SET status=?`。
3. 唯一能回 `idle` 的公开出口是对账：
   `oi_core/reconciliation_storage.py:288-291`。但对账只接受 `running / unknown / unknown_result_committed`（同文件 `229-234` 的状态谓词），B 的 `not_started` 与 D 的 `result_committed` 都会被「tool call changed before reconciliation was saved」拒绝；A 根本没有调用可对账。
4. 存储层 64 个公开方法里没有 `interrupted → idle` 的复位入口（实测枚举：`begin_run`、`build_resume_plan`、`recover_interrupted`、`reconcile_tool_call`、`finish_run` 等，无 reset/abandon）。
5. `TaskDriver` 的续跑计划只按调用账分类，不看会话状态：
   `oi_core/task_driver.py:170-185`，A/B/D 会得到 `status="resumable"`，随后 `begin_run` 被第 1 条拒绝。

### 4.3 附带缺口

- C14：A/B/D 的恢复只写 `runs.outcome_json`，**不产生 events 记录**；规格要求「每次恢复在 events 里留痕」，这三类不满足。
- C11 的「明确终态」：`interrupted` 是终态但不带任何可继续的出口，等于把会话钉死，需要人工介入而系统没有提供人工通道。

### 4.4 待拍板的两个选项

1. **内核补一条公开复位通路**（如 `resume_interrupted_session(session_id)`：确认无未决调用后把 `interrupted → idle`，并写事件）。这会改动 `oi_core`，且测的就不再是当前基线，需要重新跑四类 67 次并重跑 3 次冒烟。
2. **保持现状，按实判 0**：把「A/B/D 不可续跑」作为本轮结论写死，C3 判 0；脚本与证据保留，等复位通路落地后再跑。

本报告不替任何一方选择，也不擅自改内核。

## 5. 规格口径歧义（需拍板）

### 5.1 S3 的「状态 completed」

规格写「`tool_invocations` 落 1 条，状态 `completed`」。库内该表 `state` 列是状态机（`prepared/executed/result_committed`），`completed` 落在 `result_json.status`。两种读法：

- 按**意图**（工具结果成功落账）：`state ∈ {executed, result_committed}` 且 `result.status == completed` → 判 1。
- 按**字面**（`state` 列等于 `completed`）：该列永不产出此值 → 判 0。

本报告取前者，并把 `state=result_committed` 原样写出供复核。

### 5.2 S9 的四个事件名

规格写 `run_started / model_request / tool_batch / run_finished`，内核实际 kind 是 `model_started / tool_started / tool_completed / answer / run_summary`，`run_started` 对应 `runs` 表落库（`begin_run`）。映射关系写在 `result.json` 的 `stage_mapping_note`。按阶段抽象判 1；按字面 kind 名判 0。

## 6. 三个问题

**1. 真模型这条链，哪一环第一次就错了？**
没有哪一环错。首次请求 200、`tool_calls` 解析出 1 个 `read_file`、工具真执行并落 `result_committed`、结果回填进第二次请求（库内 ordinal=3 的 tool 行）、终态 COMPLETED、usage 与账面差 0。第一次「失败」是脚本自己传错 `task_id` 导致的装配报错，与模型链无关，去掉即通过（3/3）。

**2. 67 次崩溃，有没有一次没恢复回来？是哪一类崩溃点？**
- 规格场景（四类）没跑成：A/B/D 三类**不是偶发失败，而是没有续跑出口**（第 4 节），所以「四类 67 次」一次都没发生。
- 补充观察（全 C 类）67/67 全部恢复，没有一次失败；恢复耗时 0.155–0.231s。
- 结论：**C 类 0 例失败；A/B/D 是系统性不可恢复**，不是「偶尔没回来」。

**3. 2000 轮之后，位置、预算、调用账三者还对得上吗？**
对得上：位置 `max(message_position)=4070` 等于 `messages` 条数 4070（越界 0、跨重启单调）；预算 `tokens_used` 终值 193400，50 个快照版本单调不减、重启不归零；调用账 2000 行 / 2000 唯一 call_id，与计数器 2000 行完全相等，67 条对账全部有计数器证据，重复执行 0 次。

## 7. 遗留与观察项

1. `checkpoint` 只保留最近 50 个版本（内核保留策略），C6/C9 的序列覆盖是这 50 个版本，不是全部 2000 轮的历史。
2. 长跑每轮 116.85 ms 高于无崩溃基线 18.25 ms，来源是测试侧每轮全量读 `messages`，不是内核退化。
3. `smoke_real_model.py` 747 行，落在 AGENTS.md「>500 检查职责、<800 拆分」区间，暂未拆分。
4. 补充观察的 `meta.observation_only=true`，明确「崩溃点为单一类别，四类分布未满足，不构成 C2/C3 通过」。
5. 历史排练库（A/B/C/D 各库、两版观察目录、一次被工具超时中断的目录）按规则保留未删，均在 `_temp/` 下且不入库。

## 8. 复现

```powershell
cd C:\work\Oi-CTF-Harness
python tests\e2e\smoke_real_model.py                     # S1—S10，3 次，退出码 0 仅当全 1
python tests\e2e\soak_crash.py --rounds 2000 --crashes 67 --single-point C --seed 20261126
python tests\e2e\soak_crash.py --rounds 60 --crashes 8 --seed 20261126   # 四类排练（A/B/D 会阻塞，属预期）
```
