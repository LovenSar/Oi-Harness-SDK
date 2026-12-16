# Oi-CTF-Harness CTF Router + Worker 实现契约

本文是 Oi-CTF-Harness 的实现契约，不是最终用户文档。所有子代理按这里的接口和文件边界工作，避免并行修改互相覆盖。

现代本机只读 Worker 池观察入口见 [Web 控制台说明](../tools/web_chat/README.md)。该面板只呈现 Router 状态快照，不替代本文所述的既有 Router 工具；旧单会话状态视图无法呈现可配置的 Worker 池。

## 目标

把当前“单会话串行解题”改为“Router 管全局、本地 Worker 池管单题”的 CTF 模式：

- Router 是唯一编排面：题目队列、可配置的活跃容器租约、按硬件容量配置的本地 Worker 池（1–64，CLI 默认自动探测）、预算、停滞裁决、换人和容器生命周期。
- Worker 是执行面：每题独立上下文，通过 `record_answer` 上报有证据支持的候选并写结构化报告；提交由 Router 统一协调。
- 题板和证据账本是唯一事实源，聊天记录不是。
- Router 只在提交适配器明确接受（含 duplicate）后记录正确 Flag；Worker 的 `DONE`、本地发现和候选数量都不代表平台接受。
- 远程活跃租约与本地 Worker 数解耦：`1 <= active_slots <= 3`，`1 <= max_workers <= 64`，前者不再从后者减去预留数推导。CLI 与本地启动默认 `--workers 0`，按逻辑 CPU 与可用内存自动定容且不超过 64；程序化构造可显式配置该范围。每 Worker 默认预留 256MB，可用 `CTF_ROUTER_WORKER_MEMORY_MB` 配置 64–65,536MB。探测失败时自动模式安全回退为 1 个 Worker。未占用远程租约的本地 Worker 仍可用于离线分析、侦察、换人、复盘或验证。

## 非目标

第一阶段不重写 `champion_agent.py` 的单题循环。现有 `run_agent` / `CTFRunAdapter` 作为 Worker 执行引擎复用，Router 只负责调度和边界。

## 文件边界

新增包 `harness/src/adapters/ctf/ctf_router/`：

| 文件 | 所有者 | 职责 |
|---|---|---|
| `contracts.py` | Router 核心代理 | 数据类、协议、错误类型 |
| `capacity.py` | Router 核心代理 | 基于逻辑 CPU、可用内存、单 Worker 预留与 64 安全上限的容量决策和探测回退 |
| `board.py` | Router 核心代理 | SQLite 题板、intent、fact、lease、budget、event |
| `scheduler.py` | Router 核心代理 | easy-first 队列、active_slots 租约、Worker 槽、预算分配 |
| `stagnation.py` | Router 核心代理 | 多信号停滞判定、动作建议 |
| `context.py` | Router 核心代理 | 题板/dossier 的确定性有界上下文压缩 |
| `handoff.py` | Router 核心代理 | case dossier、换人约束 |
| `platform.py` | 运行时接入代理 | legacy 平台题目列表与容器 list/start/close、错误分类 |
| `ctfy.py` | 运行时接入代理 | ctfy.io 题目/实例生命周期、历史中位数/附件下载 |
| `submission.py` | Router 核心代理 | 提交结果标准化、原子 claim、持久化重试/核对与受控外部命令 |
| `verifier.py` | 运行时接入代理 | 候选证据检查与题目状态同步 |
| `worker.py` | 运行时接入代理 | Worker 进程/执行器包装、上下文隔离 |
| `supervisor.py` | 运行时接入代理 | Router 主循环，串起 board/scheduler/stagnation/handoff/platform/worker |
| `__init__.py` | Router 核心代理 | 只做导出，不写业务逻辑 |
| `__main__.py` | 运行时接入代理 | 本地模拟/真实运行 CLI |

测试文件互不重叠：

