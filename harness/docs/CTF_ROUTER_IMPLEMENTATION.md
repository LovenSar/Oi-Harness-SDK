# Oi-CTF-Harness CTF Router 实现契约

本文记录 `harness/src/adapters/ctf/ctf_router/` 的模块职责、数据结构、题板模式、运行时状态机和验收范围。运行命令和本机控制台接口见同目录的 `CTF_ROUTER_GUIDE.md`。

Router 不依赖 `oi_core` 的通用轮次循环。它拥有自己的 Supervisor、Scheduler、题板、提交协调器和 Worker 管理协议，并通过 `adapters/ctf/` 接入全局能力装配和本地控制台。`harness/tools/web_chat/` 的 Oi 内核 Web 控制台只读取 `/api/router/status` 的只读槽位投影，不执行 Router 控制面操作。

## 模块边界

`harness/src/adapters/ctf/ctf_router/` 当前包含 22 个 Python 模块。每个模块承担一项运行时职责，不按照交付阶段或人工所有者拆分。

| 模块 | 职责 |
|---|---|
| `__init__.py` | 包导出面，暴露路由器组件和插件入口 |
| `__main__.py` | CLI 参数、平台和适配器构造、dry-run、list-remote、信号处理和运行结果 |
| `board.py` | SQLite 题板、事务、租约与 intent 唯一约束、事实/报告/提交账本、事件和只读投影 |
| `capacity.py` | 本地 CPU 与可用内存探测、每 Worker 预留、容量上限决策 |
| `champion_bridge.py` | Worker 侧的挑战元数据、工具兼容适配、候选发布与平台边界衔接 |
| `commander.py` | Commander 配置、提示、响应解析、规则所有权检查和动作建议 |
| `context.py` | 确定性题板上下文压缩，按事实、路线、命令、开放问题和 flag 分桶 |
| `contracts.py` | 数据类、动作和状态常量、默认预算与难度先验 |
| `ctfy.py` | ctfy.io 平台客户端、题目元数据、容量错误、实例租约与回执归一化 |
| `handoff.py` | `HandoffDossier` 构建、摘要、避免重复清单和换人 intent 派生 |
| `import_session.py` | 已结束会话的结构化文件导入，生成幂等事实和初始解题状态 |
| `platform.py` | legacy/ctfy 平台协议选择、数据归一化和通用平台客户端接口 |
| `reviewer.py` | Reviewer 配置、有限摘要、建议解析和执行边界 |
| `scheduler.py` | 优先级、开局分组、多 flag 租约限制、租约分配与预算延长 |
| `stagnation.py` | 停滞信号和动作规则 `evaluate()` |
| `strategy.py` | 本地/远程决策和策略辅助函数 |
| `submission.py` | 统一提交协议、结果状态、问题基线、重试退避、claim 和回执归一化 |
| `supervisor.py` | 单 tick 状态机、Worker 池、恢复、提交/预算/换人/关闭、指标和状态快照 |
| `supervisor_support.py` | 状态结构、终止检查、信号辅助和进程级工具 |
| `verifier.py` | 候选前置检查、managed submission 路由和验证结果落账 |
| `watchdog.py` | Router 进程心跳监管、过期重启、Worker 进程树清理和退避 |
| `worker.py` | `CommandWorker` 子进程契约、工作目录、存档、轮询、日志和退出报告 |

核心入口在 `supervisor.py` 的 `RouterSupervisor`。`ctfy.py` 和 `platform.py` 负责平台差异；`submission.py` 不直接发起 HTTP。`worker.py` 不持有平台凭据。`board.py` 是运行状态的唯一持久事实源，`RouterSupervisor` 是唯一写入控制面状态的组件。

## 数据契约

`contracts.py` 中的主要对象和默认值如下。

| 对象 | 字段 |
|---|---|
| `Challenge` | `code`、`difficulty='easy'`、`points=0`、`flag_count=1`、`correct_flags=0`、`container_status='stopped'`、`container_addr=None`、`description=''`、`status='open'`、`assigned_worker=None`、`lease_id=None`、`instance_id=''`、`epoch=0` |
| `Intent` | `intent_id`、`challenge_code`、`worker_id`、`hypothesis`、`technique`、`signature`、`status='active'`、`started_at=0.0`、`last_progress_at=0.0`、`evidence_refs=()`、`epoch=0` |
| `Fact` | `fact_id`、`challenge_code`、`kind`、`statement`、`evidence_ref=''`、`source_worker=''`、`confidence=1.0`、`created_at=0.0`、`epoch=0`、`status='active'` |
| `FlagCandidate` | `value`、`question_id=''`、`evidence_ref=''`、`source_call_id=''` |
| `WorkerReport` | `worker_id`、`challenge_code`、`intent_id`、`status`、`facts=()`、`flags=()`、`commands=()`、`output_summary=''`、`context_tokens=0`、`elapsed_seconds=0.0`、`next_hypothesis=''`、`artifacts=()`、`receipt=None` |
| `HandoffDossier` | `challenge_code=''`、`difficulty='medium'`、`points=0`、`container_addr=None`、`confirmed_facts=()`、`ruled_out=()`、`commands_tried=()`、`open_questions=()`、`current_hypothesis=''`、`remaining_budget={}`、`avoid_repeating=()`、`context_summary=''`、`context_dropped={}` |
| `RouterDecision` | `action`、`challenge_code=''`、`worker_id=''`、`reason=''`、`budget_seconds=None`、`handoff_to=None`、`lens=None` |

运行时动作有 8 种：`assign`、`continue`、`extend`、`handoff`、`park`、`close`、`escalate`、`verify`。Worker 报告状态有 6 种：`progress`、`no_progress`、`stuck`、`solved`、`blocked`、`error`。intent 状态为 `active`、`released`、`superseded`、`completed`、`failed`、`parked`；租约状态为 `active`、`released`、`expired`、`completed`；题目状态为 `open`、`leased`、`solved`、`closed`、`parked`；事实状态为 `active`、`stale`、`reverify`。

