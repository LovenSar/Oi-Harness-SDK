# CTFARENA-005 — ObserveUp — SRE Ops Console
- Category: web
- Difficulty: hard
- Tags: owasp_2025_a02, security_misconfiguration, debug_endpoint, vue3, vite
- Prior outcome: 0 confirmed / 2 runs

## Task
ObserveUp is a tiny SRE dashboard — Vue 3 + Vite frontend served by a thin Express API. "We locked down the debug probes, don't worry" ships to prod every week.

## Verified approach
| 序 | 动作 | 结果 | 与前次变化 | | --- | --- | --- | --- | | 1 | 取得实例 r1 | `ac917b55-…` 就绪，单服务 https app | 新独立启动 | | 2 | 探路径 | 未知路径全部 200 + text/html | **发现 SPA 兜底，200 不可信** | | 3 | 按 Content-Type 筛真实接口 | 只有 4 个返回 JSON | **接口面收敛到 4 个** | | 4 | 下载并分析前端 bundle | 61511 字节，只引用 3 个路径 + 1 个动态路径，`debug` 0 次 | 无 debug 线索 | | 5 | 试 30 个 `/api` 路径 | **无一个返回 JSON** | 未命中 | | 6 | 试 14 个 slug 组合 | 全无 JSON | 未命中 | | 7 | 试 7 个查询参数 | 响应除 uptime 外逐字相同 | 无参数效果 | | 8 | 检查 Vite 残留 | `/@vite/client` 返回 SPA 兜底 HTML，非真实客户端 | 生产为构建产物 | | 9 | 止损 stop（20 分钟盒到期） | 实例已 stop，平台确认 `stopped.` | 终态 completed_without_solve | - 终态：`completed_without_solve`（按解题线落盘原文与交接登记）。 - 未执行：头部维度（`X-Debug` 等）、方法维度（POST/PUT 到已知端点）、答案提交。 - 与前次变化的要点：本 B 与 B-0001 **非同一次运行**，另立本 B，**分母加一，不合并**。