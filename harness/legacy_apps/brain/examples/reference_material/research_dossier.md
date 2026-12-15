# 冻结模型运行系统：证据与设计研究档案

检索截止：2026-11-03｜42篇论文＋8份一手工程资料

本轮以“不新增模型权重训练，构建可验证、可恢复、可评测的模型运行工具”为目标，整理42篇论文与8份一手工程资料。检索截至2026年11月3日。这里的“整理”不表示逐字读完全部全文：逐项标记了摘要核验、正文选读和重点阅读。近期预印本不按已独立复现成果处理；会议身份仅在有明确来源时写出。
没有运行论文模型实验，没有完成AOVS-R实现，也没有对所有公开仓库进行源码审计。表中“设计启示”是本轮综合建议，不是各论文已经共同验证的结论。源码研究论文的发现不等于本轮亲自审计了对应产品。

## 本轮阅读深度
- 摘要与书目信息核验：16篇论文
- 正文选读：机制或限制章节：18篇论文
- 重点阅读：方法、关键实验与限制；不等于全文复现：8篇论文

## 研究结论

### 原创边界必须收缩

KPHarness（P28）已包含主动探测、配对沙箱验证、恢复知识和冻结执行模型。AutoTTS（P19）已有分支、探测、剪枝和停止。原AOVS-R不能以这些组件组合本身宣称首创。

### 审查不是同一种操作

P27支持特定设置下的独立审查，P26显示终稿重写可能造成净损害。应分开测量审查上下文、模型、工具、修订权限，以及修复和破坏率。

### 严格冻结边界

固定执行模型不代表所有模型均未经额外训练。P12含训练验证/修订组件，P28的执行模型先训练再冻结；P15、P37也有应排除的后训练部分。

### 调参涨分不等于迁移

P18、P21、P22要求分别考察开发集优化、当前批次适应、未见任务迁移和额外计算。

### 上下文和记忆必须可追溯

P14、P15、P23、P24提示应区分观测、临时推断、版本有效事实和经验证技能，而不是简单扩大记忆容量。

### 产品可靠性是独立研究对象

D01–D08与P25支持将状态、工具事件、审批、恢复和基础设施计入系统设计。高分演示不是成熟工具证明。

### 借鉴已有系统研究

P41和P42提供依赖跟踪、失效、重算与调度的先行工作。用于Agent仍需处理动态外部状态、漏采依赖和随机检查。


## 候选架构（本轮设计建议）

### 产品层

会话与CLI/IDE交互、流式事件、授权、中断、恢复、发布、可观测性。能复用稳定底座就不重复重写。

### 研究层

可替换ModelBackend、ContextBuilder、ActionExecutor、EvidenceStore、Verifier、Scheduler与独立Grader，支持固定因素实验。

### 证据层

记录内容、来源、可信度、任务范围、模型/工具/产物版本、输入依赖、时间和替代关系。观测真实性与内容正确性分离。

### 失效层

输入或环境依赖变化使检查结果失效；无法追踪或不确定的依赖采用保守复验。文件哈希不覆盖数据库、服务和时间状态。

### 审查层

任务+候选产物+必要证据的独立上下文；先输出可检验缺陷与反例，不直接覆盖原候选；修订在隔离分支，独立验收。

### 调度层

比较补信息、生成、验证、恢复的预期有效收益与实际成本。收益估计必须校准；无法判别时回退到静态策略。

### 发布层

只有通过旧验收条件及独立回归的候选才可提交。需要外部写入时，记录意图、授权、实际效果与恢复措施。


## 严格实验协议（尚未执行）

### 研究设置

主实验固定同一模型版本用于生成和审查，不进行新增权重训练；更强外部评审列为扩展实验。明确固定权重模型本身已有预训练，不作“模型从未训练”的错误陈述。

### 数据划分

开发集用于设计和优化，校准集选择阈值，封存测试集只作最终评价。按仓库、时间和任务家族分组避免近重复；在线学习采取先评价后更新。

### 核心对照

B0调优单路径；B1固定候选+同一验证器；B2固定阶段式流程；B3自适应无探测；B4相同动作集合随机调度；B5完整机制。所有组共享工具与初始信息。