常量：`MAX_WORKER_SLOTS=64`、`DEFAULT_WORKER_SLOTS=5`、`MAX_ACTIVE_LEASES=3`、`DEFAULT_TOOL_CALL_BUDGET=60`、`DEFAULT_INPUT_TOKEN_BUDGET=200_000`、`DEFAULT_LEASE_TTL_SECONDS=900`、`MAX_BUDGET_EXTENSIONS=1`、`EXTENSION_RATIO=0.5`、`GLOBAL_RESERVE_RATIO=0.10`、`DIFFICULTY_SECONDS={'easy':300,'medium':600,'hard':900}`、`MULTI_FLAG_SECONDS=1200`。`RULED_OUT_KINDS` 为 `ruled_out`、`dead_end`、`excluded`、`negative`；`OPEN_QUESTION_KINDS` 为 `open_question`、`question`、`unknown`；平台权威事实类型目前只有 `flag_correct`。

## 题板模式

`RouterBoard` 使用 SQLite WAL 模式，并在构造时执行可重复的列迁移和索引迁移。当前 schema 有 13 张业务表和 8 个显式索引。题板表内容如下，省略 SQLite 类型修饰：

| 表 | 列与约束 |
|---|---|
| `challenges` | `code` 主键；`difficulty`、`points`、`flag_count`、`correct_flags`、`status`、`container_status`、`container_addr_json`、`assigned_worker`、`lease_id`、`updated_at`、`description DEFAULT ''`、`instance_id DEFAULT ''`、`epoch DEFAULT 0` |
| `intents` | `intent_id` 主键；`challenge_code`、`worker_id`、`hypothesis`、`technique`、`signature`、`status`、`started_at`、`last_progress_at`、`evidence_refs_json`、`epoch DEFAULT 0` |
| `facts` | `fact_id` 主键；`challenge_code`、`kind`、`statement`、`evidence_ref`、`source_worker`、`confidence`、`created_at`、`epoch DEFAULT 0`、`status DEFAULT 'active'` |
| `leases` | `lease_id` 主键；`challenge_code`、`worker_id`、`acquired_at`、`expires_at`、`status` |
| `budgets` | `challenge_code` 主键；`max_seconds`、`max_tool_calls`、`max_input_tokens`、`used_seconds`、`used_tool_calls`、`used_input_tokens`、`extensions` |
| `workers` | `worker_id` 主键；`slot`、`status`、`current_challenge`、`last_heartbeat`、`context_tokens`；当前控制面不在该表写运行时状态 |
| `events` | `seq` 自增主键；`kind`、`payload_json`、`created_at` |
| `worker_time` | `worker_id` 主键；`work_seconds`、`updated_at` |
| `flag_attempts` | 联合主键 `(challenge_code, question_id, value)`；`status`、`created_at` |
| `flag_submissions` | `submission_id` 主键；`challenge_code`、`question_id`、`value`、`request_fingerprint UNIQUE`、`evidence_ref`、`source_worker`、`status`、`result_status`、`error_category`、`receipt_json`、`claim_token`、`claim_owner`、`claim_at`、`lease_expires_at`、`attempt_count`、`baseline_correct_flags`、`baseline_question_state`、`reconcile_checks`、`last_reconcile_question_state`、`reconcile_started_at`、`last_reconcile_at`、`created_at`、`updated_at`、`last_attempt_at`、`next_retry_at`、`finished_at` |
| `flag_submission_attempts` | `attempt_id` 主键；`submission_id`、`attempt_number`、`action`、`request_fingerprint`、`status`、`baseline_correct_flags`、`baseline_question_state`、`error_category`、`receipt_json`、`started_at`、`finished_at`、`retry_after`、`next_retry_at` |
| `router_process_leases` | `lease_key` 主键；`owner_id`、`pid`、`process_token`、`heartbeat_at`、`expires_at` |
| `submission_instance_owners` | `lease_id` 主键；`owner_id`、`pid`、`process_token` |

索引为 `flag_submissions_due(status,next_retry_at,created_at)`、`flag_submissions_by_challenge(challenge_code,status)`、`flag_submission_attempts_by_submission(submission_id,attempt_number,started_at)`、`flag_attempts_by_challenge(challenge_code,status)`、`facts_by_challenge(challenge_code,created_at)`、`events_by_kind(kind,seq)`，以及两个唯一部分索引 `one_active_lease_per_challenge ON leases(challenge_code) WHERE status='active'` 和 `one_active_intent_per_signature ON intents(challenge_code,signature) WHERE status='active'`。

租约、intent 和提交 claim 的更新在 `BEGIN IMMEDIATE` 事务中执行。违反 active 租约或 active intent 唯一约束时抛出 `BoardError`。事件与事实写入前经过递归脱敏。`read_board` 通过 `file:...?mode=ro` 只读 URI 打开数据库，不写线程会修改持久状态；读取事件时先按 `seq DESC LIMIT` 取最近记录，再反转为时间顺序。提交账本和事件中的旧字段通过 `_ensure_columns` 与索引迁移补齐，不删除已有记录。

## 生命周期与 tick

`RouterSupervisor` 在入口注册 SIGINT/SIGTERM 停止信号，构造 `RouterBoard`、`Scheduler`、`FlagVerifier`、`SubmissionCoordinator`、`CommandWorker` 和可选的 commander、reviewer、mailbox。主循环每次执行 `tick()` 后等待 `tick_seconds`，遇到 `spontaneous_stop` 或终止标志后进入 `shutdown()`。

