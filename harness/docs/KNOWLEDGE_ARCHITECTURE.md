# Oi-CTF-Harness 知识库组织架构

这张图描述 Oi-CTF-Harness 当前的四类知识库：来源、组织、构建、生成物和消费层。原则是“原始材料在仓库内，四类文档是事实源，索引是生成物，agent 只消费生成物”。Oi-CTF-Harness 在单题循环中如何调用检索工具见 [`AGENT_ARCHITECTURE.md`](AGENT_ARCHITECTURE.md)。

## 总览

```mermaid
flowchart TB
  subgraph SRC["来源层"]
    S1["knowledge/knowledge_base/_source/0xCCAgent_CTFCase<br/>SlowDatabase_AB / QuickDatabase / _tools"]
    S2["knowledge/ 共享卡<br/>ctf_cases / vulnerabilities / protocols / cloud / ..."]
    S3["公开数据<br/>MITRE ATT&CK STIX / OSV / NVD / CWE / CAPEC"]
  end

  subgraph KB["知识组织层 knowledge/knowledge_base/（提交）"]
    K0["_incoming<br/>原始材料 + TEMPLATE.md"]
    K1["01-solve<br/>cases / playbooks / methods"]
    K2["02-authoring<br/>patterns / real-world / cves / checklists"]
    K3["03-awd<br/>playbooks / attck / web / lateral / persistence / detection / scenarios"]
    K4["04-binary<br/>patterns / crypto / reversing / pwn / forensics / cves / cwe-capec"]
  end

  subgraph BUILD["构建层 tools/"]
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
    O4["knowledge/ctf_cases<br/>115 张薄卡片"]
  end

  subgraph USE["消费层"]
    U1["champion_agent.py<br/>kb_search / read_case_dossier"]
    U2["Docker 镜像<br/>/app/knowledge"]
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
  V --> W["写入 knowledge/knowledge_base/&lt;category&gt;/&lt;subcategory&gt;/"]
  N --> W
  W --> X["kb_build.py 重建 corpus + FTS5"]
  X --> A["agent: kb_search / read_case_dossier"]
```

## 目录

```text
C:\work\Oi-CTF-Harness\
├── knowledge_base\                    # 人维护的四类框架（提交）
│   ├── README.md / taxonomy.json
│   ├── 01-solve\
│   │   ├── cases\                     # 具体题目/engagement
│   │   ├── playbooks\                 # 端到端打法
│   │   └── methods\                   # 入口/验证/止损方法
│   ├── 02-authoring\
│   │   ├── patterns\                  # 出题模式（当前 12 篇）
│   │   ├── real-world\                # 现实案例
│   │   ├── cves\                      # 现实 CVE 的设计理解
│   │   └── checklists\                # 出题审阅清单
│   ├── 03-awd\
│   │   ├── playbooks\                 # 攻防/检测/响应（当前 6 篇）
│   │   ├── attck\  web\  lateral\     # ATT&CK / Web / 横向
│   │   ├── persistence\  detection\   # 驻留 / 检测
│   │   └── scenarios\                 # AWD 场景
│   ├── 04-binary\
│   │   ├── patterns\                  # 方法卡（当前 6 篇）
│   │   ├── crypto\  reversing\  pwn\  # 密码学 / 逆向 / Pwn
│   │   ├── forensics\  cves\          # 取证 / 公开 CVE
│   │   └── cwe-capec\                 # CWE / CAPEC
│   ├── _incoming\                     # 新案例入口 + TEMPLATE.md
│   └── _source\0xCCAgent_CTFCase\     # 原始题库副本（gitignore）
├── knowledge\                         # 共享卡与镜像用产物（提交）
│   ├── ctf_cases\                     # 115 张薄卡片
│   ├── ctf_playbook.md
│   ├── vulnerabilities\  protocols\  cloud\  frameworks\
│   ├── technologies\  tooling\  reconnaissance\  analysis\
│   ├── taxonomy\                      # ATT&CK / CWE / CAPEC 快照
│   └── corpora\                       # 外部数据 manifest
├── knowledge_local\                   # 生成物（gitignore）
│   ├── corpus\                        # 四类脱敏文档
│   ├── manifest.json
│   ├── index\knowledge.sqlite         # FTS5 索引
│   └── sources\                       # 可选原始 STIX / CVE JSON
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
| `knowledge/knowledge_base/_source/` | 否（gitignore） | 人工复制原始题库 | 构建器 |
| `knowledge/knowledge_base/01..04/` | 是 | 人工（按 `_incoming` 流程） | 构建器、人 |
| `knowledge/knowledge_base/_incoming/` | 仅 README/模板 | 人工投放新案例 | 人工分类 |
| `knowledge/` | 是 | 人工/生成薄卡片 | 构建器、镜像 |
| `knowledge_local/corpus` | 否 | `kb_build.py` | `kb_query.py`、agent |
| `knowledge_local/index` | 否 | `kb_index.py` | `kb_query.py`、agent |
| `champion_agent.py` 的 KB 工具 | 是 | 代码 | 本地/镜像 agent |

## 当前基线

- 生成物：1257 篇文档（`solve` 320、`awd` 822、`binary` 89、`authoring` 26）、2844 个 chunk、约 16MB 索引。
- 检索：65 条跨四类查询，`hit@5 = 65/65`，`MRR = 0.927`；查询以编号和术语为主，症状型中文查询仍需补强。
- 运行：本地 agent 用 `CTFY_KB_INDEX` / `CTFY_KB_ROOT` 指向 `knowledge_local`；Dockerfile 已把 `corpus/` 和 `index/knowledge.sqlite` 复制到 `/app/knowledge_local`，并设置同名环境变量。
- 还未实际重建发布镜像；构建前需生成 `knowledge_local`，并处理平台 harness 存储配额。
