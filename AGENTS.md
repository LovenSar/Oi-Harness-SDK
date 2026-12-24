# Oi-CTF-Harness 工程约定

统一的执行内核加领域适配器。内核只实现与领域无关的运行时；领域通过适配器接入，不改内核。

## 一、分层

仓库源码位于 `harness/`：

- **`harness/src/oi_core/`**：唯一执行内核。轮次循环、模型与工具契约、上下文压缩、权限、存储、事件账本、任务驱动与任务协议。
- **`harness/src/adapters/`**：领域适配器。`adapters/ctf/` 存放 CTF 的求解、判题、探针、能力装配与 Router；`adapters/model/` 提供模型协议；`adapters/awd/`、`adapters/datacon/`、`adapters/harnessbench/` 是其他领域适配。
- **`harness/tools/`**：命令行入口（`cli.py`）、Web 控制台（`web_chat/`）、知识构建（`kb/`）、验收与维护脚本。
- **`harness/knowledge/`**：知识数据、技能卡与知识引擎。
- **`harness/verification/`**：测试、基准、TLA+ / Alloy 规格与开发依赖。
- **`harness/docs/`**、**`harness/examples/`**：文档与最小适配器示例。

三条硬性规则：

1. `oi_core/` 禁止 import `adapters`、`agent_runtime`、`brain`、`domains`、`champion_agent`、`cortex`、`tools`、`harness`、`http_support`、`runtime_support`、`vocabulary`；也不得出现 `CHAMPION_`、`CTFY_`、`CTF_REPLAN`、`TPCTF-Agent` 等领域标识。由 `harness/tools/arch_guard.py` 检查。
2. 领域通过两个门进入内核，内核不 import 领域：
   - `TaskAdapter`（`oi_core/task_driver.py`）：构建一次运行、处理每轮结果并决定继续或停止；`TaskDriver` 负责任务状态、循环、取消与恢复。
   - `DomainCapabilities`（`oi_core/capabilities.py`）：内核准备请求时询问的领域问题——账本权重、笔记摘要、世界状态简报、高价值 token、跨压缩保留值。
   - 领域包通过 `oi_core.adapters` 入口组注册适配器工厂。
3. 判据：删掉某个领域的全部内容后，内核仍应完整可用。做不到，说明这段逻辑放错了层。

新增领域 = 新增一个 adapter 包。只有对所有领域都成立的需求才改内核。

### 槽位判据

满足任一条才留注入点：测试里需要替换它；已有两个以上真实实现；消融实验要靠换掉它才能测出差异。只是「以后可能换」不算，否则内核变框架。

语义内核不留槽：事务边界、落盘顺序、决策唯一性、副作用判定。这几样一旦可替换，内核就保证不了崩溃可恢复、账目对得上。

单值注入与注册表分开：决策类只允许一个实现说话，走构造参数注入；工具、钩子、格式化器才用注册表。

### 领域逻辑与平台特质的边界

- **领域相关的，只做领域相关的**：CTF 的 flag 形状、占位值识别、探针、判题纪律属于领域，放进 `harness/src/adapters/ctf/`。
- **平台特质留在平台适配模块**：平台认证、题目列表、实例生命周期、提交端点与请求体、回执语义、题目问答结构都由 `harness/src/adapters/ctf/ctf_router/` 的平台模块（`ctfy.py`、`platform.py`、`submission.py`）与 `harness/src/adapters/ctf/platform_receipts.py` 处理。通用模块不得硬编码平台提交端点，`arch_guard.py` 的 `no_hardcoded_platform_submit` 规则会检查。
- **Router 是控制平面**：Router 持有平台 token，负责题目列表同步、实例启动/关闭、调度、看板，以及 `ctfy` 模式下唯一的候选提交与回执记录；Worker 不接触平台凭据。
- **两条提交路径**：设置 `CTF_ROUTER_MANAGED_SUBMISSION=1` 时，Worker 通过 `record_answer` 上报候选，由 Router 统一提交并记录平台回执；未启用时，本地会话的模型按平台文档用 `bash(curl)` 等方式自行调用平台接口，代码不代替模型提交。
- 判据：新增平台时只增加或扩展平台适配模块，不把平台细节写进内核或通用工具。