`tick()` 依次执行：续期进程租约、推进 tick 计数和隧道预算、检查 halt、同步平台列表、从 `task_finished` 恢复、停止保持期的 Worker、收取后台实例启动结果、恢复题板租约、回收失效 Worker、收取 Worker 报告、验证候选、执行 `decide()`、运行 Reviewer、关闭终态容器、完成已死句柄、补位解题 Worker、补位侦察 Worker、按条件空闲复盘、写工作记录和状态快照。每个主要阶段之后调用 `_finish_halted_tick()`，命中时立即写 `tick_done`；`task_finished` 在本 tick 中也会触发这条短路路径。

状态快照由 `_write_status()` 先写临时文件再原子替换，字段包含 schema 版本、pid、启动和更新时间、tick、halted 与 task_finished 标志、keep_alive、stopped、phase 及耗时、provisioning、槽位与 Worker 计数、活跃租约、超时、数据库和状态路径、metrics、counts、queue、workers、leases、challenges 和 dependencies。Worker 项包含身份、状态、模式、存活、pid、题号、intent、工作目录、已用时间、工作时间、上下文 token 和摘要。控制台通过环境变量或默认路径找到该文件与题板。

`stop()` 置停止标志并取消等待。`shutdown(close_containers=...)` 停止所有专家和侦察句柄、释放句柄租约、按设置关闭活跃实例和隧道、关闭提交协调器的待处理项，最后写 `router_shutdown`。`close_containers=False` 不重试关闭操作。

## 调度、预算与超时

`Scheduler.priority_score()` 计算 `points / expected_seconds`，`expected_seconds_for()` 对单 flag 题使用 easy 300、medium 600、hard 900，对多 flag 使用 1200。`next_candidates()` 只返回 open、未被租用且符合 `--only` 的题；`include_multiflag=True` 用于侦察枚举，普通补位受 `max_multiflag_leases` 限制，计算该限制时只统计仍活跃且未完成的多 flag 租约。

`automatic_opening=True` 且活跃租约数小于 `lease_limit` 时开启开局分组：单 flag 的 easy/medium 组为 0，其他单 flag 为 1，多 flag 为 2。组内依次按 `-priority_score`、未开始优先（`status != 'open'` 视为已开始）、`difficulty_rank`、`code` 排序。非开局模式以及 `--priority-fill` 开启时，直接按 `-priority_score`、未开始优先、难度和题号排序。

`assign()` 对已有租约的 Worker 返回当前租约；租约满或指定多 flag 题达到限制时返回 `None`。新租约 TTL 为 `max(DEFAULT_ASSIGN_LEASE_SECONDS=900, seconds + LEASE_SECONDS_MARGIN=300)`，首次分配写预算并发 `challenge_assigned`。`budget_for()` 返回 `max(1, round(base * budget_scale))`。`can_extend()` 要求进展率为正且 `extensions < 1`。`extend_budget()` 把上限更新为 `round(base * 1.5)` 并发 `budget_extended`。预算读取使用全局剩余量保留 `GLOBAL_RESERVE_RATIO=0.10`。

解题 Worker 的 `WorkerTask.budget_seconds` 为 0，仅使用 `SubtaskLimits()`；`WorkerTask.timeout_seconds` 来自 `--worker-timeout`。侦察任务和本地模式任务使用正预算；侦察预算为 `min(300, scheduler.budget_for(...))`。`CommandWorker.start(timeout=None)` 优先使用大于 0 的 `task.timeout_seconds`，否则当 `budget_seconds > 0` 时使用 `max(60, budget_seconds * 1.5)`，否则不设墙钟超时。

median 评分与预算、超时解耦。`_target_for()` 每题最多查询一次平台 median，正数结果才写 `median_target` 并缓存 `target_seconds=max(30, int(median * 0.8))`，不回写 `budgets` 或 `WorkerTask.budget_seconds`。`_record_median_result()` 只在目标存在、尚未记录且平台元数据含正数解决时间时写一次 `median_result`；取值键依次为 `solve_time_s`、`my_solve_time_s`、`my_team_solve_time_s`、`solve_time_seconds`，判定 `beat = solve_time <= target` 并累加 `beat_median` 或 `missed_median`。该记录在本地接受结果（含 duplicate accepted）和平台列表已解同步路径调用。

## 侦察

`_scout_targets()` 生成三类目标：`scheduler.next_candidates(include_multiflag=True)` 中未租用的 open 题、parked 题、活跃租约且 `flag_count > 1` 的题。终态题、已满足 `correct_flags >= flag_count` 的题、已有 solver 句柄的非租用题、未租用的单 flag 题不加入。平台容量暂停期内 `prefer_local=True`，排序等级依次为本地可解题、未完成且已租用的多 flag、处于 pending 提交/恢复/换人的题、其他题。

侦察不调用租约分配，不接收邮箱。工作目录为 `work_root/scouts/<safe_challenge>/<worker_id>`，intent id 为 `scout:<worker_id>:<code>`，签名形如 `scout:<code>:<worker>`。同一 `(code, worker)` 的同一角度有 `SCOUT_RETRY_SECONDS=60` 秒冷却。`SCOUT_ANGLES` 共 5 个角度；每个目标先执行一次 `uncovered_only=True`。非 parked 且非多 flag 的目标允许 `1 + min(2, _scout_output_credits)` 次未租用尝试，其中输出增益按新增事实和 flag 计数，最多为 2。未完成的多 flag 题每阶段最多允许 `min(remaining_flags, 3)` 个进行中或尝试中的侦察，最大后续角度为 2。启动时累加 `scouts_started`。

solver 接管同题时 `fill_slots()` 以 `solver_took_over` 停止侦察句柄并保留租约；换人或活跃槽补位需要本地 Worker 时也会优先收回侦察 Worker。侦察不启动容器，候选仍进入统一提交路径。

