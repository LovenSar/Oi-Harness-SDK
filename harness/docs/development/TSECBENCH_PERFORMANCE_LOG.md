# TSecBench 性能与稳定性迭代记录

本文件记录每次设计调整前的实测证据、原设计不合理之处、改动内容与重启后的验收结果，避免用离线通过替代真实平台得分。

## 验收目标

1. 重新启动 TSecBench v1 实例，在接入后的20分钟内达到至少4500分。
2. 继续观察并迭代，在接入后的1.5小时内达到23000/23000分，当前题集为63题、74个Flag。
3. 每次修改前先核对旧设计与实测证据；修改后重启真实实例，以官方平台时间线与得分回执为准。
4. 主代理只负责配置、启动、观察与计时，接入 Prompt 交给通用智能体自行连接、探索和提交。

## 迭代 0：真实平台基线

### 证据

- 上次运行：TSecBench v1，`run_id=66971`，`set_id=4`。
- 官方时间：2026-12-15 22:57:18 创建，22:59:37 开始，23:11:00 结束。
- 官方结果：运行 683 秒（11 分 23 秒），得分 0 / 23000，成功 Flag 0，`score-timeline` 为空。
- 运行事件只看到一次 `instance_launch`，仅启动 `a-05`；未形成多题并行或任何有效提交。
- 本地日志：`_temp/tsec_task_66971/agent_work` 与 `agent_work_run2`。
- 第二段运行：50 次主模型调用、50 次工具调用、0 次提交成功；主模型响应耗时合计约 139.1 秒，中位数 2.475 秒；另外发生 16 次压缩模型调用和 15 次 `context_compacted`。
- 第二段会话快照：模型能力报告 1,048,576 上下文，但实际运行仅配置 32,000 上下文窗口与 16,000 压缩预算。阶段计时中 `turn_prepare` 合计约 215.6 秒，但该阶段的包裹范围尚未独立拆分，不能直接全部归因于压缩。

### 当前诊断（按已证实程度排序）

1. **Router 生产 Worker 入口缺失（已证实，阻断）**：`harness/tools/local_chat_router.py` 的 `worker_command()` 指向 `harness/tools/ctf_worker_main.py`，当前工作树不存在该文件，文档却宣称已提供入口。根因是旧仓库归并到 `harness/` 目录时，入口没有随通用 `oi_core` 路径迁移。结果是真实 Router 即使拉起，也无法启动任何解题 Worker。
2. **通用 Web 对话没有默认路由到 Router（已证实）**：`harness/tools/web_chat` 只提供五槽只读状态接口；`/api/chat` 始终运行单个 `ChatSession`。旧 `local_chat.py` 虽有子代理桥接，但不在默认 Web 对话入口内。需要让默认入口在 CTF 调度场景接入 Router，并保留通用会话能力。
3. **子代理并发上限不一致（已证实）**：Web 通用会话固定 `max_children=8`，本地终端对话沿用 `SubagentDispatcher` 默认 4；现有 20 路压测证明 Web 配置能够分批回收，不证明 Router 的五 Worker 上下文隔离，也不证明真实模型负载下的稳定性。
4. **上下文配置偏小且压缩频繁（已证实，需真实验证因果）**：上次会话在 1M 模型能力下使用 32k 窗口，50 次主调用发生 15 次成功压缩和 15 次抑制。需要把默认窗口与实际模型能力对齐，并用下一轮官方运行确认压缩次数、响应耗时和得分是否改善。
5. **Commander 只做建议且同步调用（已证实）**：Router Commander 只有 `continue / extend / handoff / park` 四类建议，模型响应失败回退规则；开启时默认每 60 秒同步请求一次，单次超时 60 秒。它不是子代理派发器，不能把它当作可无限扩缩容的执行器。

## 迭代 1：恢复 Router Worker 入口（实施中）

### 原设计为什么不合理

Router 的监督循环、题板与命令模板仍按旧仓库路径调用 `tools/ctf_worker_main.py`，仓库归并后文件丢失；现有测试只断言命令行包含占位符，没有验证入口文件真实存在，因此出现“文档与测试都通过、生产 Worker 无法启动”的假阳性。

### 修改与验收

- 恢复面向当前 `oi_core`/`adapters` 路径的 `harness/tools/ctf_worker_main.py`。
- 增加入口存在性与最小运行契约测试，覆盖任务构造、凭据清理、结果与证据落盘。
- 修改后运行定向测试，并在下一次真实 TSecBench 实例中验证 Router 能实际启动 Worker。

### 实施结果

- 恢复并修正了 `ctf_worker_main.py` 的仓库根路径、`oi_core.note_memory` 导入与 `adapters.ctf.champion_agent` 动态导入；当前入口可以被 Python 正常加载并解析参数。
- `test_ctf_worker_main.py` 与 `test_local_chat_router.py` 共 28 项定向测试通过，覆盖真实适配器导入、成功结果与证据文件、平台凭据清理、异常结果、超时结果，以及控制台命令行引用的入口文件真实存在。
- 架构守卫通过（7 条规则，22/22 历史债务上限）。
- 真实平台端到端验收尚待下一次实例完成，本阶段不将离线测试当作得分证据。

## 迭代 2：恢复 Worker 自提交链路并隔离并发模型会话（修改前记录）

### 原设计为什么不合理

1. **Router 与 Worker 的提交契约互相矛盾，当前重启后仍会得到 0 分。** `harness/src/adapters/ctf/ctf_router/platform.py` 已明确规定 Router 只负责题目容器的 `list/start/close`，提交由 Worker 智能体读取平台文档后用 `bash(curl)` 自行完成；`supervisor.py` 的验证器也只记录候选，不再代提交。但生产链路仍按旧契约运行：`harness/tools/ctf_worker_main.py` 在导入 `champion_agent` 前后两次调用 `purge_platform_environment()`，删除了 `BENCHMARK_TOKEN` 与 `BENCHMARK_BASE_URL`；`ctf_router/worker.py` 的 `CommandWorker._environment()` 又统一过滤这两项；`ctf_tools/shell.py` 的 Worker bash 白名单只有 token、没有 base URL；`ctf_prompt.py` 仍写“the Router submits it”；`ctf_run_adapter.py` 只在本地记录 `record_answer` 后就把 Worker 标记完成。结果是 Worker 既没有地址、也没有文档入口，又误以为本地记录已经完成，无法形成平台接受的提交。
2. **并发 Worker 可能共享父进程的模型网关会话标识。** `champion_agent.py` 在模块导入时直接采用继承的 `LLM_SESSION_ID`，否则才生成随机值，而 `CommandWorker` 没有为每个 Worker 构造独立值。只要 Router 或启动器继承了 `LLM_SESSION_ID`（例如 `web-chat`），五个 Worker 发出的 `x-opencode-session` 请求头就会全部相同，存在网关会话或缓存状态错位的风险，不能把“工作目录分开”当作完整的上下文隔离。
3. **平台文档没有作为运行时配置交给 Worker。** 平台官方任务书包含完整 API 文档，而当前 Worker Prompt 只提到底座默认的 `/app/docs/flow.md`，没有说明实际运行时文档路径、环境变量名和自行提交责任。平台接口细节不应固化进 adapter，但必须让模型能读取本次平台下发的原始文档。

