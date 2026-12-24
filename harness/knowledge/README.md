# 知识库

本目录为授权安全评测与 CTF 复盘提供可追溯、可冻结、可重建的知识层。知识库不保存
靶场凭据、真实 flag、JWT、私钥或其它秘密；写入前必须经过脱敏。

## 分层

```
harness/knowledge/
├── analysis/          审计方法与反证/严重度校准参考（scope="reference"）
├── cloud/             云环境（AWS/Azure/GCP/K8s）参考（scope="reference"）
├── corpora/           原始数据集的来源清单与 SHA256（不存放大文件）
├── ctf_cases/         CTF 题解与历史案卷薄卡片（scope="case"，132 篇）
├── ctf_playbook.md    跨题打法（四类构建器索引为 solve/playbooks/ctf_playbook）
├── frameworks/        框架与组件参考（scope="technique"）
├── knowledge_base/    四类人工维护文档（solve / authoring / awd / binary）
├── knowledge_engine/  知识图谱构建、检索、覆盖与审计引擎
├── mappings/          跨分类、跨来源的映射（当前含 skills.jsonl）
├── method_cards/      方法卡（scope="technique"）
├── protocols/         协议参考（scope="technique"）
├── reconnaissance/    侦察方法参考（scope="reference"）
├── schemas/           edge / node / query 的 JSON Schema 契约
├── skills/            实战技能、复盘与配方（scope="technique"；含 case 级记录）
├── taxonomy/          冻结的分类快照（ATT&CK / CWE / CAPEC）
├── technologies/      常见中间件与平台技术栈参考（scope="reference"）
├── tooling/           安全工具用法与探测模式参考（scope="reference"）
└── vulnerabilities/   漏洞类型速查卡（scope="technique"）
```

`harness/knowledge/index/knowledge.sqlite3` 由 `knowledge_engine build` 生成，已由
`.gitignore` 忽略。`harness/tools/kb/` 的四类构建器输出到仓库根的 `knowledge_local/`，不写入本目录。

## Frontmatter 元数据契约

`harness/knowledge/**/*.md` 支持可选 YAML frontmatter，四类构建器（`harness/tools/kb/kb_sources.py`）会解析以下字段并注入检索标签与正文索引：

| 字段 | 类型 | 说明 |
|------|------|------|
| `title` | `string` | 文档标题（缺省时取首个 `# ` 标题或 `name`/文件名） |
| `name` | `string` | 文档标题的次选字段，`title`、首个 `# ` 标题均缺失时使用 |
| `description` | `string` | 文档摘要，正文未包含时拼入检索文本 |
| `aliases` | `list[string]` | 中英文别名/同义探针词（同时参与 FTS5 索引与卡片别名打分） |
| `tags` | `list[string]` | 检索标签（与 `aliases` 合并去重写入 `docs.tags`） |
| `scope` | `string` | 作用域：`case`、`technique`、`reference` 或 `general` |
| `case_id` | `string` | 关联赛题编号（如 `CTFARENA-001`）；未显式声明时，`ctf_cases/CTFARENA-*.md` 等会自动推断 `case_id` 并设 `scope="case"` |
| `category` | `string` | 可选覆写主分类：`solve`、`authoring`、`awd`、`binary` |

## 防泄漏隔离（Anti-Leak Separation）

为避免评测基准测试时泄露目标赛题答案：

- `ctf_cases/` 与含 `CTFARENA-*` 编号的实战案卷默认标记 `scope="case"` 并绑定 `case_id`。
- 技术卡片（`vulnerabilities/`、`skills/`、`frameworks/`、`protocols/`、`knowledge_base/`）与参考文档（`tooling/`、`technologies/`、`analysis/`、`cloud/`）分别标记为 `scope="technique"` 与 `scope="reference"`。
- 检索入口 `harness/tools/kb/kb_index.py` 的 `search(...)` 与 `harness/src/adapters/ctf/ctf_tools/knowledge.py`（`kb_search` / `read_case_dossier` / `load_relevant_knowledge` / `load_case_card`）均支持 `exclude_case_ids` 参数及环境变量 `OI_KB_EXCLUDE_CASE_IDS`，同时过滤匹配 `case_id` 或 `doc_id`/`path` 包含被排除编号的文档。

## 独立构建工作流（`harness/tools/kb/kb_build.py`）

即使 `harness/knowledge/knowledge_base/_source/0xCCAgent_CTFCase/SlowDatabase_AB` 归档不存在，也可直接基于仓库内 `harness/knowledge/` 构建完整语料与 SQLite FTS5 混合双语索引：

```bash
# 独立构建（_source 归档不存在时自动跳过 case_docs，使用仓库内 harness/knowledge/）
python harness/tools/kb/kb_build.py --out /tmp/kb_out

# 严格模式（要求 _source 归档存在，否则退出报错）
python harness/tools/kb/kb_build.py --out /tmp/kb_out --strict
```

