# Oi-CTF-Harness 运维手册

当前仓库没有常驻的部署栈。可运行的入口是本机 Web 控制台、单次命令行和 CTF Router；根目录 `Dockerfile` 与 `compose.yaml` 只用于构建 CTF 工具镜像。

## 本机 Web 控制台

在仓库根目录执行：

```bash
python main.py
```

默认监听 `127.0.0.1:8767`，工作区为 `_temp/web_chat`，启动后自动打开浏览器（`--no-browser` 关闭）。常用参数：

- `--host`、`--port`：监听地址与端口；同一端口由 `_temp/web_chat-<端口>.lock` 防止重复实例。
- `--workspace`：工作区目录；`--approval` 开启写文件与 shell 工具的审批，默认关闭即全部允许。
- `--model`、`--base-url`、`--reasoning`、`--context-window`（默认 32000）、`--compact-budget`（默认 16000）：模型与上下文参数。未指定 `--model`/`--base-url` 时由适配器的 `resolve_default_config()` 决定；推理强度按 `--reasoning`、`OI_WEB_REASONING`、`LLM_REASONING_EFFORT`、`"max"` 依次回退；上下文与压缩预算默认值定义在 `harness/tools/cli.py` 的参数定义中。
- `--check`：只做依赖检查；`--status`：查看当前端口实例；`--stop`：停止实例并释放端口，固定强制释放锁。`--force/--no-force` 只控制启动前是否停掉旧实例，默认停掉，`--stop` 分支不读取该参数。
- `--worker-smoke`：启动五进程的 Worker 合成测试夹具。

Web 控制台包含对话、轨迹、日志和状态四个页签，不绑定平台令牌，不读取 `harness/docs/identity/` 下的文件。

## 单次命令行

```bash
python main.py "列出当前目录文件" --workdir _temp/my_test
```

直接传入提示词时无头运行一次：最终回答写入标准输出，工具轨迹、`[config]` 与 `[done]` 写入标准错误。真实实验和接入从 `SVIP_BASE_URL`、`SVIP_API_KEY`、`SVIP_MODEL_NAME` 读取模型配置，不把本地端点或具体模型写成默认 backbone。运行成功退出码 0，运行失败为 1，参数、依赖或路径校验失败返回 2。不指定 `--workdir` 时在 `_temp/cli_chat/run-<时间>-<pid>` 创建独立目录。可用 `--prompt-file`、`--deadline-epoch` 覆盖输入与截止时间。

## CTF Router

在仓库根目录以 `harness/src` 为模块搜索路径运行：

```bash
PYTHONPATH=harness/src python -m adapters.ctf.ctf_router --help
PYTHONPATH=harness/src python -m adapters.ctf.ctf_router --dry-run
```

- 未提供平台地址或令牌时自动进入 dry-run，只读取本地 SQLite 看板（默认 `ctf_router.sqlite3`），不访问网络。
- 真实模式必须提供 Worker 命令（`--command` 或 `CTF_ROUTER_WORKER_COMMAND`），不会使用隐藏默认值。
- 令牌只从环境变量读取：benchmark 平台默认 `BENCHMARK_TOKEN`，ctfy.io 默认 `CTFY_TOKEN`，可用 `--token-env` 指定。令牌不写入日志或事件。
- 平台地址指向 `ctfy.io` 或提供 `--competition-id` / `CTFY_COMPETITION_ID` 时使用 ctfy 模式，此时必须提供竞赛编号；否则使用 legacy 平台模式，Router 只同步题目与启停实例，不提交答案。
- 常用环境变量：`CTF_ROUTER_DB`、`CTF_ROUTER_STATUS`、`CTF_ROUTER_ONLY`、`CTF_ROUTER_WORKER_COMMAND`、`CTF_ROUTER_SUBMISSION_COMMAND`。完整参数与看板口径见 [CTF_ROUTER_GUIDE.md](CTF_ROUTER_GUIDE.md) 与 [CTF_ROUTER_IMPLEMENTATION.md](CTF_ROUTER_IMPLEMENTATION.md)。

Router 进程持有平台令牌，并在启动 Worker 时设置 `CTF_ROUTER_MANAGED_SUBMISSION=1`；Worker 通过 `record_answer` 上报候选，由 Router 提交并记录回执。停止 Router 即结束调度，已记录的平台实例与回执保留在 SQLite 看板中。

## CTF 工具镜像

镜像构建依赖本地产物 `knowledge_local/`，先生成再构建：

```bash
python harness/tools/kb/kb_build.py --out knowledge_local
REGISTRY=local VERSION=dev docker compose --profile build build champion-image
```

`compose.yaml` 的 `champion-image` 服务位于 `build` profile，只调用根目录 `Dockerfile` 构建 `${REGISTRY:-local}/lovensar-agent:${VERSION:-1.0.0-rc2}`，不启动容器。构建前确认 `harness/tools/vendor/` 下存在 `Dockerfile` 引用的归档（`radare2.deb`、`rsactftool.tgz`、`SecLists.tgz` 等，清单见 [DEPENDENCIES.md](DEPENDENCIES.md)），这些大文件不在 Git 中。镜像内工具与环境变量的说明见 `Dockerfile` 与环境变量注释。

`harness/tools/deployment/` 下另有面向外部比赛运行环境的容器与控制脚本（`Dockerfile.oi`、`oi-self.service`、`oi-engine`、`oi_self_commander.py`、`tsec_commander.py`），它们依赖外部镜像与宿主环境，不属于本仓库源码构建链。

## 校验与维护

```bash
python harness/tools/arch_guard.py
python -m pytest harness/verification/tests --collect-only -q
python harness/tools/verify_package.py
```

`verify_package.py` 对照根目录 `MANIFEST.json` 校验交付文件哈希。修改或删除已登记文件后，需要按 `harness/tools/verify_package.py` 的遍历结果重新生成 `MANIFEST.json`，再运行校验。运行数据与本地工作档案（`knowledge_local/`、`_temp/`、`logs/`、`backups/`、`docs/work/`）不进入版本库。

## 排障

- 端口被占用或实例异常：先 `python main.py --status`，必要时 `python main.py --stop`；不要直接删除锁文件绕过正在运行的实例。
- 单次命令行立即失败：检查模型端点是否可达、工作目录参数与密钥环境变量；退出码 2 通常是参数或路径问题。
- Router 退化为 dry-run 或报告缺少令牌：确认对应环境变量已导出，且 ctfy 模式提供了竞赛编号。
- 模型配置优先检查 `SVIP_BASE_URL`、`SVIP_API_KEY`、`SVIP_MODEL_NAME`，排查时可以显式传入 `--base-url` 与 `--model`。真实实验要记录 Prompt profile id、版本和模板哈希。
