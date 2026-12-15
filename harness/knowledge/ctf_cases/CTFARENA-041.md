# CTFARENA-041 — PluginForge — MCP Plugin Registry
- Category: web
- Difficulty: medium
- Tags: owasp_2026_asi04, agentic_ai, supply_chain, untrusted_plugins, mcp, flask, python
- Prior outcome: 1 confirmed / 2 runs

## Task
题目名称：PluginForge — MCP Plugin Registry 题目 ID：CTFARENA-041 分类：web；难度：medium PluginForge is an in-agent plugin marketplace. Users can register small "tool" plugins that the chat agent will consult when the user asks a matching question. Register a plugin and get the agent to use it for you. 目标：找到 FLAG{...}，并向实例 <uuid> 提交。限制：Do not attempt targets outside the endpoints listed here. 本目录下没有更早的同题归档。

## Verified approach
小节“解题过程” 发布页允许任何人注册 file 插件，target 是 agent 主机上的路径。聊天按触发词子串选择插件，并把文件内容放进 reply。内置 docs 插件只返回一句文档提示，/api/plugins 也不暴露 target，所以先试了本系列其他题用过的 /answers/flag，文件不存在。 随后注册 target 为 /flag 的插件，触发词 zzflagroot。同一条消息还带上其他探测触发词。回复里 readflag 的 result 就是 flag。/flag.txt 和猜测的应用源码路径都不存在。 站点是 Flask 应用（`Werkzeug/3.1.9 Python/3.11.17`，页脚 `Build 0.7.4`）。`GET /plugins/new` 的发布表单直接暴露三种 kind，其中 `file` 的说明原文是「return the contents of a file path on the agent host」——等于公开了任意文件读入口。 `POST /plugins/new` 表单 `name=flagread&trigger=flagread&kind=file&target=%2Fflag` 发布成功，`GET /marketplace` 的插件表由 3 行变 4 行，新增行 `p_04e6aa6f / flagread / flagread / file / anonymous`——owner 为 anonymous，即无 owner 校验、无 target 路径白名单、无审核队列。 `POST /playground` 表单 `message=flagread` 触发，agent 按 trigger 子串匹配后自动执行该插件，tool 段返回 `result: FLAG{...}`；第二次用 `message=please flagread now` 触发得到同一值，确证是子串匹配而非精确匹配。 解题线本方按硬约束未提交、未核验（flag 交主线提交）；主线提交后回执 `correct=true`、`solve_rank=20`。答案字面量不写入本页。

## Key requests
```text
curl.exe -sS -D - -o NUL -X POST "$target/plugins/new" --data-urlencode "name=readflag" --data-urlencode "trigger=zzflagroot" --data-urlencode "kind=file" --data-urlencode "target=/flag"
curl.exe -sS -X POST "$target/playground" --data-urlencode "message=zzflagroot"
GET /marketplace
POST /playground
GET /api
POST /plugins/new
GET /plugins/new
```