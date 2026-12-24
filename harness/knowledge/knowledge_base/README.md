# 知识库框架

这个目录是仓库内的统一知识库框架。四类内容都在 `harness/knowledge/knowledge_base/` 下，原始资料、手工文档、生成语料和索引都不依赖仓库外的路径。

架构图和读写边界见 [`harness/docs/KNOWLEDGE_ARCHITECTURE.md`](../../docs/KNOWLEDGE_ARCHITECTURE.md)。

当前四类的边界、目录、文档契约和入库流程已经固定，四类目录中已有种子文档和方法卡。后续进来的案例按 `_incoming/` 的模板逐个分类、脱敏、验证、归档，再进入对应目录。

## 四类

| 目录 | 类别 | 负责什么 | 不负责什么 |
| --- | --- | --- | --- |
| `01-solve/` | 解题 | 具体题目的入口、利用链、验证、失败路径；把 AWD/二进制的方法组合成可执行流程 | 不重复 ATT&CK 技术描述、不重复 CVE 原文、不保存 flag/凭据 |
| `02-authoring/` | 出题 | 出题模式、约束、服务面、flag 位置、难度校准、现实案例和 CVE 的设计理解 | 不写完整解题 walkthrough；不复制公开 CVE 原文而不给分析 |
| `03-awd/` | AWD | MITRE ATT&CK、Web 攻防、横向移动、驻留、检测与响应、AWD 场景 | 不把单题 CTF 过程当 AWD 方案；不重复二进制利用细节 |
| `04-binary/` | 二进制分析与漏洞 | 密码学、逆向、Pwn、取证、漏洞研究、公开 CVE、CWE | 不重复 Web 业务逻辑；不把 CVE 列表当分析 |

`01-solve` 是消费层，可以引用 `03-awd` 和 `04-binary` 的技术卡；引用时给稳定 ID 和链接，不复制正文。四类之间允许交叉引用，但一个文档只有一个主类。

## 目录

```text
knowledge_base/
├── README.md                 # 本文件：框架、原则、流程
├── taxonomy.json             # 四类、子类、状态、字段、脱敏规则
├── 01-solve/
│   ├── cases/                # 具体题目/engagement（当前占位）
│   └── methods/              # 入口、验证、枚举、止损等方法（当前占位）
├── 02-authoring/
│   ├── patterns/             # 出题模式（当前 8 篇）
│   ├── real-world/           # 现实案例/事件
│   ├── cves/                 # 现实 CVE 的设计理解
│   └── checklists/           # 出题审阅清单
├── 03-awd/
│   ├── playbooks/            # AWD 攻防流程（当前 6 篇）
│   ├── attck/                # ATT&CK 战术/技术（生成卡在索引里）
│   ├── web/                  # Web 攻防
│   ├── lateral/              # 横向移动
│   ├── persistence/          # 驻留
│   ├── detection/            # 检测、响应、取证
│   └── scenarios/            # AWD 场景与靶场
├── 04-binary/
│   ├── patterns/             # 二进制/漏洞研究方法卡（当前 6 篇）
│   ├── crypto/               # 密码学
│   ├── reversing/            # 逆向
│   ├── pwn/                  # Pwn
│   ├── forensics/            # 取证
│   ├── cves/                 # 公开 CVE 资料
│   └── cwe-capec/            # CWE/CAPEC 种子目录
├── _incoming/                # 新案例落地区，未分类/未脱敏前不进正式目录
└── _source/                  # 原始题库副本（gitignore，构建输入）
```

跨题打法放在 `harness/knowledge/ctf_playbook.md`，由 `harness/tools/kb/kb_build.py` 索引为 `solve/playbooks/ctf_playbook`。生成卡按分类归属，CWE 写入 `binary/cwe/`，CAPEC 写入 `awd/capec/`。

## 文档字段

仓库文档由 `harness/tools/kb/kb_sources.py` 的 `repo_doc()` 解析。它识别以下可选的 YAML frontmatter 字段：

```yaml
category: solve                    # 可选；覆盖目录推导的类别
title: IconHaus — Brand Icon Library
name: IconHaus                     # title 缺省时的回退名称
aliases: [iconhaus]                # 并入检索标签
tags: [cve_2021_41773, apache_httpd]
description: 一句话摘要
```

- 文档 ID 由 `category/subcategory/文件名` 生成，`source` 自动记录仓库相对路径；`repo_doc()` 不读取 frontmatter 中的 `id` 或 `source`。
- `status` 用正文中的 HTML 注释标记：`<!-- status: verified -->`、`<!-- status: inferred -->` 或 `<!-- status: raw -->`。没有该标记时，路径包含 `knowledge/` 记为 `verified`，否则记为 `inferred`。当前构建器统一写入 `confidence=0.8`。
- `status` 描述证据强度，不是重要性。`verified` 必须有可复现证据。
- 原始大文件放 `_source/` 或 `_incoming/`，不复制进正文。跨类引用写在正文中；`related` 字段当前不被 `repo_doc()` 读取。

## 入库流程

1. 新案例先放 `_incoming/<slug>/`，保留原始材料，填写 `TEMPLATE.md`。
2. 判断主类；只有一个主类，跨类引用写在正文中。
3. 脱敏：删除 flag、JWT、token、口令、私钥、靶场实例域名和内部主机名；保留可复现的请求形态和技术术语。
4. 写正式文档：对象、动作、条件、结果、证据、边界。不要把题面原文整段复制；给来源和摘要。
5. 放到对应目录；补全正文中的跨类引用；重建索引。
6. 复核：事实、来源、脱敏、状态、索引命中；确认后再标记 `verified`。

## 构建与检索

原始题库副本在 `harness/knowledge/knowledge_base/_source/0xCCAgent_CTFCase/`（gitignore）。从仓库根目录构建：

```bash
python harness/tools/kb/kb_build.py --case-root harness/knowledge/knowledge_base/_source/0xCCAgent_CTFCase
python harness/tools/kb/kb_query.py search "横向移动" --category awd
python harness/tools/kb/kb_eval.py
```

生成物在仓库根的 `knowledge_local/`：`corpus/`、`manifest.json`、`index/knowledge.sqlite`。`_source/` 和 `knowledge_local/` 不提交；正式文档、README、taxonomy 和索引工具提交。

## 与 `harness/knowledge/` 和 `knowledge_local/` 的关系

- `harness/knowledge/knowledge_base/` 是**人维护的框架和事实源**：四类文档、案例、方法、规则。
- `harness/knowledge/` 是**共享卡和镜像用产物**：`ctf_cases/` 的薄卡片、`ctf_playbook.md`、主题卡、taxonomy 与图谱引擎；构建器会把它和 `knowledge_base/` 一起索引。
- `knowledge_local/` 是**本地生成的语料与 FTS5 索引**，供 agent 的 `kb_search`/`read_case_dossier` 使用。Dockerfile 将 `harness/knowledge/` 复制到 `/app/knowledge/`，将 `knowledge_local/corpus/`、`index/knowledge.sqlite`、`manifest.json` 复制到 `/app/knowledge_local/`；构建镜像前必须先生成这些文件。

## 原则

- 一物一词，一事一动词；同一对象不换别名。
- 先框架后内容：没有证据的案例标 `raw`/`inferred`，不要为了填满目录而编造。
- 公开 CVE、ATT&CK、CWE/CAPEC 只作为依据；要写清版本、前置条件、影响和边界。
- 任何 flag、凭据、token、私钥、实例地址都不进入正式文档。
- 后进来的案例逐个学习、逐个归档；不批量猜测。