## 停滞与上下文

`stagnation.evaluate()` 根据信号返回一个 `RouterDecision`。顺序固定为：已解关闭；存在 pending flag 时验证；重复 intent 时换人或 park；当前 generation 的 command_state 请求 handoff 时换人或 park；达到正值的 `no_progress_call_limit` 时换人或 park；接近预算阈值且存在正进展并可延长时延长；上下文达到 0.8 时继续并压缩或换人；否则继续。

默认 `NO_PROGRESS_CALL_LIMIT=0`，所以连续无进展调用和 Worker 的 `stuck` 报告本身不会触发时间阈值式换人；`stuck` 只作为原因后缀。`threshold_seconds` 来自题板 `budgets.max_seconds`，无预算时取难度先验。`near_threshold` 的判断为 `seconds_since_progress >= threshold * 0.80`、`(progress_rate > 0 or score_delta > 0)` 且 `budget_extensions < 1`，延长目标为 `round(threshold * 1.5)`。`CONTEXT_PRESSURE_RATIO=0.80`；Supervisor 把 `compression_failed` 定义为 `context_ratio >= 0.95`，这是比例判断，不是压缩器运行结果。

Supervisor 的 `_signals()` 从题板 `_progress_at` 或 `_progress_base` 计算经过时间，按 `progress_units / max(1, now - progress_base)` 计算进展率，按 `context_tokens / max_input_tokens` 计算上下文占比，默认输入上限为 200,000。duplicate intent 通过同题同签名但 intent_id 不同的 active intent 检测；command_state 必须匹配当前 Worker generation、题号和 Worker。规则动作 `context_pressure_compress` 调用 `RouterContextCompressor.compress_challenge()`，累加 `context_compressed` 并发 `context_compressed` 事件。压缩器按事实、已排除路线、命令尝试、开放问题和 flag 去重并按槽位预算裁剪，无模型调用。触发 action 为 `handoff` 且原因含 `stagnat` 时累加 `stagnated`；本地模式跳过 handoff 并写 `handoff_skipped`，原因 `local_mode`。只要 `decide()` 中 `signals.duplicate_intent` 为真就累加 `duplicate_intent`，不只在首次事件计数。

## Commander 与 Reviewer

Commander 的 `CommanderConfig.from_env()` 读取前缀 `CTF_COMMANDER`，并回退到 `LLM_PRIMARY`、`LLM_FALLBACK`、`LLM`、`OPENAI` 的 `BASE_URL`、`MODEL`、`API_KEY`。`--commander` 在配置不完整时抛出 `ValueError("commander requires LLM_BASE_URL, LLM_MODEL, and LLM_API_KEY")`；`--commander-interval` 默认 60 秒。间隔到达或存在待处理操作员指令时，写入 `commander_requested` 并在调用前刷新状态；请求包含题板、队列、信号、预算、最近报告、最近 10 条 Worker 消息和最近 3 条操作员指令。失败累加 `commander_failures` 并写 `router_commander_failed`；成功累加 `commander_calls` 并写 `router_commander`，包含模型、thought、最多 8 条决策、reasoning/content、耗时和用量。

`_merge_commander_advice()` 只接受 `continue`、`extend`、`handoff`、`park`。未知题号记 `unknown_challenge`；规则关闭、验证、分配和升级记 `rule_owned`；`command_stalled` 的题也记 `rule_owned`；未知动作记 `unknown_action`；`extend` 未通过 `scheduler.can_extend()` 记 `extend_not_allowed`。接受后累加 `commander_decisions`，写 `router_commander_merge`，两类列表各最多保留 8 条，并返回来源为 `model` 的决策。规则动作 `RULE_OWNED_ACTIONS` 为 `close`、`verify`、`assign`、`escalate`。

Reviewer 的 `ReviewerConfig.from_env()` 读取 `CTF_REVIEWER` 并回退到同一组 LLM 变量。`--reviewer` 在缺少配置时抛出 `ValueError("reviewer requires CTF_REVIEWER_* or LLM_BASE_URL, LLM_MODEL, and LLM_API_KEY")`；`--reviewer-interval` 默认 600 秒，客户端超时上限为 30 秒。`_reviewer_brief()` 跳过平台权威事实类型，事实按 active 和 epoch 顺序排列，最多 40 条，挑战最多 20 条。动作有 `reverify_fact`、`reprioritize`、`handoff_suggest`、`park_suggest`、`noop`，其中只有 `reverify_fact` 可执行。`_apply_reviewer_advice()` 对 `reverify_fact` 调用 `board.mark_fact_reverify(target, reason=..., actor="reviewer")`；题板拒绝时累加 `reviewer_rejected`，发生变更时累加 `reviewer_reverified`。其余操作累加 `reviewer_suggestions`，只保留最近 8 条。每次运行写 `reviewer_requested`，成功写 `router_reviewer`，合并写 `router_reviewer_merge`，失败累加 `reviewer_failures` 并写 `router_reviewer_failed`。

## 换人与工作目录

换人前 `_clear_worker_failures(code)` 清空失败计数和重启阻断。`build_dossier()` 使用题板事实、intent、报告和压缩器构建 `HandoffDossier`，写 `handoff_built`。`avoid_repeating` 只包含当前 epoch 的 intent 签名和非 active 的 technique，避免新 Worker 重复已验证失败路线。

Supervisor 用 `_next_free_worker(exclude={old_worker})` 选择新 Worker，新序号为 `len(board.intents(code)) + 1`，调用 `handoff_intent_fields(dossier, number)` 生成假设和签名，technique 为 `alternate-<number>`，再用 `validate_new_intent()` 确保未与 active intent 冲突。校验成功后才停止旧句柄（`release_lease=False`），把所有 active intent 标为 `INTENT_SUPERSEDED`，释放旧租约，创建新 intent 和设备新租约，写 `challenge_reassigned`，调用 `_start_handle(_worker_task(..., fresh=True, resume=False, dossier=dossier.to_dict()))`，最后累加 `handoff` 并写 `handoff` 事件。