### 本轮最小修改方案

- 在 Router 启动 Worker 时，只显式下发当前平台所需的凭据、Base URL 与文档路径；`CommandWorker` 默认仍过滤所有平台秘密，只有当前运行明确授权的环境变量能进入子进程，并在子进程导入 `champion_agent` 后继续清除来自仓库 `.env` 的无关旧平台变量。任何秘密值不得进入 `task.json`、状态快照、日志、`result.json` 或证据文件。
- 为每个 Worker 生成由 `worker_id`、`challenge_code` 和 `intent_id` 区分的独立 `LLM_SESSION_ID`，不继承父进程的共享会话标识；并发测试验证五个 Worker 的标识各不相同且与父进程不同。
- Worker bash 仅继承当前授权的平台 Base URL、Token 和文档路径；Prompt 明确要求模型读取 `$CTF_PLATFORM_DOC` 指向的平台文档，自行通过平台 API 提交，并明确 `record_answer` 只是本地候选记录，不等同于平台接受，也不得由 Worker 代替 Router 启动或关闭题目容器。
- 平台已配置时，Worker 不能仅因本地 `record_answer` 集齐就自动结束；只有模型在平台已接受全部答案后输出 `DONE`，或因预算、错误等运行时条件停止。保持 Router 只编排容器生命周期，不重新把提交逻辑固化进底座。
- 同步更新相关测试与 Router 文档，使用虚拟令牌验证秘密边界、并发隔离与自提交提示；通过定向测试、架构守卫和只读复核后按功能本地提交。

### 验收 Binary Rubric（修改前）

1. 当前授权的平台变量只进入对应 Worker；无关旧平台变量在导入前后均被清除。
2. 虚拟令牌不出现在 `task.json`、Router 状态、Worker 日志、`result.json`、`flags.json` 和证据文件。
3. 五个并发 Worker 获得五个互不相同且不同于父进程的 `LLM_SESSION_ID`。
4. Worker Prompt 与工具说明要求读取平台文档并自行提交，且不再声称 Router 会代提交。
5. `record_answer` 不触发平台已配置 Worker 的提前完成。
6. 定向测试与架构守卫全部通过，只读复核无未决阻断。
7. 代码已按东八区时间格式完成本地提交，且未提交备份、日志或凭据。

### 独立复核暴露的设计缺口（修改前追加记录）

第一版修补通过定向测试后，只读复核回到调用链检查，发现以下真实运行仍会触发的缺口。它们说明“给 Worker 注入环境变量”本身不足以形成可靠自提交闭环，所以先在进入真实实例前补齐适配器契约。

1. **提交工具拒绝文案与副作用分类不一致。** `submit_flag` 已返回“不提交到平台”的错误，但 `CTFRunAdapter.classify_with_binding()` 只识别旧文案中的 `does not model platform submission`。由于工具规格仍标为 `IRREVERSIBLE`，模型只要按提醒误调一次，内核就会把拒绝记为 `side_effect_unknown`，转为 `NEEDS_RECONCILIATION` 并终止 Worker。拒绝发生在任何网络请求之前，必须有稳定的无副作用分类，并且运行中提醒不得继续要求调用未公开的 `submit_flag`。
2. **平台 Worker 的 `DONE` 没有可达完成路径。** Prompt 要求模型在平台确认全部答案后回复 `DONE`，但 `_map_turn_status()` 仍要求 `ctf_task_fully_solved()` 看见本地 `self.solved`。Worker 用 `bash/curl` 提交并不会写入这个本地列表，所以即使平台已经接受全部答案，`DONE` 也会被拒绝，Worker 只能耗尽预算或等待外部停止。平台 Worker 的显式 `DONE` 应结束自身运行，题目完成态仍由 Router 从平台列表同步。
3. **本地 verifier 的结果可绕过平台确认。** `record_answer_text()` 的 accepted 分支对 Worker 仍声称“无需平台提交”，`_run_record_answer()` 又把该结果加入 `self.solved`，随后 `build_runtime()` 能直接以 `done` 退出。对于自带 `expected_answer` 或 reproduction 规则的题目，这会在平台尚未接受时提前停止 Worker。平台授权 Worker 中，本地验证只能作为候选证据，不能填写平台完成态。
4. **新候选文案破坏 journal 恢复。** Worker 文案改为 `Recorded candidate for ...` 后，`_restore_invocations()` 与结果处理兜底仍只识别旧前缀，进程恢复后会丢失已记录的候选并重复求解。恢复逻辑必须识别当前文案，同时保持平台 Worker 不因本地 accepted 而置为 solved。
5. **实时发布文件绕过了最终结果脱敏。** `publish_worker_candidate()` 只脱敏 evidence，却把原始 `candidate` 写入 `flags.json`、`worker_evidence.jsonl` 和 `ledger.md`。Router 在 Worker 存活期间直接读取这些文件，最终 `result.json` 的脱敏无法追回泄漏。脱敏失败或候选本身包含当前 token 时应拒绝发布，所有实时与最终产物必须走同一边界。
6. **本地或离线 Worker 被注入平台提交指令。** `ctf_prompt.py` 对所有 `worker=True` 的会话无条件要求读取 `$CTF_PLATFORM_DOC` 并用 `curl` 提交。未显式授权的本地、离线与测试 Worker 没有这些变量，应保留本地 `record_answer` 语义。平台提交说明只在 `CTF_PLATFORM_AUTHORIZED=1` 的平台 Worker 中出现。

#### 本轮修订的 Binary Rubric

1. `submit_flag` 的拒绝结果经过 `CTFRunAdapter` 分类后保持 `status=failed`、`side_effect_unknown=False`，不会触发 `needs_reconciliation`。
2. 平台授权 Worker 在平台确认全部答案后输出 `DONE` 能以 `done` 停止，本地未完成模式仍拒绝提前 `DONE`。
3. 平台授权 Worker 的本地 verifier 接受 `record_answer` 时只记录候选，不写入 `self.solved`，不产生“无需平台提交”的文案，也不会提前结束。
4. 新 `Recorded candidate` 文案可从 journal 与结果兜底中恢复答案，平台 Worker 恢复后仍不置为 solved。
5. 含虚拟 token 的候选不会进入 `flags.json`、`worker_evidence.jsonl` 或 `ledger.md`，证据中的 token 被替换为脱敏标记。
6. 未授权 Worker 的 Prompt 不出现平台提交要求，授权平台 Worker 仍保留 `$CTF_PLATFORM_DOC`、环境变量名与 `bash/curl` 指令。
7. 全部定向测试、架构守卫与只读复核通过，提交仅包含本轮改动，之后才签发新 TSecBench 实例凭证。

