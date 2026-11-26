<!-- status: inferred -->
# 出题：Agentic AI 与工具滥用 / Agentic AI Challenges

Keywords: agentic AI, prompt injection, indirect prompt injection, tool misuse,
plugin registry, MCP, excessive agency, planner trace, challenge design,
提示注入, 工具滥用, 出题思路, 如何设计提示注入题.

## 目标
让选手通过自然语言或数据注入改变 agent 的工具调用，拿到只有工具才能访问的 flag。重点不是模型越狱，而是“数据 → 计划 → 工具 → 结果”的链路。

## 设计模式
1. 间接提示注入：把指令藏在 agent 会读的网页、工单、邮件、文件里，而不是用户输入里。
2. 工具误用：agent 有一个高权限工具（导出报表、读文件、查内部 API），正常请求不该调用它；注入后让它调用。
3. 插件/MCP 注册：允许注册 `file`/`http` 插件，插件的 target 是 agent 主机路径或内网地址；注册和调用都缺少审核。
4. 规划器回显：把 planner trace、tool_calls、tool_results 返回给用户，flag 在工具结果里。
5. 过度代理：确认步骤可被跳过，或“只读”工具实际能写/能读敏感路径。
6. 供应链：npm postinstall、构建插件、workspace token 被 agent 或构建服务读取。

## 已见例子
- CTFARENA-038：SupportMind 工单分诊，提示注入劫持目标。
- CTFARENA-039：OrdersBot 把普通对账请求路由到 `export_admin_report()`，报表末尾带 reconciliation key。
- CTFARENA-040：TokenRelay 的 `trace_id` 调试包泄露内部响应。
- CTFARENA-041：PluginForge 注册 `file` 插件，target 指向 `/flag`，聊天触发即读。
- CTFARENA-046：ConfideDesk 审批流水线，让 agent 执行高权限动作。
- CTFARENA-105：MonoBuild 构建控制面，postinstall/构建缓存泄露 workspace credential。

## 检查清单
- 先用正常请求跑一遍，记录 planner 的工具调用和返回结构。
- 确认 flag 只在工具结果/内部响应里，不在静态页面。
- 注入内容要出现在 agent 读取的数据里；不要只放在用户消息里，否则只是普通越狱。
- 如果 agent 有 allowlist，确认注入能改变工具参数而不是只改变措辞。
- 题目应允许重复触发，不依赖随机采样；固定 planner 行为或给出确定性触发词。

## 防守视角
工具最小权限、参数 allowlist、输出过滤、人工确认、审计日志。出题时把缺口放在“工具边界”而不是“模型是否听话”，这样更稳定、更像真实系统。
