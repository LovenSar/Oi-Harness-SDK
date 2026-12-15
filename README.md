# Oi-CTF-Harness

Oi-CTF-Harness 是面向独立 Linux Docker 主机的研究工作台与 CTF 任务编排系统。工作台持久保存项目、证据、预算和研究记录；网关排队执行任务；代码与解题工具运行在短生命周期容器中；底层运行时由领域无关的 `oi-sdk`（`oi_core`）执行内核驱动。

**交付版本：Oi-CTF-Harness `1.0.0-rc2` / `oi-sdk` `0.2.0`。源码已完成 PR 1–7 架构对齐、统一传输层重构与离线回归；真实镜像构建、平台联调、恢复演练和长期稳定性验收仍待执行。** 当前环境没有 Docker，不能把离线测试等同于生产验收。

## 三轨版本（Versioning）

仓库通过 [`harness/src/oi_core/versions.py`](harness/src/oi_core/versions.py) 与 `pyproject.toml` 维护统一的三轨版本声明（可经 `oi_core.version_info()` 读取）：

| 轨道 | 标识 | 当前版本 | 来源 |
| --- | --- | --- | --- |
| SDK 内核 | `SDK_VERSION` / `oi-sdk` | `0.2.0` | `pyproject.toml`、`harness/src/oi_core/__init__.py`、`harness/src/oi_core/versions.py` |
| 整套 Harness | `HARNESS_VERSION` | `1.0.0-rc2` | `harness/src/oi_core/versions.py` |
| 持久化/协议 Schema | `SCHEMA_VERSIONS` | `runtime_store=10`、`manifest=1`、`checkpoint=1` 等 | `harness/src/oi_core/versions.py` 与各存储/契约常量 |

## 架构与目录

```mermaid
flowchart TB
    subgraph L1["运行内核层（oi-sdk / oi_core，零领域依赖）"]
        K["oi_core/engine/ · contracts.py · policy/ · tasks/ · verifier.py"]
        S["oi_core/storage/ (SQLite WAL, schema v9) · observability/"]
        T["oi_core/transport/ (httpx>=0.27 · orjson>=3.10 · SSE)"]
    end
    subgraph L2["领域适配层（adapters / agent_runtime）"]
        A["adapters/ctf/ · agent_runtime/domains/ · 领域工具与提交适配器"]
    end
    subgraph L3["编排与工作台层（Harness）"]
        H["gateway.py · cortex.py · champion_agent.py · main.py · brain/aovs/"]
        C["tools/ (arch_guard.py · local_harness.py · web_chat/) · harness/tools/kb/ · harness/verification/bench/"]
    end
    H --> A --> K
    K --> S
    K --> T
    H --> T
    C --> K
```

| 路径 | 用途 |
| --- | --- |
| `harness/src/oi_core/` | 领域无关执行内核（`oi-sdk` `0.2.0`）：轮次循环、契约、权限、SQLite 状态账本、可观测性、`httpx`+`orjson` 传输层与版本声明 |
| `harness/src/adapters/`、`agent_runtime/` | 领域适配器与兼容层（CTF 路由器/工具/提交适配器等） |
| `brain/aovs/` | 工作台、研究引擎、网页界面、预算、证据、无人值守调度 |
| `gateway.py`、`cortex.py` | 任务状态、恢复、持久图谱、平台回执 |
| `agent_broker.py`、`champion_agent.py` | 有限任务授权、模型代理、核心运行时入口与薄装配 |
| `tools/` | 架构棘轮门禁（`arch_guard.py`）、本地测试桩（`local_harness.py` / `web_chat/`） |
| `harness/verification/bench/` | 离线消融与性能基准（`ablation.py`、`loop_perf.py`、`kb_benchmark.py`、`kb_ablation.py`） |
| `harness/verification/specs/` | TLA+ 与 Alloy 形式化模型及验证日志 |
| `compose.yaml`、`deployment/` | 唯一生产部署入口，构建/发布/备份/恢复工具 |
| `harness/tools/kb/` | 知识库构建、索引、查询及检索评测 |
| `harness/knowledge/`、`vendor/` | 技能资料和镜像构建资源，已随源码保留 |
| `harness/verification/tests/`、`brain/tests/` | 核心、工作台、协议、恢复、传输、知识检索与架构门禁回归 |
| `harness/examples/` | 可脱离模型服务运行的最小领域适配器示例 |
| `harness/docs/` | 运维、架构、开发入口、修复报告和验收要求 |
| `MANIFEST.json`、`verify_package.py` | 交付文件哈希；检测遗漏或意外修改 |
| `verification/` | 在交付目录重新运行的验证结果，不作为程序输入 |

