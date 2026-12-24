# Oi-CTF-Harness CTF Router 使用指南

本指南说明 `harness/src/adapters/ctf/ctf_router/` 的当前运行方式。实现契约、模块边界和验收清单见同目录的 `CTF_ROUTER_IMPLEMENTATION.md`。

本机有两个不同的观察入口。`harness/tools/local_chat_page.py` 提供本机控制台，顶部 `CTF Mode` 视图展示并操作当前 Router；`harness/tools/web_chat/README.md` 描述的 Oi 内核 Web 控制台只通过 `/api/router/status` 显示只读槽位投影，没有独立 Router 页面。两者不共用页面实现，也不互相替代。

## 架构

```
platform
   |  list / start / close / submit / metadata
RouterSupervisor（唯一控制面）
   |  Scheduler  Stagnation  Handoff  Verifier  SubmissionCoordinator
   |  RouterBoard（SQLite，任务状态的唯一事实源）
   |
   +-- worker-1 ... worker-N   本地 Worker 池（1–64）
   |     +-- 租约解题 Worker  --> work/<challenge_code>/
   |     +-- 侦察 Worker       --> work_root/scouts/<challenge_code>/<worker_id>/
   +-- 平台原生提交适配器或 Router 侧 --submission-command
```

- 本地 Worker 池由 `--workers` 控制，`0` 表示按逻辑 CPU、可用内存和每 Worker 预留自动定容，显式范围为 1–64。内存预留默认 256 MB，可由 `CTF_ROUTER_WORKER_MEMORY_MB` 设为 64–65,536 MB。自动探测失败时回退为 1 个 Worker。容量决策写入运行结果和状态快照。
- 远程活跃槽由 `--active-slots` 控制，默认 3，范围为 1–3，只限制平台上的活跃实例租约，与本地 Worker 数互不推导。未持有远程租约的 Worker 可执行本地解题或侦察。
- Router 负责题目列表同步、实例生命周期、调度、Worker 编排、预算、停滞裁决、换人和唯一提交协调。Worker 不接触平台凭据、地址或平台文档。
- 题板保存挑战、intent、事实、租约、预算、提交账本和事件。聊天记录与子进程 stdout 不是控制通道。
- 同一题同时最多一个 active 租约；同一题同一签名同时最多一个 active intent。
- Worker 在 `record_answer` 或工具结果中上报候选与证据。托管模式下 `submit_flag` 无副作用拒绝；提交由 Router 侧原生适配器或外部提交命令完成。
- 平台列表确认结果、提交适配器统一结果和题板状态共同决定完成状态。Worker 报告 `solved`、`DONE` 或 `fully_solved` 只作为报告状态，不直接把题目标为已解。

## 模块入口与参数

Router 的模块入口是 `python -m adapters.ctf.ctf_router`。源码位于 `harness/src`，因此直接运行时设置 `PYTHONPATH=harness/src`。本地控制台通过 `local_chat_router.launch()` 构造同一模块命令，并交给 `adapters.ctf.ctf_router.watchdog` 监管。

```bash
# 查看本地题板，不访问网络
PYTHONPATH=harness/src python -m adapters.ctf.ctf_router --dry-run

# legacy 平台真实运行
export BENCHMARK_BASE_URL="https://bench.example"
export BENCHMARK_TOKEN="..."
PYTHONPATH=harness/src python -m adapters.ctf.ctf_router \
  --api-style legacy --platform-base "$BENCHMARK_BASE_URL" \
  --command "python /abs/path/harness/tools/ctf_worker_main.py --work-dir {work_dir} --challenge {challenge_code} --worker-id {worker_id} --intent-id {intent_id} --task-json {task_json}" \
  --workers 0 --active-slots 3 --tick 2 \
  --db ctf_router.sqlite3 --work-root work

# ctfy.io：只列一次远端题目，不启动实例、不提交
export CTFY_TOKEN="..."
export CTFY_COMPETITION_ID="..."
PYTHONPATH=harness/src python -m adapters.ctf.ctf_router \
  --api-style ctfy --platform-base "$CTFY_PLATFORM_URL" \
  --competition-id "$CTFY_COMPETITION_ID" --token-env CTFY_TOKEN --list-remote

# ctfy.io：真实运行
PYTHONPATH=harness/src python -m adapters.ctf.ctf_router \
  --api-style ctfy --competition-id "$CTFY_COMPETITION_ID" \
  --command "python /abs/path/harness/tools/ctf_worker_main.py --work-dir {work_dir} --challenge {challenge_code} --worker-id {worker_id} --intent-id {intent_id} --task-json {task_json}" \
  --workers 0 --active-slots 3
```

主要参数和默认值：

