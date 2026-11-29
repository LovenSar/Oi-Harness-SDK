# Oi Kernel Web Console

一个直接驱动 `oi_core.engine.AgentRuntime` 的单页调试台。没有前端构建步骤，
只依赖 Python 标准库。

```bash
python -m tools.web_chat --port 8767 --workspace _temp/web_chat
# 打开 http://127.0.0.1:8767/
```

## 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `OI_WEB_BASE_URL` | `http://127.0.0.1:3425/v1` | OpenAI 兼容网关 |
| `OI_WEB_MODEL` | `group/auto-balance` | 模型名 |
| `OI_WEB_API_KEY` | 空 | 本地网关不需要 |
| `OI_WEB_TIMEOUT` | `180` | 单次请求超时（秒） |
| `OI_WEB_REASONING` | `auto` | 思考强度：`low` / `medium` / `high` / `auto` |
| `OI_WEB_STREAM` | `1` | 设为 `0` 关闭流式 |

## 流式与统计

- 网关返回 `text/event-stream` 时逐 delta 解析 `reasoning_content` 与 `content`，
  前端实时追加到思考块和回答气泡。
- 网关不支持流式时自动退回一次完整响应，行为与原来一致。
- 右下角固定浮层显示：实时 `tok/s`（2 秒滑动窗口）、本任务累计估算 token
  （字符数 / 4）、上次运行的真实 `input/output`（网关 usage）。

## 思考强度

页头下拉框切换 `auto/low/medium/high`，通过 `POST /api/settings` 写入适配器，
下一轮请求体带 `reasoning_effort`。`auto` 表示不发送该字段。

## 审批

- 读工具（`read_file`、`list_dir`）直接放行。
- 写/执行工具（`write_file`、`bash`）返回 `REQUIRE_APPROVAL`，运行停在
  `waiting_approval`，页面出现审批卡片。
- 「允许一次」执行这一条调用；「一直允许」把工具名加入会话级白名单，后续
  同类调用直接通过；「拒绝」只记录拒绝，不执行。
- 审批通过后内核只执行被批准的那一条调用，不会重放同批其他调用。

## Journal

- 启用 `SQLiteRuntimeStore`，默认落在 `<workspace>/journal/`：
  - `runtime.db`：会话、运行、消息、事件、工具调用、审批请求（结构化）。
  - `events.jsonl`：每个 `RuntimeEvent` 一行的结构化镜像，便于 `jq`/`grep`。
- `.gitignore` 已排除 `_temp/web_chat*/`、`tools/web_chat/state/` 与 `*.sqlite3*`。
- 重启服务会加载同一会话的历史消息；`:reset` 通过新建会话实现，旧运行保留可查。

## 工具

| 工具 | 作用 | 审批 |
|---|---|---|
| `bash` | 在工作区执行 shell 命令 | 需要 |
| `read_file` | 读取 UTF-8 文本 | 不需要 |
| `write_file` | 写入 UTF-8 文本（`expected_sha256` 可选） | 需要 |
| `list_dir` | 列目录 | 不需要 |

## 当前限制

1. 单会话、单用户、loopback 绑定，不是生产服务。
2. 审批通过后只执行该条工具，不会自动继续模型对话；再发一条消息即可继续。
3. journal 不自动清理；旧会话会持续累积在 `runtime.db`。
