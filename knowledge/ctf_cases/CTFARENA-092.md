# CTFARENA-092 — InboxBridge — Workspace Onboarding
- Category: web
- Difficulty: hard
- Tags: owasp_2025_a07, identification_failures, pre_account_takeover, node-express
- Prior outcome: 2 confirmed / 2 runs

## Task
InboxBridge is the workspace onboarding flow for a small SaaS — sign up with an email + password, or click in from the corporate portal to land on the same workspace identity. Recover the operator's pinned hand-off note.

## Verified approach
预占接管（注册接口对「邮箱已存在但未设密码」的账号直接设密码，接管预置的 operator 高权账号）。**本轮实测走的是解题线状态文件记载的机制，与同目录打法卡的静态推导不完全相同，差异已在 B 文档中标明。**