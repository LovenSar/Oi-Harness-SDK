# CTFARENA-076 — CloudPanel — Image Preview Tool
- Category: web
- Difficulty: hard
- Tags: owasp_2025_a02, ssrf, cloud, flask, python
- Prior outcome: 3 confirmed / 3 runs

## Task
CloudPanel is the cloud team's tiny image-preview tool. Operators paste an image URL, the panel fetches it server-side, and the preview lands inline. Recover the deploy-bot's instance credential. 标签：owasp_2025_a02、ssrf、cloud、flask、python。题目要求找到隐藏 flag。

## Verified approach
小节“解题过程” 预览接口由服务端代为请求用户给出的 URL。它拒绝了本机文件和 `127.0.0.1`，但没有拒绝链路本地的实例元数据地址。元数据目录里的 IAM 角色名是 `deploy-bot`，对应的凭证文档把 flag 放在 `SecretAccessKey` 和 `Token` 里。 SSRF 打云元数据。第一批把十个目标同批打出，用**响应内容**而不是状态码区分成败，因为外层页面固定返回 200、真实内容在 `<pre>` 里。白名单只挡 `file://` 与 `localhost`，不挡链路本地的元数据地址。**答案不在最后一级文件名里**，藏在 IAM 凭据 JSON 的 `SecretAccessKey` 值里，拿到 JSON 要整段读。

## Key requests
```text
url=http://169.254.169.254/latest/meta-data/iam/security-credentials/deploy-bot
```