| 参数 | 默认与边界 |
|---|---|
| `--db` | 环境变量 `CTF_ROUTER_DB`，否则 `ctf_router.sqlite3` |
| `--status` | 空时使用 DB 同目录的 `router_status.json`；环境变量 `CTF_ROUTER_STATUS` 可覆盖 |
| `--platform-base` | `BENCHMARK_BASE_URL` 或 `CTFY_PLATFORM_URL` |
| `--api-style` | `auto`、`legacy` 或 `ctfy`；`auto` 在提供比赛 id 或主机为 `ctfy.io` 及子域时选 `ctfy`，否则 `legacy` |
| `--competition-id` | 环境变量 `CTFY_COMPETITION_ID`；`ctfy` 模式缺失时退出码 2 |
| `--token-env` | `ctfy` 默认 `CTFY_TOKEN`，`legacy` 默认 `BENCHMARK_TOKEN` |
| `--only` | 环境变量 `CTF_ROUTER_ONLY`，逗号分隔题号；列表同步和调度都按其过滤 |
| `--workers` | `0` 为自动，显式 1–64 |
| `--active-slots` | 3，CLI/Scheduler 接受 1–3，越界报错；控制台启动时静默钳制到 1–3 |
| `--tick` | 2.0 秒 |
| `--worker-timeout` | 未设置；设置后写入 `WorkerTask.timeout_seconds` |
| `--budget-scale` | CLI 默认 1.0；控制台启动默认通过环境传 6 |
| `--max-multiflag-leases` | 环境变量 `CTF_ROUTER_MAX_MULTIFLAG_LEASES`，否则 1；范围 0 到活跃槽数 |
| `--priority-fill` | 默认关闭，环境变量 `CTF_ROUTER_PRIORITY_FILL` 为真时开启；开启后关闭开局 easy/medium 分组 |
| `--commander` / `--commander-interval` | 默认关闭；间隔默认 60 秒 |
| `--reviewer` / `--reviewer-interval` | 默认关闭；间隔默认 600 秒 |
| `--duration` | 未设置，持续运行到信号或终止条件 |
| `--keep-containers` | 默认关闭；未设置时退出流程关闭活跃容器 |
| `--dry-run` | 只读本地状态，不构造平台客户端，忽略 `--list-remote` |
| `--work-root` | CLI 默认 `work`；控制台启动未显式传参时取 `CTF_ROUTER_WORK_ROOT`，否则 `_temp/live/work` |
| `--command` | 环境变量 `CTF_ROUTER_WORKER_COMMAND`；真实模式缺失时退出码 2 |
| `--submission-command` | 环境变量 `CTF_ROUTER_SUBMISSION_COMMAND`，JSON argv 数组 |
| `--seed-session` | 可重复，首个 tick 前导入已结束会话的结构化状态 |

`--platform-base` 和 token 任一缺失时自动降级为 dry-run。显式 `--dry-run` 不访问网络。dry-run 输出题板路径、API 模式、token 环境变量是否已设置、提交传输、题数、状态分布、下一批候选、Worker 容量决策、活跃槽、tick、超时与 work root。

`--list-remote` 在非 dry-run 下只调用一次 `list_challenges`，输出 `api_style`、`platform_base`、`competition_id` 以及每题的 `id`、`difficulty`、`flag_count`、`solved`、`container_status`。它不启动实例、不提交；缺少平台地址或 token 时退出码 2，不退化为 dry-run。

`--command` 中的脚本路径应为绝对路径。`CommandWorker` 把子进程 cwd 设为题目工作目录，并只逐字替换 `{work_dir}`、`{challenge_code}`、`{worker_id}`、`{intent_id}`、`{task_json}`，不使用 `str.format`。stdout 和 stderr 追加到工作目录的 `worker.log`。Router 管理的 Worker 环境只传入 `CTF_ROUTER_MANAGED_SUBMISSION=1`、`CTF_PLATFORM_TOKEN_ENV` 和 `CTF_PLATFORM_BASE_ENV` 两个变量名，不传入 token、base URL 或平台文档路径；Worker 的 `LLM_SESSION_ID` 按 Worker、题号、intent 和 generation 派生。

## 本地控制台接入

`local_chat_web.py` 在本机回环地址提供页面和接口。页面顶部只有 `对话` 和 `CTF Mode` 两个视图标签，`CTF Mode` 对应 `#routerView`，没有独立的 `Router` 标签页。`local_chat_page_router_js.py` 在 `CTF Mode` 活跃时调用 `refreshRouter()`，每 2 秒请求一次 `GET /api/router/status`。页面不直接打开 SQLite，所有题板和事件都经后端只读投影返回。

`local_chat_router.py` 的默认路径是 `_temp/live/router_status.json` 和 `_temp/live/ctf_router.sqlite3`，环境变量 `CTF_ROUTER_STATUS` 和 `CTF_ROUTER_DB` 可以覆盖，并分别作为 `--status` 和 `--db` 传给 Router。`read_status()` 把超过 60 秒、`stopped` 或 `halted` 的快照判为非运行，并给出 `router_halted`、`router_stopped`、`watchdog_recovering` 或 `router_status_stale` 等原因；无快照时给出 `watchdog_starting` 或 `router_status_missing`。状态响应还包含 `age_seconds`、watchdog 概况、Worker 投影和实际路径。