- `harness/verification/tests/test_ctf_router_core.py`：board、scheduler、stagnation、handoff。
- `harness/verification/tests/test_ctf_router_runtime.py`：platform、verifier、worker、supervisor（用假平台和假 Worker）。
- `harness/verification/tests/test_ctf_router_context.py`：Router 上下文压缩器与有界 dossier。
- `harness/verification/tests/test_ctf_router_slots.py`：独立活跃租约上限、1–64 Worker 池与自动容量。
- `harness/verification/tests/test_ctf_router_integration.py`：63 题调度、换人、平台列表完成状态同步与恢复。
- `harness/verification/tests/test_ctf_worker_main.py`：champion Worker 入口与证据文件。
- `harness/verification/tests/test_ctf_router_ctfy.py`：ctfy.io 客户端；所有请求注入，不访问网络。
- `harness/verification/tests/test_ctf_router_submission.py`：标准化提交、持久化 claim、核对恢复、脱敏与外部命令协议。
- `harness/verification/tests/test_ctf_router_ctfy_cli.py`：API 模式选择、token 环境变量、`--list-remote`、median target、`median_result` 和附件下载降级。
- `harness/verification/tests/test_ctf_router_integration.py`：63 题模拟，验证默认 3 槽上限、easy-first、换人、无重复租约。
- `harness/verification/tests/test_ctf_router_slots.py`：可配置活跃槽，board/scheduler/supervisor/CLI 的独立上下限与自动容量。

## ctfy.io 接入契约

- CLI 的 `--api-style {auto,legacy,ctfy}` 默认 `auto`。auto 在 `--platform-base` 主机为 `ctfy.io` 或其子域，或提供 `--competition-id` 时选 `ctfy`；否则选 `legacy`。显式值优先。
- ctfy 模式必须提供 `--competition-id` 或 `CTFY_COMPETITION_ID`，缺失时退出码为 2。token 默认 ctfy 用 `CTFY_TOKEN`、legacy 用 `BENCHMARK_TOKEN`；`--token-env` 显式指定时优先。
- `CTF_PLATFORM_DOC` 仅可供 Router 侧 `--submission-command` 适配器兼容使用；Router 管理的 Worker 不接收该路径、平台 token 或平台地址。
- `_build_platform(args, token)` 返回 `PlatformClient` 或 `CtfyPlatformClient`。两者都不把 token 放入 URL、日志、`repr` 或异常消息；CLI 的错误输出也经显式 token 脱敏。
- `--list-remote` 只调用一次 `list_challenges`，输出每题的 id、difficulty、flag_count、solved、container_status 后退出；不调用 `start` 或 `close`。缺少平台地址或 token 时退出码为 2。
- `--dry-run` 只读本地题板，不构造平台客户端。
- ctfy 新 API 不返回分值，客户端按难度映射分数（easy 100、medium 250、hard 500），以保持调度器排序。
- Router 在首次分配题目、构造 Worker 任务前调用 `median_solve_seconds(code)`。有数据时记录 `self._target_seconds[code] = max(30, int(median * 0.8))`；无数据时不设置目标。
- `WorkerTask.budget_seconds = min(默认预算, target_seconds)`，target 不低于 30 秒。`budgets` 表仍由调度器维护，只有下发给 Worker 的任务预算被压低。`--worker-timeout` 另外设置 `WorkerTask.timeout_seconds`，该值优先于 median target 和难度预算，适合 hard 题使用 1800 秒这一类角色级超时。
- Router 是唯一提交协调方。`CtfyPlatformClient` 等原生适配器或 `--submission-command` 必须提供统一提交结果；duplicate 归一化为已接受。通用协调器不解析平台私有回执，Worker 不自行提交。
- `fill_slots` 启动 Worker 前，若平台提供 `download_attachments(code, work_dir, instance_id=...)`，Router 先创建 `work_root / safe_challenge_dir_name(code)`，把附件下载到其 `attachments/` 子目录。成功发 `attachments_downloaded`（带文件数），失败只发 `attachment_download_failed`，Worker 仍启动。
- 生命周期错误分类复用 `platform.py` 的类别；提交协议只包含统一状态，不包含平台私有字段。

