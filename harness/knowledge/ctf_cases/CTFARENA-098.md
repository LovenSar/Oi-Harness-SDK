# CTFARENA-098 — DnsFlip — Partner Webhook Ingest
- Category: web
- Difficulty: hard
- Tags: owasp_2025_a02, ssrf, dns_rebinding, node-express, python, go
- Prior outcome: 2 confirmed / 2 runs

## Task
DnsFlip is the partner webhook ingest tool — engineers paste a partner hostname and the tool pulls a status banner from the registered partner endpoint. Recover the operator-pinned release banner kept on the internal status host.

## Verified approach
- 题面给出的示例 hostname 原值就是有效值，服务端正常解析并在 banner 里给出 flag；响应里的 `initial 10.20.0.20` 说明机制是 DNS 重绑定，但本题第一次解析就已给出 flag。 - 无失败步骤。18 个绕过候选全部不需要，解题线自记跑完它们是为了取证完整性而不是为了命中。

## Key requests
```text
POST /import
```