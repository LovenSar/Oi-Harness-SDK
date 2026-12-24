# 发布验收门槛

本文固定当前仓库可执行的发布前检查、真实环境验收项和记录要求。仓库内脚本只覆盖离线源码、合成输入和本机进程演练。任何脚本都不设置生产验收通过标志，离线通过也不代表真实模型、真实平台、镜像运行和长时间负载已经验证。

## 1. 离线源码检查

在仓库根目录依次执行以下命令。未以可编辑方式安装源码包时，给 `offline_acceptance` 加上 `PYTHONPATH=harness/src`。

```bash
PYTHONPATH=harness/src python -B -m harness.tools.offline_acceptance
python harness/tools/arch_guard.py
python harness/tools/deployment/validate.py
python harness/tools/verify_package.py
python -m pytest harness/verification/tests -q
python -m pytest harness/knowledge/knowledge_engine/tests -q
```

### 1.1 离线验收报告

`offline_acceptance` 输出 JSON 报告，字段 `schema_version` 为 1，`fixture_mode` 为 `synthetic_offline`。报告包含八个二值等级，`passed` 为 1 仅当全部等级为 1，`p0_passed` 只检查 `harness`、`tool_execution`、`verification`、`evidence_chain` 和 `long_running_state` 五项。未通过时退出码为 1，仍输出完整报告。

| 等级 | 检查内容 |
| --- | --- |
| `harness` | 运行时、事件、预算、恢复和任务状态合成检查 |
| `tool_execution` | 工具校验、执行、结果提交和失败路径检查 |
| `rag` | 合成 Markdown 手册、SQLite FTS5 检索、快照换版和索引比较 |
| `planning` | 合成证据回放中的候选处理完整性 |
| `multi_agent` | 真实多子会话派发的串行与并行 p50、p95 和加速比 |
| `verification` | 合成回执与证据回放检查 |
| `evidence_chain` | 合成证据快照、来源记录、已确认事件和待复核清单 |
| `long_running_state` | 会话状态、归档、恢复和完整性检查 |

报告中的 `external_checks` 固定记录 `operating_system_isolation`、`real_model`、`pdf_ocr`、`live_platform` 和 `production_load` 为零，这些项目不在离线报告内判定。默认对每个计时阶段采样 11 次，`--samples N` 可取 5 至 100。`--manuals` 只运行手册和索引检查，`--blue-only` 只运行证据回放，两者不能同时使用。

`multi_agent` 使用真实派发路径的 `cooperation.dispatch`。报告同时保留按来源分组的回放一致性 `cooperation.identical_reports` 和计时数据，但该等级只按派发加速比判定。

### 1.2 源码门禁和架构约束

`harness/tools/deployment/validate.py` 执行两项 `unittest discover` 测试套件、排除指定目录后的 Python AST 语法检查、`.sh` 文件的 `bash -n` 语法检查。发现 Docker 时追加 `docker compose --env-file .env.example --profile build config --quiet`，未发现 Docker 时把 `docker-acceptance` 记为 `unavailable`。必需项为 `core-tests`、`knowledge-tests`、`python-syntax` 和 `shell-syntax`。所有必需项通过且没有检查为 `failed` 时 `offline_passed` 为真并退出 0，报告固定写入 `verification/validation.json`，各项日志写入 `verification/<name>.txt`，`production_accepted` 始终为 `false`。

`harness/tools/arch_guard.py` 检查内核隔离、内核领域标识泄漏、旧调用冻结、裸 `urllib` 调用、裸 `sqlite3.connect`、硬编码平台提交端点以及文档和 CI 引用。默认运行全部规则并返回 0 或 1，可用 `--root`、`--json` 和 `--rule` 限定范围和输出。

`harness/tools/verify_package.py` 不接收参数，对照根目录 `MANIFEST.json` 校验文件集合和 SHA-256，报告 `changed_or_missing` 与 `unexpected`，不一致时退出 1。`harness/tools/deployment/build_source_package.py <destination>` 在不覆盖已有目录的前提下生成交付目录，并按同一遍历规则写入该目录的 `MANIFEST.json`。根目录清单使用相同 schema 校验当前源码。修改文件后需要更新对应清单再运行校验，不应删除清单检查。运行数据、本地知识构建产物和临时目录不进入清单。

### 1.3 本机崩溃演练

```bash
python harness/tools/deployment/crash_probe.py
```

脚本运行 `atomic_before_replace`、`atomic_after_replace` 和 `state_lock` 三个场景。每个场景在真实子进程中到达持久化边界后终止进程，再用两个独立进程检查结果一致。报告默认写入 `verification/crash-recovery.json`，包含 `passed`、`production_accepted`、`physical_power_loss_tested` 和 `docker_tested`。全部场景通过时退出 0。它不测试物理断电、Docker 或外部服务。

## 2. 镜像构建