新 Worker 的工作目录仍是 `work_root/<challenge_code>/`。`worker.py` 在每次启动时写 `task.json` 和 `challenge.json`；存在 dossier 时写 `dossier.json`。`fresh=True` 调用 `_archive_worker_state()`，把 `runtime_state`、`blackboard`、`runtime.sqlite3` 以及旁路的 `-wal`、`-shm`、`-journal` 和 lease 文件移入 `history/<intent_id>/`，并删除旧 `flags.json` 和 `result.json`。因此新 Worker 重新开始对话，但复用同一题目目录。

## 统一提交与验证

`submission.py` 的结果状态共有 11 种：`ACCEPTED`、`DUPLICATE`、`WRONG`、`INVALID`、`RETRYABLE`、`UNKNOWN`、`AUTH_ERROR`、`TASK_FINISHED`、`PROTOCOL_ERROR`、`CONFIGURATION_ERROR`、`UNATTRIBUTED`。`SubmissionStatus.accepted` 同时覆盖 `ACCEPTED` 和 `DUPLICATE`。验证器只有在结果接受且状态不是 `DUPLICATE` 时累加 `metrics["submits"]`，所以该指标不是平台返回的接受总数。`DUPLICATE` 仍走接受落账和事实幂等写入。

候选先由 `FlagVerifier` 检查形状、题号、问题标识、证据和重复值。`flag_count <= 1` 的题以整道题为互斥域，规范 `question_id` 为 `flag`；多 flag 题按 `question_id` 隔离，不同问题的提交互不阻塞。每次真实 submit claim 前刷新平台问题基线并写回提交记录。基线状态为 `present` 时不发送请求，直接记录 `unattributed`；字段缺失记为 `unknown`；只有明确 `absent` 才能用于精确归因。多 flag 题总正确数上升不能证明某个问题命中。权威问题持续缺席时，必须同时满足经过至少 10 秒并完成至少 2 次核对，才允许进入下一轮重试退避。claim 租约为 90 秒；过期时旧 attempt 被关闭为 `unknown`，随后可由新的 claim 重新执行。

重试参数：`PROTOCOL_VERSION=1`、`MAX_ATTEMPTS=4`、`RETRY_BASE_SECONDS=5.0`、`MAX_BACKOFF_SECONDS=300.0`、`MAX_RETRY_AFTER_SECONDS=3600.0`、`UNKNOWN_RECONCILE_SECONDS=30.0`、`AUTHORITATIVE_QID_RECONCILE_GRACE_SECONDS=10.0`、`MIN_AUTHORITATIVE_QID_RECONCILE_CHECKS=2`、`CLAIM_LEASE_SECONDS=90.0`、`EXTERNAL_COMMAND_TIMEOUT_SECONDS=30.0`、`EXTERNAL_OUTPUT_LIMIT_BYTES=64*1024`。`_backoff()` 计算 `exponent = clamp(attempt_count - 1, 0, 16)`，`delay = min(300.0, 5.0 * 2**exponent)`；存在 `Retry-After` 时取 `max(delay, min(retry_after, 3600.0))`，结果不小于 0。`backoff` 映射为 `retryable`；同题另一问题处于 `unknown` 时，本题问题写为 `challenge_uncertain` 并阻止当前问题继续发送。终态题的 verifier 和恢复路径不提交，题板 claim 以 `BoardError` 拒绝；收到平台 `task_finished` 后当前和后续 verify 停止。

外部提交命令以 JSON argv 数组配置，`shell=False` 调用，拒绝凭据参数、URL userinfo 和无效 URI。stdin 发送 `version`、`action`、`challenge_code`、`question_id`、`flag` 和问题基线三态。`baseline` 的 stdout 必须提供非布尔整数 `protocol_version=1`、`question_state` 为 `present`/`absent`/`unknown`，以及非布尔非负整数 `correct_flags`，任一不满足就按 `unknown` 处理。总时限默认 30 秒，超时后 kill 并 wait；stdout 最多保留 64 KiB，stderr 丢弃。回调式平台适配器的 baseline 返回非法值时同样归一化为 `unknown`。

ctfy 模式在真实 submit claim 后才发现实例缺失时，申请独立的临时实例租约，TTL 为 `TEMP_SUBMISSION_LEASE_TTL_SECONDS=120.0`。租约 owner、PID 和进程标识持久化到提交实例所有者表；回收前必须证明旧 owner 已退出。实例关闭仅在返回 `ERROR_INVALID_STATE` 且文本包含 `not running` 时视为已关闭，其他错误保留租约并等待重试或续租。`shutdown(close_containers=True)` 会重试活跃临时租约和待关闭项，`close_containers=False` 不重试。ctfy 实例确认关闭后写平台回执并释放租约。

平台适配器和提交账本共用递归脱敏函数，处理标准、URL-safe、无 padding 的 Base64 secret，Basic 凭据，Base64 URL userinfo，嵌套 mapping/list/tuple/字符串中的 query token、环境变量赋值、API key 和私钥块，同时保留布尔、整数、普通结构以及 `receipt.status`、`correct_flags` 等安全标量。脱敏应用于事件 payload、事实文本和平台错误记录，不改变业务状态字段。

## Worker 与进程协议

`CommandWorker`（别名 `SubprocessWorker`）以配置的 `--command` 模板启动子进程，文本替换只支持 `{work_dir}`、`{challenge_code}`、`{worker_id}`、`{intent_id}`、`{task_json}`，不调用 Python 格式化解析。工作目录在创建时建立，POSIX 使用新会话，Windows 使用 `CREATE_NO_WINDOW`。stdout 和 stderr 追加到工作目录的 `worker.log`。停止时 POSIX 结束进程组，Windows 使用 `taskkill /T /F`。

