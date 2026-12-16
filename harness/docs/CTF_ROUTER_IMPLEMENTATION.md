# Oi-CTF-Harness CTF Router + Worker 实现契约

本文是 Oi-CTF-Harness 的实现契约，不是最终用户文档。所有子代理按这里的接口和文件边界工作，避免并行修改互相覆盖。

现代本机只读 Worker 池观察入口见 [Web 控制台说明](../tools/web_chat/README.md)。该面板只呈现 Router 状态快照，不替代本文所述的既有 Router 工具；旧单会话状态视图无法呈现完整 Worker 池。

## 目标

把当前“单会话串行解题”改为“Router 管全局、本地 Worker 池管单题”的 CTF 模式：

- Router 是唯一编排面：题目队列、可配置的活跃容器租约、按硬件容量配置的本地 Worker 池（1–64，CLI 默认自动探测）、预算、停滞裁决、换人和容器生命周期。
- Worker 是执行面：每题独立上下文，读取平台官方文档并按文档用 bash/curl 提交答案，写结构化报告。
- 题板和证据账本是唯一事实源，聊天记录不是。
- Worker 在模型确认所有答案已被平台接受后回复 `DONE`；Router 以平台题目列表同步完成状态。
- 远程活跃租约与本地 Worker 数解耦：`1 <= active_slots <= 3`，`1 <= max_workers <= 64`，前者不再从后者减去预留数推导。直接构造默认保留 5 个 Worker，CLI 与本地启动默认 `--workers 0` 按逻辑 CPU 与可用内存自动定容且不超过 64；每 Worker 默认预留 256MB，可用 `CTF_ROUTER_WORKER_MEMORY_MB` 配置 64–65,536MB。探测失败时自动模式安全回退为 1 个 Worker。未占用远程租约的本地 Worker 仍可用于离线分析、侦察、换人、复盘或验证。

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
- `harness/verification/tests/test_ctf_router_ctfy_cli.py`：API 模式选择、token 环境变量、`--list-remote`、median target、`median_result` 和附件下载降级。
- `harness/verification/tests/test_ctf_router_integration.py`：63 题模拟，验证默认 3 槽上限、easy-first、换人、无重复租约。
- `harness/verification/tests/test_ctf_router_slots.py`：可配置活跃槽，board/scheduler/supervisor/CLI 的独立上下限与自动容量。

## ctfy.io 接入契约

- CLI 的 `--api-style {auto,legacy,ctfy}` 默认 `auto`。auto 在 `--platform-base` 主机为 `ctfy.io` 或其子域，或提供 `--competition-id` 时选 `ctfy`；否则选 `legacy`。显式值优先。
- ctfy 模式必须提供 `--competition-id` 或 `CTFY_COMPETITION_ID`，缺失时退出码为 2。token 默认 ctfy 用 `CTFY_TOKEN`、legacy 用 `BENCHMARK_TOKEN`；`--token-env` 显式指定时优先。
- 配置平台地址和 token 时，必须同时用 `CTF_PLATFORM_DOC` 指向存在且可读的普通文件。Router CLI 与 Web 本地启动接口都在启动子进程前校验并规范化该路径；无效时 CLI 退出码为 2，启动接口返回 `platform_document_not_configured`，错误不回显 token 或文件内容。
- `_build_platform(args, token)` 返回 `PlatformClient` 或 `CtfyPlatformClient`。两者都不把 token 放入 URL、日志、`repr` 或异常消息。
- `--list-remote` 只调用一次 `list_challenges`，输出每题的 id、difficulty、flag_count、solved、container_status 后退出；不调用 `start` 或 `close`。缺少平台地址或 token 时退出码为 2。
- `--dry-run` 只读本地题板，不构造平台客户端。
- ctfy 新 API 不返回分值，客户端按难度映射分数（easy 100、medium 250、hard 500），以保持调度器排序。
- Router 在首次分配题目、构造 Worker 任务前调用 `median_solve_seconds(code)`。有数据时记录 `self._target_seconds[code] = max(30, int(median * 0.8))`；无数据时不设置目标。
- `WorkerTask.budget_seconds = min(默认预算, target_seconds)`，target 不低于 30 秒。`budgets` 表仍由调度器维护，只有下发给 Worker 的任务预算被压低。`--worker-timeout` 另外设置 `WorkerTask.timeout_seconds`，该值优先于 median target 和难度预算，适合 hard 题使用 1800 秒这一类角色级超时。
- Router 不读取提交回执。Worker 按官方文档提交并判断答案是否被接受；Router 通过题目列表同步平台完成状态。
- `fill_slots` 启动 Worker 前，若平台提供 `download_attachments(code, work_dir, instance_id=...)`，Router 先创建 `work_root / safe_challenge_dir_name(code)`，把附件下载到其 `attachments/` 子目录。成功发 `attachments_downloaded`（带文件数），失败只发 `attachment_download_failed`，Worker 仍启动。
- 生命周期错误分类复用 `platform.py` 的类别；平台答案提交与响应语义留给 Worker 按官方文档处理。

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
2. 有新的 flag 候选 → 做本地证据检查并记账，不代表平台已接受。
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