当前四类语料的数据流为：`corpora/` 与 `taxonomy/` 提供外部依据，`harness/tools/kb/kb_sources.py` 合并 `knowledge_base/`、`skills/`、`method_cards/`、`ctf_cases/` 与 `ctf_playbook.md`，由 `kb_build.py` 写入 `knowledge_local/`。四类生成物可删除后重建。

图谱引擎的输入与输出独立于上述管线：`knowledge_engine build` 读取 `mappings/`、`records/`、`skills/`、`method_cards/`、根目录 `PLAYBOOK.md` 与适配器源（含 OSS-Fuzz 归一化 JSONL），写 `harness/knowledge/index/knowledge.sqlite3`。`records/` 接受单节点、节点数组或 `{"nodes": [], "edges": []}` 的 JSON，`--no-adapters` 时只读 `records/` 与 `mappings/`；当前仓库未创建 `harness/knowledge/records/` 与根 `PLAYBOOK.md`，缺失时按空输入处理。`ctf_playbook.md` 由 `harness/tools/kb/kb_build.py` 消费，不是 `knowledge_engine` 的当前输入。

`taxonomy/` 中的 ATT&CK/CWE/CAPEC 会在构建时生成
只读分类节点（`K-TECHNIQUE-*` / `K-WEAKNESS-*`），供检索与映射引用。
构建前所有文本统一经过脱敏；`runs-native/`、`logs/`、私钥文件不会进入索引。

## 目录职责

| 目录 | 职责 | 是否事实源 | 版本化 |
|------|------|------------|--------|
| `taxonomy/` | 外部分类体系的冻结快照，供记录引用 | 分类事实源 | 是，按版本新增文件 |
| `corpora/` | 原始语料的 URL、版本、许可证、SHA256、大小；OSS-Fuzz 额外提交归一化 JSONL | 溯源依据 | 是，原始大文件不进 Git |
| `mappings/` | 技能、配方与案例到 CWE/ATT&CK 的映射（当前为 `skills.jsonl` 52 条） | 是 | 是 |
| `skills/`、`method_cards/`、`knowledge_base/` | 人工维护的技能、方法卡与四类文档 | 是 | 是 |
| `schemas/` | 边、节点与查询的 JSON Schema | 契约 | 是 |
| `index/` | 图谱检索索引，构建时生成 | 否，可重建 | 否，gitignore |

## 事件类型

知识库把每条可检索知识表示为一个节点（Node）。节点类型即事件类型，必须取自
`knowledge_engine.model.NODE_TYPES`；新增类型时同步更新 `schemas/node.schema.json`。

| 分组 | 节点类型 | 用途 |
|------|----------|------|
| 案例与场景 | `case`, `awd_scenario`, `service` | 题目、赛题场景、可复现服务 |
| 攻击知识 | `technique`, `weakness`, `vulnerability`, `artifact`, `recipe`, `template` | 技术、弱点、漏洞、利用工件、配方、模板 |
| 防御知识 | `detection`, `mitigation`, `patch` | 检测、缓解、补丁 |
| 经验与证据 | `lesson`, `paper`, `claim` | 复盘结论、论文、待验证断言 |

节点编号格式为 `K-<TYPE>-<key>`，例如 `K-TECHNIQUE-T1190`、`K-WEAKNESS-CWE-89`。
编号一经写入不复用；同一实体修订时保留编号并更新 `updated_at`。

知识域取自 `knowledge_engine.model.DOMAINS`：`engineering`、`academic`、`case`、
`oss`、`awd`。

边（Edge）表示节点之间的有向关系，关系名取自 `knowledge_engine.model.EDGE_RELATIONS`：

| 分组 | 关系 |
|------|------|
| 分类与变体 | `classified_as`, `variant_of` |
| 证据与推理 | `observed_in`, `supports`, `contradicts`, `derived_from`, `cites` |
| 利用与实现 | `exploits`, `implements`, `requires`, `used_in` |
| 防御覆盖 | `detects`, `mitigates`, `covers` |

## 状态定义

状态取值固定为 `raw`、`inferred`、`verified`、`refuted`、`deprecated`。状态描述的是
证据强度，不是重要性。

| 状态 | 进入条件 | 检索行为 |
|------|----------|----------|
| `raw` | 原始录入，尚未复核；允许缺证据 | 默认参与检索，但标注低可信；不能作为结论引用 |
| `inferred` | 由已有记录或模型推导，必须用 `derived_from` 指向依据 | 默认参与检索，标注“推断”；不能当作事实 |
| `verified` | 至少一条可复现证据，且经过人工或确定性工具核对 | 可作为结论引用；默认排序靠前 |
| `refuted` | 存在反证，或复现失败且原因明确 | 保留记录，不作为结论；用于避免重复踩坑 |
| `deprecated` | 上游撤销/弃用（如 ATT&CK `revoked`），或被新记录取代 | 默认检索降权或排除；保留历史与边 |

`confidence` 是 0 到 1 的数值，只表达不确定度，不能替代状态。`verified` 必须有证据，
不能仅靠提高 `confidence` 获得。

