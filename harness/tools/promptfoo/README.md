# Promptfoo + Langfuse 调试 OI 框架

该目录提供一条不改动内核的调试链路：

- **Promptfoo** 负责批量、可重复评测：每个测试用例都通过 Python provider 调用一次
  `python main.py "<prompt>"`，与人工执行单次无头测试走同一条 CLI 路径。
- **Langfuse** 负责查看运行轨迹：`main.py` 委托 `harness.tools.cli.main` 后，由
  `harness/tools/cli.py` 的 `_run_inline_prompt` 检测 OTel/Langfuse 环境变量并调用
  `harness/tools/langfuse_trace.py`，在既有 `ChatSession` 钩子上收集事件，并在单次运行结束时用
  OTLP/HTTP JSON 导出一条 trace（根 span、每次模型 generation、每次工具调用）。

未配置环境变量时不创建 tracer、不发请求，stdout/stderr 仍保持原来的 CLI 输出格式。

## 1. 运行 Promptfoo 评测

在仓库根目录执行以下任一命令。默认使用 npx：

```bash
npx --yes promptfoo@0.128.0 eval -c harness/tools/promptfoo/promptfooconfig.yaml --no-cache
```

如果本地已安装 Promptfoo 0.128.0，可改用本地入口。`_temp/oi-promptfoo` 是忽略产物目录，仅作为可选安装位置：

```bash
node _temp/oi-promptfoo/node_modules/promptfoo/dist/src/main.js \
  eval -c harness/tools/promptfoo/promptfooconfig.yaml --no-cache --max-concurrency 1
```

默认使用 `python main.py` 的默认模型端点 `http://127.0.0.1:3425/v1` 与
`opencode-go/deepseek-v4.1-flash`。需要临时改目标时，设置环境变量
`OI_PROMPTFOO_BASE_URL`、`OI_PROMPTFOO_MODEL`，或在 provider config 中写
`baseUrl`、`model`、`workdir`。不指定 `workdir` 时，每次运行都由 CLI 新建独立目录，
彼此不会串上下文。只要测试需要调用大模型，就保持默认本机模型端点与模型，不切换到测试内假服务。

修改 `promptfooconfig.yaml` 的 `tests` 即可增加调试用例和断言。

## 2. 把轨迹送到 Langfuse

支持两种配置方式，二选一。

**Langfuse 原生变量：**

```bash
export LANGFUSE_HOST="https://cloud.langfuse.com"   # 自建服务改成实际地址
export LANGFUSE_PUBLIC_KEY="pk-lf-..."
export LANGFUSE_SECRET_KEY="sk-lf-..."
```

导出端点为 `<LANGFUSE_HOST>/api/public/otel/v1/traces`，请求头自动加入
`Authorization: Bearer <secret>`、`langfuse-project-id: <public>` 与
`x-langfuse-ingestion-version: 4`。

**OTel 标准变量：**

```bash
export OTEL_EXPORTER_OTLP_TRACES_ENDPOINT="http://localhost:3000/api/public/otel/v1/traces"
export OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer <secret>,langfuse-project-id=<public>,x-langfuse-ingestion-version=4"
```

设置 `OTEL_EXPORTER_OTLP_ENDPOINT` 时会自动补 `/v1/traces`。

运行 Promptfoo 时直接带上这些环境变量，子进程会继承并导出。以下两种启动方式二选一：

```bash
LANGFUSE_HOST=... LANGFUSE_PUBLIC_KEY=... LANGFUSE_SECRET_KEY=... \
  npx --yes promptfoo@0.128.0 eval -c harness/tools/promptfoo/promptfooconfig.yaml --no-cache
```

```bash
LANGFUSE_HOST=... LANGFUSE_PUBLIC_KEY=... LANGFUSE_SECRET_KEY=... \
  node _temp/oi-promptfoo/node_modules/promptfoo/dist/src/main.js \
  eval -c harness/tools/promptfoo/promptfooconfig.yaml --no-cache --max-concurrency 1
```

也可以用单次 CLI 直接验证 trace 导出：

```bash
python main.py "只回复 OK" --no-browser
```

成功时 stderr 末尾出现 `[trace] exported trace_id=... HTTP 200`；导出失败只打印
`[trace] export failed: ...`，不改变退出码和最终回答。`OI_TRACE_USER_ID` 可设置
Langfuse 的 user id，`OI_TRACE_TIMEOUT_SECONDS` 可覆盖导出超时（默认 5 秒）。
使用仓库 `.env` 时，上述变量必须在 `harness/tools/cli.py` 的 `_LOCAL_ENV_ALLOWED` 精确键集合中。当前允许 `LANGFUSE_HOST`、`LANGFUSE_BASE_URL`、`LANGFUSE_PUBLIC_KEY`、`LANGFUSE_SECRET_KEY`、`LANGFUSE_TRACING_ENABLED`、`OTEL_EXPORTER_OTLP_ENDPOINT`、`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`、`OTEL_EXPORTER_OTLP_HEADERS`、`OTEL_EXPORTER_OTLP_TRACES_HEADERS`、`OI_TRACE_TIMEOUT_SECONDS` 和 `OI_TRACE_USER_ID`，不支持通配键。密钥不会写进任何日志或 trace 属性。

## 3. 轨迹内容

- 根 span：`oi.cli`，类型 `agent`，带 trace 名称、session id、输入提示词、最终输出、
  状态、耗时与 token 数。
- 模型 span：`oi.model`，类型 `generation`，带请求消息、回答文本、工具调用、模型名、
  `usage_details`、finish reason 与 TTFT。
- 工具 span：工具名，类型 `tool`，带调用参数、输出预览、状态、耗时；失败时 level 为
  `ERROR` 并写入 `status_message`。

一次运行的 span 在内存中缓冲，待运行线程结束后一次性 POST，网络失败或收集器不可达
不会打断模型调用或工具执行。
