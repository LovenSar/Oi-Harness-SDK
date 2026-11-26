
## 超长文件清单

- `champion_agent.py`（当前 1,750 行）：core 唯一运行入口与 CLI（`main`/`run_agent`/`_run_agent`/`_run_agent_core`/`_drive_ctf_task`）、adapter/注册表/平台客户端装配、检查点恢复与运行模式拒绝分支、领域服务槽默认实现；模型/工具/提示词/结果/限额/用量实现已迁入 `agent_runtime/`，本文件仅留委托薄包装。v1/v2 旧循环已裁撤，不再保留第二套运行路径。
- `gateway.py`（当前 1,390 行）：暂留 HTTP 路由、作业状态机、AOVS 事务收割、容器生命周期和可信平台回执处理。这些流程共同持有作业锁、平台断路器和运行目录边界；在 dispatcher 与平台客户端接口稳定前拆分，会让状态迁移分散到多处。CTF 历史核对逻辑在 `agent_runtime/domains/ctf_gateway_reconciliation.py`，作业状态转换仍由网关统一管理。
- `agent_runtime/domains/ctf_run_adapter.py`（当前 1,136 行）：CTF 领域 `TaskAdapter` 唯一实现。装配/调用恢复/模型执行器/工具分类/邮箱指令/停滞检查点/轮次收尾/结果归集共享同一组 ctx、services 与运行状态，拆分会把单一适配器状态机散到多处；无状态 helper 已按职责落在 `ctf_config`/`ctf_prompt`/`ctf_result`/`ctf_usage` 等相邻模块。
- `agent_runtime/domains/ctf_router/supervisor.py`（当前 3,201 行）：Router 的 sync/fill/poll/decide/verify/handoff/reap、median 目标、附件下载、beat-median 记账、Worker 重启上限、异步实例启动、本地题调度和提交槽借用共享同一组 tick 顺序与内存状态，拆分会把单一状态机拆到多个文件。无状态 helper 已移到 `agent_runtime/domains/ctf_router/supervisor_support.py`；外部进程存活与 Worker 进程树恢复逻辑已独立到 `agent_runtime/domains/ctf_router/watchdog.py`。后续只有在引入独立调度器或恢复器时才继续拆分。

## 按功能自动提交

每完成一个可单独评审的功能（一个行为、一处修复或一项契约）并通过该功能相关检查后，立即 `git commit`，再开始下一个无关改动。

1. 一次提交只包含这一个功能。不要把互不相关的改动捆在一起，也不要等整段会话结束再补交。
2. 提交说明第一行固定为本地时间（`YYYY-MM-DD HH:mm`，东八区）加一句 comment，说明这个功能做了什么、为什么。示例：`2026-10-04 14:04  Limit folder uploads before extraction fills the disk`
3. 不提交 `.env`、凭据、密钥、`logs/`、`_temp/` 和样本内容。不 `push`，除非用户明确要求。不用 `--no-verify`、force push 或 hard reset。
4. 新建 `AGENTS.md` 时必须带上这一节。子目录写入同一段短文，不要改成只指向根目录的一行。

# 智能体

这是你的起点，好好对待它。

## 首次运行
如果存在 `BOOTSTRAP.md`，按照它的指引弄清楚你是谁，然后删掉它。

## 会话启动
`AGENT.md`、`SOUL.md`、`IDENTITY.md` — 这些文件会帮助你了解你的配置、性格和权限

## 心跳
收到心跳轮询时，查看 `HEARTBEAT.md` 的任务清单。
**什么时候主动联系：** 重要邮件、日历事件快到了（<2小时）、发现有趣的东西、已经 >8小时 没说过话
**什么时候安静待着（HEARTBEAT_OK）：** 深夜（23:00-08:00）、主人明显很忙、没有新内容、刚刚检查过（<30分钟前）
**提示：** HEARTBEAT.md 保持小而专注。轮换检查项目，避免浪费 API。

## 工具和技能
技能提供专业能力。需要时查看对应的 `SKILL.md`。
**技能库：** `skills/` — 存放可用技能
**子智能体：** `agents/` — 嵌套子智能体配置

## 任务管理
在 `todo/` 中跟踪任务，保持有条理。

## 让它属于你
这是一个起点。随着你发现什么适合自己，加入你自己的习惯、风格和规则。