## 证据规则

1. `verified` 节点至少有一条 `evidence_refs`。每条引用至少包含 `kind`、`locator`、
   `captured_at`；建议附带 `sha256` 或其它摘要。
2. 证据类型建议使用：`command`、`http`、`file`、`url`、`screenshot`、`log`、`test`。
   `locator` 指向可复查的位置，例如命令、URL、文件相对路径或日志行号。
3. 证据必须可复现，或明确标注不可复现的原因。模型记忆、推测和未执行的计划不能作为
   `verified` 证据。
4. 冲突证据全部保留：支持用 `supports`，反证用 `contradicts`。不要删除反证来让结论
   看起来成立。
5. 引用 taxonomy 编号时，编号必须能在 `taxonomy/` 的冻结文件中解析。查不到的编号
   保持 `raw` 或 `inferred`，并记录待补；禁止编造编号或名称。
6. 任何 flag、JWT、私钥、Bearer token、云访问密钥、带口令的 URL 都不得写入记录。
   引擎在索引前会脱敏，但写入方仍应先删除秘密。
7. `deprecated` 与 `refuted` 记录不删除，保证审计链完整；新结论通过边指向旧记录。

## Taxonomy 冻结版本

`taxonomy/` 中的文件是冻结快照。升级时新增文件，不原地修改；消费者按文件名和
`version` 字段固定版本。

| 文件 | 来源 | 版本 | `partial` | 收录量 |
|------|------|------|-----------|--------|
| `attack-v20.0.json` | MITRE ATT&CK Enterprise | 20.0 | `false` | 15 个战术，867 个技术（含 497 个子技术） |
| `cwe.json` | MITRE CWE | 5.0 | `true` | 46 个常见弱点 |
| `capec.json` | MITRE CAPEC | 3.9 | `true` | 30 个常见攻击模式 |

ATT&CK 字段直接取自 STIX bundle；CWE 与 CAPEC 的名称已用 `corpora/cwe/`、
`corpora/capec/` 下的官方 XML 快照逐条核对。

ATT&CK 结构：

- `tactics`：键为 `TA####`，值为 `{"name", "shortname"}`。
- `techniques`：键为 `T####` 或 `T####.###`，值为
  `{"name", "tactics", "subtechnique_of", "deprecated"}`。
- `tactics` 取 `kill_chain_phases[].phase_name`；`subtechnique_of` 优先取
  `subtechnique-of` 关系，缺失时按编号前缀推断（本版本 497 个子技术中 16 个为推断，
  全部解析到已存在的父技术）。
- `deprecated` 为 `true` 表示 `x_mitre_deprecated` 或 `revoked` 任一为真；本版本共
  161 条。

`partial: true` 表示只导入了精选子集，不是完整官方数据。检索与覆盖统计必须把
`partial` 文件中的“未收录”视为未知，而不是“不存在”。ATT&CK 为完整企业域导入，
因此 `partial` 为 `false`。

CAPEC 编号以官方 3.9 为准。常见对应关系：XSS 是 `CAPEC-63`（不是 79），
HTTP 请求走私是 `CAPEC-33`，HTTP 响应拆分是 `CAPEC-34`，会话凭据伪造是
`CAPEC-196`，XXE 相关的是 `CAPEC-228`（DTD Injection）。`cwe.json` 中
`CWE-613` 在 5.0 已弃用，名称保留 `DEPRECATED:` 前缀。

升级流程：

1. 下载新版本原始数据，在 `corpora/<dataset>/manifest.json` 记录 URL、版本、大小、
   SHA256、许可证。
2. 生成新的 `taxonomy/<dataset>-v<version>.json`，不覆盖旧文件。
3. 在 `mappings/` 中补充新旧编号差异；旧编号通过映射保留可追溯性。
4. 重建索引并运行 `audit`，确认记录中的 taxonomy 引用仍可解析。

## 常用命令

从仓库根目录运行：

```bash
PYTHONPATH=harness/knowledge python -m knowledge_engine build --root .
PYTHONPATH=harness/knowledge python -m knowledge_engine search "SQL 注入 报错"
PYTHONPATH=harness/knowledge python -m knowledge_engine read K-TECHNIQUE-T1190
PYTHONPATH=harness/knowledge python -m knowledge_engine coverage --axis attack
PYTHONPATH=harness/knowledge python -m knowledge_engine audit --root .
```

`build` 的默认输出索引为 `harness/knowledge/index/knowledge.sqlite3`（已 gitignore）。
在 `harness/knowledge/` 内运行时，需要把根目录指向仓库根，例如
`PYTHONPATH=. python -m knowledge_engine build --root ../..`；默认 `--root .` 会把仓库根
解析到当前目录，从而找不到 `harness/knowledge/`。

修改 `mappings/`、`records/`、`skills/`、`method_cards/`、`taxonomy/`、`corpora/oss-fuzz/normalized/`
或根 `PLAYBOOK.md` 后重新执行 `build`。提交前至少执行一次 `audit`。
