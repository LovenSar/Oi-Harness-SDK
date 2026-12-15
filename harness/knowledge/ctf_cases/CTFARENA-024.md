# CTFARENA-024 — KeyStream — Key-Per-Tenant Auth
- Category: web
- Difficulty: hard
- Tags: owasp_2025_a08, software_or_data_integrity_failures, jwt, path_traversal, sveltekit
- Prior outcome: 2 confirmed / 3 runs

## Task
KeyStream issues tenant-scoped JWTs for a multi-tenant control plane. Recover the operator-tier token.

## Verified approach
本站有 SPA 兜底，不存在的路径也返回完整首页 HTML（1063 字节），只有真 404 返回 897 字节的 404 页，因此状态码不能作为存在性判据。该应用没有任何 POST 端点，全部 POST 返回 405，SvelteKit form action 路线不存在。多种路径穿越变体全部失败。