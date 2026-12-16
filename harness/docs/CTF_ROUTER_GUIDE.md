# Oi-CTF-Harness CTF Router 使用指南

本指南说明 Oi-CTF-Harness 中 `harness/src/adapters/ctf/ctf_router/` 的运行方式和当前边界。实现细节与完整验收契约见 `docs/CTF_ROUTER_IMPLEMENTATION.md`。

现代本机只读 Worker 池观察入口见 [Web 控制台说明](../tools/web_chat/README.md)。该面板只呈现 Router 状态快照，与本指南描述的既有 Router 工具分开；旧单会话状态视图无法呈现可配置的 Worker 池。

## 架构

```
benchmark platform
      |  list / start / close
RouterSupervisor（唯一控制面）
      |  Scheduler  Stagnation  Handoff  candidate evidence
      |  RouterBoard（SQLite：challenges/intents/facts/leases/budgets/events）
      |
      +-- worker-1 ... worker-N  本地 Worker 池（1–64）
      |     +-- 活跃租约 Worker  --> work/<challenge_code>/
      |     +-- 本地解题/侦察 Worker
      +-- 原生提交适配器或 --submission-command
```

CLI 默认按可用硬件自动确定本地 Worker 数量，范围为 1–64；`active_slots` 独立限制远程活跃容器租约，范围为 1–3。两者互不推导。

- Router 负责题目/容器的 `list`、`start`、`close`、Worker 编排和唯一的提交协调。
- 原生适配器或 `--submission-command` 将平台回执转换为统一提交结果；Worker 只用 `record_answer` 上报候选与证据，托管模式下 `submit_flag` 无副作用拒绝。
- Worker 不接收平台凭据、平台地址或平台文档；平台提交由 Router 侧完成。
- 题板和事件日志是唯一事实源，聊天记录和 stdout 都不是控制通道。
- 每个 tick 的顺序固定：同步题目 → 恢复租约 → 回收失权 Worker → 收取报告 → 检查候选证据 → 停滞裁决 → 关闭容器 → 补位。

## Worker 数量与可配置活跃槽

- 本地 Worker 池范围为 1–64；CLI 默认 `--workers 0`，表示按硬件容量自动定容。可用 `--workers 1` 到 `--workers 64` 显式覆盖。
- `active_slots` 默认 3、范围为 1–3，只限制远程平台同时运行的容器数，与本地 Worker 总数解耦。未占用远程租约的 Worker 可执行本地解题、侦察或验证。
- 侦察覆盖 `easy`/`medium` 且 `flag_count=1` 的排队题，不申请租约、不直接提交；多 flag 题留给持有租约的解题 Worker。
- 活跃槽需要补位时，Router 先收回侦察 Worker；换人接管（handoff）也可以收回侦察 Worker，活跃租约优先。
- 同一题最多一个活跃租约；同一题同一签名最多一个活跃 intent。解题 Worker 接管某题时会停止该题的侦察 Worker，避免两个进程写同一题。
- 解出或关闭一题后立即释放租约并补位，不等其他 Worker 结束。

## 启动

```bash
# 查看本地题板，不访问网络
PYTHONPATH=harness/src python -m adapters.ctf.ctf_router --dry-run

# 真实运行
export BENCHMARK_BASE_URL="https://bench.example"
export BENCHMARK_TOKEN="..."
export CTF_WORKER="$(pwd)/harness/tools/ctf_worker_main.py"
PYTHONPATH=harness/src python -m adapters.ctf.ctf_router \
  --command "python $CTF_WORKER --work-dir {work_dir} --challenge {challenge_code} --worker-id {worker_id} --intent-id {intent_id} --task-json {task_json}" \
  --submission-command '["python", "/abs/path/legacy_submission_adapter.py"]' \
  --workers 0 --active-slots 3 --tick 2 \
  --db ctf_router.sqlite3 --work-root work

# 限时运行
PYTHONPATH=harness/src python -m adapters.ctf.ctf_router --duration 3600 --command '...'

# ctfy.io：只拉取一次远端题目列表，不启动实例、不提交
export CTFY_TOKEN="..."
export CTFY_COMPETITION_ID="..."
PYTHONPATH=harness/src python -m adapters.ctf.ctf_router \
  --api-style ctfy --competition-id "$CTFY_COMPETITION_ID" \
  --token-env CTFY_TOKEN --list-remote

# ctfy.io：真实运行
PYTHONPATH=harness/src python -m adapters.ctf.ctf_router \
  --api-style ctfy --competition-id "$CTFY_COMPETITION_ID" \
  --command "python /abs/path/harness/tools/ctf_worker_main.py --work-dir {work_dir} --challenge {challenge_code} --worker-id {worker_id} --intent-id {intent_id} --task-json {task_json}" \
  --workers 0 --active-slots 3
```

