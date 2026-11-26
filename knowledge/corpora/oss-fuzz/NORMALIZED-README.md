# OSS-Fuzz / OSV 归一化输出

本目录由 `QuickDatabase/工具/normalize_oss_fuzz.py` 生成，只读暂存的 `原件/`，不修改原件，不写入 `SlowDatabase_AB`。

## 文件

- `osv.jsonl.gz`：全部唯一编号的合并记录，共 4286 条，按 id 排序。
- `oss-fuzz.jsonl.gz`：至少有一个 `oss-fuzz-vulns` YAML 来源的合并记录，共 4084 条，按 id 排序。
- `id-crosswalk.json`：来源计数、`json_only` / `yaml_only` 编号列表、YAML 重复编号组。
- `README.md`：本说明。

两个 JSONL 中的同一 id 内容完全一致；前者是全部记录，后者是带 YAML 来源的子集。所有路径都相对暂存根目录，使用 `/` 分隔。

## 合并规则

- 同一 id 的 JSON 与 YAML 合成一条记录；`sources` 列出每个原始文件及 SHA256，JSON 在前，YAML 按路径排序。
- 标量字段优先取 JSON（OSV 导出），缺失时回退到 YAML；`withdrawn` 取第一个非空值。
- `packages`、`ranges`、`references` 汇总所有来源的全部 `affected`/引用条目：同名同生态系统的包补齐缺失 `purl` 后去重；同一 `type`/`repo`/`events` 的范围合并 `versions` 后去重。
- `ranges[].versions` 来自该 affected 条目自身的 `versions`；跨来源版本集合取并集。
- 同一 id 有多份内容不同的 YAML 时，不覆盖：全部文件进入 `sources`，同时全部进入 `duplicate_variants`（含被判为规范版本的那一份）。规范版本优先选非 `https_` 包目录路径，否则取路径字典序最小者。
- `severity` 取汇总后第一个非空的 `affected[].ecosystem_specific.severity`，只保留 LOW/MEDIUM/HIGH/CRITICAL，其余记为异常并置空。
- `crash_type` / `crash_state` 从 `details` 的 `Crash type:` / `Crash state:` 行解析；状态行直到空行或代码围栏为止。
- `inferred_cwe` 仅做保守关键词映射，`cwe_status` 固定为 `inferred`，不表示上游确认。

## 计数

```json
{
  "duplicate_yaml_groups": 5,
  "json_files": 4275,
  "json_only": 202,
  "json_unique": 4275,
  "overlap": 4073,
  "unique_ids": 4286,
  "yaml_files": 4132,
  "yaml_only": 11,
  "yaml_records": 4089,
  "yaml_unique": 4084
}
```

`yaml_files` 是 `oss-fuzz-vulns` 快照的全部文件数（含 `.git`）；实际解析的 YAML 记录数看 `yaml_records`，其余文件是脚本、文档和 `.git` 对象，不产生记录。YAML 重复组共 5 个，涉及 10 个文件。

与任务给定预期值的差异：无。

## 可复现性

JSONL 按 id 排序，UTF-8、`ensure_ascii=False`；gzip 使用 `mtime=0`、压缩级别 9。相同输入应生成相同字节。

## 校验

第一轮（源文件与 `sources` 对应）：通过。核对 8364 个源文件，缺失 0，多余 0，哈希不符 0，id 不符 0，重复登记 0。

第二轮（gzip 与交叉表）：通过。`osv.jsonl.gz` 4286 行，`oss-fuzz.jsonl.gz` 4084 行，mismatch 0 项。

## 限制

来源获取时间、下载来源和跨源版本对应关系未核验；`oss-fuzz-vulns` 是包含未提交状态的快照。归一化只重组字段，不证明漏洞内容已被复现或上游确认。
