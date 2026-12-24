# 02-authoring 出题

## 负责什么
出题思路和对现实案例、现实 CVE 的设计理解：题目要考什么、服务面多大、flag 放哪、怎么防止盲猜、难度如何校准、哪些检查必须通过。

## 不负责什么
- 不写完整解题 walkthrough；那属于 `01-solve`。
- 不复制公开 CVE 原文而不给分析；CVE 事实进入 `cves/`，设计理解进入 `patterns/`。
- 不保存真实 flag、凭据、靶场地址。

## 子目录
- `patterns/`：可复用的出题模式，例如历史 CVE 复现、框架数据泄露、agentic AI、上传解析、缓存/代理、多网络 pivot。
- `real-world/`：现实事件/案例的拆解，重点是可复现的攻击面和检测点。
- `cves/`：现实 CVE 的设计理解：受影响版本、前置条件、利用原语、flag 放置、难度调节。
- `checklists/`：出题审阅清单，例如确定性、干净实例复现、旁路对照、脱敏、题面标签。

## 文档要点
- 目标：选手要证明什么能力；是复现练习还是需要组合。
- 服务面：暴露哪些端点/端口/角色；哪些必须不可达。
- 约束：版本固定、种子数据、限流、网络、时间盒。
- flag 放置：真实路径、权限、与题面一致；不要放在合成文件名里。
- 旁路/对照：至少一个被拒绝或失败的路径，并验证错误不同。
- 难度：一步拿 flag 是复现练习；要难度就加编码/认证/旁路步骤，不要换成更偏的 CVE 硬凑。
- 证据：干净实例上的版本指纹、利用请求、flag、提交回执。

## 当前内容
- `patterns/` 有 8 篇种子文档：`agentic-ai-challenges.md`、`cache-proxy-smuggling.md`、`framework-data-leaks.md`、`historical-cve.md`、`jwt-session-and-auth.md`、`multi-network-pivot.md`、`ssrf-and-cloud.md`、`upload-parser-bypasses.md`。
- 公开 CVE 的原始记录由 `harness/tools/kb/kb_fetch_cve.py` 拉取到 `knowledge_local/sources/cve/`，再由 `harness/tools/kb/kb_sources.py` 生成 authoring 视图到 `knowledge_local/corpus/authoring/cve-public/`。