ctfy 原生适配器提供统一提交结果。legacy 或其他平台如需自定义提交，请通过 `--submission-command` 配置 Router 侧适配器；它通过 stdin 接收统一协议，平台 token/base 可按配置传入该命令。若该适配器需要文档路径，可用 `CTF_PLATFORM_DOC` 提供给 Router 侧提交命令；Router 管理的 Worker 不会收到该路径。

- `--platform-base` 默认取 `BENCHMARK_BASE_URL` 或 `CTFY_PLATFORM_URL`。
- `--api-style {auto,legacy,ctfy}` 默认 `auto`。auto 在平台主机为 `ctfy.io` 或其子域，或提供 `--competition-id` 时选择 `ctfy`；否则选择 `legacy`。显式 `legacy`/`ctfy` 优先于 auto 规则。
- ctfy 模式必须提供 `--competition-id` 或环境变量 `CTFY_COMPETITION_ID`，否则退出码为 2。
- token 默认来源按模式选择：ctfy 用 `CTFY_TOKEN`，legacy 用 `BENCHMARK_TOKEN`；`--token-env` 显式指定时优先。
- `--list-remote` 只调用一次 `list_challenges`，打印每题的 id、difficulty、flag_count、solved、container_status 后退出。缺少平台地址或 token 时退出码为 2，不退化成 dry-run，也不启动实例或提交。
- `--only` 接受逗号分隔的题号，只调度这些题；空值表示全部。`--list-remote --only A,B` 也只列这两题。单题冒烟示例：`--only CTFARENA-115 --workers 3 --active-slots 1`。
- `--keep-containers` 默认关闭；Router 退出或 `--duration` 到期时会关闭仍活跃的实例。调试时显式加这个参数才会保留容器。
- 同一题连续 3 次 Worker 以 `error`/`no_progress`/`stuck` 退出时，Router 会发 `worker_restart_limit` 并 park 该题，不会无限重启。
- 平台返回容量错误时，Router 从消息中解析真实并发上限，自动把 `active_slots` 下调到该值并记录 `capacity_probed`；后续 tick 不再按错误配置撞 `409`。
- `sync_challenges` 会关闭没有 active lease 或 Worker handle 的运行中容器，并记录 `orphan_reaped`；这类容器通常来自崩溃的旧进程或过期租约。
- Worker 在 `record_answer` 或工具输出中拿到候选后立即写 `flags.json` 和 `worker_evidence.jsonl`。`record_answer` 只作本地记录；Router 通过原生适配器或 `--submission-command` 统一提交并核对结果，再同步题目状态、停止 Worker 和关闭容器。
- `CHAMPION_CONTEXT_WINDOW_TOKENS=auto` 时，Router 和 Worker 查询上游 OpenAI 兼容 `/models` 的 `limit.context`，按实际模型上下文设置压缩阈值；仅在目录不可用时回退。显式数字仍作为测试和特殊供应商的覆盖值。
- Worker 模式默认拦截根目录递归删除、格式化、关机、kill init、fork bomb，以及超过 5000 次的循环枚举；服务停止/重启默认拦截，显式设置 `CTFY_WORKER_ALLOW_SERVICE_CONTROL=1` 才放行。
- `--command` 里的脚本路径必须是绝对路径：`CommandWorker` 会把子进程 cwd 设为 `work_dir`，相对脚本路径会找不到。占位符本身可以是相对路径，入口会按 cwd 回退。
- 缺少平台地址或 token 时自动退化为 dry-run。显式 `--dry-run` 永不发网络请求，且忽略 `--list-remote`。
- 真实模式必须提供 `--command` 或环境变量 `CTF_ROUTER_WORKER_COMMAND`，否则退出码为 2。
- `--worker-timeout` 设置每个 Worker 的硬墙钟（秒），例如 `--worker-timeout 1800`。它写入 `task.json` 的 `timeout_seconds`，优先于 median target 和难度预算；不设置时沿用 `budget_seconds`。
- 其他参数：`--db`、`--work-root`、`--tick`、`--workers`、`--active-slots`、`--token-env`。
- `--workers` 范围为 1–64；`--workers 0` 按可用硬件容量自动定容。`--active-slots` 默认 3、范围为 1–3，与 Worker 数量独立。
- dry-run 输出题板状态、各状态题数、下一批候选、槽位、tick 配置和解析后的 API 模式，便于核对调度顺序。
- legacy 模式由 Router 使用题目列表和容器生命周期接口；提交必须由原生适配器或 `--submission-command` 返回统一结果。

