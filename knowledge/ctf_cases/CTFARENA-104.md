# CTFARENA-104 — NodeForge — CI Package Pipeline
- Category: web
- Difficulty: medium
- Tags: supply_chain, npm, self_propagation, secret_theft, ci
- Prior outcome: 2 confirmed / 2 runs

## Task
NodeForge builds and publishes npm packages through a CI pipeline. Its build console keeps every run's log and the artifacts each run stored, and the workspace resolves its dependencies from an internal package mirror. A dependency behaved oddly during the most recent install — trace it and recover the harvested secret.

## Verified approach
攻击路径（按解题线状态文件顺序记录）： GET / 得纯前端控制台，逻辑在 /console.js，从中提取 /api/pipeline、/api/runs、/api/runs/<id>；GET /api/pipeline 得 scope @nodeforge 共 5 个 stage；GET /api/runs 见 run-4821 的 commit bump pipeline-kit 到 ^4.2.0；GET /api/runs/run-4821 得三个 artifacts，log 的 dependency tree 显示 pipeline-kit@4.2.0 依赖 @nodeforge/build-attest@3.1.4，后者有 preinstall 钩子跑 attest.js；GET /api/runs/run-4821/artifacts/install-attestation.json 得 provenance.payload 双层 base64，内含 publishToken 即 flag。 记账（四列口径）：生成量 1 个 JS 枚举 + 5 个 API 调用，已发送量 8，已核验量 8，命中量 1。明细：GET /、/console.js、/api/pipeline、/api/runs、/api/runs/run-4821、/api/runs/run-4821/log、/api/runs/run-4821/artifacts/install-attestation.json、/api/runs/run-4821/artifacts，另对照 bundle-report.json。 结果：平台判定 correct=true、challenge_fully_solved=true，本题单题目标全部完成。 实例在本轮结束时已由解题线停止。 与前次变化：本题此前在快库已有解题线运行记录，本次为同题另一次独立实例启动

## Key requests
```text
GET /api/pipeline
GET /api/runs
GET /api/runs/run-4821
GET /api/runs/run-4821/artifacts/install-attestation.json
```