- Router 不提交 flag，也不解析平台提交响应。Worker 读取 `CTF_PLATFORM_DOC` 指向的官方文档，以 bash/curl 自行提交。
- `record_answer` 只保存本地候选和证据，不代表平台接受。平台配置 Worker 只有在模型确认所有答案已接受后才返回 `DONE`。
- 平台授权 Worker 的本地报告不产生 `solved`；`DONE`、本地 `fully_solved`、候选或 answers 只能归为 `progress`，无进展归为 `no_progress`，错误停止原因仍归为 `error`。未授权本地模式保持原语义。
- Router 从平台题目列表同步完成状态，再决定关闭容器；生命周期错误处理与关闭幂等规则保持在 Router。

## Worker 隔离

第一阶段用子进程或独立工作目录隔离，最省事：

- 每个 Worker 一个 `work/<challenge_code>/`，独立 `task.json`、`notes.md`、`result.json`。
- Worker 子进程默认过滤平台环境变量；Router CLI 只显式传递当前平台配置、`CTF_PLATFORM_DOC` 的规范化绝对路径、对应环境变量名和授权标记。每个 Worker 还生成不同于父进程及其他 Worker 的 `LLM_SESSION_ID`。
- Worker 把答案候选写入 `flags.json` 并用 bash/curl 自行提交；秘密值不写入任务、状态、日志、结果、flag 或证据文件。
- Worker 进程退出后，Router 读结构化报告，不读完整 stdout。

如果暂不接子进程，`worker.py` 先提供 `WorkerExecutor` 协议和假实现，测试用假执行器跑完整 Router 循环；生产接线下一阶段再做。

## 控制面干预

以下策略由 Router 代码执行，不依赖模型自评或人工提示：

- **容量探测**：`start` 返回容量错误时，`capacity_limit()` 从平台消息中解析真实并发上限（例如 `max active challenge instances reached (2)`），把 `active_slots`、`Scheduler.lease_limit` 和 `RouterBoard.lease_limit` 一起下调，并记录 `capacity_probed`。平台没有报告上限时只做退避，不改配置。
- **候选及时回收**：Worker 在运行中调用 `record_answer` 或从工具输出发现候选时，立即写入 `flags.json` 和 `worker_evidence.jsonl`。`CommandWorkerHandle.poll()` 在进程存活时读取候选；Worker 自行提交并确认所有答案后返回 `DONE`，Router 继续同步平台题目列表并据此关闭容器。
- **孤儿容器回收**：`sync_challenges()` 比较平台运行中的实例与 active lease/Worker handle；没有归属的容器直接 `close`，记录 `orphan_reaped`，避免白占活跃槽位。
- **命令边界**：Worker 模式拦截明显破坏容器的命令（根目录递归删除、格式化、关机、kill init、fork bomb）和超过 5000 次的循环枚举；服务停止/重启默认拦截，需显式设置 `CTFY_WORKER_ALLOW_SERVICE_CONTROL=1`。命中的命令记录为未执行错误，不进入目标容器。
- **队列与超时**：开局先 easy/medium，同难度按 `points / expected_seconds` 排序；每题预算可被 median target 压低，但 `--worker-timeout` 可设置独立的硬墙钟，避免把性能目标误当成正确性预算。

这些事件都写入题板 `events`，指标增加 `capacity_probes`、`orphans_reaped`。

## 接入点

- 平台 API：Router 仅使用题目列表、容器生命周期和附件能力；Worker 的答案提交端点、字段与响应语义由本次平台官方文档描述。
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
- 完成：平台 Worker 只在模型确认所有答案已被接受后返回 `DONE`；Router 仍从平台题目列表同步题目状态。
- 授权边界：需要平台文档可读才启动；平台授权 Worker 的本地结果不会报告 `solved`；实时与最终候选及证据都不含当前平台 token。
- 恢复：重启后从题板恢复，不重复 start/close；答案提交由 Worker 按平台文档处理。
- ctfy：`--list-remote` 只调用 `list_challenges`；median 100 秒对应 target 80 秒，任务预算被压低。
- 附件：下载失败只记录事件，Worker 仍启动。

## 提交纪律

- 子代理不执行 `git commit`；主代理审查后按功能提交。
- 不修改 `.env`、凭据、`logs/`、`_temp/`、样本内容。
- 新文件尽量保持在 200 到 500 行；超过 500 行先检查职责拆分。