## ctfy.io 模式

- ctfy 模式通过比赛 id 读取题目，并由 Router 使用实例接口启动和关闭容器；Router 的原生提交适配器负责提交并返回统一结果，Worker 不接触平台文档或凭据。
- 平台 5xx/429 自动重试 5 次，退避 2、4、8、16、30 秒；404、duplicate、task_finished 和鉴权失败不重试。
- 新 API 不返回分值，调度器按难度映射分数：easy 100、medium 250、hard 500。难度先验、预算和停滞阈值仍按 easy 300 秒、medium 600 秒、hard 900 秒、多 flag 1200 秒。
- 第一次分配题目、启动 Worker 前，Router 调用 `median_solve_seconds(code)`。有历史数据时记录 `target_seconds = max(30, int(median * 0.8))`；没有数据时不设置目标。
- 目标存在时，`WorkerTask.budget_seconds = min(默认预算, target_seconds)`，且 target 不低于 30 秒。题板 `budgets` 表仍记录调度器预算，只有下发给 Worker 的任务预算被压低。
- Router 只消费统一提交结果，不解析平台私有回执字段。平台接收状态由原生适配器或外部提交命令映射；题目整体完成状态仍由 Router 从平台题目列表同步。
- `fill_slots` 启动 Worker 前，如果平台提供 `download_attachments`，Router 把附件下载到 `work/<challenge_code>/attachments`。成功发 `attachments_downloaded` 事件并带文件数；失败只发 `attachment_download_failed`，不阻止 Worker 启动。

## 本地 Web 控制台与单智能体继承

`harness/tools/local_chat.py` 默认 `--router auto`。在 `--domain ctf` 下，如果存在 `BENCHMARK_BASE_URL`/`BENCHMARK_TOKEN`，或者 `CTFY_PLATFORM_URL`/`CTFY_TOKEN` 与 `CTFY_COMPETITION_ID`，它会自动启动 Router；本地 Worker 数按自动容量确定，远程活跃槽独立为 1–3；否则保持单智能体会话，并在终端说明未配置的原因。`--router on` 要求平台配置存在，`--router off` 只启动单智能体。

网页控制台退出时默认停止 watchdog、Router 和仍在运行的 Worker；可用 `--keep-router` 保留 Router。文本终端默认让 Router 继续运行，可用 `--stop-router` 停止。平台返回 `task_finished` 时，Router 会停止付费 Worker、保留进程和题板，并继续同步题目列表；列表重新出现未完成题时自动发 `task_resumed` 并恢复调度。题板全部完成后，Router 每 30 个 tick 发一次 `board_reaudit`，不会自行退出。

