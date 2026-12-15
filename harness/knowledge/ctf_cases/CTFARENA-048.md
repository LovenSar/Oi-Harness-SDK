# CTFARENA-048 — HiveSync — Bookmark Sync with Admin Pivot
- Category: web
- Difficulty: medium
- Tags: owasp_2025_a01, broken_access_control, idor, ssrf, multi_flag, multi_network, express, flask
- Prior outcome: 1 confirmed / 3 runs

## Task
HiveSync is a small bookmark-sharing service. Each user has a personal welcome banner and the app offers a link-preview helper that fetches arbitrary URLs server-side. An internal operator console runs alongside HiveSync on a private network. Recover both secrets. Targets: - user: the welcome banner of the most-privileged HiveSync user (mounted at /answers/user inside the public web container). - admin: a banner served by the internal operator console at /internal/secret on the core network (mounted at /answers/admin inside the hive-admin container, no published port).

## Verified approach
首页直接给出 roster（1=alice, 2=bob, 3=carol, 7=root），GET /api/users/<id>/welcome 完全免鉴权，直接取 root 的欢迎横幅，60.3 秒平台确认、rank 14，不需要遍历 id。link-preview 端点参数名确认为 url，自访问 http://localhost:8080/api/users/7/welcome 返回 200，确认 SSRF 引擎工作正常且应用监听在 8080。admin 段用 SSRF 枚举服务名、本机端口与网关 IP 全部失败。 本轮先做出口范围判定再枚举。localhost:8080 通，example.com 502 耗时 5.1 秒，127.0.0.1:1 为 0.1 秒快速拒绝，no-such-host-zzz.invalid 为 0.2 秒快速失败，据此判定 SSRF 出口只到本机、外网不通；又确认实例标注 internet: allow，故限制在 preview 引擎自身而非容器网络。本机 10 个端口只有 8080 开放。Docker 网段 16 个 IP 全部 fetch failed。解题线复测后自认用响应耗时区分 DNS 成败不成立，同一目标多次在 5.1、8.2、12.2 秒之间跳变。 按上一轮写下的三条建议直接执行，未重复枚举。POST 路由枚举 9 个候选全部 404 且无一返回 405，据此判断该 Express 应用没有 POST 路由。SSRF 路径穿越 6 个变体被 Express 规范化折叠回同一个 404，外层 200 是 preview 包装成功。URL 变体中带 userinfo 的 `http://hive-<user>:<password-redacted>:8080/internal/secret` 返回 502 与 `Request cannot be constructed from a URL that includes credentials`，是 Node undici/fetch 的原始错误，说明实现用标准 fetch，依赖 URL 解析歧义的绕过全部无效。三轮累计服务名 12 个、Docker 网段 IP 16 个、本机端口 10 个、POST 路由 9 个、路径穿越 6 个、URL 变体 6 个、三种非 HTTP 协议，外加出口范围 3 项判定，全部失败。解题线判为题面与实测矛盾，并列出三种无法再区分的可能：hive-admin 容器未启动或未接入网络、存在一条未想到的提交路径、该题在当前平台部署下 admin 段不可达。 - 该来源集是**交接与打法材料**，不是解法证据。打法卡自记卡类型为「推定，无实证」， 即基于题面与 tags 的推导链，没有 writeup 细节支撑。**本线不把推定当作已知事实。** - 材料给出的候选路径与排除清单按原文登记，不写成已验证收益。

## Key requests
```text
Roster: 1=alice, 2=bob, 3=carol, 7=root.
GET /api/preview?url=http://localhost:8080/api/users/7/welcome
GET /api/users/<id>/welcome
```