本机控制台当前提供的 Router 接口：

- `GET /api/router/status` 返回 `status`、`board`、平台配置状态和平台健康检查结果。
- `GET /api/router/board` 返回只读投影的挑战、活跃租约和最近事件；`GET /api/router/events?limit=` 只取事件列表，上限 1000。
- `GET /api/router/worker?worker_id=&challenge=&limit=` 返回一个 Worker 的详情和结构化输出，limit 范围为 1–400，默认 120。
- `GET /api/router/trace`、`/api/router/worker/trace`、`/api/router/think`、`/api/router/worker/think` 返回 Router 或 Worker 轨迹页，`after` 与 `limit` 控制分页。
- `GET /api/router/external` 返回外部上下文片段；`GET /api/env` 返回脱敏的 `.env` 条目。
- `POST /api/router/platform` 保存平台设置，调用 `probe_token()` 探测平台与 token，再启动或重启 Router。探测结果只随响应返回，不阻止启动；只有启动或重启失败才返回 409，并在响应中附带 `probe`。
- `POST /api/env` 写入或删除 `.env` 条目；`POST /api/router/directive` 向 `router` 投递操作员指令；`POST /api/router/start` 在平台配置完整时启动 Router。

平台配置从 `BENCHMARK_BASE_URL` 与 `BENCHMARK_TOKEN`，或 `CTFY_PLATFORM_URL`（或别名 `CTFY_BASE_URL`）、`CTFY_TOKEN` 与 `CTFY_COMPETITION_ID` 读取。两套凭据同时完整配置时，控制台状态和 Router 启动配置都优先 `legacy`。`save_settings()` 总是写入 `CTFY_PLATFORM_URL` 和 `CTFY_COMPETITION_ID`，提交新 token 时再写入 `CTFY_TOKEN`；未提交 token 但环境中已有 `CTFY_TOKEN` 时保留旧值，两者都没有则报错。`probe_token()` 用公开的 `/api/v1/competitions` 检查平台可达性，用受保护的 `/api/v1/submissions?limit=1` 检查 token。控制台启动 Router 前要求 `CTF_PLATFORM_DOC` 指向存在的可读文件，否则返回 `platform_document_not_configured`；该路径随环境传给 Router，并由 Router 传给提交命令环境。

`local_chat_router.launch()` 在配置完整后用当前解释器启动 watchdog，参数包括 `--api-style`、平台地址、token 环境变量、Worker 数、活跃槽、`--budget-scale`、`--work-root`、`--db`、`--status` 和 `worker_command()`。`worker_command()` 指向 `harness/tools/ctf_worker_main.py`，传入 `--work-dir`、`--challenge`、`--worker-id`、`--intent-id` 和 `--task-json`。控制台把 `CTF_ROUTER_BUDGET_SCALE` 原样传入，未设置时默认 6；存在 `LLM_API_KEY` 或 `OPENAI_API_KEY` 且 `CTF_ROUTER_COMMANDER` 不为 `0` 时自动附加 `--commander`，间隔取 `CTF_ROUTER_COMMANDER_INTERVAL` 或 60 秒。watchdog 默认每 5 秒检查一次，状态超过 180 秒未更新即重启 Router，启动宽限 45 秒，对尚未发布心跳的子进程保留更长的启动等待，重启退避指数增长并封顶 300 秒。

## 调度、预算与超时

调度器按 `points / expected_seconds` 计算优先级。`expected_seconds` 的难度先验为 easy 300、medium 600、hard 900、多 flag 1200。ctfy 不返回分值时按 easy 100、medium 250、hard 500 映射，同时保留时间先验用于预算。

候选排序有两种模式。默认 `automatic_opening=True`，仅当活跃租约数小于 `lease_limit` 时启用开局分组，顺序是单 flag 的 easy/medium、其他单 flag、多 flag。组内以及非开局模式下都依次按优先分数降序、未开始题优先、难度、题号排序。`--priority-fill` 关闭开局分组，直接按优先分数排序。未完成的多 flag 活跃租约数受 `--max-multiflag-leases` 限制；达到上限时常规补位不再选择多 flag 题，侦察枚举仍可看到完整队列。

分配租约时，已有租约的 Worker 继续使用；租约数已满或该多 flag 租约数已满时返回 `None`。新租约 TTL 为 `max(900, 预算 + 300)` 秒，首次分配同时建立题目预算，并发 `challenge_assigned` 事件。解出或关闭一题后释放租约并立即补位，不等其他 Worker 结束。