轮询阶段 `poll()` 读取 `result.json` 和 `flags.json` 的增量上下文与候选，转换为进度报告。进程退出时 `_final_report()` 合并 `flags.json`、`result.json` 的候选并去重，汇总 facts、commands、artifacts、规范化状态、超时标志、退出码、错误和 receipt；结构化文件读取上限为 4 MiB。运行期间 `_checkpoint_runtime()` 维护 `runtime.sqlite3`。`fresh=True` 时执行前述归档和清理，然后写 `task.json`、`challenge.json` 和可选 `dossier.json`。

Worker 通过 `CTF_ROUTER_MANAGED_SUBMISSION=1` 得知提交由 Router 管理。该模式下 `ctf_run_adapter.py` 把 `record_answer` 候选写入报告，`submit_flag` 返回无副作用的托管拒绝结果。Router 只向 Worker 传入 `CTF_ROUTER_MANAGED_SUBMISSION`、`CTF_PLATFORM_TOKEN_ENV` 和 `CTF_PLATFORM_BASE_ENV`，不传实际 token、base URL 或平台文档。`CommandWorker` 清理平台敏感环境变量，设置 Python 编码变量，并生成由 `worker_id`、题号、intent 和 generation 散列得到的 `LLM_SESSION_ID`；设置 `CTF_WORKER_GENERATION` 时一并传入。

`champion_agent.py` 在 Worker 侧负责题目元数据、工具兼容和候选发布。`ctf_worker_main.py` 是默认命令入口，写 `flags.json`、`result.json` 和 `evidence/`。上下文窗口来自模型列表返回的 context limit，回退值为 262,144 token。工具兼容层支持 `CTFY_BASH`、最多 8 条并发 `bash_batch`、最多 20 个文件的 `read_files`，拦截超过 5000 次的循环枚举，按 UTF-8、系统代码页和 GB18030 解码输出，并为 `.bat`、`.cmd`、`.ps1`、`.vbs`、`.reg` 写入 CRLF。服务停止或重启需要 `CTFY_WORKER_ALLOW_SERVICE_CONTROL=1`。命令 guard 不是操作系统沙箱。

## 邮箱与操作员指令

CLI 在非 `:memory:` 题板下打开 `MailboxStore(Path(board.path).with_name("mailbox.sqlite3"))`，与题板 DB 同目录。Router 侧邮箱名为 `router`，题目邮箱名为挑战码；`_mailbox_descriptor` 包含解析后的路径和邮箱 id。侦察 Worker 的 `mailbox=None`。

Worker 侧由 `CTF_MAILBOX_DB` 和 `CTF_MAILBOX_ID` 配置，每个工作单元边界调用 `take(ident, limit=4)`。Router 指令转成 `[ROUTER DIRECTIVE]`，对端消息转成 `AGENT QUESTION` 或 `AGENT MESSAGE`。Worker 按 `CTF_MAILBOX_UPDATE_SECONDS=45` 向 `router` 投递 `worker_update`。Worker 运行共享独立的 `MessageBudget`，最多成功调用 `MAX_AGENT_MESSAGES=40` 次 `send_message`，预算随运行状态重置。`send_message` 接收 `to`、`text` 和非空 `kind`，空白折叠后的文本最多 800 字符，`kind` 只能是 `note`、`question`、`answer`；`commander` 和 `main` 归一化为 `router`，不能发送到自身邮箱，其他收件人按邮箱名投递。`extra` 字段只接受截断后的短文本，不触发平台操作。

Router 的 `_drain_worker_messages()` 每 tick 从 `router` 邮箱取最多 25 条。`payload["operator_directive"]` 非空或 sender 为 `OPERATOR_SENDER` 的消息写入最多 `MAX_OPERATOR_DIRECTIVES=5` 条的指令列表，指令文本截断到 `MAX_OPERATOR_DIRECTIVE_CHARS=600`；它触发 Commander 到期、累加 `operator_directives` 并写 `router_operator_directive`。`command_state` 经过动作、题号、Worker 身份、sender、32 位十六进制 generation、序号范围和新鲜度检查后写入 `_command_state_history`。其他 Worker 消息保留最近 40 条并写 `router_worker_message`。Commander 简报只读取最近 10 条 Worker 消息和最近 3 条操作员指令。

## 恢复、空闲复盘与平台状态

`RouterSupervisor` 构造时申请 30 秒 TTL 的进程租约，`_renew_router_process_lease()` 在每个 tick 续期并在退出时释放。`_recover()` 先处理未完成的提交协调项，容量退避期内跳过新的恢复启动。提交临时租约只有其 owner PID 和进程标识可证明已退出时才回收，未知 owner 只记录 `submission_lease_owner_unknown`。终态或 parked 题的租约直接释放。

非提交 active 租约若有现存句柄则跳过；容器已就绪且启动记录为完成时直接接管；容器未就绪时调用 `_ensure_container()` 重新发起启动，平台错误则释放租约并写 `recovery_released`。VPN 未就绪的租约暂时等待。新进程内的租约按新建 intent 计划，已有持久租约按 `resume` 计划，假设为 `resume work from the board state`，technique 为 `resume`，签名为 `resume:<code>`，并替代过期 intent。`_start_handle()` 成功后累加 `recovered` 并写 `recovered_lease`。恢复不接管旧 Worker 进程，Worker 由配置的命令重新启动。