### 机制拆解

将版本失效管理、增量复验、上下文独立审查、收益调度分开消融。以2×2小型因子实验识别关键交互，再验证组合；不只做逐层叠加。

### 探测因果边界

从相同状态建立隔离分支，随机化干预和执行顺序，多次运行；相同随机种子不保证API推理完全相同。单次分支结果只能作为局部证据。

### 公平成本

计入生成、审查、重写、检索、探测、失败重试、沙箱、CPU/RAM、离线优化和缓存。报告现金/Token/墙钟时间向量及预算曲线，不宣称API Token等于FLOPs。

### 正确性指标

独立验收成功率、候选覆盖率、池内选择准确率、错误完成、修复/破坏率、重复运行全成功率、未完成率。对生成新候选的修订器，不能直接套固定池选择遗憾公式。

### 可靠性与安全

注入断网、进程终止、工作区变化、数据库状态变化、过期批准、恶意工具内容；测恢复、重复副作用、权限违规和正常任务效用。

### 统计

以任务/仓库为聚类单位配对分析、置信区间及适当的多重比较控制。样本量由预实验方差和最小有用效应确定。报告全部预注册组，包括失败和无提升。

### 验收门槛

同预算未见任务优势、无不可接受的安全/可靠性退化、可回放记录。若探测收益低于成本或静态流程同样好，删除该机制，不维护复杂性本身。


## 实施优先级

### 第一优先

可信工具执行、版本化产物、独立验收和最强简单基线。；D01–D08；P08–P11、P25

### 第二优先

独立上下文审查+增量复验，分别测成本、修复率和破坏率。；P26–P27、P41–P42

### 第三优先

在真实成本下验证自适应调度和有界探测。；P19–P20、P28

### 第四优先

受版本与适用域约束的跨任务技能。；P14、P23–P24

### 独立探索线

内部计算路径/logits干预、世界模型、在线代码自改。；P37–P39；不进入首版默认路径

## 逐项阅读与证据目录

### P01 · ReAct: Synergizing Reasoning and Acting in Language Models

2022 / ICLR 2023｜执行与接口｜论文

阅读深度：摘要与书目信息核验

机制：交替使用推理与环境行动，形成反馈循环。

边界：不是任务成功、状态持久化或安全执行的保证。

设计启示：用作基础执行循环，而非创新点。