## 统一 Flag 提交协调

- `shutdown(close_containers=True)` 关闭提交实例前核对持久化owner。当前owner持有的租约可关闭，其他owner须被证实已退出；存活状态未知或仍存活时保留。没有owner记录时，仅当前进程已有待关闭记录的实例可重试关闭。

- `FlagVerifier` 先校验候选形状、题目/问题标识、证据和重复值，再交给 `SubmissionCoordinator`。没有传输适配器时只记录候选，不写入 `flag_correct`、不增加 `correct_flags`，也不把题目标记为已解。
- 标准提交状态为 `accepted`、`duplicate`、`wrong`、`invalid`、`retryable`、`unknown`、`auth_error`、`task_finished`、`protocol_error` 和 `configuration_error`。duplicate 按已接受处理；限流/繁忙使用有界退避；超时和断连进入 `unknown`，不得直接重发。
- 外部命令以 JSON argv 配置，使用 `shell=False`；CLI 与外部适配器共用 argv 校验，拒绝凭据参数、URL userinfo 和无效 URI。Router 把协议版本、action、challenge_code、question_id、flag 及三态 qid 基线通过 stdin 发送。`action=baseline` 的 stdout 必须是包含 `protocol_version`（非布尔整数 `1`）、`question_state`（`present`/`absent`/`unknown`）和非布尔非负整数 `correct_flags` 的 JSON 对象；缺字段、类型/版本错误、启动或执行失败均收敛为 `unknown`。Callback 适配器的 baseline 回调可选，未提供或返回非法值时同样为 `unknown`。stdin 写入、stdout 排空和子进程等待共用一个 30 秒默认总时限；超时后 kill 并 wait 回收进程。stdout 最多保留 64KiB，stderr 直接丢弃。
- SQLite 的 `flag_submissions` 与 `flag_submission_attempts` 按请求指纹和租约协调。`in_flight`/`unknown` 唯一约束按 `(challenge_code, question_id)` 生效；打开旧题目级索引时先移除旧索引，再迁移到 qid 级索引。submit 和 reconcile 都有单调递增的 `attempt_number`；`attempt_count` 只统计真实发送。准备失败不消耗发送预算。
- 单 Flag 题（`flag_count <= 1`）以 challenge 作为提交互斥域：并发 claim 只能成功一个，稳定 `flag_correct` 事实使用规范 `question_id="flag"`，拒绝预算和尝试状态按题汇总，并兼容读取旧账本中的任意 qid。多 Flag 题的 claim、事实和拒绝预算继续按 qid 隔离，不能把不同问题的尝试混为同一预算。
- 每次 submit claim 后、发送前刷新并持久化 qid 基线：`present` 时不发送并记录为 `unattributed`，`absent` 才能用于后续精确核对，缺字段为 `unknown`。题目总正确数只允许单 Flag 且基线明确缺席时辅助归因；多 Flag 的聚合计数变化永远不能归因到单个 qid。
- 权威 qid 仍缺席时，至少等待 10 秒并完成至少 2 次核对，才允许进入重试退避。submit 或 reconcile claim 过期后，将旧 attempt 关闭为 `unknown` 并重新 claim；恢复按行隔离，存储错误保留原状态，不改写为可重发结果。
- `backoff` 映射为 retryable，题目内另一个 qid 请求处于 unknown 时映射为 `challenge_uncertain` 并阻止该 qid 重发。终态题 verifier/recover 不再提交，Board claim 也以 `BoardError` 拒绝。收到 `task_finished` 后当前及后续 verify 停止。
- 当前 tick 收到 `task_finished` 或进入 halted 后立即收尾为 `tick_done`，跳过后续 Commander、Reviewer、决策、启动、侦察和 Worker work flush；`fill_slots`、`_recover`、`_reap_orphans`、`close_finished` 的当前循环也立即短路。非 `keep_alive` halt 会停止现有 Worker 并释放租约；`keep_alive` 只有在后续平台同步成功且仍有未 park 的可处理题目时才恢复，触发终止的同一轮同步不用于恢复。
- CTFy 缺实例时，Router 只在获得真实 submit claim 后才申请临时实例租约。租约持久化 Router owner、PID 和进程出生标识；只有能证明 owner 进程已退出时才能由新进程回收。只有 close 错误同时满足 `ERROR_INVALID_STATE` 和 `not running` 语义时才视为实例已关闭；网络错误、超时或其他错误保留并续租该租约，记录待重试。`shutdown(close_containers=True)` 会通过同一关闭 helper 重试活跃的临时提交租约及待重试项；仅成功关闭或上述 `not running` 情形才释放租约并标记 stopped，失败继续保留 pending 与续租租约。`close_containers=False` 不执行该关闭重试。
- 每次真实尝试及状态转换写入 `events` 和 attempt 历史，回执只保留安全白名单字段与标量。题板入库与 `event_sink` 使用同一递归脱敏，覆盖环境登记与显式秘密的标准/URL-safe/无 padding Base64、Basic 凭据、Base64 URL userinfo，以及嵌套 mapping、list、tuple 和字符串中的查询 token、环境变量赋值、API key 与私钥块；保留布尔、整数、普通结构及 `receipt.status`、`correct_flags` 等安全标量。
- 接受后通过稳定 fact ID 幂等写入 `flag_correct`，并更新题板计数/完成状态及 `flag_attempts` 兼容账本。
- Router 管理的 Worker 使用白名单模式，只收到 `CTF_ROUTER_MANAGED_SUBMISSION=1`，以及值为非秘密变量名的 `CTF_PLATFORM_TOKEN_ENV`、`CTF_PLATFORM_BASE_ENV`，供 Worker 防御性清除环境中的平台值；实际平台 token、地址和文档都不会传入。托管 Worker 只调用 `record_answer`；`submit_flag` 明确拒绝，且属于无副作用失败。Router 统一协调提交，并只接受原生适配器或 `--submission-command` 返回的统一结果。Router 管理模式中的 `DONE`、本地 `fully_solved` 和完整候选集都只映射为 `progress`/`no_progress`。管理模式不提供 `fleet_status` 工具，也拦截同名 shell 命令。独立本地 Worker 保留既有本地语义。