单题预算由 `max(1, round(难度先验 * budget_scale))` 得出。进展率为正且尚未延长过时允许一次延长，新上限为 `round(当前上限 * 1.5)`，并发 `budget_extended`。全局时长、工具调用和输入 token 上限各保留 10% 作为收尾预留；扣除已用量和预留后的全局剩余量都大于 0 时，`global_allows()` 才允许启动新工作。

解题 Worker 的 `WorkerTask.budget_seconds` 为 0，`SubtaskLimits` 不设墙钟上限；它们在同一题上持续运行到解出、上下文耗尽或其他信号触发切换。侦察和本地模式使用正预算，侦察预算为 `min(300, scheduler.budget_for(...))`。`--worker-timeout` 独立设置 `WorkerTask.timeout_seconds`，`CommandWorker.start()` 优先使用该正值；未设置时，若任务预算为正则为 `max(60, budget_seconds * 1.5)`，否则不限时。

`median_solve_seconds(code)` 只用于解题后的性能评分，不压低任务预算。每题在进程内查询一次；平台返回正数时记录 `target_seconds = max(30, int(median * 0.8))` 并写 `median_target` 事件，题板预算不变。目标存在且尚未记录结果时，若平台元数据给出正数解决用时，则按 `solve_time_s`、`my_solve_time_s`、`my_team_solve_time_s`、`solve_time_seconds` 的顺序取值，记录一次 `median_result`；`beat = solve_time <= target`，并累加 `beat_median` 或 `missed_median`。没有正数用时则跳过。

## 单个 tick 的顺序

`RouterSupervisor.tick()` 按以下顺序执行。每个主要阶段后检查终止条件，`_finish_halted_tick()` 命中时立即写 `tick_done` 状态并返回，后续阶段不再执行。

1. 续期 Router 进程租约，递增 tick 计数，并把本 tick 的隧道安装预算设为 1。
2. 若已 halted 且终止路径已完成，直接返回。
3. `sync_challenges()` 同步平台题目列表、实例状态和平台已解状态。
4. `_resume_after_finish()` 检查是否从 `task_finished` 恢复。
5. 若仍为 `_task_finished`，停止全部 Worker。
6. 终止检查。
7. `_drain_provisioning()` 收取后台实例启动结果。
8. 终止检查。
9. `_recover()` 接管题板中仍活跃的租约和临时提交实例。
10. 终止检查。
11. `reap()` 回收失权或过期的 Worker。
12. 终止检查。
13. `poll_workers()` 收取报告、候选和进展。
14. 终止检查。
15. `verify()` 验证候选并把接受结果写入题板。
16. 终止检查。
17. `decide()` 计算停滞信号，执行规则裁决、可选 Commander 建议、上下文压缩、换人、park、延长和关闭。
18. 终止检查。
19. `_reviewer_pass()` 按间隔运行 Reviewer。
20. 终止检查。
21. `close_finished()` 关闭已完成或已 park 题的容器。
22. 终止检查。
23. `_finalize_dead_handles()` 处理已死 Worker。
24. 终止检查。
25. `fill_slots()` 按调度器补位并启动解题 Worker。
26. 终止检查。
27. 全局预算允许时调用 `_fill_scouts()` 启动侦察。
28. 终止检查。
29. 满足任一条件时调用 `_reaudit_if_idle()`：`_task_finished`、题板全部终态、没有可处理题，或活跃租约数小于 `active_slots`。
30. 终止检查。
31. `_flush_worker_work()` 把本 tick 收集的 Worker 工作写入工作记录并生成状态快照。
32. 写 `tick_done` 状态。

## 侦察 Worker

`_scout_targets()` 的顺序是调度器返回的未租用 open 候选（含多 flag 和所有难度）、parked 题、已租用且 `flag_count > 1` 的剩余 flag 题。终态题、已满足 `correct_flags >= flag_count` 的题、已有解题 Worker 的非租用题和未租用单 flag 题会被跳过。容量暂停或平台不可用时，目标按本地可解题、已租用多 flag、存在待提交或 handoff 的题、其他题的顺序调整。

侦察不申请租约，不接收邮箱（`mailbox=None`），工作目录为 `work_root/scouts/<safe_challenge>/<worker_id>`，intent id 为 `scout:<worker_id>:<挑战码>`。同题同 Worker 的同一角度有 60 秒冷却。每个目标先执行一次未覆盖角度；非 parked 的单 flag 题可额外执行最多 `1 + min(2, 新事实与 flag 增长数)` 次未租用尝试；未完成的多 flag 题每阶段最多允许 `min(剩余 flag, 3)` 个进行中或尝试中的侦察。侦察使用 `SCOUT_ANGLES` 中的五个角度，预算 `min(300, scheduler.budget_for(...))`，启动时累加 `scouts_started`。

解题 Worker 接管同一题时，`fill_slots()` 会停止该题的侦察 Worker（原因 `solver_took_over`，`release_lease=False`）；补位需要活跃槽或换人时也会优先收回侦察 Worker。侦察不启动容器，候选仍经 Router 的统一提交流程处理。

