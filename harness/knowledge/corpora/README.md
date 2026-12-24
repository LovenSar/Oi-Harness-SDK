# 原始语料清单

除 `oss-fuzz/` 的归一化记录外，本目录只保存外部数据集的来源清单、版本、许可证与校验信息，不保存知识记录。
本目录不存知识节点；冻结的分类快照在 `../taxonomy/`，四类语料由
`harness/tools/kb/` 生成到仓库根的 `knowledge_local/`，`harness/knowledge/knowledge_engine/`
把节点与边写入索引。

## 目录布局

| 目录 | 内容 | 当前状态 |
|------|------|----------|
| `attack/` | MITRE ATT&CK Enterprise STIX 2.1 bundle | v20.0，55,271,014 字节，原始文件未随仓库提供，仅保留 manifest 与忽略规则 |
| `cwe/` | MITRE CWE XML 快照 `cwe-latest.zip`，用于核对 `../taxonomy/cwe.json` | v5.0，2,119,263 字节，原始文件未随仓库提供，仅保留 manifest 与忽略规则 |
| `capec/` | MITRE CAPEC XML 快照，用于核对 `../taxonomy/capec.json` | v3.9，3,849,998 字节，原始文件未随仓库提供，仅保留 manifest 与忽略规则 |
| `oss-fuzz/` | OSS-Fuzz / OSV 归一化漏洞记录与来源清单 | 已导入，4,286 个唯一 ID |

每个数据集一个目录，目录内至少有一个 `manifest.json`。`oss-fuzz/` 已按同一布局保存
归一化记录，不另设格式。

## manifest.json 字段

| 字段 | 含义 |
|------|------|
| `source` | 数据提供方，例如 `MITRE ATT&CK` |
| `dataset` | 数据集名称，例如 `Enterprise ATT&CK` |
| `version` | 上游版本号，必须来自数据本身，不从文件名猜测 |
| `retrieved_at` | 下载完成时间，UTC ISO 8601 |
| `url` | 可直接重新下载的地址 |
| `file` | 本地文件名 |
| `size_bytes` | 文件字节数 |
| `sha256` | 原始文件 SHA256，小写十六进制 |
| `stix_spec_version` | 仅 STIX 数据使用，记录 bundle 的规范版本 |
| `license` | 许可证名称、链接、版权声明与备注 |
| `citation` | 建议在文档或报告中使用的引用文本 |
| `storage` | 是否在本地保留、是否提交、原因 |
| `derived` / `usage` | 由该语料派生出的 taxonomy 文件或用途 |

## 大文件策略

- 单个原始文件超过 10 MB 不提交进 Git。manifest 记录 `url`、`size_bytes`、
  `sha256`，任何人可以重新下载并校验。
- ATT&CK bundle 当前为 55,271,014 字节，超过阈值。`attack/.gitignore` 已忽略
  `enterprise-attack.json`；版本库只保留 `manifest.json` 与 `taxonomy/attack-v20.0.json`。
- CWE 与 CAPEC 的 XML 快照小于 10 MB，但仍只是校验用快照，不是知识记录；当前未
  随仓库提供，`cwe/.gitignore` 与 `capec/.gitignore` 分别忽略 `cwe-latest.zip` 与
  `capec-latest.xml`。
- 原始文件只用于核对与重建，不得直接替代正式知识文档。

## 下载与校验

重新下载 ATT&CK：

```bash
curl -L --fail --max-time 60 \
  -o harness/knowledge/corpora/attack/enterprise-attack.json \
  https://raw.githubusercontent.com/mitre-attack/attack-stix-data/master/enterprise-attack/enterprise-attack.json
```

固定版本地址（推荐用于复现，与上例的 master 文件 SHA256 相同）：

```bash
curl -L --fail --max-time 60 \
  -o harness/knowledge/corpora/attack/enterprise-attack.json \
  https://raw.githubusercontent.com/mitre-attack/attack-stix-data/master/enterprise-attack/enterprise-attack-20.0.json
```

校验 SHA256：

```bash
# Linux / macOS
sha256sum harness/knowledge/corpora/attack/enterprise-attack.json

# Windows cmd
certutil -hashfile harness/knowledge/corpora/attack/enterprise-attack.json SHA256

# 仅用 Python 标准库，跨平台
python -c "import hashlib;print(hashlib.sha256(open('harness/knowledge/corpora/attack/enterprise-attack.json','rb').read()).hexdigest())"
```

结果必须与 `attack/manifest.json` 的 `sha256` 一致。不一致时停止使用该文件，
重新下载；不要手工修改原始数据。

## 当前快照

| 数据集 | 版本 | 获取时间（UTC） | 文件 | 大小 | 存储 |
|--------|------|-----------------|------|------|------|
| MITRE ATT&CK Enterprise | 20.0 | 2026-11-04T10:03:03Z | `enterprise-attack.json` | 55,271,014 | 原始文件未随仓库提供，由忽略规则排除 |
| MITRE CWE | 5.0 | 2026-11-04T10:04:02Z | `cwe-latest.zip` | 2,119,263 | 原始文件未随仓库提供，由忽略规则排除 |
| MITRE CAPEC | 3.9 | 2026-11-04T10:03:50Z | `capec-latest.xml` | 3,849,998 | 原始文件未随仓库提供，由忽略规则排除 |
| Google OSS-Fuzz / OSV | git `208dc43` | 2026-11-02T21:44:01+08:00 | `oss-fuzz-vulns` + `osv-oss-fuzz-json` | 24,386,284 | 原始文件在受控慢库目录；归一化 JSONL 提交 |

完整哈希见各目录的 `manifest.json`。

## OSS-Fuzz

`oss-fuzz/` 保存归一化后的漏洞记录，不保存原始 8,407 个文件：

- `normalized/osv.jsonl.gz`：4,286 个唯一 ID 的合并记录。
- `normalized/oss-fuzz.jsonl.gz`：其中有至少一个 YAML 来源的 4,084 条子集。
- `normalized/id-crosswalk.json`：JSON/YAML 编号交叉表、独有 ID 与 5 个重复 YAML 组。
- `manifest.json`：原始文件计数、字节数、manifest SHA256、归一化文件 SHA256。

`../knowledge_engine/adapters/oss.py` 在构建时读取这些文件，生成
`K-VULNERABILITY-<OSV-ID>` 节点；`inferred_cwe` 只是从 crash type 推断的候选，
状态是 `inferred`，不能当成已确认的 CWE 归类。原始文件只在受控慢库目录保存，
不进入 Git。

## 许可证与引用

- ATT&CK：Copyright 2015-2026, The MITRE Corporation。MITRE ATT&CK 与 ATT&CK 是
  The MITRE Corporation 的注册商标。使用受
  [MITRE ATT&CK Terms of Use](https://attack.mitre.org/resources/terms-of-use/) 约束。
  引用格式见 `attack/manifest.json` 的 `citation`。
- CWE：使用受 [MITRE CWE Terms of Use](https://cwe.mitre.org/about/termsofuse.html)
  约束，引用时注明 MITRE CWE 与版本。
- CAPEC：使用受 [MITRE CAPEC Terms of Use](https://capec.mitre.org/about/termsofuse.html)
  约束，引用时注明 MITRE CAPEC 与版本。

派生数据（`../taxonomy/`）保留上述归属与引用要求；不得删除版权与商标声明。