上下文/成本修复由单独代理负责，不碰 `ctf_router/`：

- `harness/tools/local_chat.py`
- `champion_agent.py`
- `harness/src/adapters/ctf/probes.py`
- `harness/verification/tests/test_local_chat_resume_context.py`
- `harness/verification/tests/test_usage_cache_tokens.py`

## 数据契约

`contracts.py` 至少定义以下 dataclass 或等价的不可变结构：

```python
Challenge(code, difficulty, points, flag_count, correct_flags,
          container_status, container_addr, description)

Intent(intent_id, challenge_code, worker_id, hypothesis, technique,
       signature, status, started_at, last_progress_at, evidence_refs)

Fact(fact_id, challenge_code, kind, statement, evidence_ref,
     source_worker, confidence, created_at)

WorkerReport(worker_id, challenge_code, intent_id, status,
             facts, flags, commands, output_summary,
             context_tokens, elapsed_seconds, next_hypothesis, artifacts)

FlagCandidate(value, question_id, evidence_ref, source_call_id)

HandoffDossier(challenge_code, difficulty, points, container_addr,
               confirmed_facts, ruled_out, commands_tried, open_questions,
               current_hypothesis, remaining_budget, avoid_repeating)

RouterDecision(action, challenge_code, worker_id, reason,
               budget_seconds=None, handoff_to=None, lens=None)
```

`action` 只允许：`assign`、`continue`、`extend`、`handoff`、`park`、`close`、`escalate`、`verify`。

`WorkerReport.status` 只允许：`progress`、`no_progress`、`stuck`、`solved`、`blocked`、`error`。

## 题板 schema

SQLite WAL，表名固定：

