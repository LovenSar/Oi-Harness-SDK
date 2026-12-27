# harness/verification/tests 测试约束

本目录保存自动化测试。根目录、`harness/AGENTS.md` 和 `harness/verification/AGENTS.md` 规则同时适用。

## 文档传播

- 测试名称和注释描述当前契约，不把历史实现细节写成永恒要求。
- 每个新增测试至少说明要证明的行为、输入边界和失败判据。涉及文档中的能力时，测试路径必须能被文档引用。
- 测试依赖外部服务时必须显式标记并提供离线替身或清楚的阻塞原因，不得把网络失败吞成通过。

## 最小验收

- 先运行被修改文件或测试类，再按变更范围运行 `python -m pytest harness/verification/tests -q`。
- 测试输出中的临时文件统一写入 `_temp/`，不得写入源码目录。

## 文件规模

- 单个测试文件建议 200～500 行，400～600 行可接受。
- 超过 500 行先检查夹具、断言和数据是否可按职责拆分，超过 800 行原则上拆分，参数化数据可以例外。
- 超过 1000 行必须在本目录的 `AGENTS.md` 中说明原因。禁止机械拆分测试文件。

## 按功能自动提交

- 一个独立测试契约通过检查后立即单独提交。
- 提交前只暂存测试和必要的契约文档，不提交日志、缓存、数据库、密钥和用户已有改动。
- 提交说明第一行使用东八区时间，格式为 `YYYY-MM-DD HH:mm 功能变更说明及原因`。
- 禁止 `--no-verify`、强制推送和 `git reset --hard`。推送按根目录规则执行。

## 测试门禁：Prompt、拒答与长程 Goal

- 新增测试覆盖同任务同评分下的多 Prompt profile、profile 版本/哈希持久化、稀疏语义投影和 Goal checkpoint/接管/恢复/旧代次保护。
- Provider 适配器测试必须分别覆盖 `MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER`、`INCOMPLETE_REASONING`，并保留拆题或改词规避过滤的负例。
- 外部服务测试只从 `SVIP_BASE_URL`、`SVIP_API_KEY`、`SVIP_MODEL_NAME` 读取配置，输出不得包含凭据。
