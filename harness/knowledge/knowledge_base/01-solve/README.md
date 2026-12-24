# 01-solve 解题

## 负责什么
具体题目或 engagement 的解题思路：入口识别、基线、利用链、验证、提交和失败路径。它是消费层，可以把 `03-awd` 的攻防技术和 `04-binary` 的漏洞/逆向方法组合成一条可执行流程。

## 不负责什么
- 不重复 ATT&CK 技术描述、CVE 原文、CWE/CAPEC 定义；在正文中引用对应类别。
- 不保存 flag、凭据、token、私钥、实例地址。
- 不把单题成功写成普遍规律；写清适用条件和证据。

## 子目录
- `cases/`：按题目/来源归档的完整案例。id 建议 `solve/cases/<source>-<challenge>`，例如 `solve/cases/ctfarena-052`。当前仅保留 `.gitkeep` 占位。
- `methods/`：更小的技术动作或检查表，例如 source map 检查、隐藏字段检查、双 payload 复现。当前仅保留 `.gitkeep` 占位。
- 跨题打法位于 `harness/knowledge/ctf_playbook.md`，由构建器索引为 `solve/playbooks/ctf_playbook`。

## 文档要点
- 题目身份：来源、题号、题面摘要、目标服务、问题列表。
- 初始假设：验证过的入口信号；未验证的假设标 `inferred`。
- 利用链：每一步的请求/命令、预期响应、为什么继续。
- 失败路径：试过什么、为什么停、下次换什么条件。
- 证据：最小可复现请求、响应指纹、提交回执；不写 flag 原文。

## 当前内容
- `cases/` 与 `methods/` 仅保留 `.gitkeep` 占位。
- `knowledge_local/corpus/solve/` 由 `SlowDatabase_AB` 题库、`harness/knowledge/ctf_cases/`、`harness/knowledge/skills/` 和 `harness/knowledge/method_cards/` 等来源生成。
- `harness/knowledge/ctf_cases/` 存放面向镜像的薄卡片，同时被知识引擎索引为 `solve/<来源>/<题号>` 卡片。