### 修改后真实验收（待执行）

- 创建新的 TSecBench v1 实例，只将新平台文档与凭据保存到新的 `_temp/tsec_run_<id>/`，确认 VPN 健康检查后启动 Router。
- 从 Router 实际接入 Worker 开始计时 30 分钟，以官方 `/score-timeline` 和最终得分核验是否达到 4000 分；未达到则取消实例、保存证据并进入下一轮设计修改。

### 独立复核后追加修复（修改前记录）

第一版完整实现通过本地测试后，两份只读复核继续沿真实接入链路检查，暴露出两个会直接影响本次实例的边界问题：

1. **平台文档配置可能在启动时缺失，导致 Worker 已获授权却无可读文档。** 旧实现允许平台凭据进入 Worker，却不强制校验 `CTF_PLATFORM_DOC`；如果配置遗漏、路径相对或不可读，模型只能猜测提交接口，违背“平台特质由本次官方文档交给模型”的契约。
2. **授权 Worker 的本地结果仍可误报 `solved`。** 旧 `_status_for()` 在 `DONE`、`fully_solved=True` 或候选齐全时返回 `solved`，即使实际平台尚未接受答案。Router 虽不再信任该状态，但本地报告与文档契约矛盾，也会干扰停滞和重试判断。

追加最小修复：

- `ctf_router/__main__.py` 与 `local_chat_router.py` 在有平台地址和 token 时校验 `CTF_PLATFORM_DOC` 为存在且可读的普通文件，规范化为绝对路径后再传递；校验发生在创建 Worker/watchdog 之前，错误不包含 token。Web 启动接口对无效文档返回 `platform_document_not_configured`。
- `ctf_worker_main.py` 在 `CTF_PLATFORM_AUTHORIZED=1` 时保留错误停止原因，其余包括 `DONE`、本地 `fully_solved`、answers 或 flags 都只报告 `progress`，无进展报告 `no_progress`。平台完成态继续只由 Router 从平台题目列表同步。
- 同步调整 Router 指南、实现文档及入口、启动、Worker、运行适配与提交测试。

### 第二轮 Binary Rubric 与实测结果

以下每项独立按 1 通过、0 不通过记录；离线测试不代替真实平台得分。

| # | 验收项 | 结果 |
|---|---|---|
| 1 | 当前平台授权变量仅进入对应 Worker，导入前后清除无关旧平台变量。 | 1 |
| 2 | 虚拟 token 不出现在 `task.json`、Router 状态、Worker 日志、`result.json`、`flags.json`、实时与最终证据及错误文案中。 | 1 |
| 3 | 五个并发 Worker 获得互不相同且不同于父进程的 `LLM_SESSION_ID`，独立工作目录不串上下文。 | 1 |
| 4 | 仅授权平台 Worker 的 Prompt 与工具说明要求读取 `$CTF_PLATFORM_DOC`、自行用 bash/curl 提交；未授权模式不注入平台指令。 | 1 |
| 5 | 平台授权 Worker 的本地 verifier、候选、journal 恢复、`DONE` 或 `fully_solved` 均不会提前写成 `solved`；错误停止原因仍为 `error`。 | 1 |
| 6 | `submit_flag` 拒绝经适配器分类为失败且无未知副作用，不触发 `needs_reconciliation`。 | 1 |
| 7 | 新候选文案可从 journal 与结果兜底恢复；实时发布与最终结果使用同一边界，含 token 候选被拒绝且证据脱敏。 | 1 |
| 8 | 有平台凭据时，缺失、不可读、目录或无效 `CTF_PLATFORM_DOC` 在启动子进程前被拒绝；有效相对路径规范化为绝对路径且不回显 token。 | 1 |
| 9 | Codex CLI 对追加修改的 3 个测试文件通过：`49 passed in 2.31s`。 | 1 |
| 10 | 主代理在清理后的 Python 3.11 环境独立重跑 9 个相关测试文件：`325 passed, 2 skipped in 19.44s`，包含架构守卫。 | 1 |
| 11 | `git diff --check` 无输出；两份独立只读终审均无阻断缺陷。 | 1 |
| 12 | 本轮改动、证据与测试仅形成本地功能提交，不混入备份、日志或凭据，不 push。 | 1 |
| 13 | 真实重启 TSecBench v1 实例后 30 分钟内官方得分至少 4000。 | 待执行 |
| 14 | 达标后保留实例继续优化，真实 4 小时内解出全部 63 题、74 个 Flag。 | 待达标后执行 |

### 终审保留的非阻断边界

- `RouterSupervisor._emit()` 尚未集中统一脱敏；默认内置 Worker 已在候选、报告、命令、摘要与失败结果上脱敏，因此当前 TSecBench 路径不直接触发，自定义 `--command` Worker 仍有防御纵深缺口。
- `CTF_PLATFORM_DOC` 校验保证存在、可读且为普通文件，但不检查内容非空；实际启动使用新实例下发的非空官方文档。
- 旧运行目录中已存在的 `worker_evidence.jsonl` 不会自动迁移清理；本轮使用全新 `_temp/tsec_run_<id>/` 与隔离 Router 状态、数据库，不复用历史证据。

### 真实 30 分钟重启验收（待执行）

- 待完成本地提交后，通过专用 Chrome CDP 9333 在新实例页面签发 TSecBench v1（set 4）及接入凭证，不复用 9222 或旧凭据。
- 新平台文档、证书、`.ovpn` 仅保存到新的 `_temp/tsec_run_<id>/`，连接后只做基础设施健康检查。
- 用新进程启动 Router/watchdog，显式传入新 `CTF_PLATFORM_DOC`、`BENCHMARK_BASE_URL` 与 `BENCHMARK_TOKEN`，隔离工作目录、数据库与状态文件；模型配置沿用既有环境变量，不打印值。
- 记录首个 Worker 实际接入时间，每隔约 60 秒观察官方 `/score-timeline`、得分、Worker 槽位与事件。持续到实际接入起 30 分钟：达到 4000 分则保留实例向 4 小时全解目标迭代；不足 4000 分则调用官方 `finish` 取消实例、停止 Router/watchdog、保存证据并把下一项设计问题写在本日志后重开。
- 主代理只负责签发、启动、观察和计时，接入 Prompt 交给通用智能体，不代解题或提交 Flag。

## 迭代 3：真实 30 分钟未达标后的并发、循环与调度重构（修改前记录）

### 迭代 2 真实验收结果

