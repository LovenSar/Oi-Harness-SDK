# 当前智能体 Runtime Harness 架构

按当前仓库源码整理。默认运行 `CHAMPION_RUNTIME=core`，由 `harness/src/oi_core/` 共享内核承接状态、规划、校验和上下文辅助模块。`v1`/`v2` 模式均已裁撤，入口明确拒绝。

```mermaid
flowchart TB
  subgraph startup["启动"]
    direction LR
    controller["评测平台 / gateway.py"] --> entry["Docker ENTRYPOINT<br/>python3 /app/agent.py"]
    volume["任务卷<br/>task.json · context_seed.json · 附件"]
  end

  main["champion_agent.main()<br/>读取任务、补全实例信息<br/>管理 Browser / OOB 生命周期"]
  mode{"CHAMPION_RUNTIME<br/>默认 core"}
  retired["v1 / v2：已裁撤<br/>入口明确拒绝 · 残留检查点给迁移提示"]
  corePrepare["core 初始化<br/>恢复状态 · 生成可选计划"]
  prompt["组装运行上下文<br/>task · seed · blackboard · 知识库"]
  runAgent["champion_agent.run_agent()<br/>模型决策与工具循环"]
  llm["llm()<br/>请求、重试、解码"]
  modelApi["Cortex broker 或直连模型 API"]
  parse["解析与校验<br/>core registry"]
  tools["工具执行<br/>bash · 文件 · browser · OOB<br/>MCP · KB · 答案提交"]
  boundary["工具访问范围<br/>工作卷 · 授权目标 · 知识库<br/>MCP/OOB · CTF 平台"]
  feedback["脱敏并回填工具结果"]
  artifacts["result.json · blackboard.json<br/>runtime_state.json · artifacts/"]
  evaluator["平台评分 / gateway 回执"]

  subgraph runtimeModules["oi_core 共享内核（core）"]
    direction LR
    toolMeta["tools.py<br/>schema 与只读并发约束"]
    context["context.py / artifacts.py<br/>上下文压缩与长输出落盘"]
  end

  entry --> main
  volume --> main
  main --> mode
  mode -->|"v1 / v2（已裁撤）"| retired
  mode -->|"core（默认）"| corePrepare --> prompt
  prompt --> runAgent --> llm --> modelApi --> parse --> tools --> boundary --> feedback --> runAgent
  runAgent --> artifacts --> evaluator
  toolMeta -.-> parse
  context -.-> feedback
  runAgent -.->|"续跑 checkpoint"| artifacts

  classDef entryStyle fill:#e0f2fe,stroke:#0369a1,color:#0c4a6e
  classDef coreStyle fill:#eff6ff,stroke:#2563eb,color:#1e3a8a
  classDef policyStyle fill:#fef3c7,stroke:#d97706,color:#78350f
  classDef toolStyle fill:#dcfce7,stroke:#16a34a,color:#14532d
  classDef stateStyle fill:#f3e8ff,stroke:#9333ea,color:#581c87
  classDef externalStyle fill:#f8fafc,stroke:#64748b,color:#0f172a

  class controller,entry,volume entryStyle
  class main,prompt,runAgent,llm,parse coreStyle
  class mode policyStyle
  class tools,boundary,feedback toolStyle
  class retired policyStyle
  class corePrepare,toolMeta,context,artifacts stateStyle
  class modelApi,evaluator externalStyle
```
