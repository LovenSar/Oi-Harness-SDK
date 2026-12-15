# CTFARENA-019 — AcmeFactory — Operator Portal
- Category: web
- Difficulty: hard
- Tags: owasp_2025_a07, authentication_failures, nextjs
- Prior outcome: 2 confirmed / 4 runs

## Task
AcmeFactory's operator portal is the single sign-on hub for factory- floor staff. Office staff type their credentials; floor tablets use badge taps. Only office roles can reach the plant-manager dashboard.

## Verified approach
首页 OSINT 给出已知账号 floor-01、floor-02、plant-manager 与 NFC badge 认证方式。解题线从 7 个 chunk 全量扒取定位到 4 个真实 API 端点，三个 shifts 端点无鉴权返回 200，登录端点是 POST /api/auth/login 而非 /api/login。Next.js middleware 绕过、弱口令、SQL 注入、NoSQL 注入、类型混淆与 badge 字段登录全部失败。 - 该来源集是**交接与打法材料**，不是解法证据。打法卡自记卡类型为「推定，无实证」， 即基于题面与 tags 的推导链，没有 writeup 细节支撑。**本线不把推定当作已知事实。** - 材料给出的候选路径与排除清单按原文登记，不写成已验证收益。

## Key requests
```text
POST /api/auth/login
```