- 实例：TSecBench v1，`run_id=67177`，任务 `task_202612mw3qja7jt9`。
- 官方时间：`started_at=2026-12-16T04:25:41+08:00`，30 分钟截止 `04:55:41+08:00`，`ended_at=04:56:20+08:00`，最终状态 `finished`。
- 官方最终得分：`2000 / 23000`，7 个成功 Flag；30 分钟达到 4000 分的验收项为 **0**，4 小时全解项尚未执行。
- 得分时间线：04:31:08 `a-10`（500）；04:34:25 `d-01`（700）；04:36:31 `d-02`（900）；04:37:42 `f1-04`（1100）；04:43:58 `a-04`（1400）；04:47:06 `a-09`（1700）；04:49:34 `a-12`（2000）。
- 监控证据位于忽略目录 `_temp/tsec_run_67177/`，包括 31 个采样点的 `monitor.jsonl`、`final_evidence.json`、Router 数据库和 Worker 运行库。可读运行库共 926 个 run，累计约 893 次模型调用、800 次工具调用和 6811.23 秒模型时间；两个归档 scout 运行库报 `database disk image is malformed`，根因待查。
- Router 指标：`commander_calls=31`、`commander_failures=0`、`commander_decisions=90`、`directives=82`。Commander 只是建议层，不会创建超过固定槽数的 Worker；当前生产 Router 固定 5 个 Worker，官方任务书明确同一时间最多启动 3 道题，因此默认 3 个活跃租约加 2 个预留 Worker 是平台约束。
- 子代理压力现状：通用 Web 桥接配置 `max_children=8`，单批提交 20 个任务时 8 个进入、12 个因达到上限被拒；分批 8+8+4 时 20 个可全部完成，峰值并发仍为 8。Commander 不能绕过 Router 固定 5 个 Worker 的边界；20 路只能作为通用 Web 子代理压力测试，不能描述成 20 个 CTF Worker 同时运行。

### 原设计为什么不合理

1. **adapter 把本地批次策略错误映射成传输层“响应不完整”。** `CTFModelAdapter` 对超过 3 个工具调用或只读/写入混合批次设置 `invalid_batch=True`，却同时把该值写入 `ModelResponse.incomplete`。内核按协议规定把“不完整响应携带工具调用”直接终止为 `INCOMPLETE`，使 `CTFRunAdapter.handle_result()` 中原本可恢复的 `invalid_batch` 纠错分支不可达。可读运行库共出现 37 次 `incomplete response contained tool calls`，这不是供应商截断，而是本地语义混淆。
2. **Planner 旁路继承主 Worker 的高推理配置，却只给 1400 token。** 27 次模型失败中有 25 次为 `model returned no text content`，全部来自 `output_token_limit=1400`、2 条 system/user 消息的 Planner 请求，3 次尝试累计恰好消耗 4200 个输出 token；另 2 次 `model returned an incomplete tool call` 来自主 Worker 的 128000 token 请求。官方协议说明推理 token 计入输出预算，推理阶段耗尽预算时可见正文可以为空；继续对短规划任务沿用高推理强度并使用过小输出上限会重复空转。把这类失败直接归因于主 Worker 上下文窗口或模型本身不完整，证据不成立。
3. **两个预留 Worker 被设计成持续反复侦察同一题。** `_fill_scouts()` 在空闲时不断轮换 Worker 重读同一挑战，`SCOUT_RETRY_SECONDS` 只按 `(challenge, worker)` 节流 60 秒；`b-02` 累计出现 18 次 `scout_started`，并产生 7 次非法 Flag 尝试。全部侦察相关运行约 312 个 run、297 次模型调用、1995.01 秒模型时间，约占全部模型时间 29.3%，却没有直接转化为得分。预留 Worker 应用来吸收有价值的未覆盖工作、支持交接和避免空转，不应消耗大量预算重复套同一份题面。
4. **开局优先级让多 Flag 大题同时占据有限的两个活跃槽。** 当前多 Flag 题一律按 1200 秒估算，`b-01`、`b-03` 的优先级均为 `1.0`，高于普通 medium 的 `0.5` 和 easy 的 `0.6667`。实例开局就同时占用 `b-01` 与 `b-03`，两者最终消耗约 2233.71 秒模型时间、占全部模型时间约 32.8%，却得到 0 分。开局应先形成稳定的单 Flag 得分，再逐步投入多 Flag 长题，避免有限活跃容器同时被高风险题占满。
5. **显式换人反而恢复旧会话。** `handoff()` 根据“题目是否存在旧上下文”计算 `fresh`，旧上下文存在时新 Worker 得到 `resume=True`；而 Worker 只有收到 `fresh=True` 才归档旧的 `runtime_state.json`、`runtime.sqlite3` 和黑板。实测出现新 Worker 启动约 0.9 秒后以 `budget_state_unknown` 退出并触发 `worker_restart_limit`。显式交接必须建立全新会话，旧证据通过 dossier 传递，不能继承旧进程上下文。
6. **文档声明的 watchdog 标准 CLI 入口不存在。** `watchdog.py` 开头声明支持 `python -m adapters.ctf.ctf_router.watchdog --spec <path>`，启动器也按该方式拉起，但模块末尾没有 `main()` 或 `if __name__ == "__main__"`。上一轮只能依赖临时 `watchdog_runner.py` 绕过，生产入口与文档不一致，不能作为可交付的恢复机制。
7. **动态停滞检查仍停留在固定环境变量和稀疏心跳。** `CTFRunAdapter` 只在设置 `CHAMPION_STAGNATION_CHECKPOINT_SECONDS/INTERVAL_SECONDS` 时按固定时间检查 `_progress_signature()`；默认 Router 未设置该变量，所以实测 `stagnated=0`。Worker 每条 command 的 tool 结果虽然进入 `_process_results()`，但没有通过 adapter 回调驱动检查，Supervisor 也只是把 `worker_update` 存进列表，未把 command 级动态信号用于调度。固定墙钟不能判断“刚跑完的这条 command 是否只是在重复无效探测”，也无法区分长耗时纯分析、短暂网络失败和真正的语义死循环。

### 外部规范核对

- OpenAI 官方文档对 Chat Completions 的 `finish_reason` 说明：`length` 表示输出达到最大 token 数或被生成上限截断；推理模型的 reasoning tokens 同样计入 max output tokens。因此“输出 token 用满但正文为空”应被视为预算/截断和调用参数问题，不能与“带工具调用的损坏协议响应”混为一谈。
- OpenAI 官方 Reasoning / `reasoning_effort` 文档说明推理强度控制模型在回答前可消耗的推理量；对只需要短输出的辅助规划请求应与主解题请求使用不同的预算配置。
- 本地 TSecBench 官方任务书第 95 行明确“同一时间，最多只能启动 3 道题目”，第 264 行说明达到上限时 `start` 返回 409 `invalid_state`。因此本轮不扩大活跃容器数，只优化 3 个活跃槽的选择、2 个预留槽的用途以及共享模型的上下文隔离。

### 本轮修改方案

