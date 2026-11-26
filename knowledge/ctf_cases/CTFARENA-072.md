# CTFARENA-072 — PingCheck — Network Health Dashboard
- Category: web
- Difficulty: medium
- Tags: owasp_2025_a05, injection, command_injection, go
- Prior outcome: 1 confirmed / 1 runs

## Task
PingCheck is the on-call team's ad-hoc network-health dashboard. Operators monitor a small list of upstream hosts and run quick reachability checks. Recover the deploy-bot's release token. 标签：owasp_2025_a05、injection、command_injection、go。题目要求找到隐藏 flag。

## Verified approach
小节“解题过程” 快速检查把 `host` 拼进本机执行的探测命令。`kind=ping` 时，分号后面的 `cat /flag` 被 shell 当成下一条命令执行，输出出现在结果页的 `<pre>` 里。页面上的 `*.internal` 主机名不需要从客户端去访问。