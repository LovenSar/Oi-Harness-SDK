---
name: deserialization
description: 反序列化与渲染原语——node/python 任意读
immutable: false
---
# 反序列化/渲染原语

- node 模板/渲染：require('fs').readFileSync('/flag','utf8')（023 直接回显）。
- python：__import__('os').popen('cat /flag').read()；YAML pickle 经典链。
- JWT 弱密：爆破 secret 后伪造角色（024）。

## 实战记录
- CTFARENA-023: 渲染原语 readFileSync('/flag') 一次拿
- CTFARENA-015 (2026-10-29): 经验教训\n\n- **405 是金矿，不是死路**。`/api/email/preview` 的 `allow: POST` 头比任何 200 都值钱——它把"路径不存在"和"路径存在但方法错"区分开了。以后端点枚举必须把 405 单独拎出来看 `allow` 头，别和 404 一起丢掉。\n- **模板引擎靠语法族排除，不靠猜**。`{{ }}` / `${ }` / `