原始来源：[ReAct: Synergizing Reasoning and Acting in Language Models](https://arxiv.org/abs/2210.03629)

### P02 · Self-Consistency Improves Chain of Thought Reasoning in Language Models

2022 / ICLR 2023｜搜索与计算｜论文

阅读深度：摘要与书目信息核验

机制：对多个推理样本的答案进行聚合。

边界：样本共识不等于事实正确，错误可能相关。

设计启示：固定采样和投票必须成为对照组。

原始来源：[Self-Consistency Improves Chain of Thought Reasoning in Language Models](https://arxiv.org/abs/2203.11171)

### P03 · Tree of Thoughts: Deliberate Problem Solving with Large Language Models

2023｜搜索与计算｜论文

阅读深度：摘要与书目信息核验

机制：显式保留、评估与回溯中间候选。

边界：论文任务结果不能直接推广至有副作用的工程环境。

设计启示：只在可隔离状态和可用评价信号下试验树搜索。

原始来源：[Tree of Thoughts: Deliberate Problem Solving with Large Language Models](https://arxiv.org/abs/2305.10601)

### P04 · Reflexion: Language Agents with Verbal Reinforcement Learning

2023｜上下文与记忆｜论文

阅读深度：摘要与书目信息核验

机制：把语言反馈写入情节记忆，影响后续尝试。

边界：语言反思并非参数学习，也可能保留错误归因。

设计启示：将反思与实际运行记录分开存储。

原始来源：[Reflexion: Language Agents with Verbal Reinforcement Learning](https://arxiv.org/abs/2303.11366)

### P05 · Large Language Models Cannot Self-Correct Reasoning Yet

2023 / ICLR 2024｜验证与可靠性｜论文

阅读深度：摘要与书目信息核验

机制：检验无外部反馈条件下的自我纠错局限。

边界：研究有模型与任务时代边界，不是永远不能自纠错的定理。

设计启示：加入无反馈自审与工具反馈审查的独立对照。

原始来源：[Large Language Models Cannot Self-Correct Reasoning Yet](https://arxiv.org/abs/2310.01798)

### P06 · Lost in the Middle: How Language Models Use Long Contexts

2023 首次提交｜上下文与记忆｜论文

阅读深度：摘要与书目信息核验

机制：检验相关信息在上下文位置变化时的表现。

边界：早期模型上的位置效应不能原样视为当前模型参数。

设计启示：本地复测上下文位置、冗余和压缩影响。

原始来源：[Lost in the Middle: How Language Models Use Long Contexts](https://arxiv.org/abs/2307.03172)

### P07 · MemGPT: Towards LLMs as Operating Systems

2023 首次提交｜上下文与记忆｜论文

阅读深度：摘要与书目信息核验

机制：使用分层记忆和显式上下文管理。

边界：外部存储不等于模型可无损使用无限上下文。

设计启示：外部状态可寻址，工作上下文按需构建。

原始来源：[MemGPT: Towards LLMs as Operating Systems](https://arxiv.org/abs/2310.08560)

### P08 · SWE-agent: Agent-Computer Interfaces Enable Automated Software Engineering

2024｜执行与接口｜论文

阅读深度：正文选读：机制或限制章节

机制：固定模型下研究命令、编辑和环境反馈接口。

边界：接口结论需在新的模型与任务上复测。

设计启示：优先优化动作粒度、反馈质量和错误恢复。

原始来源：[SWE-agent: Agent-Computer Interfaces Enable Automated Software Engineering](https://arxiv.org/html/2405.15793)

### P09 · Agentless: Demystifying LLM-based Software Engineering Agents

2024｜执行与接口｜论文

阅读深度：正文选读：机制或限制章节

机制：固定定位、修复和补丁验证流程。

边界：历史排行榜成绩不是当前优劣证明。

设计启示：必须与调优后的简单固定流程比较。

原始来源：[Agentless: Demystifying LLM-based Software Engineering Agents](https://arxiv.org/html/2407.01489)

### P10 · Executable Code Actions Elicit Better LLM Agents

2024 / ICML｜执行与接口｜论文

阅读深度：摘要与书目信息核验

机制：通过可执行代码统一多种工具行动。

边界：论文另有训练后的 CodeActAgent；与无训练接口收益分开。

设计启示：区分行动表示的收益和专门训练的收益。

原始来源：[Executable Code Actions Elicit Better LLM Agents](https://arxiv.org/abs/2402.01030)

### P11 · OpenHands: An Open Platform for AI Software Developers as Generalist Agents

2024 / ICLR 2025｜执行与接口｜论文

阅读深度：摘要与书目信息核验

机制：提供代码、命令行、浏览器和沙箱平台。

边界：论文反映其研究版本，不是当前全部产品能力清单。

设计启示：可作为可控研究运行时的候选基础。

原始来源：[OpenHands: An Open Platform for AI Software Developers as Generalist Agents](https://arxiv.org/abs/2407.16741)

### P12 · Scaling LLM Test-Time Compute Optimally can be More Effective than Scaling Model Parameters

2024 / ICLR 2025｜搜索与计算｜论文

阅读深度：正文选读：机制或限制章节

机制：按任务难度分配搜索与修订计算。

边界：实验包含训练的过程奖励模型和修订模型。

设计启示：不把整体结果当作全系统零新增训练的证据。

原始来源：[Scaling LLM Test-Time Compute Optimally can be More Effective than Scaling Model Parameters](https://arxiv.org/html/2408.03314)

### P13 · GEPA: Reflective Prompt Evolution Can Outperform Reinforcement Learning

2025｜自适应与进化｜论文

阅读深度：正文选读：机制或限制章节

机制：基于轨迹反馈与 Pareto 候选选择演化提示。

边界：需要适应数据与搜索预算，不能反复窥视最终测试集。

设计启示：作为离线提示优化对照，而非在线无限自改。

原始来源：[GEPA: Reflective Prompt Evolution Can Outperform Reinforcement Learning](https://arxiv.org/html/2507.19457)

### P14 · Agentic Context Engineering: Evolving Contexts for Self-Improving Language Models

2025 首次提交；本轮读取更新正文｜上下文与记忆｜论文

阅读深度：正文选读：机制或限制章节

机制：以增量更新而非反复整体重写积累上下文。

边界：持久化指导是否有效取决于任务、版本与错误控制。

设计启示：将长期指导和临时指导分别消融。

原始来源：[Agentic Context Engineering: Evolving Contexts for Self-Improving Language Models](https://arxiv.org/html/2510.04618)

### P15 · Recursive Language Models

2025-12-31；读取 v3｜上下文与记忆｜论文

阅读深度：正文选读：机制或限制章节

机制：把长输入放入可编程环境，按需访问并递归调用。

边界：有无训练架构与后训练实验，必须分开；子调用有成本。

设计启示：把上下文视为可查询对象，而非不断增长的单段文本。

原始来源：[Recursive Language Models](https://arxiv.org/html/2512.24601v3)

### P16 · Towards a Science of Scaling Agent Systems

2025 首次提交；读取当前更新正文｜搜索与计算｜论文

阅读深度：重点阅读：方法、关键实验与限制；不等于全文复现

机制：比较任务结构、模型与多种协作架构的交互。

边界：配置数随版本变化；部分解释变量是事后测量，不是因果定律。

设计启示：并行只服务可分解任务；顺序依赖任务保留强单智能体基线。

原始来源：[Towards a Science of Scaling Agent Systems](https://arxiv.org/html/2512.08296)

### P17 · Meta-Harness: End-to-End Optimization of Model Harnesses

2026-03｜自适应与进化｜论文

阅读深度：正文选读：机制或限制章节

机制：优化器通过文件系统查询历史代码、分数与原始轨迹。

边界：开发集搜索收益和新任务迁移不是同一指标。

设计启示：保留可检索原始运行档案，计入离线优化成本。

原始来源：[Meta-Harness: End-to-End Optimization of Model Harnesses](https://arxiv.org/html/2603.28052)

### P18 · Agentic Harness Engineering: Observability-Driven Automatic Evolution of Coding-Agent Harnesses

2026-04；读取 v4｜自适应与进化｜论文

阅读深度：重点阅读：方法、关键实验与限制；不等于全文复现

机制：按可修改组件组织执行证据并迭代 Harness。

边界：迁移到 SWE-bench Verified 的成功率增量小于主开发场景；Token 收益另报。

设计启示：组件化可观察性优先，泛化与效率分别评价。

原始来源：[Agentic Harness Engineering: Observability-Driven Automatic Evolution of Coding-Agent Harnesses](https://arxiv.org/html/2604.25850v4)

### P19 · LLMs Improving LLMs: Agentic Discovery for Test-Time Scaling (AutoTTS)

2026-05；读取 v2｜搜索与计算｜论文

阅读深度：正文选读：机制或限制章节

机制：在离线轨迹回放中搜索分支、继续、探测和停止策略。

边界：部分设置将探测成本置零；回放不覆盖真实写操作副作用。

设计启示：真实探测必须收费，并验证状态隔离。

原始来源：[LLMs Improving LLMs: Agentic Discovery for Test-Time Scaling (AutoTTS)](https://arxiv.org/html/2605.08083v2)

### P20 · ATLAS: Agentic Test-time Learning-to-Allocate Scaling

2026-06｜搜索与计算｜论文

阅读深度：正文选读：机制或限制章节

机制：由模型决定继续独立探索或停止并综合。

边界：同模型新上下文采样不保证错误互相独立。

设计启示：自适应调用次数已有先例，不能单独声称原创。

原始来源：[ATLAS: Agentic Test-time Learning-to-Allocate Scaling](https://arxiv.org/html/2606.01667)

### P21 · TTHE: Test-Time Harness Evolution

2026-07；本轮读取更新正文｜自适应与进化｜论文

阅读深度：正文选读：机制或限制章节

机制：冻结模型依据无标签执行轨迹修改 Harness。

边界：当前批次适应后的评测与对未来任务迁移必须区分。

设计启示：分别测试当前批次适应、冻结迁移和先预测后更新。

原始来源：[TTHE: Test-Time Harness Evolution](https://arxiv.org/html/2607.08124)

### P22 · Harness-Delta Attribution: Dissecting Gains From Harness Evolution

2026-10-15｜评测与归因｜论文

阅读深度：重点阅读：方法、关键实验与限制；不等于全文复现

机制：用预算扩展基线和捷径中和区分进化收益来源。

边界：归因依赖其协议；剩余量只是可泛化增益上界。

设计启示：加入同成本原始 Harness 和不调用模型的规则程序对照。

原始来源：[Harness-Delta Attribution: Dissecting Gains From Harness Evolution](https://arxiv.org/html/2610.22466)

### P23 · More Memory, Worse Agents: Error Reproduction and Anti-Persistence in LLM Agents

2026-10-19｜上下文与记忆｜论文

阅读深度：正文选读：机制或限制章节

机制：持久保存经历，但按需生成并丢弃任务指导。

边界：原始轨迹仍可能间接传播错误；并非所有设置都最优。

设计启示：经验、假设与可复用技能采用不同持久化门槛。

原始来源：[More Memory, Worse Agents: Error Reproduction and Anti-Persistence in LLM Agents](https://arxiv.org/html/2610.27406)

### P24 · When Retrieval Is Not Enough: Obsolete Facts in Agent Memory

2026-10-26｜上下文与记忆｜论文

阅读深度：重点阅读：方法、关键实验与限制；不等于全文复现

机制：用等长度证据干预分析过期竞争事实的影响。

边界：受控合成事实更新任务不能直接代表所有长期记忆。

设计启示：在相似度检索之外加入版本、替代关系与时效过滤。

原始来源：[When Retrieval Is Not Enough: Obsolete Facts in Agent Memory](https://arxiv.org/html/2610.36308)

### P25 · Harness Self-Evolution for Long-Horizon Terminal Agents (RiseHarness)

2026-10-20｜验证与可靠性｜论文

阅读深度：正文选读：机制或限制章节

机制：通过真实产物、会话恢复和完成证据改善执行。

边界：具体实现存在失败放行和检查重叠；不是一般正确性证明。

设计启示：复用执行证据思想，但提交策略需单独审计。

原始来源：[Harness Self-Evolution for Long-Horizon Terminal Agents (RiseHarness)](https://arxiv.org/html/2610.27435)

### P26 · Vestrum: Improving Agent Harnesses by Adapting Their Verification, Structure and Memory

2026-09-27｜验证与可靠性｜论文

阅读深度：重点阅读：方法、关键实验与限制；不等于全文复现

机制：从失败类别提出有适用范围的 Harness 改动。

边界：部分持出实验规模很小；终稿重写审查也会改坏正确答案。

设计启示：审查优先提供可检验缺陷，不默认推翻最终答案。

原始来源：[Vestrum: Improving Agent Harnesses by Adapting Their Verification, Structure and Memory](https://arxiv.org/abs/2609.33822)

### P27 · Rethinking Verification in Agent Harnesses

2026-10-25｜验证与可靠性｜论文

阅读深度：重点阅读：方法、关键实验与限制；不等于全文复现

机制：比较指令、过程提醒、完成门禁、独立审查四层验证。

边界：使用固定的外部 critic；不是所有执行模型都与审查模型相同。

设计启示：把上下文独立性、工具访问和评审模型能力分别消融。

原始来源：[Rethinking Verification in Agent Harnesses](https://arxiv.org/abs/2610.34577)

### P28 · KPHarness: Co-Evolving Knowledge and Probing for Long-Horizon Gaming Harnesses

2026-10-20｜自适应与进化｜论文

阅读深度：重点阅读：方法、关键实验与限制；不等于全文复现

机制：主动探测、恢复知识与配对沙箱验证共同演化。

边界：actor 先专门训练再冻结；存在研究者模型及显著交互成本。

设计启示：与原 AOVS-R 核心机制接近，必须列为直接先行工作。

原始来源：[KPHarness: Co-Evolving Knowledge and Probing for Long-Horizon Gaming Harnesses](https://arxiv.org/html/2610.27417v1)

### P29 · Defeating Prompt Injections by Design (CaMeL)

2025-03｜安全与权限｜论文

阅读深度：正文选读：机制或限制章节

机制：分离控制生成与不可信数据处理，以解释器和信息流策略约束。

边界：策略完备性、侧信道与执行环境仍有边界。

设计启示：权限与数据流限制必须在模型之外实施。

原始来源：[Defeating Prompt Injections by Design (CaMeL)](https://arxiv.org/html/2503.18813)

### P30 · AgentDojo: A Dynamic Environment to Evaluate Prompt Injection Attacks and Defenses for LLM Agents

2024-06｜安全与权限｜论文

阅读深度：摘要与书目信息核验

机制：在不可信工具输出环境中评估任务与攻击防御。

边界：安全阻断和正常任务效用必须同时衡量。

设计启示：加入工具结果注入、数据外传与正常任务回归测试。

原始来源：[AgentDojo: A Dynamic Environment to Evaluate Prompt Injection Attacks and Defenses for LLM Agents](https://arxiv.org/abs/2406.13352)

### P31 · τ-bench: A Benchmark for Tool-Agent-User Interaction in Real-World Domains

2024-06｜评测与归因｜论文

阅读深度：摘要与书目信息核验

机制：结合工具状态、任务策略与重复运行可靠性评估。

边界：连续全部成功与至少一次成功不是同一个指标。

设计启示：分别报告 pass@1、经验全成功率与覆盖率。

原始来源：[τ-bench: A Benchmark for Tool-Agent-User Interaction in Real-World Domains](https://arxiv.org/abs/2406.12045)

### P32 · SWE-Bench Pro: Can AI Agents Solve Long-Horizon Software Engineering Tasks?

2025-09｜评测与归因｜论文

阅读深度：摘要与书目信息核验

机制：评价更长程、跨仓库的软件工程任务。

边界：后续研究指出泄漏与任务质量问题；必须固定版本。

设计启示：只作评测组合的一部分。

原始来源：[SWE-Bench Pro: Can AI Agents Solve Long-Horizon Software Engineering Tasks?](https://arxiv.org/abs/2509.16941)

### P33 · SWE-Bench Pro Verified: A Reliable Benchmark for Software Engineering Agents

2026-09-08｜评测与归因｜论文

阅读深度：摘要与书目信息核验

机制：检查奖励投机、评测泄漏和任务描述不一致。

边界：本轮仅核验摘要；不能据此保证所有样本无污染。

设计启示：与 Pro V2 分开标识，不混用结果。

原始来源：[SWE-Bench Pro Verified: A Reliable Benchmark for Software Engineering Agents](https://arxiv.org/abs/2609.08149)

### P34 · SWE-Bench Pro V2: A Cleaner, Harder-to-Game Coding Benchmark

2026-10-16｜评测与归因｜论文

阅读深度：正文选读：机制或限制章节

机制：修订任务并加强干净环境重评分和泄漏防护。

边界：新版本仍需独立审计，不自动成为完美验收器。

设计启示：评测数据、网络策略和隐藏测试与求解器隔离。

原始来源：[SWE-Bench Pro V2: A Cleaner, Harder-to-Game Coding Benchmark](https://arxiv.org/html/2610.24206)

### P35 · Harness Engineering: Anatomy, Architecture, and Evolution of Coding Agents—A Source-Code Study of Eleven Systems

2026-09｜执行与接口｜论文

阅读深度：正文选读：机制或限制章节

机制：从源码研究整理编码智能体的共用子系统。

边界：特定历史快照；个别来源非厂商正式公开代码。

设计启示：用作工程组件地图，不作为当前产品优劣证明。

原始来源：[Harness Engineering: Anatomy, Architecture, and Evolution of Coding Agents—A Source-Code Study of Eleven Systems](https://arxiv.org/html/2609.00006)

### P36 · How good is your harness?

2026 / CTB@ICML workshop｜评测与归因｜论文

阅读深度：摘要与书目信息核验

机制：研究模型和 Harness 对榜单表现的共同影响。

边界：基于不完整观测矩阵；不是随机化因果实验，也非 ICML 主会论文。

设计启示：固定模型后比较 Harness，并单独检测交互效应。

原始来源：[How good is your harness?](https://openreview.net/pdf/99eabc2ce65fd2871a253a0a57954c934ea9e6b0.pdf)

### P37 · Architectural Sampling: Test-Time Scaling via Computational Diversity in Frozen Vision-Language Models

2026-10-01｜内部推理干预｜论文

阅读深度：正文选读：机制或限制章节

机制：复用已有解码器层块生成不同计算路径。

边界：相同候选数不等于相同计算；另有更新 LoRA 的实验。

设计启示：只保留冻结路径实验，要求本地模型和算力匹配。

原始来源：[Architectural Sampling: Test-Time Scaling via Computational Diversity in Frozen Vision-Language Models](https://arxiv.org/abs/2610.01687)

### P38 · EMO: A Closed-Loop Test-Time Computation Framework via Alternating Context Optimization and Logits Steering

2026-10-15｜内部推理干预｜论文

阅读深度：重点阅读：方法、关键实验与限制；不等于全文复现

机制：将上下文更新引起的分布差异转为 logits 干预。

边界：生成预算未包括全部评审、重写和长度开销。

设计启示：单独测量解码干预增量，不归因整个系统涨分。

原始来源：[EMO: A Closed-Loop Test-Time Computation Framework via Alternating Context Optimization and Logits Steering](https://arxiv.org/html/2610.22160)

### P39 · Agentic World Modeling for Agent Test-time Scaling without Environment Replica

2026-10-29｜搜索与计算｜论文

阅读深度：摘要与书目信息核验

机制：以只读环境查询支持假设动作后的观测预测。

边界：本轮以摘要为主；预测状态不等于真实执行证据。

设计启示：作为后续研究线，不让模拟结果批准不可逆操作。

原始来源：[Agentic World Modeling for Agent Test-time Scaling without Environment Replica](https://arxiv.org/abs/2610.40927)

### P40 · Inference-Time Scaling of Verification: Self-Evolving Deep Research Agents via Test-Time Rubric-Guided Verification (DeepVerifier)

2026-01；更新至 2026-04｜验证与可靠性｜论文

阅读深度：摘要与书目信息核验

机制：按失败分类和任务量表进行研究结果验证。

边界：另提供训练数据；要区分不训练插件与训练方案。

设计启示：开放研究任务用可追溯证据量表，保留未知。

原始来源：[Inference-Time Scaling of Verification: Self-Evolving Deep Research Agents via Test-Time Rubric-Guided Verification (DeepVerifier)](https://arxiv.org/abs/2601.15808)

### P41 · Practical Regression Test Selection with Dynamic File Dependencies (Ekstazi)

2015 / ISSTA｜增量验证基础｜论文

阅读深度：正文选读：机制或限制章节

机制：记录测试读取文件的依赖和校验值，选择需要重跑的测试。

边界：安全性依赖所记录依赖、运行条件及技术假设；非一般 Agent 证明。

设计启示：复用选择性复验思想；漏采依赖时保守扩大验证。

原始来源：[Practical Regression Test Selection with Dynamic File Dependencies (Ekstazi)](https://users.ece.utexas.edu/~gligoric/papers/GligoricETAL15Ekstazi.pdf)

### P42 · Build Systems à la Carte

2018 / ICFP｜增量验证基础｜论文

阅读深度：正文选读：机制或限制章节

机制：分离调度器与重建判断，统一建模多种增量构建机制。

边界：模型正确性条件不能直接套用到随机、外部有状态的 Agent。

设计启示：把何时验证与哪些证据失效分成两个接口。

原始来源：[Build Systems à la Carte](https://simon.peytonjones.org/build-systems-a-la-carte/)

### D01 · Unrolling the Codex agent loop

2026-01-23｜一手工程资料｜官方工程文档

阅读深度：正文选读：机制或限制章节

机制：解释模型、工具、消息与执行循环。

边界：官方描述不是对全部当前实现的独立源码审计。

设计启示：把用户可见状态和工具事件建立在真实执行上。

原始来源：[Unrolling the Codex agent loop](https://openai.com/index/unrolling-the-codex-agent-loop/)

### D02 · Codex as a platform

本轮读取当前官方页｜一手工程资料｜官方工程文档

阅读深度：正文选读：机制或限制章节

机制：区分非交互调用、SDK 与带状态的 App Server 集成。

边界：开源 Harness 不等于模型和托管服务开源。

设计启示：产品底座复用，研究机制通过明确接口实现。

原始来源：[Codex as a platform](https://developers.openai.com/blog/codex-as-a-platform)

### D03 · Running Codex safely

2026-05-08｜一手工程资料｜官方工程文档

阅读深度：正文选读：机制或限制章节

机制：沙箱与审批分别限制执行范围和授权扩展。

边界：配置与平台行为需逐版本测试。

设计启示：不要把安全提示词当执行隔离。

原始来源：[Running Codex safely](https://openai.com/index/running-codex-safely/)

### D04 · Effective harnesses for long-running agents

2025-11-26｜一手工程资料｜官方工程文档

阅读深度：正文选读：机制或限制章节

机制：初始化、进度记录、增量工作与跨会话交接。

边界：厂商场景经验不是跨模型最优性实验。

设计启示：恢复流程读取真实进度与产物，而非只信对话摘要。

原始来源：[Effective harnesses for long-running agents](https://www.anthropic.com/engineering/effective-harnesses-for-long-running-agents)

### D05 · Effective context engineering for AI agents

2025-09-29｜一手工程资料｜官方工程文档

阅读深度：正文选读：机制或限制章节

机制：按需检索、结构化笔记和控制工作上下文。

边界：具体上下文策略必须在目标模型和任务上测量。

设计启示：避免将全部历史拼入上下文。

原始来源：[Effective context engineering for AI agents](https://www.anthropic.com/research/effective-context-engineering-for-ai-agents)

### D06 · Quantifying infrastructure noise in agentic coding evals

2026-02-05（按正文日期）｜一手工程资料｜官方工程文档

阅读深度：正文选读：机制或限制章节

机制：实验显示运行资源配置会显著改变编码基准得分。

边界：特定资源实验不代表所有基准具有相同噪声幅度。

设计启示：固定 CPU、RAM、超时和隔离方式，记录基础设施失败。

原始来源：[Quantifying infrastructure noise in agentic coding evals](https://www.anthropic.com/research/infrastructure-noise)

### D07 · Demystifying evals for AI agents

2026-01-09｜一手工程资料｜官方工程文档

阅读深度：正文选读：机制或限制章节

机制：区分任务、运行、轨迹、最终结果和评分器。

边界：模型评审与用户真实验收可能不一致。

设计启示：综合结果评分、轨迹审计和重复运行。

原始来源：[Demystifying evals for AI agents](https://www.anthropic.com/research/demystifying-evals-for-ai-agents)

### D08 · Codex App Server API

动态文档；检索 2026-11-03｜一手工程资料｜官方 API 文档

阅读深度：正文选读：机制或限制章节

机制：提供会话、轮次、事件、中断、审查与审批协议。

边界：接口随版本变化；实验能力与稳定接口必须区分。

设计启示：锁定运行版本和生成的协议 Schema；外层集成不能控制所有内部行为。

原始来源：[Codex App Server API](https://developers.openai.com/codex/app-server)

## 如何使用本档案

先读P08–P11与D01–D08建立产品底座认识，再读P26–P28和P41–P42确定验证机制；P19–P22用于设计调度和归因实验；P14–P15、P23–P24用于记忆与上下文。P37–P39保持独立探索。

本档案不包含论文全文、模型权重或实验结果。来源链接以本轮核验地址为准；动态网页、预印本版本和软件接口可能变化。