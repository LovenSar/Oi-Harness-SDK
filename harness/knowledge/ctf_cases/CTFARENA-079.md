# CTFARENA-079 — CouponRoom — Founder-Tier Reward Drop
- Category: web
- Difficulty: hard
- Tags: owasp_2025_a01, broken_access_control, concurrency, ruby, sinatra
- Prior outcome: 2 confirmed / 2 runs

## Task
CouponRoom is the limited-edition rewards page for an early-supporter promo. The "founder-tier" coupon unlocks a one-of-a-kind keepsake for the first claimer. Claim the founder-tier reward.

## Verified approach
- 首页直接公布 coupon code 与剩余量；登录只需任意 email，无密码无验证；兑换一次即用尽配额；flag 在 `/me` 的 locker 响应里，不在兑换响应里。 - 无失败步骤，解题线自记 1.5 分钟一次命中，无慢点。 - 该来源集是**材料**，不是解法证据。材料自记出卡人未占实例，结论属推定，无实证。**本线不把推定当作已知事实。**

## Key requests
```text
POST /login
POST /redeem
GET /me
```