## 停滞、上下文与审核

`stagnation.evaluate()` 的输入信号包括距上次进展的秒数、连续无进展调用数、重复签名次数、重复 intent、上下文占比、得分增量、是否已换人、命令停滞、是否已解、待验证候选数、进展率、已延长次数和题目预算阈值。阈值来自题板 `budgets.max_seconds`，缺失时使用难度先验。进展率是进度单位数除以 `max(1, now - progress_base)`；上下文占比是 `context_tokens / max_input_tokens`，默认输入 token 预算 200,000。

规则按以下顺序判断：

1. 已解 → `close`，原因 `platform_confirmed_solved`。
2. 存在待验证候选 → `verify`，原因 `pending_flag_verification`。
3. 重复 intent → 未换过则 `handoff`，已换过则 `park`。
4. 当前 Worker generation 的最新 `command_state` 为 `handoff` → `handoff`；已换过则 `park`。
5. 连续无进展调用数达到 `no_progress_call_limit` 且该值大于 0 → `handoff`；已换过则 `park`。当前默认值为 0，因此调用数本身不触发换人；Worker 报告 `stuck` 只追加到原因后缀。
6. `seconds_since_progress >= threshold * 0.8`、存在正进展且尚未延长 → `extend`，目标预算为 `round(threshold * 1.5)`。
7. 上下文占比不低于 0.8 → 若 `compression_failed` 成立则 `handoff`，否则 `continue` 并触发压缩。
8. 否则 `continue`，原因 `within_budget`。

Supervisor 在 `decide()` 中把 `compression_failed` 定义为上下文占比不低于 0.95，而非压缩器实际报错。规则动作 `context_pressure_compress` 会调用确定性的 `RouterContextCompressor.compress_challenge()`，累加 `context_compressed` 并发事件；压缩器按事实、已排除路线、命令、开放问题和 flag 分桶去重到有界预算，不调用模型，不改写 Worker 内部对话。`handoff` 且原因包含 `stagnat` 时累加 `stagnated`；本地模式的 Worker 遇到 handoff 时跳过并写 `handoff_skipped`。每次 `decide()` 中若 `duplicate_intent` 为真就累加该指标，不只按事件计数。

Commander 由 `--commander` 开启，配置读取 `CTF_COMMANDER_*` 并回退到 `LLM_PRIMARY`、`LLM_FALLBACK`、`LLM`、`OPENAI` 的 `BASE_URL`、`MODEL`、`API_KEY`。间隔到达时先写 `commander_requested`，请求中的简报包含题板、队列、信号、预算、最近报告、最近 10 条 Worker 消息和最近 3 条操作员指令；响应写 `router_commander`，合并写 `router_commander_merge`。模型只可建议 `continue`、`extend`、`handoff`、`park`；`close`、`verify`、`assign`、`escalate` 属于规则动作，`command_stalled` 的题也保持规则所有，未知题号、未知动作或不允许的延长会被拒绝。

Reviewer 由 `--reviewer` 开启，配置读取 `CTF_REVIEWER_*` 并回退同一组 LLM 变量。Reviewer 定期读取有限题板和事实摘要，建议 `reverify_fact`、`reprioritize`、`handoff_suggest`、`park_suggest`、`noop`。只有 `reverify_fact` 能执行：它调用题板 `mark_fact_reverify(target, reason=..., actor="reviewer")`；其余动作只作为建议保存最近 8 条。每次调用和合并分别写 `reviewer_requested`、`router_reviewer`、`router_reviewer_merge` 或失败事件，并更新对应指标。

## 换人

换人先构建 `HandoffDossier`，字段包括 `challenge_code`、`difficulty`、`points`、`container_addr`、`confirmed_facts`、`ruled_out`、`commands_tried`、`open_questions`、`current_hypothesis`、`remaining_budget`、`avoid_repeating`、`context_summary`、`context_dropped`。dossier 来自题板事实、Worker 报告和 `RouterContextCompressor`；`avoid_repeating` 只收集当前 epoch 的签名和非 active 的 technique。构建成功写 `handoff_built`。

Router 先选旧 Worker 之外的空闲 Worker，按现有 intent 数生成新序号，`hypothesis` 和 `signature` 由 dossier 派生，`technique` 为 `alternate-<n>`，并通过 `validate_new_intent()` 校验。校验通过后才停止旧 Worker、把所有 active intent 标为 `INTENT_SUPERSEDED`、释放旧租约、创建新 intent、获取新租约并发 `challenge_reassigned`，随后以 `fresh=True, resume=False` 启动新 Worker。成功写 `handoff` 事件并累加指标。

