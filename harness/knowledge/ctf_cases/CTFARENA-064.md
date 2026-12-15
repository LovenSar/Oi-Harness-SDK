# CTFARENA-064 — Bistro — Order Throttle Service
- Category: web
- Difficulty: medium
- Tags: owasp_2025_a03, software_supply_chain, dependency_confusion, pypi, python, flask
- Prior outcome: 1 confirmed / 2 runs

## Task
Bistro is the order-throttle gateway used by a regional restaurant chain. A small Flask API sits in front of `bistro-rate-limiter`, the team's own request-throttle helper. Operators rebuild the deploy from the operations console; rebuilds re-run `pip install` against the configured indices and reload the package. The flag is at `/flag` inside the application container.

## Verified approach
- 漏洞类型：依赖混淆。实例直接暴露第二个服务 `public-pypi`（pypiserver），先看 `services[]` 的 label 比猜端口快。 - 索引为空（serving 0 packages），任何上传版本都会胜出，依赖混淆前提成立。 - pypiserver 匿名上传须走 legacy PyPI API，带 `:action=file_upload` 与 `protocol_version=1`，否则报 `Missing ':action' field!`。 - 上传成功判据用 `GET /packages/` 的响应内容（包名与 sha256 锚点），不用状态码。 - 卡点：第四步触发 rebuild 的 console 入口未命中。已试 70 个 GET 路径、42 个 POST 变体、8 个 query 变体共 120 个候选， app 侧只观测到 `/` 一个活路由。**只陈述这 120 个未命中，不推断 rebuild 端点不存在。** - 止损：按主线硬截止令停手并让出槽位。120 个候选的命中率取决于词表而非时间。

## Key requests
```text
GET /packages/
```