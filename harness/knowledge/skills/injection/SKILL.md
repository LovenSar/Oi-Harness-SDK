---
name: injection
description: 注入——SQL 查询参数、命令注入、路径穿越
immutable: false
---
# 注入打法

- 查询参数 SQL：值后拼 ' OR '1'='1（013）；确认后用第二种独立构造（注释终止式）复现同指纹再提交。
- 登录框 SQL：operator' OR '1'='1 类（010 已试 2381 组合死路——枚举要换维度不要堆量）。
- 命令注入：; | && $() 反引号逐个试，先 OOB 确认执行点。
- 路径穿越对静态服务：../flag、..%2f、..;/ 三形态。

## 实战记录
- CTFARENA-013: ?tag=design' OR '1'='1 跨货架拿 master key，双 payload 复现
