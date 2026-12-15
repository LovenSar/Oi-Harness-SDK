---
name: webapp-entry
description: Web 应用第一入口——指纹基线、框架水合数据、SPA bundle 端点挖掘
immutable: false
---
# Web 应用入口侦察

任何 web 题的前三步（已实证 003/012/035）：
1. GET / 和一个不存在路径取基线指纹（status/size/hash）——后续只看差异。
2. 读框架水合数据/隐藏域：SvelteKit `data:`、Nuxt payload、`<input type=hidden>`——id 和端点名经常直接在里面（003: student_id=1001）。
3. SPA 先拉 JS bundle（/assets/index-*.js），grep API 路径（035: 挖出仅 3 条真实路由）。

## 实战记录
- CTFARENA-035: bundle 挖出 /api/team /api/company /api/login，登录是唯一入口
- CTFARENA-015 (2026-10-29): 经验教训\n\n- **405 是金矿，不是死路**。`/api/email/preview` 的 `allow: POST` 头比任何 200 都值钱——它把"路径不存在"和"路径存在但方法错"区分开了。以后端点枚举必须把 405 单独拎出来看 `allow` 头，别和 404 一起丢掉。\n- **模板引擎靠语法族排除，不靠猜**。`{{ }}` / `${ }` / `
