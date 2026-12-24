# Oi-CTF-Harness 知识库组织架构

这张图描述 Oi-CTF-Harness 当前的四类知识库：来源、组织、构建、生成物和消费层。原则是“原始材料在受控目录，四类文档是事实源，索引是生成物，agent 只消费生成物”。Oi-CTF-Harness 在单题循环中如何调用检索工具见 [`AGENT_ARCHITECTURE.md`](AGENT_ARCHITECTURE.md)。

本图覆盖 `harness/tools/kb/` 的四类语料管线。`harness/knowledge/knowledge_engine/` 另建节点与边图谱，输入、输出与命令见 [`harness/knowledge/README.md`](../knowledge/README.md)。

## 总览

```mermaid
flowchart TB
  subgraph SRC["来源层"]
    S1["harness/knowledge/knowledge_base/_source/0xCCAgent_CTFCase<br/>SlowDatabase_AB / QuickDatabase / _tools"]
    S2["harness/knowledge 共享卡<br/>ctf_cases / ctf_playbook.md / vulnerabilities / protocols / cloud / ..."]
    S3["公开数据<br/>MITRE ATT&CK STIX / OSV / NVD / CWE / CAPEC"]
  end

  subgraph KB["知识组织层 harness/knowledge/knowledge_base/（提交）"]
    K0["_incoming<br/>原始材料 + TEMPLATE.md"]
    K1["01-solve<br/>cases / methods"]
    K2["02-authoring<br/>patterns / real-world / cves / checklists"]
    K3["03-awd<br/>playbooks / attck / web / lateral / persistence / detection / scenarios"]
    K4["04-binary<br/>patterns / crypto / reversing / pwn / forensics / cves / cwe-capec"]
  end

  subgraph BUILD["构建层 harness/tools/kb/"]
    B1["kb_fetch_cve.py<br/>OSV / NVD 公开 CVE"]
    B2["kb_sources.py<br/>四类抽取 + 脱敏"]
    B3["kb_build.py<br/>corpus + manifest"]
    B4["kb_index.py<br/>FTS5 trigram + BM25"]
    B5["build_ctf_cards.py<br/>镜像用薄卡片"]
  end

  subgraph OUT["生成物"]
    O1["knowledge_local/corpus<br/>solve / authoring / awd / binary"]
    O2["knowledge_local/manifest.json"]
    O3["knowledge_local/index/knowledge.sqlite"]
    O4["harness/knowledge/ctf_cases<br/>132 张薄卡片"]
  end

  subgraph USE["消费层"]
    U1["ctf_tools/knowledge.py<br/>kb_search / read_case_dossier / load_relevant_knowledge / load_case_card"]
    U2["champion_agent.py 包装与 Docker 镜像<br/>/app/knowledge + /app/knowledge_local"]
    U3["CTF Arena 评测"]
  end

  S1 --> B2
  S2 --> B2
  S3 --> B1
  B1 --> B2
  K1 --> B2
  K2 --> B2
  K3 --> B2
  K4 --> B2
  K0 -.->|"分类 / 脱敏 / 验证后归档"| K1
  K0 -.-> K2
  K0 -.-> K3
  K0 -.-> K4
  S1 --> B5
  B5 --> O4
  B2 --> B3
  B3 --> O1
  B3 --> O2
  B3 --> B4
  B4 --> O3
  O1 --> U1
  O2 --> U1
  O3 --> U1
  O1 --> U2
  O3 --> U2
  O4 --> U2
  U1 --> U3
```

## 四类关系

`01-solve` 是消费层：它把 `03-awd` 的攻防方法和 `04-binary` 的漏洞/逆向原语组合成具体解题链。`02-authoring` 从已解案例和现实 CVE 中提炼出题模式。

```mermaid
flowchart LR
  SOLVE["01-solve<br/>解题 / 消费层"]
  AWD["03-awd<br/>AWD / 攻防"]
  BIN["04-binary<br/>二进制 / 漏洞"]
  AUTHOR["02-authoring<br/>出题"]

  SOLVE -->|"引用攻防方法"| AWD
  SOLVE -->|"引用漏洞/逆向原语"| BIN
  AUTHOR -->|"从案例提炼模式"| SOLVE
  AUTHOR -->|"现实 CVE 理解"| BIN
  AWD -->|"检测/驻留/横向"| SOLVE
  BIN -->|"公开 CVE/CWE"| AUTHOR
```

## 新案例入库

新案例只从 `_incoming/` 进入；分类、脱敏、证据核对完成后才写入四类目录。`verified` 必须有可复现证据，`inferred`/`raw` 保留但降级引用。

```mermaid
flowchart LR
  I["_incoming/&lt;slug&gt;<br/>原始材料 + TEMPLATE.md"] --> C["判定唯一主类<br/>solve / authoring / awd / binary"]
  C --> R["脱敏<br/>flag / token / 口令 / 实例地址"]
  R --> E["证据核对"]
  E -->|"有可复现证据"| V["status: verified"]
  E -->|"推导或未复核"| N["status: inferred / raw"]
  V --> W["写入 harness/knowledge/knowledge_base/&lt;category&gt;/&lt;subcategory&gt;/"]
  N --> W
  W --> X["kb_build.py 重建 corpus + FTS5"]
  X --> A["agent: kb_search / read_case_dossier"]
```

