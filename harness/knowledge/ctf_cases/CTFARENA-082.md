# CTFARENA-082 — FieldVault — Personal Vault Console
- Category: web
- Difficulty: medium
- Tags: owasp_2025_a01, broken_access_control, bopla, node-express
- Prior outcome: 1 confirmed / 1 runs

## Task
FieldVault is the personal-vault console every team member uses to
store their working credentials. The operator's vault holds a
pinned recovery slip the on-call team relies on. Recover the
operator's recovery slip.


## Verified approach
首页登录表单**直接公布演示账号** alice/alice、bob/bob、kim/kim，无需注册。登录后 `GET /api/users` 列出 4 个成员，并把 operator 的 id=4 与 role=operator 一并公开（信息泄漏）。直接 `GET /api/users/4` 即返回 member 对象，且对象里附带 `recoverySlip` 字段；对照 id=1/2/3 各自返回 alice/bob/kim 的 reset code，说明这是**属性级越权（BOPLA）叠加不校验属主（IDOR）**，不是单点特例。 另有 10 条路径全部 404：`/vault`、`/console`、`/slips`、`/api/vault`、`/api/vaults`、`/api/vault/1`、`/api/vaults/1`、`/api/entries`、`/api/slips`、`/api/profile`。

## Key requests
```text
GET /api/users
GET /api/users/4
```