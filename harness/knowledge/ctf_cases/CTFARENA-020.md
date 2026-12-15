# CTFARENA-020 — KeyRelay — Password-First Onboarding
- Category: web
- Difficulty: hard
- Tags: owasp_2025_a07, authentication_failures, password_reset, sveltekit
- Prior outcome: 1 confirmed / 2 runs

## Task
KeyRelay lets users reset their password from any device. The support engineer kept the "email preview" debug response on so they could QA the new UI. Just for this sprint. Really.

## Verified approach
解题线的攻击链是五步。 1. `GET /` 拿首页 HTML，从 `app.C08nBQfY.js` 的 `dt={"/":[2],"/account":[-4],"/login":[4],"/vault":[-6]}` 读出路由表只有四个页面。 2. 首页 node2 调用 `fetch("/api/profile/stats")`，据此推出 API 命名风格为 `/api/*`。 3. `POST /api/reset/request` body `{"username":"admin"}` 返回 200 `{"ok":true,"preview_url":"/reset?token=<16hex>"}`。 4. `POST /api/reset/confirm` 字段为 `{"token","username","newPassword"}` 返回 200 `{"ok":true}`。 5. `POST /login`（form-urlencoded）返回 303 跳 `/vault`，响应头带 `Set-Cookie: kr=<32hex>`； `GET /vault` 带该 cookie 返回 200，node5 的 `admin_note` 字段即 flag。 解题线自记的关键反例有三条。confirm 的字段名 `password`、`new_password`、`newPassword` 都返回 ok， 但只有 `newPassword` 真正改写数据库。token 一次性，重复使用返回 invalid token。 除 admin 外的 26 个用户名候选在 confirm 阶段全部返回 invalid token。 结果状态：**平台确认成功（confirmed_success）**。 解题线在本题一轮打通，平台回执确认成功。

## Key requests
```text
POST /api/reset/request
POST /api/reset/confirm
POST /login
GET /vault
```