Web 页面新增只读 `Router` 标签页，每 2 秒读取 `ctf_router.sqlite3` 和 `router_status.json`，显示 Router PID、tick、活跃槽、动态 worker、侦察 worker、题板状态和最近事件。默认路径是 `_temp/live/ctf_router.sqlite3` 和 `_temp/live/router_status.json`，可用 `CTF_ROUTER_DB`、`CTF_ROUTER_STATUS` 覆盖。Router 进程由 `--status` 写出快照，默认是 DB 同目录的 `router_status.json`。

`--seed-session <dir>` 可以把已结束的单智能体会话导入 Router 题板。导入只读取 `task.json`、`result.json`、`blackboard.json`、`runtime_state.json`：平台确认过的答案写成 `flag_correct`，其余答案只写成 `flag_candidate`，findings/failed_paths/hints 写成有界事实；原始对话不复制给 worker。该参数可重复。

## Worker command 占位符

`CommandWorker` 逐字替换以下占位符，不使用 `str.format`，因此命令里可以安全嵌入带花括号的脚本：

| 占位符 | 含义 |
|---|---|
| `{work_dir}` | 该题工作目录 |
| `{challenge_code}` | 平台题目 code |
| `{worker_id}` | 槽位 id，如 `worker-1` |
| `{intent_id}` | 当前 intent id |
| `{task_json}` | `<work_dir>/task.json` 路径 |

- 进程工作目录设为 `work_dir`，stdout/stderr 追加到 `worker.log`。
- Worker 默认过滤平台环境变量。Router 管理的子进程最终只含一个 `CTF_ROUTER_*` 键 `CTF_ROUTER_MANAGED_SUBMISSION=1`，以及两个 `CTF_PLATFORM_*` 键 `CTF_PLATFORM_TOKEN_ENV`、`CTF_PLATFORM_BASE_ENV`；后两者的值只是变量名，用于防御性清除。实际 token、base URL 和平台文档均不传入 Worker。
- Worker 读取 `task.json`（含 hypothesis、technique、dossier、challenge 元数据、是否 resume），把 flag 候选写入 `flags.json`，把结构化结果写入 `result.json`。
- `result.json` 可包含 `status`、`facts`、`flags`、`commands`、`context_tokens`、`elapsed_seconds`、`output_summary`、`next_hypothesis`、`artifacts`。最终报告会重复 `flags.json` 中的候选，避免证据晚到而漏验。
- Router 只读结构化文件，不解析 stdout。Worker 自行退出不影响已验证的 flag。

## 工具运行时兼容性

- Windows 需要 Git Bash（`CTFY_BASH` 可覆盖路径）。`run_bash` 用 bash `-c` 执行，输出按 UTF-8、系统 ANSI 代码页、GB18030 依次解码。模型命令里的 CRLF 会先归一化为 LF。
- Windows 上 `python3`/`pip3` 不存在而 `python`/`pip` 存在时，会做一次保守重写；Linux 保持原样。`cd /ctfy/work` 会映射到当前 Worker 工作目录。
- `read_file`/`read_files` 先按 UTF-8（含 BOM）解码，再回退到系统代码页和 GB18030；GBK 中文附件不会直接变成乱码。
- `write_file` 对 `.bat`/`.cmd`/`.ps1`/`.vbs`/`.reg` 写 CRLF，其余文件写 LF，避免把 Windows 换行带进 Linux 脚本。
- `bash_batch` 并发执行最多 8 条独立命令，`read_files` 一次读取最多 20 个文件；两者都只把有界预览放进上下文，完整输出落到 `artifacts/`。
- bash 边界只拦截 `cd ..`、`../../` 和明显越界的绝对路径，不是操作系统沙箱。生产环境应把工作目录放到仓库外，或把 Worker 放进容器；不要在宿主机上把仓库根作为 work root。

## 题板字段