## 目录

```text
Oi-CTF-Harness/
├── harness/knowledge/
│   ├── README.md
│   ├── knowledge_base/                # 人维护的四类框架（提交）
│   │   ├── README.md / taxonomy.json
│   │   ├── 01-solve/
│   │   │   ├── cases/                 # 具体题目/engagement（当前占位）
│   │   │   └── methods/               # 入口/验证/止损方法（当前占位）
│   │   ├── 02-authoring/
│   │   │   ├── patterns/              # 出题模式（当前 8 篇）
│   │   │   ├── real-world/            # 现实案例
│   │   │   ├── cves/                  # 现实 CVE 的设计理解
│   │   │   └── checklists/            # 出题审阅清单
│   │   ├── 03-awd/
│   │   │   ├── playbooks/             # 攻防/检测/响应（当前 6 篇）
│   │   │   ├── attck/  web/  lateral/ # ATT&CK / Web / 横向
│   │   │   ├── persistence/  detection/ # 驻留 / 检测
│   │   │   └── scenarios/             # AWD 场景
│   │   ├── 04-binary/
│   │   │   ├── patterns/              # 方法卡（当前 6 篇）
│   │   │   ├── crypto/  reversing/  pwn/ # 密码学 / 逆向 / Pwn
│   │   │   ├── forensics/  cves/      # 取证 / 公开 CVE
│   │   │   └── cwe-capec/             # CWE / CAPEC
│   │   ├── _incoming/                 # 新案例入口 + TEMPLATE.md
│   │   └── _source/0xCCAgent_CTFCase/ # 原始题库副本（gitignore）
│   ├── ctf_cases/                     # 132 张薄卡片（115 CTFARENA + 17 SAMPLE）
│   ├── ctf_playbook.md
│   ├── vulnerabilities/  protocols/  cloud/  frameworks/
│   ├── technologies/  tooling/  reconnaissance/  analysis/
│   ├── skills/  method_cards/
│   ├── taxonomy/                      # ATT&CK / CWE / CAPEC 快照
│   ├── corpora/                       # 外部数据 manifest
│   ├── schemas/                       # edge / node / query JSON Schema
│   └── knowledge_engine/              # 节点与边图谱引擎
├── knowledge_local/                   # 生成物（gitignore）
│   ├── corpus/                        # 四类脱敏文档
│   ├── manifest.json
│   ├── index/knowledge.sqlite         # FTS5 索引
│   └── sources/                       # ATT&CK STIX / cve/*.json（构建输入）
└── harness/tools/kb/
    ├── kb_fetch_cve.py                # OSV / NVD
    ├── kb_sources.py                  # 四类抽取 + 脱敏 + process_all
    ├── kb_build.py                    # 构建入口
    ├── kb_index.py                    # FTS5 / chunk / search / read
    ├── kb_query.py                    # CLI: search / read / stats
    ├── kb_eval.py                     # 65 条检索评测
    ├── kb_queries.json
    └── build_ctf_cards.py             # 镜像用薄卡片
```

## 读写边界

| 位置 | 是否提交 | 谁写 | 谁读 |
| --- | --- | --- | --- |
| `harness/knowledge/knowledge_base/_source/` | 否（gitignore） | 人工复制原始题库 | 构建器 |
| `harness/knowledge/knowledge_base/01..04/` | 是 | 人工（按 `_incoming` 流程） | 构建器、人 |
| `harness/knowledge/knowledge_base/_incoming/` | 仅 README/模板 | 人工投放新案例 | 人工分类 |
| `harness/knowledge/` | 是 | 人工/生成薄卡片 | 构建器、图谱引擎、镜像 |
| `knowledge_local/corpus` | 否 | `kb_build.py` | `kb_query.py`、agent |
| `knowledge_local/index` | 否 | `kb_index.py` | `kb_query.py`、agent |
| `harness/src/adapters/ctf/ctf_tools/knowledge.py` | 是 | 代码 | 本地/镜像 agent |

## 当前基线

- 生成物：1257 篇文档（`solve` 320、`awd` 822、`binary` 89、`authoring` 26）、2835 个 chunk、约 16MB 索引；该基线包含 `harness/knowledge/knowledge_base/_source/0xCCAgent_CTFCase` 题库副本，重建结果随当前输入变化。
- 检索：65 条跨四类查询，`hit@5 = 65/65`，`MRR = 0.927`，`category_top1 = 65/65`；查询以编号和术语为主。`harness/tools/kb/kb_index.py` 的 `normalize_query` 已对中文查询生成 2/3-gram，并用 `SYNONYM_GROUPS` 做 16 组双语同义词扩展。
- 运行：`ctf_tools/knowledge.py` 读取 `CTFY_KB_DIR`（默认 `/app/knowledge`）、`CTFY_KB_ROOT` 与 `CTFY_KB_INDEX`；Dockerfile 将 `harness/knowledge/` 复制到 `/app/knowledge/`，并将 `knowledge_local/corpus/`、`index/knowledge.sqlite`、`manifest.json` 复制到 `/app/knowledge_local/`。
- 构建：`knowledge_local/` 不提交，构建镜像前需先生成；仓库内的 standalone 构建在缺少 `_source` 时跳过题库副本，`--strict` 要求该归档存在。