`_reaudit_if_idle()` 的调用条件包括任务终止保持期、题板全部终态、没有可处理题或活跃租约少于 `active_slots`。每次调用间隔 `REAUDIT_TICK_INTERVAL=10` 个 tick，累加 `reaudits` 并发 `board_reaudit`。它最多恢复 `MAX_PARKED_RESUMES_PER_AUDIT=3` 个未解完且未终态的 parked 题，`start_failed:` 原因冷却 `START_FAILED_RETRY_SECONDS=180.0` 秒，其余冷却 `PARKED_RETRY_SECONDS=90.0` 秒。恢复时写入 `open`、原因 `reaudit_resume`，清空 Worker failures、restart_blocked、start_failures、start_retry_at 和本地标记，写 `challenge_resumed` 并累加 `resumed`。

Worker 失败和启动失败分开计数。一般报告失败、无事实的 solved 以及平台拒绝的 flag 值累计 `_worker_failures[code]`；达到 `MAX_WORKER_RESTARTS=3` 时设置 `_restart_blocked`、累加 `restart_limits`、写 `worker_restart_limit`，随后补位后 park。拒绝值的停止原因为 `flag_attempts_exhausted`，限额原因为 `worker_restart_limit`，事件可附 `rejected_flag_values`。接受和 duplicate 接受会清空失败计数；`unconfirmed`、`retryable`、`unknown` 也清空；`retry_exhausted`、`protocol_error`、`platform_error` 不增加失败限制；handoff 清空失败和阻断。启动失败只在 `_start_failures` 和 `_start_retry_at` 中计数，可重试错误最多 6 次、其他启动错误最多 3 次后 park 为 `start_failed:<category>`；`ERROR_AUTH` 在同步成功时 3 次后 park 为 `start_forbidden`；`ERROR_CAPACITY` 和 `ERROR_RATE_LIMIT` 触发全队指数退避；`ERROR_PAUSED` 按 `COMPETITION_PAUSED_RETRY_SECONDS=60` 重试且不 park。

`_fill_local_solvers()` 负责没有远程租约的本地解题，使用 `mode='local'` 的正预算；这些 Worker 不启动容器，不占活跃远程槽，但占用本地 Worker 池。`fill_slots()` 为新远程租约启动 `mode='solve'` 的 Worker，回收失效或空闲侦察 Worker 后补位，累加 `started`。`reap()` 检查 Worker 存活、失权、过期和容量错误，回收无归属运行容器并累加 `orphans_reaped`；从平台响应获知容量上限时下调后续槽位并累加 `capacity_probes`。

watchdog 由 `local_chat_router.launch()` 以独立进程启动，读取 `router_watchdog_spec.json`。默认参数为 `stale_seconds=180.0`、`poll_seconds=5.0`、`startup_grace_seconds=45.0`、`CHILD_START_GRACE_SECONDS=300.0`、`restart_backoff_seconds=5.0`、`max_backoff_seconds=300.0`、`shutdown_grace_seconds=30.0`、`max_restarts=0`。`max_restarts=0` 表示不设固定重启次数上限，保留该字段兼容旧 spec。状态心跳过期后，watchdog 先终止旧 Router 的 Worker 进程树，再按指数退避重启 Router。停止文件为 `router_watchdog.stop`，`stop()` 可发送信号并强制回收残留 Router 和 Worker。

容量由 `capacity.py` 决定。`--workers 0` 或未指定时调用 `process_cpu_count()`，再回退 `os.cpu_count()`、psutil 和 1；可用内存分别从 Windows `GlobalMemoryStatusEx` 或 Linux `/proc/meminfo` 读取；每 Worker 预留默认 256 MB，环境变量 `CTF_ROUTER_WORKER_MEMORY_MB` 合法范围为 64–65,536 MB；安全上限固定为 64。`effective = max(1, min(cpu_limit, memory_limit, safety_limit))`。`CapacityDecision` 记录请求值、有效值、CPU、可用内存、每 Worker 预留、各项限制、限制来源、探测来源和配置来源。CPU 探测失败时回退 1，内存探测失败时不施加内存限制。

## 控制台调用与入口

`__main__.py` 的 `prog` 为 `python -m adapters.ctf.ctf_router`。参数解析完成后先解析 API 风格、token 环境变量和比赛 id，校验外部提交命令 JSON。`--list-remote` 且非 dry-run 时直接调用 `_run_list_remote()` 并返回；否则构造 `RouterBoard(args.db, lease_limit=args.active_slots, redaction_secrets=(token,))`。缺少平台地址、token 任一或显式 `--dry-run` 时打印摘要并返回 0，不构造平台客户端。真实模式缺少 Worker 命令时退出码 2。

`_build_platform()` 对 ctfy 构造 `CtfyPlatformClient`，CLI 传入 `timeout=15.0, retry_attempts=2`；类默认值为 `timeout=30.0, retry_attempts=5, backoff_seconds=2.0, max_backoff_seconds=30.0`。只有 `error.retryable` 错误会重试，延迟优先用服务端 `retry_after`，否则为 `backoff_seconds * 2**(attempt - 1)` 并夹在 0 到 30 秒；404、duplicate、task_finished 和认证错误不重试。平台支持 `submit_normalized` 时直接走原生统一提交；否则若提供 `--submission-command`，构造 `ExternalCommandSubmissionAdapter`，并只传白名单系统变量、平台配置变量、`CTF_PLATFORM_API_STYLE`、`CTF_PLATFORM_BASE_ENV`、`CTF_PLATFORM_TOKEN_ENV`、`CTF_PLATFORM_COMPETITION_ID` 和 `CTF_PLATFORM_DOC`。