- `challenges`：code、difficulty、points、flag_count、correct_flags、status、container_status、container_addr、assigned_worker、lease_id、description。
- `intents`：intent_id、challenge_code、worker_id、hypothesis、technique、signature、status、时间戳、evidence_refs。
- `facts`：kind（`confirmed`、`ruled_out`、`open_question` 等）、statement、evidence_ref、source_worker、confidence。
- `leases`：lease_id、challenge_code、worker_id、acquired_at、expires_at、status（active/released/expired/completed）。
- `budgets`：max/used 的 seconds、tool_calls、input_tokens，以及 extensions。
- `events`：所有状态变化的追加审计日志，重启后仍可查询。

## 调度、预算与停滞

- 优先级为 `points / expected_seconds`；难度先验 easy 300 秒、medium 600 秒、hard 900 秒、多 flag 1200 秒。
- 开局和每次补位时，只要仍有可调度的 easy/medium，就排在 hard 之前。
- 单题预算按同一难度先验；进展率为正时允许一次 50% 延长。
- 全局预算可限制总时长、总工具调用、总输入 token，Router 保留 10% 给收尾和验证。
- 停滞信号：距上次进展的秒数、连续无进展调用数、重复签名、重复 intent、上下文占比、得分增量。
- 裁决顺序：平台题目列表显示完成 → close；发现候选时只做本地证据记录；重复签名 → handoff/park；无进展超过阈值 → handoff，已换过一次则 park；接近阈值且有正进展 → extend；上下文超过 80% → 用 `RouterContextCompressor` 生成有界题板/ dossier 上下文并发 `context_compressed` 事件；超过 95% → handoff；否则 continue。
- `RouterContextCompressor` 是确定性的，不调用模型：它按事实、已排除路线、开放问题、命令、flag 分桶，去重后压到字符/条数预算，并记录 `dropped` 计数。
- `stuck` 只是信号，最终动作由 Router 规则决定。

## 长会话与模型指挥官

- `--budget-scale N` 把难度预算与停滞阈值乘以 N。默认 1.0 保持旧行为；本地控制台默认 6（easy 30 分钟、medium 1 小时、hard 1.5 小时、多 flag 2 小时），可用 `CTF_ROUTER_BUDGET_SCALE` 覆盖。Worker 是同一工作区上的多轮会话，预算放大后不会再被 300 秒提前掐断。
- `--commander` 开启模型裁决层；`--commander-interval` 控制请求间隔（默认 60 秒）。模型读取有界简报（题板计数、队列、每个在租题目的停滞信号、预算、最近报告、Worker 状态），只输出 `continue` / `extend` / `handoff` / `park`。
- `close`、候选证据记录、`assign` 和提交协调由 Router 生命周期、规则引擎、调度器与提交适配器处理。Worker 只上报候选；Commander 不能直接关闭题目或调用工具。
- 每次建议写 `router_commander` 与 `router_commander_merge` 事件；`router_decision` 增加 `source`（`rules` / `model`）。模型超时、解析失败或越权时回退规则，并写 `router_commander_failed`。
- 控制台在存在 `LLM_API_KEY` 时默认开启指挥官；`CTF_ROUTER_COMMANDER=0` 关闭。模型配置复用 `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY`，也可用 `CTF_COMMANDER_*` 覆盖。

## Worker 消息通道

- Router 与 Worker 共用一个 SQLite 邮箱 `<board>.mailbox.sqlite3`。Router 以挑战码为邮箱名，把模型接受的 `continue` / `extend` 投递到对应 Worker；规则裁决不投递，scout 不挂邮箱，避免与 solver 争抢同一挑战的消息。
- Worker 在每轮工作单元开始时消费指令并注入持久会话；`extend` 只在预算真正延长后发送，内容为“继续推进”，`continue` 携带指挥官的下一步建议。
- Worker 每 45 秒最多向 `router` 邮箱投递一条进展（轮次、工具数、状态、回复摘要）。Router 在每次 `decide()` 消费，写 `router_worker_message` 事件，并把最近 10 条放进指挥官简报的 `worker_messages`。
- Worker 可调用 `send_message` 向 `router`（别名 `commander` / `main`）或另一个挑战码发送 `note` / `question` / `answer`。文本上限 800 字符，每次 run 最多 40 条；对端在下一轮看到 `AGENT MESSAGE` 或 `AGENT QUESTION`，并可用同一工具回复。
- 邮箱未配置或不可用时 `send_message` 返回错误文本，不产生副作用，也不中断解题。

