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

## 页面

- 左侧：对话、思考过程（可折叠）、工具调用卡片与结果。
- 右侧三个页签：
  - **事件**：全部 `RuntimeEvent`（模型、工具、生命周期、压缩、授权等）。
  - **日志**：Python `logging`（`oi_core` 与 `tools.web_chat`）与运行日志。
  - **状态**：当前模型、工作区、消息数与运行状态。

## 工具

只暴露四个工具，路径限制在工作区内：

| 工具 | 作用 |
|---|---|
| `bash` | 在工作区执行 shell 命令 |
| `read_file` | 读取 UTF-8 文本 |
| `write_file` | 写入 UTF-8 文本，支持 `expected_sha256` |
| `list_dir` | 列目录 |

## 当前限制

1. 模型协议是一次返回完整响应，没有 token 级流式；思考过程在响应完成后整段显示。
2. 权限策略使用 `AllowAllPolicy`，前端审批按钮尚未接入；需要审批时改
   `server.py` 的 `policy`。
3. 未启用 SQLite journal；事件只存在于进程内，重启即清空。
4. 单会话、单用户、loopback 绑定，不是生产服务。