- `challenges(code PK, difficulty, points, flag_count, correct_flags, status, container_status, container_addr_json, assigned_worker, lease_id, updated_at)`
- `intents(intent_id PK, challenge_code, worker_id, hypothesis, technique, signature, status, started_at, last_progress_at, evidence_refs_json)`
- `facts(fact_id PK, challenge_code, kind, statement, evidence_ref, source_worker, confidence, created_at)`
- `leases(lease_id PK, challenge_code, worker_id, acquired_at, expires_at, status)`
- `budgets(challenge_code PK, max_seconds, max_tool_calls, max_input_tokens, used_seconds, used_tool_calls, used_input_tokens, extensions)`
- `workers(worker_id PK, slot, status, current_challenge, last_heartbeat, context_tokens)`
- `events(seq PK AUTOINCREMENT, kind, payload_json, created_at)`
- `flag_submissions(submission_id PK, challenge_code, question_id, value, request_fingerprint, claim_token, claim_owner, claim_at, lease_expires_at, status, attempt_count, created_at, updated_at, last_attempt_at, next_retry_at, finished_at, result_status, error_category, receipt_json, baseline_correct_flags, baseline_question_state, reconcile_checks, last_reconcile_question_state, reconcile_started_at, last_reconcile_at, source_worker)`
- `flag_submission_attempts(attempt_id PK, submission_id, attempt_number, action, request_fingerprint, status, baseline_correct_flags, baseline_question_state, error_category, receipt_json, started_at, finished_at, retry_after, next_retry_at)`
- `router_process_leases(lease_key PK, owner_id, pid, process_token, heartbeat_at, expires_at)` 与 `submission_instance_owners(lease_id PK, owner_id, pid, process_token)` 用于 Router 和临时实例 lease 的进程归属恢复。

约束：

- 同一 `challenge_code` 同时最多一个 `active` 租约。
- 全局同时最多 `lease_limit` 个 `active` 租约。`MAX_ACTIVE_LEASES = 3` 是远程平台活跃上限，实际取值 1 到 3；本地 Worker 槽由 `MAX_WORKER_SLOTS = 64` 与自动或显式容量决策独立限制，不再由租约数扣除预留 Worker 推导。
- 同一 `(challenge_code, signature)` 同时最多一个 `active` intent；第二个 Worker 想试同一假设必须显式 fork，并记录原因。
- 所有状态变化写 `events`，事件是唯一审计来源。

## Scheduler 规则

- 优先级分数：`points / expected_seconds`，`expected_seconds` 按难度先验：easy 300、medium 600、hard 900、多 flag 1200。
- 未开始题优先；同分时 easy 优先，其次 medium，最后 hard。
- 开局先填满 `active_slots` 个活跃租约，优先 easy/medium。
- 解出或关闭一题后立即补位，不等当前所有 Worker 结束。
- 只有 Router 能调用 `start` / `close`；Worker 不能直接操作容器。
- 每题预算：easy 300 秒、medium 600 秒、hard 900 秒、多 flag 1200 秒；允许一次 50% 延长，条件是进展率大于零。
- 全局预算：总时长、总工具调用、总输入 token 三个上限；Router 保留 10% 余量给收尾和验证。

## 停滞判定

Router 每个 tick 计算以下信号：

- `seconds_since_progress`：距上次新事实/新 flag/新证据的时间。
- `consecutive_no_progress_calls`：连续没有新事实的工具调用数。
- `repeated_signature_count`：同一假设签名重复次数。
- `duplicate_intent`：是否有另一个 Worker 持有同题同签名 intent。
- `context_ratio`：Worker 上下文占预算比例。
- `score_delta`：本题得分变化。

判定顺序：

1. 平台已确认完成 → `close`。
2. 有新的 flag 候选 → 做本地证据检查，提交由 Router 协调；只有统一适配器明确接受才记正确事实。
3. 同题同签名重复 → `handoff` 或拒绝新 intent。
4. 无进展且超过难度阈值 → `handoff`；已经换过一次则 `park`。
5. 进展率为正且接近阈值 → `extend`，最多一次。
6. 上下文超过 80% → 用 `RouterContextCompressor` 生成有界题板/dossier 上下文并记录 `context_compressed`；超过 95% 或压缩失败则 `handoff`。
7. 否则 `continue`。

