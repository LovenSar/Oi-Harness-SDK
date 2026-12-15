# Oi-CTF-Harness 发布验收门槛

> **退役说明：** 本文包含旧 AOVS/网关部署栈的发布验收口径，已退役服务验收仅作历史记录；当前源代码和 SDK 仍需真实验证。

版本 1.0.0-rc1 仅表示本轮源码候选交付。下列外部环境验证完成前，不标记“生产验收通过”。所有步骤应使用将要发布的同一套镜像 ID/digest。

## 离线源码

运行 `python -B -m tools.offline_acceptance` 输出八项二值分数和各项运行证据。任一项为 0 时退出码为 1，仍会输出完整 JSON。报告在内存中使用合成输入、固定响应和模拟工具。加 `--blue-only` 可单独输出蓝队回放，内容包含证据快照、原始记录、已确认事件与关联、待复核清单和四项分数。`ref` 对应报告 `source_records` 中的合成记录。

加 `--manuals` 可单独检查合成 Markdown 手册、SQLite FTS5 检索和快照换版。此项使用 Python 3.11 及以上版本的 SQLite 序列化接口。精确查找、BM25 与固定向量各自输出指标，PDF/OCR 另行验收。

全量报告默认对各阶段计时 11 次，使用 `--samples N` 可指定 5 至 100 次。内存指标为各阶段 Python 分配峰值。重复调用在单次内存运行内验证，回执和重开使用离线专用夹具。

`multi_agent` 一项度量真实的多智能体派发路径：报告的 `cooperation.dispatch` 记录串行与并行派发 4 个子会话的 p50/p95 与加速比，并行快于串行才记 1。按来源分工的蓝队回放不再参与该判定：同一证据快照按来源切分产生的报告完全相同，且把纯 Python 的分组步骤分给线程在 GIL 下恒慢于串行，两者都无法作为该分数的依据。分工回放的报告一致性仍记录在 `cooperation.identical_reports`。

操作系统隔离、真实模型、PDF/OCR、平台联调和生产负载见报告的 `external_checks`，需独立验收。

运行 `python harness/tools/deployment/validate.py`，确认所有必要项通过，阅读跳过项。Node.js、Bash 或必需前端文件缺失会使验证失败；无 Docker 环境仍可完成离线门槛，但不能获得生产验收。运行 `python harness/tools/verify_package.py` 检查交付完整性。源码有意修改后需要重新生成审计后的发布清单；不应以旧清单报错为由直接删除完整性检查。

## Linux Docker 与真实镜像

可先运行 `python harness/tools/deployment/crash_probe.py` 做本地进程故障演练，结果写入 `verification/crash-recovery.json`。它强制终止子进程后，用两次独立进程恢复检查原子文件、额度预扣、可信回执收割、数据锁、连接配置与密钥成对恢复，以及中断备份的旧档保留与临时文件回收。此演练不调用外部服务、不启动 Docker，也不能证明物理断电时存储设备缓存已落盘。

在独立测试主机上构建三个镜像，拉取 `python:3.12-slim`，执行（无需配置真实密钥）：

```bash
BINSHAO_DISPOSABLE_TEST_HOST=1 python harness/tools/deployment/docker_smoke.py
cd brain
AOVS_TEST_DOCKER=1 python -m unittest discover -s tests -p test_ctfy.py -v
```

smoke 使用独立 HTTP fixture，不调用真实服务。每次生成随机 `binshao-smoke-<随机值>` 项目、临时假密钥、三个独占数据卷和两个无外网的内部网络，不发布宿主端口。容器标签、网络和回收范围均绑定本次测试；不会使用正式栈的数据卷。它覆盖真实解题镜像、launcher、代理、平台回执入图、执行沙箱和网关重启持久性。结束时保存 `verification/docker-smoke.log` 并回收本次资源。仍要求独立测试主机，避免重型镜像与故障注入影响正式负载。

CI `.github/workflows/verify.yml` 默认执行离线回归，手动勾选 docker_acceptance 时执行完整镜像验收。构建工具镜像体积较大；CI 必须具备足够磁盘，且 checkout 中保留 vendor 资源。

smoke 还会停止测试服务，调用生产归档程序备份三个测试卷，再恢复到第二套随机空卷并启动。检查研究证据、图谱、回执及已完成任务保留；待执行任务不重放；研究任务暂停且调用数仍为零。两套资源均在结束时清理。脚本离线回归中的 SQLite/tar 检查不能代替此 Docker 演练的实际成功日志。

运行前核验并固定全部镜像的 `linux/amd64` 镜像 ID，包含应用、计算沙箱及 fixture；恢复栈继承同一身份。`verification/docker-acceptance.json` 记录这组 ID、逐项状态和起止时间，清理失败或检查未完成都不能标为通过。CI 同时保存该报告与日志。fixture 验收不包含真实平台和长期负载，因此该报告的 `production_accepted` 始终为 `false`。

## 平台与模型联调

使用授权的测试题及小预算：核对实际平台的成功/部分成功/already_solved 响应、实例状态、附件和释放行为。验证模型接口、参数、token 上限和超时。不要将 fixture 的协议兼容等同于真实账号联调成功。验证平台目标网络路径，特别是内部域名/VPN。

验证任务容器没有长期 API key、平台 token、管理 token 或 Docker socket；它只拥有当前任务短期令牌。取消、超时和网关强制退出后确认 Docker 子容器与平台实例都回收；未明确完成的外部效果必须显示为待核对/失败，不伪造成功。

## 备份恢复与负载

完成一次真实备份，将它恢复到另一台空卷测试主机；校验研究记录、图谱和回执，确认恢复后不会自动重复启动付费任务。旧主机先停止，避免同时使用平台实例。

至少 24—72 小时小额度持续运行，记录磁盘增长、内存、队列延迟、每日额度、日志轮转、实例泄漏、重复提交和容器退出次数。注入网络中断、模型429/5xx、只读/满盘、进程终止、容器重启以及运行中取消。阈值应依据实际负载制定；本版没有测得的吞吐量或可用性 SLO。

## 发布记录

通过后使用不变标签推送镜像，保存 release-lock.json、验证日志、构建依赖清单、测试环境与未解决风险。依赖镜像和工具供应链仍需要漏洞扫描/许可证检查。没有通过的检查不能从报告中隐藏，也不能将 production_accepted 改为 true 代替验收。