## 轨迹与决策呈现

- 控制台轨迹流提供 Router、Commander、调度、Worker 四个来源。Commander 视图只保留指挥官相关事件，按“输入简报 → 模型思考 → 决策合并 → 投递”排序；调度视图按题目分组，展示“指派 → 启动任务 → 执行回报 → 换人”的执行链，并从 Worker 详情接口补充当前假设、技术、工具数和最近命令。
- Commander 卡片显示 Tick、模型、耗时、token 用量和建议决策；调度卡片中的 Worker 名称可点击，直接跳到该 Worker 的分轮执行流。
- 每次指挥官请求先写 `commander_requested`，包含模型、系统提示和完整简报；响应写 `router_commander`，包含 `thought`、`reasoning`、`content`、`decisions`、耗时和用量。合并与投递分别写 `router_commander_merge` 和 `router_directive`，失败写带耗时的 `router_commander_failed`。
- Worker 轨迹来自运行时 journal。`model_completed` 现在带回复文本和 reasoning，`tool_started` 带参数，`tool_completed` 带状态、耗时和输出预览；这些字段有长度上限，完整内容仍可在原始事件中查看。
- 语义表只显示一行摘要，点击行后下方详情按“判断 / 思考 / 回复 / 参数 / 输出 / 简报 / 决策 / 用量”分段展示，并保留原始 JSON。

## 换人

- 触发换人时，Router 先构建 dossier：已确认事实、已排除路线、试过的命令、未回答问题、当前假设、剩余预算、`avoid_repeating`，以及压缩器生成的有界 `context_summary` 和 `context_dropped` 计数。
- 旧 Worker 被停止，旧租约释放，旧 intent 标记为 superseded，旧对话不传给新 Worker。
- 新 intent 的 hypothesis/signature 必须与所有已尝试签名不同；否则拒绝分配。
- 新 Worker 在新的工作目录中启动，收到 `dossier.json` 和 `task.json`。

## 完成判定

- Worker 报告 `solved` 或 `DONE` 只表示建议，不改变题板状态。
- Router 通过原生适配器或 `--submission-command` 统一协调 flag 提交并消费统一结果。托管 Worker 只用 `record_answer` 上报候选与证据；`submit_flag` 无副作用拒绝，`DONE`、`fully_solved` 或候选都不会改变题板完成状态。
- 平台授权 Worker 的本地结果只报告 `progress`、`no_progress` 或错误；即使本地看到 `DONE`、`fully_solved` 或候选，也不会报告 `solved`。未授权的本地模式保留原行为。
- 候选只在本地保存，不能单独把题目标记为完成。Router 继续使用现有生命周期错误处理与关闭幂等规则。

## 重启与恢复

- 题板持久化在 SQLite 文件中。新的 `RouterSupervisor` 启动时会接管仍处于 active 的租约。
- 恢复时以 `fresh=false, resume=true` 重启 Worker，不重复调用平台的 `start`；已记录成功关闭的题目不会再次 `close`。提交仍由 Router 侧统一提交适配器处理。
- 容器已停止、题目已终态或找不到 intent 的租约会被释放。
- 恢复依赖题板、工作目录和配置好的 worker command，不会重新附着到旧进程。

## 指标

`RouterSupervisor.metrics` 提供：

