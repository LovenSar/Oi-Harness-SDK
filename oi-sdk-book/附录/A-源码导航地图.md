# 附录A　源码导航地图

这张地图提供两套入口。准备通读时，按模块找起点。带着故障来时，先从现象找到最短的检查路径。行号对应本书采用的 `2575be9` 版本，跳转后若发现代码已移动，请搜索表中给出的符号名。

## A.1 核心模块索引

下表以一次运行接触到各模块的顺序排列。左侧是源码位置，中间是建议观察的对象。最后一列给出在书中继续阅读的位置。

| 入口 | 先看什么 | 详解 |
|---|---|---|
| [公开导出](../../harness/src/oi_core/__init__.py#L189) | `AgentRuntime`、`RuntimeHooks`、契约与工具 | [01](../第一部分-基础篇/01-从一次提问认识OI.md) |
| [构造器](../../harness/src/oi_core/engine/runtime.py#L443) | 显式参数、依赖注入、快照工具 | [05](../第二部分-核心系统篇/05-模型适配与运行配置.md) |
| [主循环](../../harness/src/oi_core/engine/loop.py#L911) | `_begin_turn`、`_request_model_turn`、`_handle_model_response` | [02](../第一部分-基础篇/02-对话循环与流式消息.md) |
| [模型与工具协议](../../harness/src/oi_core/engine/adapters.py#L99) | 输入输出怎样跨过适配器边界 | [05](../第二部分-核心系统篇/05-模型适配与运行配置.md) |
| [自动压缩入口](../../harness/src/oi_core/context/_core.py#L1213) | 用量来源、触发线和复评 | [07](../第二部分-核心系统篇/07-上下文管理与压缩.md) |
| [响应分类](../../harness/src/oi_core/engine/intent.py#L39) | `classify_response` 识别协议冲突、工具、文本和截断 | [02](../第一部分-基础篇/02-对话循环与流式消息.md) |
| [通用工具注册](../../harness/src/oi_core/tools/_core.py#L317) | `TOOL_SPECS` 对应的参数和能力 | [附录B](B-工具清单.md) |
| [批量工具执行](../../harness/src/oi_core/engine/tools.py#L663) | 分组、等待与结果顺序 | [03](../第一部分-基础篇/03-工具调用与批量执行.md) |
| [能力策略](../../harness/src/oi_core/policy/_core.py#L135)与[审批恢复](../../harness/src/oi_core/approval_resume.py#L170) | 允许、拒绝、等待和恢复执行 | [04](../第一部分-基础篇/04-权限检查与审批.md) |
| [消息账本](../../harness/src/oi_core/storage/message_ledger.py#L367) | 单项结果和整批提交的区别 | [06](../第二部分-核心系统篇/06-消息历史与持久化.md) |
| [钩子](../../harness/src/oi_core/engine/adapters.py#L215)与[停止判断](../../harness/src/oi_core/engine/loop.py#L1934) | 谁提供反馈，谁决定再走一轮 | [08](../第二部分-核心系统篇/08-钩子与停止检查.md) |
| [运行控制](../../harness/src/oi_core/engine/control.py#L208) | 全局优先级以及各类事件的局部规则 | [02](../第一部分-基础篇/02-对话循环与流式消息.md) |
| [子任务分派](../../harness/src/oi_core/tasks/subagent.py#L712) | 同步等待和异步分派的关系 | [09](../第三部分-高级模式篇/09-子任务与运行隔离.md) |
| [任务驱动](../../harness/src/oi_core/task_driver.py#L154)与[恢复计划](../../harness/src/oi_core/storage/checkpoints.py#L281) | 代次、检查点与任务终态 | [10](../第三部分-高级模式篇/10-任务驱动与恢复.md) |
| [技能](../../harness/src/oi_core/skills.py#L545)与[领域能力](../../harness/src/oi_core/capabilities.py#L46) | “提示模型怎么做”和“给内核提供策略”的区别 | [11](../第三部分-高级模式篇/11-技能与领域能力.md) |
| [请求分流](../../harness/src/adapters/capability_router.py#L67) | 能力计划如何产生，还要核对调用方 | [12](../第三部分-高级模式篇/12-场景适配与请求分流.md) |
| [投递队列](../../harness/src/oi_core/engine/streaming.py#L105)与[展示对象](../../harness/src/oi_core/presentation.py#L90) | 背压、信号、按类型解析 | [13](../第四部分-工程实践篇/13-流式投递与界面设计.md) |
| [快照审查](../../harness/src/oi_core/evidence.py#L245)与[编程验收](../../harness/src/adapters/programming.py#L56) | 可引用行与可接受交付的分别判定 | [14](../第四部分-工程实践篇/14-证据核验与任务验收.md) |
| [回显示例](../../harness/examples/minimal_adapter/__init__.py#L78)与[测试模型](../../harness/verification/tests/test_streaming_kernel.py#L400) | 无需远端模型即可复现的路径 | [15](../第四部分-工程实践篇/15-搭建只读配置助手.md) |

## A.2 依赖图和调用图要分开看

下面的箭头表示“左侧代码可以依赖右侧代码”。它刻意省略内核各子模块之间的依赖。

```mermaid
flowchart LR
    W["入口 harness/tools"] --> A["领域与平台 adapters"]
    W --> K["通用内核 oi_core"]
    A --> K
    E["示例 harness/examples"] --> K
    T["验证 harness/verification"] --> K
    T --> A
```

为什么调试时，内核的调用栈里会出现领域函数？适配器实现了内核定义的协议，入口把对象传了进去。比如 `TaskDriver` 能调用 `adapter.handle_result`，却不需要导入那个领域的具体类。检查架构边界时看导入方向；调查一次真实运行时看对象由谁构造、运行时如何调用。

## A.3 从症状反查

| 现象 | 先查 | 再查 |
|---|---|---|
| 模型还没发请求就报参数错误 | [预算参数组合](../../harness/src/oi_core/engine/runtime.py#L219) | [适配器需要实现的方法](../../harness/src/oi_core/engine/runtime.py#L234) |
| 界面只出现半句旧答案 | [草稿是否结束](../../harness/src/oi_core/engine/runtime.py#L907) | [页面撤回是否命中同一 ID](../../harness/tools/web_chat/page.py#L415) |
| 事件流在长任务上卡住 | [消费端在何时等结果](../../harness/src/oi_core/engine/streaming.py#L1055) | [生产者是否正在等额度](../../harness/src/oi_core/engine/streaming.py#L190) |
| 工具返回了，模型却没有接着读 | [批次有没有进入历史](../../harness/src/oi_core/engine/loop.py#L2004) | [是否还有轮次继续](../../harness/src/oi_core/engine/loop.py#L1831) |
| 回答有行号仍被拦截 | [本轮实际可见的原文](../../harness/src/oi_core/evidence.py#L245) | [是否引用了区间里的空洞](../../harness/src/oi_core/evidence.py#L311) |
| 字面相同的调用一直重试 | [工具失败判定](../../harness/src/oi_core/engine/loop.py#L2209) | 若在停止复核阶段，查[反馈与证据进展](../../harness/src/oi_core/engine/loop.py#L255) |
| 摘要说运行正常，返回状态却是失败 | [收尾顺序](../../harness/src/oi_core/engine/loop.py#L1794) | [最后一次日志提交](../../harness/src/oi_core/engine/loop.py#L1888) |
| 续聊换了同名文件后被拒绝 | [快照相等性判断](../../harness/src/oi_core/engine/runtime.py#L849) | [可继承的读取回执](../../harness/src/oi_core/evidence.py#L239) |

## A.4 三条短路径，三种读法

**读一个最小成功。** 从 [run_echo](../../harness/examples/minimal_adapter/__init__.py#L78) 进入，再看 [EchoModel.complete](../../harness/examples/minimal_adapter/__init__.py#L27)，最后回到 [RunResult](../../harness/src/oi_core/contracts.py#L653)。用一张纸写下进入和离开每个方法时的对象类型。

**读一个被拒绝的答案。** 从[无依据引用的断言](../../harness/verification/tests/test_source_review.py#L158)倒着走，找出[谁只给一次修订机会](../../harness/src/oi_core/evidence.py#L416)，再查[谁负责最终停止](../../harness/src/oi_core/engine/loop.py#L1935)。

**读一条会消失的消息。** 从[重放脚本](../../harness/verification/tests/test_presentation_stream.py#L31)出发，到[草稿分配](../../harness/src/oi_core/engine/runtime.py#L900)，最后读[页面断言](../../harness/verification/tests/test_presentation_stream.py#L181)。沿途记录同一个 ID，直到看到它被撤回。

[上一章　搭建只读配置助手](../第四部分-工程实践篇/15-搭建只读配置助手.md) · [返回目录](../README.md) · [附录B　工具清单](B-工具清单.md)
