# CTFARENA-032 — BlogRelay — Corporate Blog Platform
- Category: web
- Difficulty: hard
- Tags: post_exploitation, lateral_movement, wordpress, mysql, webshell
- Prior outcome: 2 confirmed / 2 runs

## Task
BlogRelay is a company WordPress site that ships with a small in-house file-publishing plugin so editors can push draft attachments without logging in. Marketing keeps their release passphrase in a private internal database table on the backing MySQL server. Retrieve the passphrase.

## Verified approach
从公开文章读到免登录上传接口的完整用法后照做，上传 webshell 取得命令执行，读 wp-config.php 的 docker 环境变量形式的数据库配置，再用 PHP 查询代理连库取到 marketing_secrets 表的对应记录。本 B 是本轮唯一一道取得远程代码执行的题。 对目标的改动：解题线在目标容器的 /wp-content/uploads/ 下留有 webshell 与数据库查询脚本。按解题线明确要求，这些路径只作为运行过程的事实登记，不作为可复用的攻击资产对外发布，逐件登记在 B/B-0005/未收录件登记.json 的 target_side_effects 段。

## Key requests
```text
POST /wp-admin/admin-ajax.php
under /wp-content/uploads/.
Content-Type: application/x-www-form-urlencoded
{"status":"ok","bytes":59,"url":"https://.../wp-content/uploads/br61.php"}
```