## 二、改动前先读

按顺序读到能回答当前问题为止，不做全目录扫描。

1. `harness/src/oi_core/__init__.py` —— 内核公开面，即对外契约清单。
2. `harness/src/oi_core/contracts.py` —— 数据结构、`RunRequest`、`RunResult`、`DomainOutcome`、`RetainedValuePolicy`。
3. `harness/src/oi_core/capabilities.py` —— 内核会向领域问什么、如何容错。
4. `harness/src/oi_core/task_driver.py` —— `TaskAdapter` 与 `TaskDriver` 的任务契约。
5. 按改动类型选读其一：
   - 轮次、停止、预算：`harness/src/oi_core/engine/loop.py`
   - 上下文压缩与上下文窗口：`harness/src/oi_core/context/_core.py`、`harness/src/oi_core/engine/context_prep.py`
   - 工具注册与校验：`harness/src/oi_core/tools/_core.py`（`TOOL_SPECS` 是唯一注册表）
   - 权限与审批：`harness/src/oi_core/policy/`
   - 持久化与恢复：`harness/src/oi_core/storage/`
6. 领域侧再看 `harness/src/adapters/ctf/__init__.py`（能力装配）、`harness/src/adapters/ctf/ctf_run_adapter.py`（CTF 运行适配）与 `harness/src/adapters/ctf/ctf_router/__main__.py`（Router 入口）。

## 三、不重复造轮子

1. 写新能力前，先在内核搜索是否已有实现；工具先查 `TOOL_SPECS`。
2. 能在现有接口上加参数解决的，不新开模块。
3. 不复制另一处实现再改。抽共用函数，或走能力门。
4. 外部有成熟实现或稳定规范时优先复用。
5. 同一行为只允许一份实现。发现两份相同实现，先合并再开发。

## 四、按功能自动提交

每完成一个可独立评审的功能、修复或契约，并通过该功能相关检查后立即 `git commit`，不得等会话结束集中补交。

1. 一次提交只包含一个功能。提交前检查暂存内容，禁止混入用户已有改动及无关文件。
2. 提交说明第一行使用东八区本地时间：`YYYY-MM-DD HH:mm 功能变更说明及原因`。
3. 禁止提交 `.env`、凭据、密钥、`logs/`、`_temp/`、敏感样本及临时产物。
4. 默认只做本地提交，未经明确授权不 `push`。
5. 禁止 `--no-verify`、强制推送、`git reset --hard`。
6. 无法安全隔离提交内容、检查失败或授权不明确时，停止提交并说明原因。

## 五、运行时约定

- 身份与心跳文件位于 `harness/docs/identity/`（`SOUL.md`、`IDENTITY.md`、`HEARTBEAT.md`、`USER.md`）。通用 SDK 与 Web 控制台不读取这些文件；只有外部 Agent 运行环境在会话启动时按自己的约定加载。
- `HEARTBEAT.md` 是外部运行环境的清单模板，仓库代码不调度心跳。

## 六、三性与验证方法

验收顺序：先有效性、再鲁棒性，高效性后置。性能只认基准测量，任何形式化方法都不覆盖性能。

有效性底线：每条新行为至少一条能证明该行为的用例，旧用例全绿不算证明。

鲁棒性按错法选工具，四种都上：

- **Hypothesis**：日常属性测试。纯函数的不变量、边界值、非法输入，随机生成加收缩找反例。它是采样不是证明。
- **TLA+**：时序错。并发交错、崩溃、重试与恢复流程，枚举中断点，看是否存在无法恢复的非法中间态。
- **Alloy**：关系错。多表多对象之间的引用完整性与约束，找「存在一组对象违反约束」的反例。
- **Dafny**：算法正确性。前置条件内全称成立；前置条件写窄等于证明空集，必须单独审。

判据：时序错走 TLA+，关系错走 Alloy，算法错走 Dafny，其余走 Hypothesis。