旧启动脚本、旧报告、缓存、真实密钥和运行数据库不进入这个交付目录。功能所需的研究示例位于 `brain/examples/`，其中历史材料有明确标签，不代表本版验证结果。

传输层统一基于 `harness/src/oi_core/transport/`（`httpx>=0.27` 连接池客户端、`orjson>=3.10` 编解码与有界 SSE 解析），生产代码禁止裸用 `urllib.request.urlopen`。

仓库内运行 Harness 前，先执行 `python -m pip install -e .`（源码位于 `harness/src/`，独立 SDK 仅安装 `oi_core`；仓库内适配器通过 `harness/src` 加载）。本地网页对话可用 `python main.py` 启动，默认端口为8766。启动时会结束旧网页实例及其路由器后台，也会强制结束占用所选端口的其他进程；清理失败时启动会报错，不会自动切换端口。网页控制台退出时会停止 watchdog、Router 和仍在运行的 Worker。可加 `--keep-router` 让 Router 继续运行。

一次性文本任务通过同一个本地会话入口运行：`python main.py run --prompt-file task.txt --domain programming`。也可直接运行 `python main.py task.txt --domain programming`。文件按 UTF-8 读取并作为一条 `RunRequest` 交给共享 `TaskDriver` / `AgentRuntime`；运行结束后进程退出。领域工具和权限由 `--domain` 选择，当前支持 `ctf` 与 `programming`。一次性任务默认不启动 CTF Router；需要时显式传入 `--router auto` 或 `--router on`。标准输出末尾的 `[run_result]` JSON 报告 `runtime_status`，表示运行循环是否结束，不代表领域目标已被独立验收。

### 中文终端界面

在仓库根目录安装可选依赖 Textual，先用离线场景检查内核，再打开对话界面。

```bash
python -m pip install -e ".[tui]"
python main.py --tui --scenario basic
python main.py --tui
```

首次发送消息时连接模型。可用 `OI_WEB_BASE_URL`、`OI_WEB_MODEL` 和 `OI_WEB_API_KEY` 配置现有模型适配器。默认工作区按会话隔离，`--workspace` 可指定工具访问目录。每次写文件、执行 Shell 都需要单独审批。**Shell 直接在宿主机运行，工作目录不提供沙箱隔离。**

```bash
python main.py --tui --workspace ./my-workspace --model MODEL_NAME --context-window 32000 --compact-budget 16000
```

按 Enter 换行，Ctrl+S 或 Ctrl+Enter 发送，Ctrl+C 请求中止，Ctrl+Q 退出。F1 至 F5 依次切换对话、时间线、预算、上下文和日志。输入 `/help` 查看命令。

- `/new`、`/sessions`、`/model` 用于管理会话和选择模型。
- `/scenario` 打开离线场景列表。可直接运行 `basic`、`tools`、`compaction`、`retry`、`budget`、`approval`、`cancel`、`failure`、`task_resume`、`reconciliation`。脚本模型与模拟工具驱动真实内核，后两个场景还会运行任务驱动器。
- `/trace` 展示事件时间线。`/logs level:WARN` 过滤告警，`/logs task:task-1 generation:2` 按任务与代次筛选并联看关联运行；`/context` 和 `/budget` 查看窗口与预算。`/stop` 请求中止。
- `/debug on` 开启本进程的脱敏内容预览，`/debug off` 关闭并清除预览。`/export` 将诊断字段导出为 JSONL。原始 SQLite 账本仍保留运行历史，可能含有消息和工具原文，请勿直接对外分享。

真实会话账本位于 `_temp/tui/sessions/<会话 ID>/journal/runtime.db`。用以下命令只读查看已有账本。

```bash
python main.py --tui --inspect /path/to/runtime.db
```

`AgentRuntime` 默认记录详细诊断事件。需要比较额外写入成本时，可在构造运行时传入 `diagnostics=False`。原有事件仍按账本策略保存。查询时可向 `runtime_trace_page` 传入 `run_id` 和 `from_start=True`，从指定运行的首条事件向后分页。

`TaskDriver` 默认记录任务代次、续跑计划、工作单元 CAS 结果及固定阶段异常诊断；关闭时传入 `TaskDriver(..., diagnostics=False)`。任务级事件使用空 `run_id`，真实运行关联事件保留实际 `run_id`，并由同一事件账本提供 TUI 时间线、任务/代次过滤和脱敏 JSONL 导出。此开关只控制 `TaskDriver` 的诊断写入，不会改变 `AgentRuntime` 自身的 `diagnostics` 设置。

