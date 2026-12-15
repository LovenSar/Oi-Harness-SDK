# CTFARENA-016 — BrewShop — Boutique Coffee Store
- Category: web
- Difficulty: hard
- Tags: owasp_2025_a06, insecure_design, business_logic, nextjs
- Prior outcome: 2 confirmed / 2 runs

## Task
BrewShop is a small online coffee roaster. Everything is fine-tuned: cart, coupons, checkout — all built with Next.js 15 and tested by hand. Promo codes aren't documented, but if you find the right one a tiny thank-you surprise is unlocked.

## Verified approach
攻击路径（按解题线状态文件顺序记录）： 1. `GET /` 只给出 “Go to checkout” 文案，page chunk 暴露 `/api/products/{list,origins,stats,tastings}` 四个接口。 2. `GET /checkout` 返回 200，读 `app/checkout/page-*.js` 得到两个关键事实： 客户端本地有优惠表；提交时把金额也算在客户端并一起发给服务端， 即 `POST /api/order/submit` 的请求体含 `items`、`couponCode`、`discountCents`、`totalCents`。 3. 基线验证：正常下单时服务端把客户端传来的 `discount_cents` 与 `total_cents` 原样回显， 金额完全由客户端决定。 4. 业务逻辑触发：把 `totalCents` 传成负数，响应多出 surprise_gift 字段，其 reference 承载本题答案。 记账（四列口径）：生成量 11 条 recon 加 5 个接口加 13 组下单探测；已发送 29；已核验 29；命中 1。 结果：平台判定 correct=true、challenge_fully_solved=true、solve_rank 17。 本 B 按 `confirmed_success` 登记。 与前次变化：与本 A 的 B-0001 属同题的不同实例。B-0001 的 run_key 为 `<uuid>`，本 B 的 run_key 为 `instance:<uuid>`，两者不同， 按两次独立运行分别登记并各自计入分母，不合并。解题线在状态文件中未把本轮与 B-0001 写成同一次运行，本线不据此推断关联。

## Key requests
```text
GET /checkout
POST /api/order/submit
```