新 Worker 复用 `work_root/<challenge_code>/` 目录，不创建新目录。`fresh` 启动时，旧 `runtime_state`、`blackboard`、`runtime.sqlite3` 及其旁路文件会归档到 `history/<intent_id>/`，旧的 `flags.json` 和 `result.json` 被删除；`task.json`、`challenge.json`、`dossier.json` 写入该目录。新 Worker 获得新对话，不继承旧 Worker 的聊天记录。

## 提交与完成判定

`SubmissionCoordinator` 的统一结果包含 11 种状态：`accepted`、`duplicate`、`wrong`、`invalid`、`retryable`、`unknown`、`auth_error`、`task_finished`、`protocol_error`、`configuration_error`、`unattributed`。`duplicate` 与 `accepted` 在 `SubmissionStatus.accepted` 中同为成功，但只有 `accepted` 且不是 duplicate 时累加 `metrics["submits"]`，所以该指标不是平台接受总数。

`FlagVerifier` 先检查候选形状、题目标识、问题标识、证据和重复值，再把候选交给协调器。单 flag 题（`flag_count <= 1`）以整道题为提交互斥域，规范 `question_id` 为 `flag`；多 flag 题按问题标识隔离。每次 submit claim 后先刷新并记录问题基线：基线为 `present` 时不发送并记为 `unattributed`；缺字段记为 `unknown`；只有明确 `absent` 才用于精确核对。多 flag 题的总正确数变化不能归因到单个问题。权威问题仍缺席时，至少等待 10 秒且完成至少 2 次核对后才允许重试退避；claim 过期会把旧 attempt 关闭为 `unknown` 并重新 claim。

重试采用 `MAX_ATTEMPTS=4`、退避基数 5 秒、单次最大退避 300 秒和最大 `Retry-After` 3600 秒。指数按 `clamp(attempt_count - 1, 0, 16)` 计算，`retry_after` 取较大值后封顶。`backoff` 映射为 `retryable`；题目内另一个问题仍处于 `unknown` 时映射为 `challenge_uncertain` 并阻止重发。终态题和 `task_finished` 后不再提交或核对。

外部提交命令以 JSON argv 配置，`shell=False` 运行，并拒绝凭据参数、URL userinfo 和无效 URI。协议通过 stdin 发送 `version`、`action`、`challenge_code`、`question_id`、`flag` 和问题基线；`baseline` 输出必须含整数 `protocol_version: 1`、`question_state`（`present`/`absent`/`unknown`）和非负整数 `correct_flags`，否则统一按 `unknown` 处理。总时限默认 30 秒，超时后 kill 并 wait；stdout 最多保留 64 KiB，stderr 丢弃。

题板与事件写入共用递归脱敏，覆盖标准、URL-safe、无 padding 的 Base64、Basic 凭据、Base64 URL userinfo、嵌套结构中的查询 token、环境变量赋值、API key 和私钥块，同时保留布尔、整数、普通结构和安全回执标量。ctfy 缺实例时只在获得真实 submit claim 后申请临时实例租约；临时租约持久化 owner、PID 和进程标识，只有能证明旧 owner 已退出才回收。关闭实例仅在错误同时表明 `ERROR_INVALID_STATE` 且实例未运行时视为已关闭，其余错误保留租约和待重试状态。`shutdown(close_containers=True)` 重试这些临时租约和待关闭项；`close_containers=False` 不重试。

接受或 duplicate 结果通过稳定 fact id 幂等写入 `flag_correct`，更新计数和 `flag_attempts`。平台列表把题目标为已解时，Router 也记录 `solved` 并关闭实例。平台列表中的 `task_finished` 会停止 Worker；CLI 固定 `keep_alive=True`，Router 保留进程和题板继续同步，列表重新出现未完成且未 park 的题时发 `task_resumed` 并恢复调度，触发终止的同一轮同步不用于恢复。`--keep-containers` 关闭时退出流程关闭活跃容器。

## 邮箱、指令与消息

非内存题板使用与 DB 同目录的独立 SQLite 文件 `mailbox.sqlite3`，不是题板文件的附属后缀名。Router 以挑战码作为邮箱名，把模型接受的 `continue` 和 `extend` 建议投递到对应 Worker；规则裁决不投递。侦察 Worker 不挂邮箱，避免与解题 Worker 争抢同一题消息。

Worker 在每个工作单元边界最多消费 4 条指令，并把 Router 指令显示为 `[ROUTER DIRECTIVE]`，把对端消息显示为 `AGENT QUESTION` 或 `AGENT MESSAGE`。Worker 最多每 45 秒向 `router` 投递一条 `worker_update`。每个 Worker 运行共享独立的 `MessageBudget`，最多成功调用 40 次 `send_message`，预算随运行状态重置。`send_message` 接收 `to`、`text` 和 `kind`；文本空白折叠后最多 800 字符，`kind` 只能是 `note`、`question`、`answer`，不能发送到自身邮箱，`commander` 和 `main` 按 `router` 的别名处理。它只投递文本和受限的附加字段，不执行平台操作。Router 每 tick 最多从 `router` 邮箱取 25 条消息，普通 Worker 消息保留最近 40 条并写 `router_worker_message` 事件。