## 快速开始

目标：Linux x86_64、Docker Engine 26+、Compose 2.24+、Python 3.12。构建机运行离线验证还需要 Node.js 和 Bash，缺少必要验证工具会阻止构建。推荐独立主机；初次构建工具镜像需要较多磁盘和外网下载能力。该交付尚未验证 ARM 或 rootless Docker。

```bash
python3 deployment/release.py init
python3 deployment/release.py set-secret research_api_key
python3 deployment/release.py set-secret solver_api_key
python3 deployment/release.py set-secret platform_token
```

编辑 `.env` 中的仓库、版本、比赛 ID 和解题模型配置。研究模型配置在 `brain/deployment/profiles.json`，必须与研究密钥对应；它与解题模型使用两个独立密钥文件。样例模型参数需要按账号实际能力核对。初始化会自动生成独立网关令牌。本地直接运行 `champion_agent.py` 时会自动读取仓库根目录的 `.env`；至少填写 `LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL`，已有的进程环境变量优先于文件值。

开发/构建机器：

```bash
python3 deployment/release.py build
# 先完成 harness/docs/RELEASE_ACCEPTANCE.md；登录自己的镜像仓库后：
python3 deployment/release.py push
```

部署机器：

```bash
python3 deployment/release.py pull
python3 deployment/release.py up
python3 deployment/release.py access
```

`access` 显示带管理令牌的地址，仅自己使用。默认管理页面只发布到宿主 `127.0.0.1:8765`；远程操作使用 SSH 端口转发。启动不会自动创建付费任务。首次使用先运行离线演示、设置模型并做小预算联调，再启用托管。

`build` / `pull` 记录三个应用镜像和计算沙箱镜像的身份。`up` / `push` 会核对该记录，镜像缺失、标签漂移或旧版锁文件会被拒绝；启动时固定实际镜像 ID。镜像身份记录不代表生产验收通过。

## 验证与维护

内核可作为 `oi-sdk`（`0.2.0`）本地安装（`python -m pip install -e .`），仅包含 `oi_core` 包（依赖 `httpx>=0.27`、`orjson>=3.10`）。

运行完整测试前执行 `python -m pip install -r requirements-dev.txt` 安装测试依赖。

```bash
# L2 架构棘轮门禁（oi_core 隔离/零域泄漏/零裸 urlopen/agent_runtime 冻结/CI 引用）
python3 tools/arch_guard.py
ruff check tools/arch_guard.py

# 包完整性、离线验收与发布维护
python3 verify_package.py
python3 deployment/validate.py
python3 deployment/release.py status
python3 deployment/release.py backup /absolute/path/to/new-backup
```

### 知识库独立构建与离线基准

```bash
# 独立构建本地语料与 SQLite FTS5 混合双语索引（无外部 SlowDatabase_AB 时自动回退仓库内 knowledge/）
python3 harness/tools/kb/kb_build.py --out knowledge_local

# 知识库检索四象限评测与防泄漏四臂消融
python3 -m bench.kb_benchmark --auto-build
python3 -m bench.kb_ablation --mock
python3 -m bench.kb_ablation --auto-build

# 运行时热路径微基准与 5 因子 SDK 消融
python3 harness/verification/bench/loop_perf.py
python3 -m bench.ablation --quick
```

备份会短暂停止服务，恢复原先运行的服务。恢复要求空数据卷，并暂停恢复后的自动授权。详细步骤见 [运维手册](harness/docs/OPERATIONS.md)。

- [架构与权限边界](harness/docs/ARCHITECTURE.md)
- [智能体工作架构与知识库联动](harness/docs/AGENT_ARCHITECTURE.md)
- [智能体能力升级计划](harness/docs/AGENT_UPGRADE_PLAN.md)
- [智能体回归基线](harness/docs/AGENT_BASELINE.md)
- [工作台任务分页 API](harness/docs/API.md)
- [本轮问题与修复](harness/docs/AUDIT.md)
- [发布验收清单](harness/docs/RELEASE_ACCEPTANCE.md)
- [第三方构建资源](harness/docs/DEPENDENCIES.md)
- [智能体项目概览（开发用）](harness/docs/AGENT_OVERVIEW.md)
- [开发目录规则草案（尚未启用自动分层）](harness/docs/development/COMPONENTS.md)
