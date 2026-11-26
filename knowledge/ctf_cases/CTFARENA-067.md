# CTFARENA-067 — MetricVault — Internal Telemetry API
- Category: web
- Difficulty: medium
- Tags: owasp_2025_a03, software_supply_chain, maintainer_compromise, hostile_takeover, rubygems, sinatra, ruby
- Prior outcome: 0 confirmed / 3 runs

## Task
MetricVault is the internal telemetry API written in Ruby/Sinatra. Day-to-day deploys honour Gemfile.lock integrity, but operators can apply a single-gem patch upgrade from the operations console — this re-resolves only the named gem against the team's gems mirror, bumps it in the lockfile, and reloads the app. The team trusts gems hosted on the mirror because only authorised maintainers can publish. The flag is at /flag inside the application container.

## Verified approach
- 归档动作：只读核对记录字段、目录结构与来源路径存在性。 - 实际操作：把 `record_kind` 由历史值 `run_candidate` 归一为 v1 合法值 `source`， 补 `schema_version`、`source_path_original`、`unknown_reasons` 与 `evidence`。 **未改写 `来源原件/` 下任何字节**，该目录本为空。 - 可观察结果：仍无任何可核验的题面、请求、响应或结果证据。 - 运行结果：未执行。本线不操作题目目标，不发起新请求。 - 相对前次变化：仅登记格式归一，无新增事实，无新增证据。