形式化不替代需求评审：规范漏一条约束，证明照样通过，还会放大错误信心。

## 七、开源卫生与敏感信息

本仓库计划开源。以下内容不得进入工作区文件、提交说明、分支名、标签或任何历史对象；2026-12-24 已对全部历史 blob、tree、commit 做过一次全量清理与复核，此后的新增内容同样受此约束。

### 禁止入库的内容类别

1. **个人设备与路径**：本机 Windows 用户名、个人电脑主机名、个人工作区根路径（如个人盘符目录、桌面、用户目录下的临时路径）。文档和示例统一写成 `C:\Users\user`、`C:\work\<项目名>` 等占位路径。
2. **个人身份与提交身份**：个人邮箱不得出现在作者、提交者、文档或配置中。提交统一使用 `LovenSar <LovenSar@users.noreply.github.com>`；在本机仓库设置 `user.name`/`user.email` 时也要使用该身份，避免带个人邮箱的提交再次进入历史。
3. **服务器与基础设施**：远程主机 SSH 别名、公网 IP 与端口、跳板机地址、平台生产实例的内部 IP（容器网段）、容器与代理名、证书与私钥、部署账户名。示例统一用 `build-host`、`<internal-ip>`、`platform-proxy` 等占位符。
4. **平台与竞赛私有封装**：第三方平台或竞赛的封装目录、提示词、评测脚本、打包回执实现（如 `competition/` 下的私有目录）不进入开源历史。开源版只保留通用 adapter 与守卫代码，外部文件缺失时按既有降级路径处理。
5. **凭据与令牌**：`.env`、API Key、平台 token、cookie、私钥、口令一律不得提交，也不得写入文档示例、测试夹具、提交说明或 issue。文档只引用环境变量名。
6. **知识库资料**：可以保留公开题目知识与公开平台地址，但不得写入本机实例拓扑、平台生产拓扑、个人部署细节；历史战报只保留解题内容，删除实例网络拓扑与生产服务信息。
7. **本地产物与工作档案**：`backups/`、`docs/work/`、`_temp/`、`logs/`、`knowledge_local/`、本地数据库、构建镜像与缓存产物均不入库（已在 `.gitignore` 中忽略）。

### 占位符约定

| 类别 | 统一写法 |
| --- | --- |
| Windows 用户目录 | `C:\Users\user` |
| 本机工作区路径 | `C:\work\<项目名>` |
| 远程构建主机 | `build-host`（端口 `build-host:22`） |
| 本机主机名 | `local machine` |
| 平台内部地址 | `<internal-ip>` |
| 代理/容器名 | `platform-proxy`、`platform-traefik` |
| 提交身份 | `LovenSar <LovenSar@users.noreply.github.com>` |

### 提交前检查

新增或修改文档、脚本、测试夹具、提交说明后，提交前至少做一次字符串自查，命中项要么改写成占位符，要么说明为何属于公开内容：

```bash
git grep -n -I -E 'C:\\Users\\|[A-Z]:[\\/]|/home/|@gmail|@qq|@163' -- ':!harness/knowledge'
git log -1 --format='%an <%ae> | %cn <%ce>'
```

上面命令会命中占位符（如 `C:\Users\user`、`/home/agent`）和公开的第三方路径，需要逐条确认；出现真实用户名、真实主机名或真实个人邮箱就改掉再提交。

发布或推送前额外做全历史对象复核，确保旧提交与游离对象中没有残留：

```bash
git rev-list --objects --all | cut -d' ' -f1 | git cat-file --batch-check='%(objecttype) %(objectname)'
git log --all --format='%an <%ae> | %cn <%ce> | %B'
```

发现敏感内容已经进入历史（哪怕只有一次提交）时，不用新提交遮盖，走全量历史重写：先备份到 `backups/`（镜像克隆或 bundle），再用 `git filter-repo` 同时处理 commit 身份、提交说明和 blob 内容，最后用 `git gc --prune=now` 确认对象库只剩可达对象；重写会改写提交哈希并移除 `origin`，完成后需要按原地址恢复 `origin`，未经明确授权不得强制推送。