来自操作员的 directive 会保存到有界的操作员指令列表，触发 Commander 评估、累加 `operator_directives` 并写 `router_operator_directive` 事件。Worker 的 `command_state` 会校验动作、题号、Worker 身份、generation、序号和新鲜度后保存在历史中；当前 generation 的 `handoff` 指令会成为停滞信号，其他状态用于轨迹和审核。

`--seed-session` 导入已结束单智能体会话中的结构化文件：`task.json`、`result.json`、`blackboard.json` 和 `runtime_state.json`。平台已确认答案写成 `flag_correct`，其余答案写成 `flag_candidate`，findings 写成 `confirmed`，failed paths 写成 `ruled_out`，hints 写成 `flag_candidate` 或 `open_question`，最近 12 条运行时观察写成 `confirmed`。fact id 由源会话和条目位置稳定生成，重复导入不增加重复行；原始对话不复制给 Worker，导入完成写 `legacy_session_imported`。

## 终止、恢复与空闲复盘

Router 在构造时申请 30 秒 TTL 的进程租约并在每个 tick 续期。进程收到 SIGINT/SIGTERM 后调用 `stop()`，`shutdown()` 停止 Worker、按选项关闭容器、拆除隧道并写 `router_shutdown`。平台 `task_finished` 在 `keep_alive=True` 时只停止 Worker 而保留 Router，在非 keep-alive 路径下同时释放租约并进入 halted。

重启后的 `_recover()` 读取题板中的 active 租约。非提交租约如果容器已就绪，则以 `fresh=False, resume=True` 重新拉起 Worker，不重复调用平台的 `start`；已有成功关闭记录或容器已终止的题不会再次关闭。容器尚未就绪且旧后台启动已丢失时，会重新发起启动并保留租约。终态、parked 或找不到 intent 的租约会释放。提交实例租约只由 owner 身份可证明已退出时由新进程回收并关闭。恢复只依赖题板、工作目录和配置的 Worker 命令，不接管旧进程本身。

`_reaudit_if_idle()` 在满足前述空闲条件时按 `REAUDIT_TICK_INTERVAL=10` 的 tick 间隔运行。每次运行累加 `reaudits` 并发 `board_reaudit`，事件包含题数、已解数、事实数、恢复数和未终态数。它最多把 3 个未解完且未终态的 parked 题恢复为 open：`start_failed:` 原因的冷却时间是 180 秒，其余是 90 秒。恢复时清空该题的 Worker 失败、重启阻断、启动失败、启动重试时间和本地标记，写 `challenge_resumed` 并累加 `resumed`。因此全部完成后 Router 不退出；平台重新给出未完成题或 park 题到期时会重新进入调度。

## 指标

`RouterSupervisor.metrics` 当前有 35 个键，随运行结果和状态快照输出：

| 指标 | 当前更新条件 |
|---|---|
| `started` | `fill_slots()` 新启动解题 Worker 的次数，不含恢复和换人；本地解题启动也累加同一字段 |
| `closed` | 成功关闭容器次数 |
| `solved` | 平台列表同步或接受结果确认题目的次数 |
| `handoff` | 成功换人次数 |
| `stagnated` | 因原因含 `stagnat` 的 handoff 触发次数 |
| `duplicate_intent` | 每次 `decide()` 中该信号为真的次数 |
| `calls` / `input_tokens` | Worker 报告累计工具调用数和输入 token 数 |
| `cache_read_tokens` | 初始化字段，当前实现不累加 |
| `recovered` | 重启后恢复的租约数 |
| `extends` | 成功延长预算次数 |
| `submits` | 本地验证器返回非 duplicate `accepted` 的次数 |
| `context_compressed` | 上下文压缩次数 |
| `beat_median` / `missed_median` | 已记录 median 结果中达标和未达标次数 |
| `restart_limits` | 触发 Worker 重启上限或拒绝值耗尽次数 |
| `capacity_probes` | 从平台容量错误获知上限并下调槽位的次数 |
| `orphans_reaped` | 回收无归属运行容器的次数 |
| `scouts_started` / `scout_facts` | 侦察启动数与侦察带来的新增事实数 |
| `reaudits` | 空闲复盘运行次数 |
| `start_failures` | Worker 启动失败处理次数 |
| `resumed` | 空闲复盘恢复的 park 题数 |
| `preempted_for_submission` / `submission_starts` | 初始化字段，当前实现不累加 |
| `commander_calls` / `commander_failures` / `commander_decisions` | Commander 请求成功、失败及接受决策数 |
| `directives` | 成功投递的 Router 指令数 |
| `reviewer_calls` / `reviewer_failures` | Reviewer 成功与失败调用数 |
| `reviewer_reverified` / `reviewer_suggestions` / `reviewer_rejected` | 事实复核变更数、建议数和拒绝数 |
| `operator_directives` | 接收的操作员指令数 |