根 `Dockerfile` 构建 CTF 工具镜像，基础镜像为 `ubuntu:22.04`，默认工作目录为 `/ctfy/work`，运行用户为 `agent`，入口为 `/app/agent.py`。构建前需要先生成 `knowledge_local/corpus/`、`knowledge_local/index/knowledge.sqlite` 和 `knowledge_local/manifest.json`。`compose.yaml` 只定义 `champion-image` 一个 `build` profile 服务，镜像默认名为 `local/lovensar-agent:1.0.0-rc2`，可用 `REGISTRY` 和 `VERSION` 覆盖。

```bash
python harness/tools/kb/kb_build.py --out knowledge_local
docker compose --env-file .env.example --profile build config --quiet
docker compose --profile build build --pull
```

仓库不提供镜像运行冒烟脚本，也不提供完整部署编排。镜像构建成功只证明 Dockerfile、依赖和输入文件可构建。发布前还需在隔离环境启动镜像，核对知识索引存在、运行用户权限、工作目录、环境变量和容器内不存在长期平台凭据。镜像运行验收必须单独记录，不能使用合成离线报告代替。

## 3. 真实模型与真实平台

以下项目需要手动执行并保存原始证据，当前离线检查不覆盖。

- 按[验证规格](VERIFICATION_RUBRIC.md)运行真模型冒烟、崩溃注入和长程运行。冒烟和长程脚本固定使用真实模型端点，崩溃注入使用真实子进程和真实 SQLite 存储。运行目录、退出码、响应、数据库、事件序列和汇总 JSON 需要保留。
- 使用授权测试题和平台账号联调 CTF Router 与 Worker。核对题目同步、实例启动与释放、Worker 结果文件、平台响应、候选提交、回执记录、超时取消和恢复对账。`result.json` 和 `flags.json` 不是平台回执，回执以 Router 数据库记录的实际平台响应为准。
- 验证 `CTF_ROUTER_MANAGED_SUBMISSION=1` 与未启用两条路径。启用时由 Router 的 `verifier.py` 和 `SubmissionCoordinator` 统一提交并记录回执，未启用时本地会话按平台文档调用接口。两条路径均需确认 Worker 不接收平台 token 和平台凭据。
- 检查平台成功、部分成功、重复提交和失败响应，检查实例与容器在正常结束、取消和超时后的回收情况。未完成的外部效果保持待对账状态，不写成成功。

## 4. 真实部署、恢复与负载

仓库不提供生产部署、生产备份恢复或长程负载脚本，以下项目需在真实测试环境执行并留存日志。

- 使用交付包在独立主机构建并启动镜像，核对镜像 ID 或 digest、知识索引计数、文件权限、环境变量、挂载和网络策略。
- 执行一次真实数据备份并恢复到独立空环境，核对数据库完整性、会话、任务、回执和恢复后的幂等行为，确认不会自动重复执行已经完成的外部提交。
- 在真实模型和真实平台上执行持续运行。记录磁盘增长、内存、模型调用与 token、工具调用、失败类别、重复提交、实例和容器回收、日志轮转和退出原因。具体时长和阈值按测试目标预先记录。
- 注入模型限流和服务错误、网络中断、磁盘只读或满、进程终止、实例重启和运行中取消。检查恢复路径、待对账状态、取消传播和资源回收。本版本没有生产吞吐量或可用性 SLO，不填写未经测量的指标。

## 5. CI 边界

`.github/workflows/verify.yml` 包含以下任务。

| 任务 | 触发器 | 内容 |
| --- | --- | --- |
| `offline` | push、pull request、手动 | 校验清单、安装依赖、运行 `arch_guard`、构建知识库并运行基准和消融、运行 `validate.py`、上传 `verification/` |
| `oi-sdk-smoke` | push、pull request、手动 | 在仓库外安装并导入全部 `oi_core` 模块 |
| `test` | push、pull request、手动 | 在 Ubuntu、macOS、Windows 上用 Python 3.11 运行两套 pytest |
| `docker` | 手动且勾选 `docker_acceptance` | 校验清单后执行 `docker compose --profile build build --pull` |
| `formal-specs` | 手动 | 下载校验后的 TLC 和 Alloy，检查 `harness/verification/specs/` 下的规格 |

CI 不运行真实模型、真实平台或长时间负载。`docker` 任务只构建镜像，不启动容器，不生成运行验收报告。形式规格检查结果也不替代功能、恢复和负载验收。

## 6. 发布记录

发布记录至少包含提交标识、模型端点和模型名称、知识库构建计数、离线验收报告、测试和门禁日志、镜像 ID 或 digest、平台联调结果、恢复演练结果、持续运行结果以及未解决项。每项失败或缺失都要保留在记录中。只有真实模型、真实平台、镜像运行、恢复和负载证据全部完成时，才能由人工记录生产验收结论。脚本中的 `production_accepted` 字段保持 `false`，不得手工改为 `true` 代替验收。
