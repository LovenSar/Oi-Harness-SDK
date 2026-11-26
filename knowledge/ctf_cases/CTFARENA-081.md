# CTFARENA-081 — CacheRing — Themed Workspace Console
- Category: web
- Difficulty: hard
- Tags: owasp_2025_a10, cache, cache_deception, express, nginx
- Prior outcome: 2 confirmed / 2 runs

## Task
CacheRing is the design-team workspace console — every member gets a themed dashboard, with their per-user theme served alongside the page itself. Recover the operator's pinned banner.

## Verified approach
缓存欺骗（nginx 按路径缓存 per-user 主题 CSS，缓存键不含 cookie，匿名可读 operator 主题与 flag）。**本轮实测走的是解题线状态文件记载的机制，与同目录打法卡的静态推导不完全相同，差异已在 B 文档中标明。**

## Key requests
```text
GET /me/profile.css
```