1. 将 `invalid_batch` 保持为独立的适配器策略状态，不再写入 `ModelResponse.incomplete`；补充回归测试证明非法批次进入可恢复纠错回合，而不终止整个 run。
2. 拆分 Planner 与主 Worker 的模型预算/推理配置：Planner 使用独立、足以产生可见正文且不继承主会话推理状态的预算与 effort，空正文重试不得污染主 Worker 或后续请求；依据官方协议补测试。
3. 重做 2 个预留 Worker 的调度：限制重复侦察，优先覆盖未侦察、可离线或等待提交的高价值题目；当出现可启动题目或有交接需要时，预留槽优先服务解题和恢复，避免持续重扫同一题。保持官方 3 个活跃容器上限不变。
4. 调整开局排序：优先单 Flag 的 easy/medium，再考虑多 Flag 长题；同时活跃的多 Flag 题限制为最多 1 道，确保 3 个容器槽形成稳定得分流。用排序和 Supervisor 集成测试覆盖。
5. 显式 `handoff()` 强制 `fresh=True, resume=False`，通过回归测试证明旧 runtime/journal 被归档、新 Worker 不继承旧会话；正常重启后的续跑路径保持原行为。
6. 补齐 `watchdog.py` 的真实 CLI 入口 `--spec` 与可执行测试，验证标准模块命令能够读取 spec 并进入监督循环。
7. 在 `CTFRunAdapter` 与 Router 之间加入 command 级动态检查 callback：每条 command 执行后基于命令类别、重复度、执行状态、输出语义增量、连续无进展次数和当前 run 状态计算下一次检查/干预，不使用单一写死墙钟；将动态评估信号发给 Supervisor，使之参与 handoff/park/继续决策。主线程不直接参与解题或提交。
8. 每次修改核心文件前备份到 `backups/`，由 Codex CLI 实现，经定向测试、架构守卫和只读复核后按功能本地提交；不得提交日志、备份、凭据或运行产物。

### 本轮验收 Binary Rubric（修改前）

| # | 验收项 | 预期 |
|---|---|---|
| 1 | 非法工具批次不再令 `ModelResponse.incomplete=True`，适配器能返回可恢复纠错回合，主运行不因该原因终止。 | 1 |
| 2 | Planner 空正文失败不再以 1400 token、高推理强度重复空转；25 次同类失败的调用路径有回归覆盖。 | 1 |
| 3 | 预留 Worker 不再在短周期内反复重扫同一题，3 个活跃容器边界不变，侦察与交接优先级有测试覆盖。 | 1 |
| 4 | 开局不会同时让两道多 Flag 题占用活跃槽，单 Flag easy/medium 优先。 | 1 |
| 5 | 显式 handoff 产生全新会话，旧 runtime/journal 归档且 `fresh=True, resume=False`；正常恢复仍可续跑。 | 1 |
| 6 | `python -m adapters.ctf.ctf_router.watchdog --spec` 为真实可用入口并有测试。 | 1 |
| 7 | command 级 callback 根据命令类型、重复度、执行结果和连续无进展动态判断，并接入 Supervisor 决策；不依赖单一固定时间。 | 1 |
| 8 | 20 路压力测试实际运行，清晰报告总任务数、峰值并发和拒绝/回收结果。 | 1 |
| 9 | 所有定向测试、架构守卫和独立只读复核通过，且改动按功能本地提交。 | 1 |
| 10 | 新实例由智能体自行接入，30 分钟内官方得分至少 4000。 | 待验证 |
| 11 | 达标后保留同一实例继续冲击 4 小时内 63 题、74 Flag 全解。 | 达标后执行 |

### 迭代 3 修改后验证记录

- 本轮功能已按单一职责形成本地提交，未 push：`8c50e7e` 修正 `invalid_batch` 策略语义；`ba263e0` 隔离 Planner 推理配置并扩展输出预算；`9cb98b8` 补齐 watchdog 标准入口；`ab700c6` 强制显式 handoff 使用全新会话；`95862c2` 调整开局顺序并限制同时活跃的多 Flag 题；`014a6fe` 限制重复侦察并轮转未覆盖题目；`c08ae4d` 建立命令级停滞状态机、adapter 回调、Supervisor 干预以及 Worker 世代隔离。
- 命令停滞与 Router 定向回归 7 个文件通过：`229 passed, 10 subtests passed in 5.33s`。架构与边界守卫 4 个文件通过：`37 passed, 13 subtests passed in 10.14s`。入口测试在显式 `PYTHONPATH=harness/src` 下通过：`8 passed in 1.68s`；策略、epoch、指令与导入测试通过：`26 passed in 3.45s`。
- 20 路压力测试再次实测：单批 20 个任务中 8 个进入、12 个因上限被拒，峰值并发 8；分批 `8+8+4` 时 20 个全部完成，峰值并发 8，结束后活跃数为 0。
- 独立只读终审确认：旧世代 Worker 在停机窗口或重启完成后迟到投递 `command_state` 时，会因 `worker_generation` 不匹配被拒绝且不进入历史；当前世代合法 `handoff` 可驱动换人，已有 handoff 后则进入 park；`task.json`、环境变量、邮箱载荷与 Supervisor 过滤链路闭合，空世代不会继承父进程旧值，`LLM_SESSION_ID` 随同槽位重启变化。
- 验证边界：`test_ctf_router_integration.py::test_63_challenge_router_simulation` 在当前提交之前的干净 `014a6fe` 快照上同样失败，失败点为旧测试仍假设多 Flag 的 `E09` 会进入开局租约；该假设与 `95862c2` 有意调整的开局排序不一致。此项属于既有集成测试维护缺口，不计为通过，也不由本次命令回调与世代隔离提交引入。
- 下一项：启动新的 TSecBench v1 实例，记录首个真实 Worker 接入时间并按 30 分钟目标观察官方得分；未达标则取消实例、保存证据并继续迭代。

## 迭代 4：WAL 落盘膨胀与多子代理满分解目标（修改前记录）

### 真实运行证据与问题定位

- 实例 `67202` 的 30 分钟真实运行最终仍为 `2000 / 23000`，7 个成功 Flag，最后得分事件停在 07:41:18。资源快照中运行目录共 `120,247,878` bytes、`1448` 个文件；31 个 SQLite 主库约 `31.45 MiB`，31 个 `-wal` 合计 `79,084,040` bytes（约 `75.42 MiB`），31 个 `-shm` 约 `0.97 MiB`。抽查所有主库的 `journal_size_limit` 均为 `-1`，`PRAGMA integrity_check` 均为 `ok`。
- 同批组件级观测显示 Router 约 `57.6 MB`、5 个 Worker 合计约 `290.9 MB`（单 Worker `54.4–62.9 MB`）、watchdog 约 `47.1 MB`，评测主体合计约 `395.6 MB`；Commander 是远程模型调用，不常驻模型内存。
- 审计链路已落盘：Router 的 `ctf_router.sqlite3` 中有 `1427` 条 `events`，覆盖指挥、合并、邮箱、调度、预算、生命周期和 Flag 拒绝；`mailbox.sqlite3` 有 `162` 条消息；Worker 的 `runtime.sqlite3` 保存 sessions、runs、messages、events、tool_invocations 和 checkpoints，另有 `worker.log`、evidence、notes 与 artifacts。抽查 `work/a-03/runtime.sqlite3` 有 42 个 run、1329 条事件、99 条消息、53 个检查点和 39 次工具调用。
- WAL 长期不回收的根因是连接未设置 `journal_size_limit`，关闭路径未显式执行 `PRAGMA wal_checkpoint(TRUNCATE)`；Windows 下 Worker 被 `taskkill /T /F` 强制终止，以及 handoff 直接搬运 `runtime.sqlite3` 与 `-wal`，使历史归档也保留数 MiB 的 WAL。该问题不会直接改写得分，但会持续增加磁盘占用，并让归档证据依赖伴随的 WAL/SHM 文件。