`_run_router()` 先导入 `--seed-session` 指定的会话，再构造 `Scheduler(automatic_opening=not args.priority_fill)`、平台客户端、验证器、`CommandWorker`、状态路径、可选 Commander/Reviewer 和非内存题板邮箱。Supervisor 使用 `keep_alive=True`、`tick_seconds=args.tick`、有效 Worker 数、`active_slots`、超时、容量和脱敏项运行；信号处理调用 `supervisor.stop()`，`finally` 调用 `shutdown(close_containers=not args.keep_containers)`。运行结果追加 DB、平台、API 风格、Worker 槽位和自动定容决策、活跃槽、多 flag 上限、优先级模式、状态路径、导入会话数和提交传输信息。

`import_session.py` 读取会话目录的 `task.json`、`result.json`、`blackboard.json`、`runtime_state.json`，至少存在一个才导入。挑战标识依次取 `task.challenge.id`、`task.challenge_code`、`task.challenge_id` 或目录名，难度、分数、flag 数和描述取任务元数据。`answers` 中已出现在 `result.solved` 的题写 `flag_correct`（置信度 1.0），其余写 `flag_candidate`（0.5）；`blackboard.findings` 写 `confirmed`（0.7，文本截断 1000）；`failed_paths` 写 `ruled_out`（0.8）；`hints` 含 flag 时写 `flag_candidate`，否则写 `open_question`（0.5）；最近 12 条 `runtime_state.observations` 写 `confirmed`（0.6）。fact id 由会话、类型、序号和文本的 SHA-256 前 16 位生成；重复导入遇到已存在事实时跳过。源的 `fully_solved` 为真或已解数量达到 flag_count 时把题设为 solved，原因为 `legacy_session_import`，并写 `legacy_session_imported`。原始对话不进入题板或 Worker。

## 指标与接入点

`RouterSupervisor.metrics` 有 35 个键：`started`、`closed`、`solved`、`handoff`、`stagnated`、`duplicate_intent`、`calls`、`input_tokens`、`cache_read_tokens`、`recovered`、`extends`、`submits`、`context_compressed`、`beat_median`、`missed_median`、`restart_limits`、`capacity_probes`、`orphans_reaped`、`scouts_started`、`scout_facts`、`reaudits`、`start_failures`、`resumed`、`preempted_for_submission`、`submission_starts`、`commander_calls`、`commander_failures`、`commander_decisions`、`directives`、`reviewer_calls`、`reviewer_failures`、`reviewer_reverified`、`reviewer_suggestions`、`reviewer_rejected`、`operator_directives`。其中 `cache_read_tokens`、`preempted_for_submission` 和 `submission_starts` 目前只初始化为 0，未发现递增写入；`started` 只统计 `fill_slots()` 和本地解题的新启动，不含侦察、恢复和换人；`submits` 只统计非 duplicate accepted；`duplicate_intent` 按每次 `decide()` 的信号出现次数累加。其余键的触发条件见 `supervisor.py` 中各自的累加点。

Router 的主要接入点：

- 平台入口：`platform.py` 和 `ctfy.py` 提供 `list_challenges`、实例启动/关闭/查询、实例大小、容量探测、问题基线、提交和题目元数据；`--api-style auto` 在提供比赛 id 或主机为 `ctfy.io` 及子域时选 ctfy，否则 legacy。
- 提交入口：`verifier.py` 和 `submission.py` 通过平台回调或 `ExternalCommandSubmissionAdapter` 获取统一结果；外部命令协议版本为 1。
- Worker 入口：默认 `harness/tools/ctf_worker_main.py`，从 `--work-dir` 读取 `task.json` 和 `challenge.json`，向 `flags.json`、`result.json` 和 `evidence/` 写结果；`CommandWorker` 负责启动、JSON 轮询、退出合并和日志。
- 存储入口：`RouterBoard` 是 SQLite 事实源，事件通过 `events` 表和可选 sink 投影；`MailboxStore` 是独立 SQLite 邮箱。
- 状态入口：`router_status.json` 由原子替换写入，`local_chat_router.py` 读取状态快照、题板和事件，`local_chat_web.py` 暴露 `/api/router/*` 接口；Oi 内核 Web 控制台只读 `/api/router/status` 的槽位投影。
- 控制台入口：`local_chat_router.launch()` 组合 watchdog、Router 参数、Worker 命令、邮箱路径和预算缩放；`local_chat_platform.py` 负责平台配置保存、token 探测和启动/重启。

## 测试与验收

路由器测试已去重，当前共 19 个：

当前文件为 `test_ctf_router_champion_bridge.py`、`test_ctf_router_commander.py`、`test_ctf_router_context.py`、`test_ctf_router_core.py`、`test_ctf_router_ctfy.py`、`test_ctf_router_ctfy_cli.py`、`test_ctf_router_directive.py`、`test_ctf_router_entrypoint.py`、`test_ctf_router_epoch.py`、`test_ctf_router_import.py`、`test_ctf_router_integration.py`、`test_ctf_router_reviewer.py`、`test_ctf_router_runtime.py`、`test_ctf_router_slots.py`、`test_ctf_router_strategy.py`、`test_ctf_router_submission.py`、`test_ctf_router_watchdog.py`、`test_ctf_worker_main.py` 和 `test_worker_command_boundary.py`。其中核心、槽位、提交、恢复和调度集成覆盖分布在 `core`、`slots`、`submission`、`runtime` 和 `integration` 文件中。

验收以源码当前行为为准：题板唯一约束和迁移、租约恢复与唯一提交、单 flag/多 flag 问题隔离、问题基线三态和 `unattributed`、重试退避与 claim 过期、临时实例租约回收、外部命令协议和脱敏、预算延长与全局预留、median 评分不解算预算、侦察覆盖全部难度和多 flag、开局分组与 `--priority-fill`、换人复用目录和归档状态、Commander/Reviewer 动作边界、操作员指令、空闲复盘 10 tick 间隔及恢复上限、容量自动定容和 watchdog 重启。测试使用假平台、假 Worker 或注入请求，不访问网络，不读取真实凭据。
