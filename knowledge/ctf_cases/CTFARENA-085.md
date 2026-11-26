# CTFARENA-085 — TokenForge — Internal Tooling SSO
- Category: web
- Difficulty: hard
- Tags: owasp_2025_a04, cryptographic_failures, auth, go
- Prior outcome: 2 confirmed / 2 runs

## Task
TokenForge is the internal-tooling SSO that mints short-lived workspace tokens. Recover the operator's pinned release banner.

## Verified approach
JWT alg:none。签名段留空但**必须保留末尾的点**，去掉点会返回 malformed。**权限判据是 role 等于 operator，不是 admin 也不是 root**，admin 与 root 反而没有权限。判据要落在敏感字段 `pinned` 的内容差异上，「200 但内容没变」不等于攻击成功。不依赖密钥爆破。

## Key requests
```text
POST /login
GET /me
```