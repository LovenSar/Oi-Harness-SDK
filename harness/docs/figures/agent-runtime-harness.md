# 智能体 Runtime Harness 结构

按当前源码整理。两条入口共用 `harness/src/oi_core/` 执行内核：本机 Web 控制台与单次命令行直接创建内核运行循环；CTF 求解由 `champion_agent.py` 组装领域适配器，经 `TaskDriver` 驱动内核。Router 只做控制平面，持有平台令牌并调度 Worker 进程，Worker 不接触平台凭据。

```mermaid
flowchart TB
  subgraph entry["入口"]
    cli["harness/tools/cli.py<br/>Web 控制台 / 单次命令行"]
    router["adapters.ctf.ctf_router<br/>控制平面：题目、实例、调度、提交"]
  end
  worker["Worker 进程<br/>--command 配置"]
  champion["champion_agent.py<br/>CTF TaskAdapter"]
  driver["oi_core TaskDriver<br/>任务状态 · 循环 · 取消 · 恢复"]
  runtime["oi_core AgentRuntime<br/>轮次 · 工具契约 · 上下文压缩 · 权限"]
  model["adapters/model/openai_chat.py<br/>或 adapters/ctf/ctf_model_client.py"]
  store["SQLite<br/>会话状态 · Router 看板"]
  platform["平台 API<br/>benchmark 平台 / ctfy.io"]

  cli --> runtime
  router -->|启动| worker --> champion --> driver --> runtime
  runtime --> model --> modelApi["模型端点"]
  runtime --> store
  router --> store
  router -->|启停实例| platform
  router -->|ctfy 模式提交与回执| platform
```

接口与字段以源码为准；分层与信任边界见 [ARCHITECTURE.md](../ARCHITECTURE.md)。
