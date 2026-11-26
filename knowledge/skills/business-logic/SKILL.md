---
name: business-logic
description: 业务逻辑缺陷——信任客户端字段、账号合并、可预测序号
immutable: false
---
# 业务逻辑打法

- 客户端提交的金额/折扣/数量一律改大改负（016: discountCents=999999 → 负总价 → surprise_gift 吐 flag）。
- merge/link/change-email 流程的目标账号参数是越权点（017: 合并进 ops 账号）。
- 注册奖励/验证码序号可预测则可领他人（018）。
- 非英文站点载荷要多语言变体（017 意大利语界面）。

## 实战记录
- CTFARENA-016: 负总价触发隐藏礼物字段
- CTFARENA-017: 账号合并接管 ops
