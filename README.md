# Oi-CTF-Harness

Oi-CTF-Harness 是面向独立 Linux Docker 主机的研究工作台与 CTF 任务编排系统。工作台持久保存项目、证据、预算和研究记录；网关排队执行任务；代码与解题工具运行在短生命周期容器中。

**交付版本：1.0.0-rc1。源码已完成本轮修复与离线回归；真实镜像构建、平台联调、恢复演练和长期稳定性验收仍待执行。** 当前环境没有 Docker，不能把离线测试等同于生产验收。

## 目录

| 路径 | 用途 |
| --- | --- |
| `brain/aovs/` | 工作台、研究引擎、网页界面、预算、证据、无人值守调度 |
| `gateway.py`、`cortex.py` | 任务状态、恢复、持久图谱、平台回执 |
| `agent_broker.py`、`champion_agent.py` | 有限任务授权、模型代理、解题循环 |
| `compose.yaml`、`deployment/` | 唯一生产部署入口，构建/发布/备份/恢复工具 |
| `knowledge/`、`vendor/` | 技能资料和镜像构建资源，已随源码保留 |
| `tests/`、`brain/tests/` | 核心、工作台、协议、恢复和权限回归 |
| `docs/` | 运维、架构、开发入口、修复报告和验收要求 |
| `MANIFEST.json`、`verify_package.py` | 交付文件哈希；检测遗漏或意外修改 |
| `verification/` | 在交付目录重新运行的验证结果，不作为程序输入 |

旧启动脚本、旧报告、缓存、真实密钥和运行数据库不进入这个交付目录。功能所需的研究示例位于 `brain/examples/`，其中历史材料有明确标签，不代表本版验证结果。

本地网页对话可用 `python main.py` 启动，默认端口为8766。启动时会结束旧网页实例及其路由器后台，也会强制结束占用所选端口的其他进程；清理失败时启动会报错，不会自动切换端口。网页控制台退出时会停止 watchdog、Router 和仍在运行的 Worker。可加 `--keep-router` 让 Router 继续运行。

一次性文本任务通过同一个本地会话入口运行：`python main.py run --prompt-file task.txt --domain programming`。也可直接运行 `python main.py task.txt --domain programming`。文件按 UTF-8 读取并作为一条 `RunRequest` 交给共享 `TaskDriver` / `AgentRuntime`；运行结束后进程退出。领域工具和权限由 `--domain` 选择，当前支持 `ctf` 与 `programming`。一次性任务默认不启动 CTF Router；需要时显式传入 `--router auto` 或 `--router on`。标准输出末尾的 `[run_result]` JSON 报告 `runtime_status`，表示运行循环是否结束，不代表领域目标已被独立验收。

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
# 先完成 docs/RELEASE_ACCEPTANCE.md；登录自己的镜像仓库后：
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

内核可作为 `oi-sdk` 本地安装（`python -m pip install -e .`），仅包含 `oi_core` 包。

运行完整测试前执行 `python -m pip install -r requirements-dev.txt` 安装测试依赖。

```bash
python3 verify_package.py
python3 deployment/validate.py
python3 deployment/release.py status
python3 deployment/release.py backup /absolute/path/to/new-backup
```

备份会短暂停止服务，恢复原先运行的服务。恢复要求空数据卷，并暂停恢复后的自动授权。详细步骤见 [运维手册](docs/OPERATIONS.md)。

- [架构与权限边界](docs/ARCHITECTURE.md)
- [智能体工作架构与知识库联动](docs/AGENT_ARCHITECTURE.md)
- [智能体能力升级计划](docs/AGENT_UPGRADE_PLAN.md)
- [智能体回归基线](docs/AGENT_BASELINE.md)
- [工作台任务分页 API](docs/API.md)
- [本轮问题与修复](docs/AUDIT.md)
- [发布验收清单](docs/RELEASE_ACCEPTANCE.md)
- [第三方构建资源](docs/DEPENDENCIES.md)
- [智能体项目概览（开发用）](docs/AGENT_OVERVIEW.md)
- [开发目录规则草案（尚未启用自动分层）](docs/development/COMPONENTS.md)
