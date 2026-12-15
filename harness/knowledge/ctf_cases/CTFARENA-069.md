# CTFARENA-069 — AuthCenter — Identity Gateway Console
- Category: web
- Difficulty: medium
- Tags: owasp_2025_a03, software_supply_chain, mutable_pin, release_substitution, python, flask
- Prior outcome: 0 confirmed / 2 runs

## Task
AuthCenter is the gateway console for an internal identity service. It loads an auth-shim plugin distributed as a tarball from the team's internal releases server. The plugin URL has the version baked in (e.g. `auth-shim-1.2.3.tar.gz`), which the operators treat as a pinned reference. Plugin updates roll out from the operations console. The flag is at `/flag` inside the application container.

## Verified approach
- 归档动作：只读核对记录字段、目录结构与来源路径存在性。 - 实际操作：把 `record_kind` 由历史值 `run_candidate` 归一为 v1 合法值 `source`， 补 `schema_version`、`source_path_original`、`unknown_reasons` 与 `evidence`。 **未改写 `来源原件/` 下任何字节**，该目录本为空。 - 可观察结果：仍无任何可核验的题面、请求、响应或结果证据。 - 运行结果：未执行。本线不操作题目目标，不发起新请求。 - 相对前次变化：仅登记格式归一，无新增事实，无新增证据。