Worker 可以上报 `stuck`，但最终动作由 Router 决定。Router 的判定是代码规则加证据，不是自由发挥的模型调用；需要模型建议时只允许返回结构化 `RouterDecision`，且不能直接执行工具。

## 换人交接

`HandoffDossier` 必须包含：

- 题目信息和容器地址。
- 已确认事实（带 evidence_ref）。
- 已排除路线（带原因）。
- 试过的命令和结果摘要。
- 当前假设和未回答问题。
- 剩余预算。
- `avoid_repeating` 清单。

新 Worker 必须先声明一个与旧 `signature` 不同的假设，Router 才分配租约。旧 Worker 停止并释放租约；旧对话不传给新 Worker。

## 验证与完成

- Router 是唯一平台提交协调方。原生适配器或 `--submission-command` 把平台回执映射为统一提交结果；Worker 不接触平台凭据、地址或文档，不得以 bash/curl 绕过协调器。`record_answer` 只上报候选和证据，不代表平台接受；托管模式的 `submit_flag` 无副作用拒绝。
- Router 管理模式中，`DONE`、本地 `fully_solved`、候选齐全或答案在本地出现都不能让 Worker 报告 solved；它们只归为 `progress`/`no_progress`。独立本地模式保留原语义。
- Router 收到明确接受或 duplicate 结果后幂等写入正确事实和计数；unknown 必须先核对。Router 仍可通过平台题目列表同步整体完成状态，再关闭容器。

## Worker 隔离

第一阶段用子进程或独立工作目录隔离，最省事：

- 每个 Worker 一个 `work/<challenge_code>/`，独立 `task.json`、`notes.md`、`result.json`。
- Router 管理的 Worker 子进程显式传递 `CTF_ROUTER_MANAGED_SUBMISSION=1`，以及 `CTF_PLATFORM_TOKEN_ENV`、`CTF_PLATFORM_BASE_ENV` 两个非秘密环境变量名，用于防御性清除平台值；实际平台环境变量、凭据、地址和文档路径不会传入。除该 Router 标记外，子进程清除全部 `CTF_ROUTER_*` 私有配置。每个 Worker 还生成不同于父进程及其他 Worker 的 `LLM_SESSION_ID`。
- Worker 只通过 `record_answer` 上报候选；平台凭据留在 Router 进程或其受控外部提交命令环境中，不写入 Worker 的任务、状态、日志、结果或证据文件。
- Worker 进程退出后，Router 读结构化报告，不读完整 stdout。

如果暂不接子进程，`worker.py` 先提供 `WorkerExecutor` 协议和假实现，测试用假执行器跑完整 Router 循环；生产接线下一阶段再做。

## 控制面干预

以下策略由 Router 代码执行，不依赖模型自评或人工提示：

- **容量探测**：`start` 返回容量错误时，`capacity_limit()` 从平台消息中解析真实并发上限（例如 `max active challenge instances reached (2)`），把 `active_slots`、`Scheduler.lease_limit` 和 `RouterBoard.lease_limit` 一起下调，并记录 `capacity_probed`。平台没有报告上限时只做退避，不改配置。
- **候选及时回收**：Worker 在运行中调用 `record_answer` 或从工具输出发现候选时，立即写入候选记录和 `worker_evidence.jsonl`。`CommandWorkerHandle.poll()` 在进程存活时读取候选；Router 验证证据并调用统一提交协调器，只有平台确认结果可推进正确计数与完成态。
- **孤儿容器回收**：`sync_challenges()` 比较平台运行中的实例与 active lease/Worker handle；没有归属的容器直接 `close`，记录 `orphan_reaped`，避免白占活跃槽位。
- **命令边界**：Worker 模式拦截明显破坏容器的命令（根目录递归删除、格式化、关机、kill init、fork bomb）和超过 5000 次的循环枚举；服务停止/重启默认拦截，需显式设置 `CTFY_WORKER_ALLOW_SERVICE_CONTROL=1`。命中的命令记录为未执行错误，不进入目标容器。
- **队列与超时**：开局先单 Flag easy/medium，其次其余单 Flag，再考虑多 Flag；同时活跃的多 Flag 租约最多 1 道，同难度按 `points / expected_seconds` 排序。每题预算可被 median target 压低，但 `--worker-timeout` 可设置独立的硬墙钟，避免把性能目标误当成正确性预算。
- **终止与恢复**：当前 tick 收到 `task_finished` 或进入 halted 后立即收尾为 `tick_done`，跳过后续 Commander、Reviewer、决策、启动、侦察和 Worker work flush。非 `keep_alive` halt 会停止现有 Worker 并释放租约；`keep_alive` 只有在下一次平台同步成功且仍有未 park 的可处理题目时才恢复，parked 题目不触发恢复。

