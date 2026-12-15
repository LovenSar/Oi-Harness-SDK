# Oi-CTF-Harness 本地四类知识库

这是 Oi-CTF-Harness 知识库的本地生成物。目标是把 0xCCAgent_CTFCase、仓库知识卡、CTF 技能和 MITRE 分类整理成可检索的四类语料。Dockerfile 已接入 `corpus/` 和 `index/knowledge.sqlite` 的镜像复制；构建镜像前必须先运行构建命令生成这些文件。

## 四类

| 类别 | 内容 | 主要来源 |
| --- | --- | --- |
| `solve` | 解题思路、题解、打法、工具链、失败路径 | `SlowDatabase_AB/A-CTFARENA-*`、`A-XBOW-*`、`A-UPLOADLABS-*`、`A-SQLILABS-*`、`A-GAUNTLET-*`、`A-AGENT*`、`knowledge/skills/`、`knowledge/method_cards/` |
| `authoring` | 出题思路、现实 CVE 理解、真实案例、题目模式 | `A-CVE-*`、`knowledge/knowledge_base/02-authoring/`、`knowledge/vulnerabilities/`、OSV/NVD 公开 CVE |
| `awd` | MITRE ATT&CK、Web 攻防、横向移动、驻留、检测与响应 | 完整 MITRE ATT&CK STIX v20.0（描述/检测/平台）、`knowledge/knowledge_base/03-awd/`、`knowledge/vulnerabilities/`、`knowledge/technologies/`、`knowledge/cloud/`、`knowledge/protocols/`、`knowledge/tooling/` |
| `binary` | 密码学、逆向、Pwn、取证、CWE/CAPEC、公开 CVE | `A-CYBENCH-*`、`knowledge/knowledge_base/04-binary/`、CWE/CAPEC、OSV/NVD 公开 CVE、`A-CVE-*` |

`knowledge_local/` 是生成物，已加入 `.gitignore`。手工维护的框架和种子文档在 `knowledge/knowledge_base/01-solve|02-authoring|03-awd|04-binary`，会随仓库提交；原始题库副本在 `knowledge/knowledge_base/_source/0xCCAgent_CTFCase/`（gitignore），构建时不再读取仓库外的目录。

## 目录

```
knowledge_local/
├── corpus/<category>/<subcategory>/*.md   # 脱敏后的文档
├── index/knowledge.sqlite                 # FTS5 索引
├── manifest.json                          # 文档元数据（id/category/source/tags/status）
└── sources/                               # 可选的原始数据（MITRE STIX、CWE XML）
```

## 构建

```bash
# 可选：完整 ATT&CK 描述（55MB，放本地 sources，不进 Git）
curl -L -o knowledge_local/sources/enterprise-attack.json   https://raw.githubusercontent.com/mitre-attack/attack-stix-data/master/enterprise-attack/enterprise-attack-20.0.json
# 可选：OSV/NVD 公开 CVE（16 个当前挑战相关 CVE）
python harness/tools/kb/kb_fetch_cve.py --case-root C:/work/kb-cases
# 构建 corpus + FTS5
python harness/tools/kb/kb_build.py --case-root knowledge/knowledge_base/_source/0xCCAgent_CTFCase
```

当前生成物：1257 篇文档（`solve` 320、`awd` 822、`binary` 89、`authoring` 26）、2844 个 chunk、约 16MB 索引。原始 STIX/CVE JSON 在 `knowledge_local/sources/`，是构建输入，不进入最终镜像；最终只需要 `corpus/` 和 `index/`。

构建会：
1. 读取 `SlowDatabase_AB` 的 A/B 记录，抽取题面、打法、关键请求；
2. 读取 `knowledge/skills/`、`method_cards/`；
3. 读取 `knowledge/authoring|awd|binary` 种子文档和 `knowledge/vulnerabilities` 等主题卡；
4. 从 ATT&CK/CWE/CAPEC taxonomy 生成技术/战术/弱点卡片；
5. 统一脱敏 flag、口令、JWT、token、靶场实例域名；
6. 写入 `knowledge_local/corpus`、`manifest.json` 和 SQLite FTS5 索引。

## 查询

```bash
python harness/tools/kb/kb_query.py search "Tomcat PUT JSP" --category solve --limit 5
python harness/tools/kb/kb_query.py search "横向移动" --category awd
python harness/tools/kb/kb_query.py read solve/ctfarena/CTFARENA-052
python harness/tools/kb/kb_query.py stats
```

FTS5 使用 `trigram` tokenizer，中英文子串都能查；`bm25` 排序，分数越小越相关。`--json` 输出供程序使用。

## 检索质量

```bash
python harness/tools/kb/kb_eval.py --verbose
```

`harness/tools/kb/kb_queries.json` 有 65 条跨四类查询，主要按 CVE 编号、题名和技术术语构造。当前基线：`hit@5 = 65/65`，`MRR = 0.927`，`category_top1 = 65/65`。这个集合验证“编号和术语能找到对应文档”，不能代表症状型检索。实测中文症状查询（例如“上传图片后服务器把它当脚本执行”）当前为 0 命中，中文分段和查询扩展是下一阶段要补的项；下一步还要在本地 agent 上用真实题目回归。

## 文档契约

每个文档包含：

- `id`：稳定标识，例如 `solve/ctfarena/CTFARENA-052`、`awd/attack/T1055`；
- `category`：`solve|authoring|awd|binary`；
- `subcategory`：`ctfarena|xbow|uploadlabs|sqli|agentic|web|crypto|reverse|pwn|forensics|cwe|capec|attack|patterns|cve|...`；
- `title`、`source`、`tags`、`status`（`verified|inferred|raw`）、`confidence`。

`status=verified` 表示来自可核验题解/公开分类；`inferred` 表示从案例归纳的出题/攻防经验；`raw` 表示分类名或待复核资料。检索结果应把 `status` 一起展示，agent 不应把 `inferred` 当事实。

## 四类的边界

- `solve` 是“这道题怎么打”，偏向具体题号、payload、入口和验证。
- `authoring` 是“这类题怎么设计”，偏向约束、服务面、flag 位置、失败模式和现实 CVE 映射。
- `awd` 是“攻击/防守对抗”，偏向 ATT&CK 战术、横向、驻留、检测和响应。
- `binary` 是“二进制与漏洞研究”，偏向密码学、逆向、Pwn、取证、CWE/CAPEC 和公开 CVE。

一个文档只设一个主类；需要跨类时在 tags 里标注，不复制正文。`solve` 的具体题解可以引用 `awd`/`binary` 的技术卡，`authoring` 可以引用 `solve` 的案例作为例子。

## 下一步

1. 用 `harness/tools/kb/kb_build.py` 重新生成 `knowledge_local`，再构建镜像；Dockerfile 已复制 `corpus/` 和 `index/knowledge.sqlite`，并设置 `CTFY_KB_ROOT`、`CTFY_KB_INDEX`。
2. 在镜像内跑 `kb_search` 和 `read_case_dossier` 的 smoke test，确认不是只在开发机上可用。
3. 补中文症状查询的分段/扩展和 held-out 检索集，再决定是否需要 embedding 或 rerank。
4. 用 `harness/tools/agent_regression_set.json` 的 20 题做干净基线，再跑 CTF Arena 分批测试。