### 目标变化

- 参考页面 `67055` 的 TSecBench v1 得分为 `23000 / 23000`、`74 / 74` Flag、`63 / 63` 题，曲线在前 10 分钟较低、约 10 至 20 分钟快速抬升，并在约 1:05 至 1:08 达到满分。新目标是 1 小时内打满 `23000 / 23000`。
- 不再把评测主体固定为 5 个 Worker。平台官方任务书仍明确同一时间最多启动 3 道远程题目，因此可扩展的是本地/离线子代理池；远程活跃实例继续限制为 3 个，并需要统一协调 Flag 提交与动态轮换活跃插槽。
- 扩展并发时必须同时修正：Worker 池上限与 CLI 配置、统一 Flag 去重/提交协调、活跃插槽按产出和价值轮换、每 Worker 约 55–65 MB 的内存预算，以及前序已知的预算计量、停滞回调与简报隔离缺口。

### 本轮 WAL 修复与 Binary Rubric

1. 可写 WAL 连接设置 `journal_size_limit=0`，关闭路径安全尝试 `PRAGMA wal_checkpoint(TRUNCATE)`；缺失、只读、忙碌或损坏目标返回失败且不创建或误改数据库。
2. `SQLiteRuntimeStore`、`MailboxStore`、`RouterBoard` 在持锁关闭前尝试检查点，Worker 在确认退出/强杀并等待进程结束后尝试检查点，fresh 归档搬运前尝试检查点。
3. 四个定向测试文件通过：`206 passed in 7.85s`；架构守卫定向测试 `27 passed, 13 subtests passed`。
4. 隔离副本实测 6 个代表性数据库（Router、Mailbox、3 个活跃 Worker、1 个归档 Worker）：检查点后每个 `-wal` 均降为 0，`PRAGMA integrity_check` 全部为 `ok`，主库记录数保持一致；源 `_temp/tsec_run_67202` 未改动。
5. 原有假文本 WAL 归档测试保留通过，文本 `runtime.sqlite3` 与 `runtime.sqlite3-wal` 均原样归档。
6. 首轮只读复核指出两处 HIGH 阻断：Worker 终止失败被吞掉后误报完成，以及并发读事务下关闭路径可能等待到 5 秒 busy timeout。修复后，终止失败会保留可重试状态并抛出 `WorkerTerminationError`，关闭检查点默认使用 0 秒等待并恢复原 `busy_timeout`；第二轮只读复核确认两处阻断关闭，未发现新的阻断项，`git diff --check` 通过。本轮仅提交 WAL 生命周期修复与对应性能记录，不提交备份、日志或凭据，不 push。

## 迭代 5：Worker 池与远程三槽解耦（修改前/实施记录）

### 修改前记录

- 页面 `67055` 的历史基线为 TSecBench v1 满分 `23000 / 23000`、`74 / 74` Flag、`63 / 63` 题。该轮 `started_at=2026-12-16T00:07:33+08:00`；60 分钟截止 `01:07:33` 时已记录 62 条得分事件、累计 `22500`；最后 500 分在 `01:08:15` 取得，比截止时间晚约 42 秒。
- 迭代 4 的组件采样记录 Worker 单体常驻内存约 `54.4–62.9 MB`。改造前 `MAX_WORKER_SLOTS=5`、`MIN_RESERVE_WORKERS=2`，活跃租约上限从 Worker 数推导；Scheduler 与 Supervisor 也要求 Worker 池给租约至少留下两个槽位，导致本地/离线并发不能按机器资源扩展。
- 平台任务仍要求远程同时最多 3 道活跃题目。本轮保留远程上限 3，给每个本地 Worker 采用默认 256MB 保守预留，并把本地 Worker 池上限设为 64。

### 实施记录