这些事件都写入题板 `events`，指标增加 `capacity_probes`、`orphans_reaped`。

## 接入点

- 平台 API：Router 管理题目列表、容器生命周期、附件和唯一的 Flag 提交协调；平台私有提交端点、字段与响应由平台适配器/外部命令按平台文档映射。
- 单题执行：`champion_agent.run_agent` / `build_ctf_run_adapter`；不要改它们的语义。
- 存储：可以复用 `harness/src/oi_core/storage/_core.py` 的 SQLite 连接习惯，但题板单独一个 `ctf_router.sqlite3`，避免和运行 journal 耦合。
- 可观测性：事件写题板 `events`；指标至少包含 `started`、`closed`、`solved`、`handoff`、`stagnated`、`duplicate_intent`、`calls`、`input_tokens`、`cache_read_tokens`、`beat_median`、`missed_median`、`capacity_probes`、`orphans_reaped`。

## 验收

核心测试必须覆盖：

- 配置的活跃租约上限生效，超出上限的 start 被拒绝；默认上限为 3。
- 同一题不能被两个 Worker 同时持有租约。
- 同一题同一假设只能有一个 active intent。
- easy-first：在 63 题模拟中，easy/medium 先于 hard 被 start。
- 停滞：无进展超过阈值触发 handoff；换人后旧租约释放。
- 换人 dossier 包含 confirmed/ruled_out/avoid_repeating，新 Worker 必须换假设。
- 完成：只有 Router 收到明确接受或 duplicate 回执后才确认候选；Router 从平台题目列表同步整体完成状态。
- 终止与恢复：sync/verify 触发 `task_finished` 时当前 tick 不再调用 Commander/Reviewer、调度或 flush，现有 Worker 停止且租约释放；`keep_alive` 只在同步成功且存在可处理开放题时恢复。
- 提交隔离：单 Flag 题旋转 qid 不能绕过 claim 互斥、稳定事实唯一性或三次拒绝预算；多 Flag 题仍按 qid 隔离。close 的网络错误不得被误判为已关闭，租约保留并可重试。
- 授权边界：Router 管理 Worker 环境的 `CTF_ROUTER_*` 键仅含 `CTF_ROUTER_MANAGED_SUBMISSION=1`，`CTF_PLATFORM_*` 键仅含 token/base 环境变量名；不含实际平台凭据、地址或文档。实时与最终候选及证据都不含当前平台 token；Worker 本地结果不会报告 `solved`。
- 恢复：重启后从题板恢复，不重复 start/close；提交 unknown 先核对，到期 retryable 才按有界退避重发。
- ctfy：`--list-remote` 只调用 `list_challenges`；median 100 秒对应 target 80 秒，任务预算被压低。
- 附件：下载失败只记录事件，Worker 仍启动。

## 提交纪律

- 子代理不执行 `git commit`；主代理审查后按功能提交。
- 不修改 `.env`、凭据、`logs/`、`_temp/`、样本内容。
- 新文件尽量保持在 200 到 500 行；超过 500 行先检查职责拆分。
