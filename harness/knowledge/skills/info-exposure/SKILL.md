---
name: info-exposure
description: 信息暴露——审计日志、无鉴权导出、sourcemap、吞异常端点
immutable: false
---
# 信息暴露打法

- audit/export/logs/metrics/tail 类端点**不带 cookie 也请求一次**——鉴权失败被吞的接口直接吐数据（029: authed:false 但全量 notes）。
- 日志里常有 release_token（026: /api/audit/tail 三行之一带 flag）。
- sourcemap 还原 admin 代码（004）；.git/HEAD、.env、package.json 常规探测。

## 实战记录
- CTFARENA-026: 审计尾巴直接吐 token
- CTFARENA-029: 吞异常导出全量数据