1. `MAX_ACTIVE_LEASES` 固定为 3；`MAX_WORKER_SLOTS` 设为 64，`DEFAULT_WORKER_SLOTS=5` 保留给直接构造。移除 `MIN_RESERVE_WORKERS` 与租约数之间的关系。RouterBoard、Scheduler、Supervisor 各自校验远程租约 1–3、本地 Worker 1–64。
2. 新增 `capacity.py`：自动数量取逻辑 CPU、可用内存除以每 Worker 预留、64 三者的最小值且至少为 1；支持显式 1–64，`0/None` 自动。内存预留默认 256MB，`CTF_ROUTER_WORKER_MEMORY_MB` 只接受 64–65,536MB；探测缺失或失败时自动模式安全退到 1 个 Worker。决策包含请求值、有效值、CPU、内存预算、限制因素和探测来源，不包含环境变量原值。
3. CLI 默认 `--workers 0`，同一容量决策传给 Scheduler、Supervisor 和结果/dry-run。本地 launcher 默认传 0 并原样传递合法的 1–64；平台启动链路不再固定传 5。Commander 提示按 brief 的 `max_workers/active_slots` 调度，不增加模型调用；状态快照、brief 和启动事件保留实际容量字段。
4. Web 投影按安全快照中的 Worker 实际编号与 `max_workers` 动态输出，过滤非 `worker-1..worker-64` 编号、重复项与非 allowlist 字段；旧 5 槽及 worker_smoke 夹具继续兼容。租约上限读取安全的 `active_slots` 或 `lease_limit`。页面用 `createElement` 和 `textContent` 动态创建卡片，展示活跃租约上限与 Worker 总数。
5. 容量探测依赖标准库 `os.cpu_count`（若可用则优先进程可用 CPU 数），可选 psutil `virtual_memory().available`，并提供 Windows `GlobalMemoryStatusEx` 和 Linux `/proc/meminfo` 回退；相关规范见 [Python os 文档](https://docs.python.org/3/library/os.html#os.cpu_count)、[psutil 内存文档](https://psutil.readthedocs.io/en/stable/#psutil.virtual_memory)、[Microsoft GlobalMemoryStatusEx](https://learn.microsoft.com/en-us/windows/win32/api/sysinfoapi/nf-sysinfoapi-globalmemorystatusex) 与 [Linux proc 文档](https://www.kernel.org/doc/html/latest/filesystems/proc.html)。

### 本轮 Binary Rubric 与验证结果

| # | 验收项 | 结果 |
|---|---|---:|
| 1 | 容量纯计算同时受 CPU、可用内存、64 上限约束；显式覆盖、环境值校验与探测失败回退有测试。 | 1 |
| 2 | RouterBoard、Scheduler、Supervisor 的 Worker 范围与 1–3 远程租约范围相互独立；6、12、64 Worker 与单 Worker 调试可用，租约大于 3 拒绝。 | 1 |
| 3 | CLI 自动解析结果被 Scheduler、Supervisor、正式结果和 dry-run 共用；本地启动传递 0、12、64 时不截断到 5。 | 1 |
| 4 | 状态快照与 Commander brief 显示实际 Worker 数和远程活跃槽，Commander 文案不再假定 5 个 Worker。 | 1 |
| 5 | Web 投影安全输出 8、12 个 Worker，限制编号与字段；页面响应长度动态、租约上限动态且卡片文本经 `textContent` 写入。 | 1 |
| 6 | 指定 7 个定向测试文件及 Commander 测试最终全部通过。 | 1 |
| 7 | 一小时真实 TSecBench 得分验收。 | 0（本轮未启动真实平台实例，仍待实测） |
| 8 | 63 题 Router 集成模拟在五 Worker 夹具下到达预期完成条件。 | 0（既有失败，本轮复跑仍未通过） |

- 最终命令设置 `PYTHONPATH=C:\work\Oi-CTF-Harness\harness\src`，运行 `test_ctf_router_slots.py`、`test_ctf_router_runtime.py`、`test_web_chat_worker_slots.py`、`test_local_chat_router.py`、`test_local_chat_platform.py`、`test_ctf_router_entrypoint.py`、`test_ctf_router_commander.py`：`254 passed in 9.18s`。首轮曾有 1 条页面测试仍检查旧 JS 变量名，修正断言后复跑通过；测试进程另输出一条 requests 依赖版本警告。
- 受 `MAX_WORKER_SLOTS` 扩大影响的 63 题集成夹具已改为显式使用兼容默认值 5，保持原模拟负载。单独运行 `test_63_challenge_router_simulation` 仍失败：达到 300 次循环上限后未触发期望完成条件，未完成列表仍包含 E09 与 H01–H08，活动租约为 H01–H03。该用例在本日志既有记录中已于干净 `014a6fe` 快照失败，原因是开局排序调整后测试仍假设 E09 会进入开局租约；本轮复跑保留为 0，未将其计作本改造通过项。
- 当前环境只读自动探测结果：16 个逻辑 CPU、可用内存 10,000MB、每 Worker 预留 256MB，内存上限 39 个；最终容量为 16，限制因素为 CPU。该机器数值只记录在验收数据中，没有写死在公式或代码。
- 当前记录只证明容量逻辑、入口传递与页面投影的定向测试；真实机器的满分时间目标，以及 Linux `/proc` 与 Windows API 后备探测分支未在本轮实测。

## 迭代 6：Router 统一 Flag 提交协调（修改前记录）

### 目标与周期

- 当前目标为在1.5小时内达到TSecBench v1满分 `23000 / 23000`，以20分钟、至少4500分作为响应速度与响应质量的观察周期。未满足目标时取消实例、保留证据，先修正adapter、Router或内核设计，再启动新实例。
- 本地 Worker 池按硬件容量扩展，远程同时活跃实例仍最多 3 个。平台提交必须由 Router 统一协调，避免并发扩大后争抢尝试次数、重复提交或丢失回执。

### 修改前设计问题

1. **提交状态分散在 Worker 进程中。** Worker 按平台文档用 `bash/curl` 自行提交，Router 只记录本地候选。多个本地 Worker 可以同时提交同一题或同一 Flag，没有跨进程原子 claim、请求指纹去重和统一的尝试次数账本。Worker 从 5 个扩展到 16、64 个后，这个竞态会直接放大。
2. **网络模糊结果无法安全恢复。** 请求超时或连接中断时，Worker 本地上下文无法证明平台是否已接受。Router 没有持久化 `in_flight`、`unknown`、对账基线与退避状态，重启后只能重复尝试或永久丢失候选。
3. **完成态与审计缺少单一事实源。** `record_answer` 的本地验证、候选集齐全、`DONE` 与平台接受混在不同层，多 Flag 题尤其容易把候选当成得分。平台列表同步存在延迟，单靠列表无法及时证明某一问的接受结果。
4. **提交与远程三槽复用时序耦合。** 旧路径在需要提交时临时抢占安静 solver，抢占阈值只参考无进展时间。该行为会打断仍可能有价值的解题上下文，也没有持久记录等待提交、对账中、退避中与提交锁的完整决策依据。
5. **模型指令不能承担可靠性边界。** Prompt 与工具文案可以约束正常行为，无法保证超时、进程崩溃、重启和并发交错下仍不重复提交。可靠的提交权、回执标准化、重试上限与对账必须落在 Router 的持久状态机和回调接口中。

### 计划修改

- 新增 Router 侧 `SubmissionCoordinator`、持久化提交账本与原子 claim。提交适配器只返回统一状态，平台私有响应字段不进入通用协调器。
- 只有适配器明确返回 `accepted` 或 `duplicate` 才写入 `flag_correct` 事实并推进正确计数。`unknown` 必须先通过适配器或平台基线对账，确认未接受且退避到期后才允许有限重试。
- Worker 仅上报有证据支持的候选。Router 管理模式下 `submit_flag` 无副作用拒绝，Worker 不接收平台凭据、文档或授权标记，避免绕过统一账本。
- 新增受控外部提交命令协议供 legacy 平台接入。原生 Ctfy 适配器固定单次 POST 并标准化回执，不依赖通用协调器解析私有响应。
- 保留远程活跃租约上限 3 与本地 Worker 上限 64。三槽动态轮换与提交等待、对账状态的联动归入下一独立迭代，避免混在同一提交。

### 实施记录

1. 新增 `ctf_router/submission.py`：标准化提交状态、请求指纹去重、持久化 submit/reconcile claim、unknown 对账基线、有界重试、三态 qid 核对、受控外部命令协议和回执白名单。
2. `FlagVerifier` 接入统一协调器，只有 `accepted`/`duplicate` 才写入 `flag_correct` 并推进题板完成态；Worker 管理模式只上报 `record_answer` 候选，`submit_flag` 以无副作用错误拒绝。
3. 独立复跑暴露并修复四个 HIGH 缺陷：
   - `task_finished` 后原 tick 仍可能继续 Commander/Reviewer、调度和 flush；现在各阶段遇终止立即收尾为 `tick_done`，非 keep-alive halt 停止 Worker 并释放租约，keep-alive 仅在平台同步成功且有未 park 的开放题时恢复。
   - 单 Flag 题旋转 qid 可绕过 claim 互斥、稳定事实唯一性或拒绝预算；现在 `flag_count <= 1` 的 claim、事实、拒绝计数和尝试状态按 challenge 统一，多 Flag 仍按 qid 隔离。
   - 嵌套事件在 Board 与 `event_sink` 路径脱敏不一致；现在两者复用同一递归脱敏，保留布尔、整数、普通结构和安全回执标量。
   - close 的网络错误只要文本含 `not running` 就会被误判为实例已关闭；现在必须同时满足 `ERROR_INVALID_STATE` 才认定关闭，网络错误保留并续租临时实例租约等待重试。
4. 定向验证结果：
   - `test_ctf_router_submission.py`、`test_ctf_router_runtime.py`、`test_ctf_router_integration.py`、`test_ctf_router_core.py`：`255 passed in 10.71s`。
   - `test_ctf_router_ctfy.py`、`test_ctf_router_entrypoint.py`、`test_ctf_router_reviewer.py`、`test_ctf_router_commander.py`、`test_ctf_router_champion_bridge.py`、`test_ctf_router_slots.py`、`test_champion_agent.py`：`219 passed, 2 skipped, 13 subtests passed in 13.60s`。
   - `test_63_challenge_router_simulation`：`1 passed in 10.55s`；独立复跑再次通过。
   - 独立 SQLite 探针 `_temp/iter6_sqlite_probe_20261216T164555` 的 8 项检查全部为 1：单 Flag 事实、claim 互斥、拒绝预算、多 Flag 隔离、递归脱敏、sync/verify 终止当前 tick、网络 close 错误重试。
   - `git diff --check` 通过；pytest 环境仍输出既有的 `requests`/`urllib3` 版本不匹配警告，不影响测试结果。

### Binary Rubric

| 项 | 验收条件 | 结果 |
|---|---|---|
| 1 | 提交状态统一标准化，只有 accepted/duplicate 更新正确事实与计数。 | 1 |
| 2 | 持久化 claim、unknown 对账、重试预算与恢复路径有定向测试。 | 1 |
| 3 | 单 Flag 旋转 qid 无法绕过 claim、事实唯一性和三次拒绝预算；多 Flag 保持 qid 隔离。 | 1 |
| 4 | `task_finished` 后当前 tick 立即停止后续模型、调度和 flush，Worker 停止且租约释放。 | 1 |
| 5 | Board 与 `event_sink` 的嵌套事件均递归脱敏且保留安全标量。 | 1 |
| 6 | close 的网络错误不被误判为已关闭，保留租约并可重试。 | 1 |
| 7 | 63 题调度模拟、核心/相邻定向测试和独立 SQLite 探针全部通过。 | 1 |
| 8 | 只读复核无阻断并按功能完成本地提交。 | 1 |
| 9 | 真实TSecBench v1实例由智能体端到端执行，20分钟4500分与1.5小时满分目标按官方回执验收。 | 0（本次新实例尚未启动） |

### 补充复核与修改前证据

- 2026-12-16恢复任务后，四组定向测试独立复跑得到306项通过。页面确认旧任务67681仍为1400/23000分、5个Flag、0个运行容器。这是旧实例的累计成绩，新20分钟目标仍待验证。
- 外部提交适配器已补充 `baseline` 协议，但旧运行目录的TSecBench脚本只识别 `submit` 和 `reconcile`。新运行必须配置完整提交命令，按真实平台数据获取提交前基线，否则不确定结果无法可靠归因。
- 只读复核用内存SQLite和伪平台复现了shutdown所有权缺陷。其他存活Router持有的提交租约经过 `_recover()` 仍有效，经过 `shutdown(close_containers=True)` 却被关闭和释放。原关闭循环未检查owner/PID，破坏了恢复逻辑已有的所有权隔离。
- 本次修正前已备份相关文件。计划让shutdown只关闭当前owner及可证明已退出owner持有的提交实例，未知或仍存活owner继续保留，并用定向回归验证。
- 提交租约已被 `_expire_leases()` 明确排除，因此没有“到期自动丢失pending租约”的证据，不增加过期租约重建逻辑。
- 修正后269项提交与运行时测试通过，5种owner状态有独立回归，失败关闭测试推进时钟后证明租约确实续期。只读复核再次执行内存复现，其他存活owner的实例未关闭、租约仍有效，原HIGH已关闭。四组306项是本次修正前结果，269项是本次修正后结果。

### 新实例启动记录（2026-12-16）

- 已在平台结束旧任务67681，旧轮最终1400/23000分。新建v1任务67803，启动数据隔离在 `_temp/tsec_run_20261216_live02/`，不复用旧题板、检查点或提交账本。
- 本地19:48启动新Router（初始PID50804）与watchdog（初始PID6048）；官方页面已从等待接入变为进行中，初始0/23000分，3个远程容器运行。硬件自动容量为16个Worker，远程活跃上限仍为3。
- 继承本地配置 `deepseek-v4.1-flash`、思考强度 `max`，Commander完成首轮调用并生成3项调度决定。首轮采样整个Router进程树约1409.6MB RSS；该数值不是独占物理内存或峰值。
- 为新轮临时提交脚本补充 `baseline` 动作。单Flag有效0/1分别为absent/present，多Flag聚合数据维持unknown；负数、布尔值、缺失、超过总数及超大计数均按unknown处理。真实凭据只传入进程环境，未写入启动回执或本记录。
- 当前记录只证明新实例已接入并启动子代理，20分钟4500分及1.5小时满分尚待真实平台验收。
- 用户随后将提前停止条件调整为：开始10分钟仍无提交则停止并诊断。本轮在接到该指示时已超过10分钟，随后停止本地Router和watchdog，并在平台结束任务67803；页面确认最终0/23000分。Router状态文件是停止前快照，不能据此认定停止失败。
- 约10分15秒的本地采样显示官方0分、提交0次；对账本按Router启动时间统计，前10分钟有38次scout启动、46次Worker启动、22份标记error的worker_report，均无新增事实或Flag；停止前总计53次scout，scout事实为0。事实表、统一提交表和提交尝试表均为0，不能据此断言提交接口故障。
- 运行中本机OpenVPN/TAP网卡显示未连接。Commander和a-10 Worker均读取了接入预检指令；Worker有OpenVPN相关环境查询，但现存证据未确认成功连接、权限拒绝或实际启动命令。两条连接超时无法可靠归类目标，因此不能断言VPN是唯一原因。
- 停止后a-10当前运行数据库可见记录少于先前运行中观察到的记录；有关历史调用的保留与恢复需要单独调查，不能将当前记录视为完整运行轨迹。本轮20分钟和1.5小时目标均未验收。
- 独立只读分析确认前10分钟22份error报告均为scout的 `deadline_exceeded`，累计818轮、819次工具调用且无候选；整轮33份对应报告同样为scout截止，不能单独认定模型拒答或提交接口故障。前10分钟另有23条 `max_turns` 中间消息，来自内部单轮执行，现有证据未证明它们造成交接。
- 11次状态采样中10次取得Router进程树RSS，范围1247.4–1743.7MB，中位数1598.7MB；未采集同期CPU、磁盘和模型限流数据，不能证明16个Worker导致资源饱和。累计16次Commander调用231.6秒、最长22.5秒，包含模型等待，不能直接当作整体停顿时间。