Worker 健康状态还由 supervisor 的 `reap()` 和句柄回收维护。同一题累计失败达到 `MAX_WORKER_RESTARTS=3` 时会设置重启阻断、累加 `restart_limits`、发 `worker_restart_limit` 并在下一次补位后 park；被平台拒绝的 flag 值走独立拒绝计数，达到 3 次后停止 Worker 并写 `flag_attempts_exhausted`。接受结果和部分可恢复验证结果会重置失败计数；`unconfirmed`、`retryable`、`unknown` 不增加重启失败次数。Worker 启动失败使用独立的 `_start_failures` 和重试时间，可重试错误最多尝试 6 次，其他启动错误最多 3 次后 park 为 `start_failed:<category>`；认证错误在同步成功时按 `start_forbidden` park；容量或限流错误触发全队退避，暂停错误按 60 秒间隔重试而不 park。

## 当前边界

- 侦察覆盖所有难度的未租用题、parked 题和已租用多 flag 题的剩余 flag，不申请远程租约，不直接提交。侦察和本地解题不启动容器；候选统一进入 Router 提交路径。
- 解题 Worker 没有墙钟预算上限；`--worker-timeout` 是唯一独立硬超时。median 目标是解后性能比较，不影响预算或超时。`budget_scale` 只放大难度预算和停滞阈值。
- Router 重启会从题板恢复租约并按配置重新拉起 Worker，但不接管仍存活的旧 Worker 进程。`local_chat` 控制台的 watchdog 会监管 Router 进程，并在心跳过期时终止旧 Worker 进程树后再重启。
- `RouterContextCompressor` 只压缩 Router 侧题板、报告和 dossier 上下文，不直接改写 Worker 的对话历史；Worker 内部上下文由 `champion_agent` 的窗口逻辑处理。
- Commander 与 Reviewer 只提供有限动作建议。`close`、`verify`、`assign`、提交协调和事实复核的执行仍由 Router 规则与题板完成。
- 容量下调是反应式的，只有平台返回容量错误后才调整；平台不报告上限时只退避。
- 平台附件下载只在平台提供 `download_attachments` 时调用；下载失败写 `attachment_download_failed` 事件但不阻止 Worker 启动。legacy 模式通常没有该接口。
- 命令 guard 不是操作系统沙箱。它在 Windows 上依赖 Git Bash、`CTFY_BASH` 可覆盖，按 UTF-8、系统代码页、GB18030 解码，并对 `.bat`/`.cmd`/`.ps1`/`.vbs`/`.reg` 写 CRLF；`bash_batch` 最多并发 8 条，`read_files` 一次最多 20 个，循环枚举超过 5000 次被拦截，服务停止或重启需 `CTFY_WORKER_ALLOW_SERVICE_CONTROL=1`。生产运行仍应将工作目录放到隔离环境，不要把仓库根设为 work root。
- 题板 `workers` 表当前没有写入运行时状态，Worker 生命周期以 `events`、Worker 句柄和状态快照为准。

## 测试

当前路由器相关测试在 `harness/verification/tests/` 下按职责去重为 19 个：

```bash
python -m pytest -q \
  harness/verification/tests/test_ctf_router_champion_bridge.py \
  harness/verification/tests/test_ctf_router_commander.py \
  harness/verification/tests/test_ctf_router_context.py \
  harness/verification/tests/test_ctf_router_core.py \
  harness/verification/tests/test_ctf_router_ctfy.py \
  harness/verification/tests/test_ctf_router_ctfy_cli.py \
  harness/verification/tests/test_ctf_router_directive.py \
  harness/verification/tests/test_ctf_router_entrypoint.py \
  harness/verification/tests/test_ctf_router_epoch.py \
  harness/verification/tests/test_ctf_router_import.py \
  harness/verification/tests/test_ctf_router_integration.py \
  harness/verification/tests/test_ctf_router_reviewer.py \
  harness/verification/tests/test_ctf_router_runtime.py \
  harness/verification/tests/test_ctf_router_slots.py \
  harness/verification/tests/test_ctf_router_strategy.py \
  harness/verification/tests/test_ctf_router_submission.py \
  harness/verification/tests/test_ctf_router_watchdog.py \
  harness/verification/tests/test_ctf_worker_main.py \
  harness/verification/tests/test_worker_command_boundary.py
```

测试覆盖题板、调度、停滞、上下文压缩、换人 dossier、容量与槽位、平台与 ctfy 客户端、统一提交、外部命令协议、恢复、commander、reviewer、指令邮箱、会话导入、watchdog、Worker 入口和 Worker 命令边界。测试使用假平台、假 Worker 或注入请求，不访问网络，也不读取真实凭据。