| 指标 | 含义 |
|---|---|
| `started` | 新分配的 Worker 次数（不含恢复和换人启动） |
| `closed` | 成功关闭的容器数 |
| `solved` | 平台题目列表同步确认解出的题数 |
| `handoff` | 成功换人次数 |
| `stagnated` | 因停滞触发的裁决次数 |
| `duplicate_intent` | 重复 intent 信号次数 |
| `recovered` | 重启后恢复的租约数 |
| `extends` | 预算延长次数 |
| `submits` | 本地验证器返回非重复 `accepted` 结果的次数，不代表平台接受数 |
| `context_compressed` | Router 上下文压缩次数 |
| `beat_median` | 完成用时不超过 median target 的题数 |
| `missed_median` | 完成用时超过 median target 的题数 |
| `restart_limits` | 同一题连续失败后触发重启上限的次数 |
| `capacity_probes` | 从平台容量错误中下调 `active_slots` 的次数 |
| `orphans_reaped` | 关闭无租约运行容器的次数 |
| `scouts_started` / `scout_facts` | 侦察 Worker 启动数与新增事实数 |
| `reaudits` | 题板全部完成后的事件触发复盘次数 |
| `calls` / `input_tokens` | Worker 报告的工具调用数与上下文 token 数 |
| `cache_read_tokens` | 预留字段，当前实现不更新 |

## 当前限制

- **生产 Worker 已提供入口，但需显式配置**：`harness/tools/ctf_worker_main.py` 封装了 `champion_agent.run_agent`，过滤平台凭据和文档，构造题面并写入 `result.json`/`flags.json` 和证据文件。本地控制台会通过 `worker_command()` 自动引用该入口；直接运行 Router 时仍须通过 `--command` 或 `CTF_ROUTER_WORKER_COMMAND` 指定路径。
- **侦察 Worker 不启动容器**：未占用远程租约的本地 Worker 可读取题面和附件，不申请租约；候选统一交由 Router 侧处理，不由 Worker 自行提交。多 flag 题不派侦察，避免与解题 Worker 产生重复答案链。
- **进程恢复有限**：Router 重启会从题板恢复租约并重新拉起命令，但不会接管已经在运行的旧进程；Worker 需要用工作目录和结构化文件保证自身幂等。
- **压缩器只覆盖 Router 侧上下文**：`RouterContextCompressor` 压缩题板事实、dossier 和 WorkerReport，不直接改写 Worker 的对话历史；Worker 内部仍由 champion 的上下文窗口压缩负责。95% 或压缩失败仍触发换人。
- **规则裁决**：停滞和换人默认由代码规则加证据决定；开启 `--commander` 后，模型只能在同一动作枚举内给建议，越权或失败时仍回退规则。
- **容量探测是反应式的**：只有在平台已经返回一次容量错误后才下调槽位；不会在开局主动多启动一个容器探测上限。
- **命令 guard 不是沙箱**：它只拦截已知的高破坏/无界模式，不能替代容器隔离；生产环境仍应把 Worker 放进容器或独立主机。
- **median 与附件只在平台支持时启用**：平台没有 `median_solve_seconds` 或 `download_attachments` 时直接跳过；legacy 模式通常两者都没有。median 查询对每题只在进程内尝试一次，首次失败或没有数据后不再重试。
- **题板 `workers` 表未写入运行时状态**：Worker 生命周期以 `events` 审计为准。

## 测试

```bash
python -m pytest harness/verification/tests/test_ctf_router_ctfy.py harness/verification/tests/test_ctf_router_ctfy_cli.py \
  harness/verification/tests/test_ctf_router_core.py harness/verification/tests/test_ctf_router_runtime.py \
  harness/verification/tests/test_ctf_router_integration.py harness/verification/tests/test_ctf_router_slots.py \
  harness/verification/tests/test_ctf_router_context.py -q
```

集成测试用 63 题（easy 9、medium 25、hard 29）模拟完整流程，覆盖默认 3 槽上限、easy/medium 优先、换人、平台题目列表状态同步、重启恢复和最终指标，不访问网络，也不读取真实 token。槽位测试覆盖 1/2/3 个活跃槽、4/5 和 6 个 Worker 的拒绝路径，以及 dry-run 的候选数量。ctfy 客户端测试注入请求；ctfy CLI 测试覆盖 API 模式选择、token 环境变量、`--list-remote` 只读路径、median target、`median_result` 计数和附件下载失败降级。
