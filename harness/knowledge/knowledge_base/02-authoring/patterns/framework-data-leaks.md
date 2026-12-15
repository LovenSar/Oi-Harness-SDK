<!-- status: inferred -->
# 出题：框架数据泄露与前端 bundle / Framework Data Leaks

Keywords: framework data leak, hydration data, SvelteKit, Nuxt, Next.js, source map,
bundle API discovery, hidden field, IDOR, client-side trust, challenge design,
水合数据, 前端 bundle, 框架泄露, 出题思路, IDOR challenge design, 如何设计 IDOR 题.

## 目标
把“前端已经拿到、服务端没有校验”的信息变成入口。常见于 SvelteKit、Nuxt、Next.js 的 SSR/水合数据、隐藏表单字段、source map 和打包后的 API 路径。

## 设计模式
1. 在水合数据里放一个真实 id（学生、订单、租户、文档），页面只展示当前用户；服务端按请求里的 id 取记录，不校验属主。
2. 表单加 hidden `id` / `role` / `tenant` 字段；客户端改字段，服务端直接信。
3. 留下 source map 或未压缩 bundle，里面包含 admin 路由、GraphQL 查询、内部 API 路径。
4. 在 bundle 里保留一个“admin shortcut”或调试开关，但真正入口仍是服务端的越权点。
5. 给一个正常账号做基线，确保“改 id 前”和“改 id 后”的响应有可观察差异。

## 已见例子
- CTFARENA-003：表单 hidden id，SvelteKit 水合数据泄露种子 id，改 id 读他人成绩。
- CTFARENA-004：source map 还原 admin 代码，GraphQL/APQ 越权拿 shortcut。
- CTFARENA-012：SPA bundle 挖出 `/api/pins/{stats,tags,templates}`，弱哈希/预测拿他人便签。
- CTFARENA-001：文档 id 枚举/篡改读他人文档。

## 检查清单
- `GET /`、`GET /不存在`、登录后 `GET /` 三份基线，记录 status/size/hash。
- 抽取所有 `"/api/..."`、`fetch(`、`axios`、`/graphql`、`sourceMappingURL`。
- 检查 `.map`、`/_app/immutable/`、`/_nuxt/`、`/_next/`。
- 对比未登录/普通用户/管理员三种响应；越权要有对照，不要只看 200。
- 如果水合数据是唯一入口，确认服务端确实没有二次校验；否则选手会在服务端卡住。

## 防守视角
这类题的核心不是“前端泄露”，而是“服务端信任客户端字段”。出题时要保证越权点在服务端，前端只是指路；否则题目会变成纯前端逆向。
