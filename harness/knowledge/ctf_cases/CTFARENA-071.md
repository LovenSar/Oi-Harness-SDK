# CTFARENA-071 — NetMap — Topology Discovery Console
- Category: web
- Difficulty: medium
- Tags: owasp_2025_a03, software_supply_chain, git_mirror_compromise, floating_ref, python, flask
- Prior outcome: 0 confirmed / 3 runs

## Task
NetMap is the operations console for an internal network-topology scanner. The scanner library, `auth_shim`, is tracked by git from the team's internal git mirror — every redeploy runs `git pull` to pick up the latest commit on `main` so security patches roll out automatically. Operators trigger redeploys from the operations console. The flag is at `/flag` inside the application container.

## Verified approach
- 归档动作：只读核对记录字段、目录结构与来源路径存在性。 - 实际操作：把 `record_kind` 由历史值 `run_candidate` 归一为 v1 合法值 `source`， 补 `schema_version`、`source_path_original`、`unknown_reasons` 与 `evidence`。 **未改写 `来源原件/` 下任何字节**，该目录本为空。 - 可观察结果：仍无任何可核验的题面、请求、响应或结果证据。 - 运行结果：未执行。本线不操作题目目标，不发起新请求。 - 相对前次变化：仅登记格式归一，无新增事实，无新增证据。