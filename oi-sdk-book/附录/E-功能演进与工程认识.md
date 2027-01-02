# 附录E　功能演进与工程认识

一个任务何时才算完成？早期有过重试次数耗尽却报告完成的情况。后来发现，终态可能没写进日志。再后来，验证工具甚至会同时交出零退出码和失败状态。沿着这些反例，可以看到 OI 怎样把循环退出、可靠记录和业务验收分给不同的层。

**历史基线**　2026 年 11 月 26 日至 12 月 25 日，从 [78f8206](https://github.com/LovenSar/Oi-Harness-SDK/commit/78f8206cb565332ab0d9099130204c61f4498c3f) 到 [20ad4d5](https://github.com/LovenSar/Oi-Harness-SDK/commit/20ad4d57dc647741ea6b60f26ac640b8048300ee)。该版本可达 648 条提交，含 18 条合并。第一父链 589 条，另有 59 条经其他父链进入。按北京时间提交日期分为八段，共 22 个活跃日。以下阶段数字包含同期维护提交，不代表功能数量。后续条目单列，不改写这次快照。

**如何读证据**　每节按问题首次出现的阶段归组，追踪后续修正。点击提交号查看当时路径与差异。“原有认识”和“新增认识”是根据代码选择反推的设计假设，无法代替作者当时的自述。根提交已是一次迁移，之前的研发过程不可见。消融栏区分相邻版本实测、历史结果、回归断言与待验证推断。

| 想追的问题 | 阅读路径 |
|---|---|
| 完成凭什么可信 | E.2 循环终止 → E.4 终态落库 → E.8 领域验收 |
| 哪些历史可以复用 | E.3 恢复切点 → E.4 记忆失效 → E.5 编辑资格 → E.8 草稿撤回 |
| 什么优化值得保留 | E.3 无差异实验 → E.6 提示撤回 → E.7 按需加载 → E.8 检索实测 |

## E.1 11.26　通用内核与业务的分界　·　59 条

### E.1.1 谁决定任务怎样提交？

提交　[78f8206](https://github.com/LovenSar/Oi-Harness-SDK/commit/78f8206cb565332ab0d9099130204c61f4498c3f) · [2bac016](https://github.com/LovenSar/Oi-Harness-SDK/commit/2bac016d1f5cea197b09e9b07f973daf9175be58) · [7113c9c](https://github.com/LovenSar/Oi-Harness-SDK/commit/7113c9c89cafbce336a06e91b19eee6974f8e8bd) · [82a688d](https://github.com/LovenSar/Oi-Harness-SDK/commit/82a688de6d66da174a8abe845a449fe741abc1b8)

- **原始问题**　最早可见的版本里，平台提交逻辑、工具执行和会话管理同时存在。换一个平台，哪些代码应该跟着变？
- **原有认识**　把问题格式和提交回执放在执行链上，单一业务接入很直接。
- **新增认识**　生命周期、审批和恢复可以复用，提交格式与业务成功条件则由具体调用方掌握。
- **设计决策**　剥离平台提交链路，统一会话复位与运行事件。同期已用 TLA+ 描述恢复时序，用 Alloy 描述归档关系。
- **消融证据**　缺少迁移前的同题对照。根提交已有预算、审批、存储和 MCP，不能把这些能力都算作当天新增。
- **适用边界**　根提交的 `oi_core/engine/runtime.py` 已将 `max_turns` 默认为 0。单个限制解除后，其他预算和截止条件仍可能结束运行。

## E.2 11.27—11.29　长任务的两把尺子　·　66 条

### E.2.1 窗口还有空间，为什么要压缩？

提交　[f2933bd](https://github.com/LovenSar/Oi-Harness-SDK/commit/f2933bd1aff369e240daf215860fe3008f54822e) · [93c48d0](https://github.com/LovenSar/Oi-Harness-SDK/commit/93c48d0bee526b922f02679ac13780d62cc733e2) · [78cef00](https://github.com/LovenSar/Oi-Harness-SDK/commit/78cef00b368ab361f73d5a7684d95775f3c62e1c) · [1ad2825](https://github.com/LovenSar/Oi-Harness-SDK/commit/1ad28251c0afb7e14327e3d1e5da1d05b3d4ce5a)

- **原始问题**　对话没有超过供应商窗口，重复回传大量历史仍然昂贵。摘要还可能刚生成就被新内容填满。
- **原有认识**　用一个窗口阈值同时决定何时压缩、压到多少，配置简单。
- **新增认识**　能容纳多少、值得发送多少、压缩后实际省下多少，是三个独立问题。
- **设计决策**　分离触发线与目标，优先参考供应商用量，按预算保留原文，净收益不足时回滚，连续失败时暂停自动压缩。
- **消融证据**　可查 `tests/atoms/test_fusion_compaction.py` 的边界断言。未找到固定任务下移除每项保护的独立节省量。
- **适用边界**　压缩后文本更短也可能遗漏关键事实。还要核查工具调用与回执是否成对、关键原文能否恢复。

### E.2.2 决定继续，下一轮就一定存在吗？

提交　[924236c](https://github.com/LovenSar/Oi-Harness-SDK/commit/924236cbe427269ffa918d4a66119ebaae80d0d3) · [6c67d45](https://github.com/LovenSar/Oi-Harness-SDK/commit/6c67d454c3594755bca315e316d78a728371ebae)

- **原始问题**　最后一轮遇到截断或可重试错误，下一轮没有额度启动，默认完成状态却可能留下来。
- **原有认识**　当前分支只要发出继续信号，下一轮就会接管错误处理。
- **新增认识**　最后一次决策和最终返回之间还有一道轮次检查。收尾也可能被重复调用。
- **设计决策**　保存待返回的失败终态，在契约层拒绝携带错误的 COMPLETED，修复停止钩子重复调用。
- **消融证据**　历史反例见 `tests/test_loop_terminal_status.py`。检查末轮耗尽与仍有下一轮两种情况；未重跑历史版本。
- **适用边界**　运行正常结束只说明循环走完，答案是否满足需求还要由业务验收。

## E.3 11.30—12.02　从单个循环到协同执行　·　131 条

### E.3.1 恢复会话时还欠谁一个结果？

提交　[9e7b537](https://github.com/LovenSar/Oi-Harness-SDK/commit/9e7b537105742c3674d1a45cb7c0a94cb485c518) · [17637de](https://github.com/LovenSar/Oi-Harness-SDK/commit/17637de7104b2bae0110adab22d06a27868423b3) · [b27158f](https://github.com/LovenSar/Oi-Harness-SDK/commit/b27158fc4e7d8db68f79105acdc299dcfe7294bf)

- **原始问题**　跨进程执行后，重启可能丢失排队输入，分叉还可能留下半个工具调用。
- **原有认识**　保存可见消息，重启后从最后一条接着聊。
- **新增认识**　恢复要还原未消费的输入和调用关系。历史中每个可见位置未必都是合法切点。
- **设计决策**　加入跨进程入口与编排，把队列和运行中追加的指令写入日志，拒绝切断未完成调用的分叉。
- **消融证据**　持久化提交含 `tests/atoms/test_storage.py`。未见断电后外部副作用恰好一次的对照证明。
- **适用边界**　恢复本地日志不能撤销已经发生的外部写入，重放前仍需核实执行结果。

### E.3.2 两个子任务能同时花掉最后一份预算吗？

提交　[2075ecb](https://github.com/LovenSar/Oi-Harness-SDK/commit/2075ecb3ec769fbb31639aa02532dd273ea78103) · [2462f1c](https://github.com/LovenSar/Oi-Harness-SDK/commit/2462f1c749bb1833c686f7d7542ac904ed9f6b42)

- **原始问题**　多个子任务分别读取剩余额度时，都可能认为自己有资格发出请求。
- **原有认识**　子任务遵守自己的限制，父任务最后汇总即可。
- **新增认识**　事后汇总能发现超额，却来不及阻止请求。父子额度必须在发出请求前一起检查。
- **设计决策**　在预算与子任务调用链连接嵌套请求准入，补上预算持久化失败及超额结算的检查。
- **消融证据**　历史测试覆盖失败路径。未做关闭准入的生产对照，也没有据此估算并发吞吐。
- **适用边界**　准入控制能决定是否放行，实际费用仍取决于供应商回执。

### E.3.3 五个开关全部关掉，为什么任务仍能通过？

提交　[9ff216f](https://github.com/LovenSar/Oi-Harness-SDK/commit/9ff216f57e67924d4199790a491247d7b3653812) · [06fd94e](https://github.com/LovenSar/Oi-Harness-SDK/commit/06fd94eb38731835ffeefab9931776264ca67b9a)

- **原始问题**　能力声明、压缩、预算、审批和回执各自对任务有什么贡献？
- **原有认识**　全开跑通一个任务，就可以评价每个组件。
- **新增认识**　成功率相同可能说明任务没有触及组件的约束。实验也需要能区分方案的反例。
- **设计决策**　在确定性替身上运行三次查找、一次提交和结果报告，比较全开、逐一关闭、全关。
- **消融证据**　历史原始记录 `bench/results/ablation-20261201-011246-669588.json` 在第二条提交中。7 组各 3 次，21 次全部成功。这个任务没有区分出成功率差异。
- **适用边界**　不能推断五项能力无用。可分别构造余额不足、需要审批、窗口接近上限的任务，再比较行为。

## E.4 12.08—12.15　记录在什么条件下可信　·　53 条

### E.4.1 昨天的事实还能直接拿来用吗？

提交　[cc06906](https://github.com/LovenSar/Oi-Harness-SDK/commit/cc0690660641db56c334724cbccadffe2792254d) · [5db468e](https://github.com/LovenSar/Oi-Harness-SDK/commit/5db468e644ab0ad137997f5b0dadf449f606c970)

- **原始问题**　环境变化后，旧结论仍可能被用于新的任务。
- **原有认识**　只要记录曾经成立，读取时就能直接引用。
- **新增认识**　要区分曾经成立和此刻仍然有效，尤其是跨轮次交接。
- **设计决策**　在领域任务、意图和事实中加入世代信息，世代变化时降低旧结论可信度并清理过期签名。
- **消融证据**　历史有世代生命周期与事实关系模型，未见去掉世代标记后的错误复用率。
- **适用边界**　这是特定领域的设计，不能据此声称所有 SDK 记忆都自动失效。

### E.4.2 终态没有写进去，调用方该看到什么？

提交　[a50800b](https://github.com/LovenSar/Oi-Harness-SDK/commit/a50800b13c8b6a995770a1532ddeccc388fbdf11) · [d42e6e9](https://github.com/LovenSar/Oi-Harness-SDK/commit/d42e6e9c6bf890f56affdfe4f85d4fb7eb82136c) · [fcd441b](https://github.com/LovenSar/Oi-Harness-SDK/commit/fcd441b21e458cca0597dab01869aa48e1d2c1b7) · [77a6d56](https://github.com/LovenSar/Oi-Harness-SDK/commit/77a6d56e06bf0048688b033880d8af005a2add3e)

- **原始问题**　内存里已经完成，但日志写入失败。重启后无法从归档核对这次完成。
- **原有认识**　日志是事后排障的辅助信息，返回值可以先确定。
- **新增认识**　当调用方依赖持久化恢复时，关键写入结果会影响能否报告完成。
- **设计决策**　收尾前刷新关键事件，允许持久化失败改变终态，按运行分页诊断，加入离线场景。随后迁移至 `harness/src` 并检查分层。
- **消融证据**　历史 `tests/test_diagnostic_persistence.py` 提供写入失败路径，未重测不同存储后端。
- **适用边界**　关键终态与可丢弃的观察信息要分别处理。目录迁移也不代表重新实现了这些功能。

## E.5 12.16—12.18　评测也需要验收　·　100 条

### E.5.1 五个槽位等于五次独立成功吗？

提交　[d9bde78](https://github.com/LovenSar/Oi-Harness-SDK/commit/d9bde78e8d27f5c228423cc2336feef53be339c0) · [bbf8478](https://github.com/LovenSar/Oi-Harness-SDK/commit/bbf847893960eca4e96acc0817561427a14a0394) · [0f1ceef](https://github.com/LovenSar/Oi-Harness-SDK/commit/0f1ceef591ddc6b82b0deace05d323940b781e4b) · [514ecf3](https://github.com/LovenSar/Oi-Harness-SDK/commit/514ecf30e77418a5aca9991b6b51c305ddd2c418)

- **原始问题**　面板能显示多个 worker，长程比较却可能把同一份归档重复算作多次成功。
- **原有认识**　按展示行数或报告条数统计即可。
- **新增认识**　观测数量、独立执行数量和成功数量必须分开统计。
- **设计决策**　增加五槽只读面板和合成夹具，统一主会话与 worker 的展示接口。长程比较逐轮核对会话及运行标识。
- **消融证据**　`test_harnessbench_comparison.py` 随身份核对提交更新。未重跑真实五进程业务。
- **适用边界**　合成夹具用于检验调度与展示，无法替代独立的模型任务。

### E.5.2 预览过文件，就能覆盖它吗？

提交　[04dc127](https://github.com/LovenSar/Oi-Harness-SDK/commit/04dc1270f050174d7a7a0d5c0743433317dad122) · [8401436](https://github.com/LovenSar/Oi-Harness-SDK/commit/8401436f05c99bf11f4dd88fb238f956a0b64f26) · [4114448](https://github.com/LovenSar/Oi-Harness-SDK/commit/4114448f64c5ea338556ebe57ffa3c3b0c235772)

- **原始问题**　预览可能截断，搜索可能只给文件名，读完之后文件也可能被别人改动。
- **原有认识**　工具返回过目标路径就说明模型掌握文件内容。
- **新增认识**　知道位置、看过正文、仍持有当前版本，是不同的编辑前提。
- **设计决策**　编程评测加入版本校验和精确编辑。后续区分脚本读取与文件工具授权，阻止无正文搜索刷新编辑资格。
- **消融证据**　后续测试见 `test_harnessbench_edit_preconditions.py`，未量化误覆盖率。
- **适用边界**　此处追踪到 12 月 25 日。规则属于相应工具路径，不能直接套用到所有外部编辑器。

## E.6 12.19—12.21　保留有效的改动　·　84 条

### E.6.1 为什么把刚加的并批提示又撤了？

提交　[21ca150](https://github.com/LovenSar/Oi-Harness-SDK/commit/21ca150a2c11a29d3977c57c8a694fd0f9fe8dff) · [42a720d](https://github.com/LovenSar/Oi-Harness-SDK/commit/42a720dc0b993b8ca1b713c6f2e9e7585db5eb37) · [be8c889](https://github.com/LovenSar/Oi-Harness-SDK/commit/be8c8896e99a5225fdc368940ed14f5379d608af)

- **原始问题**　模型把能一起发出的独立调用拆到多轮，增加往返。
- **原有认识**　详细说明独立调用应在同一回复发出，模型就更容易照做。
- **新增认识**　调度允许并批，不代表加长提示一定能提高并批率。
- **设计决策**　接入批量调试与追踪。12 月 19 日 23:11 强化并批提示，23:40 恢复短提示，仍要求保留依赖和用户指定顺序。
- **消融证据**　撤回提交说明称未观察到批量率收益。差异可核对新旧提示，缺少可重算的任务样本与分母。
- **适用边界**　29 分钟是两条提交的间隔。撤回的是提示措辞，不能推断并行执行本身无效。

### E.6.2 一条命令失败，哪些任务应该跟着停？

提交　[5968a7d](https://github.com/LovenSar/Oi-Harness-SDK/commit/5968a7de883d3f28333ad4193b906175d9f513a3) · [e62677e](https://github.com/LovenSar/Oi-Harness-SDK/commit/e62677e3ece0b5d9bd49f7001d205b9530f10aa4) · [5d0f678](https://github.com/LovenSar/Oi-Harness-SDK/commit/5d0f678380437abe3f482be2a0d34d3e9535fbed)

- **原始问题**　一条命令已知退出，其他独立调用仍有价值。临近截止时，模型也可能还要修复验证失败。
- **原有认识**　一遇到失败就停掉整批，接近截止就直接收走工具。
- **新增认识**　应先区分已知失败、仍在执行、结果未知和依赖失败。
- **设计决策**　缩小非零退出对同批调用的影响，临近截止先提醒交付。后续在确认超时终止后报告 124。
- **消融证据**　历史断言可查 [51c94ae](https://github.com/LovenSar/Oi-Harness-SDK/commit/51c94ae5fe9bcc337976a02dbdbcd555e940040d) 对同批后续调用的检查；未比较不同策略的整体完成率。
- **适用边界**　后续超时修复在 12 月 23 日。依赖失败结果的调用不能据此盲目继续。

## E.7 12.22—12.23　动态装配与服务切换　·　80 条

### E.7.1 工具越多，每轮要带的说明也越多吗？

提交　[ff70ea6](https://github.com/LovenSar/Oi-Harness-SDK/commit/ff70ea6881a8dcfd8ad6e280fbfe022d771f35a7) · [5944d04](https://github.com/LovenSar/Oi-Harness-SDK/commit/5944d04c160c8b2b19acb601b2ac2fc0f2bce777)

- **原始问题**　任务用不到的工具仍可能增加请求准备开销，禁用工具后构建参数说明甚至可能失败。
- **原有认识**　请求前一次性构建全部说明，调用时最直接。
- **新增认识**　发现工具、构建说明、发给模型可以分别决定。
- **设计决策**　并行预取并隔离失败，延迟发现和构建工具说明。12 月 24 日进一步在禁用工具时跳过构建。
- **消融证据**　可在历史差异中核对未发现工具的请求内容与构建时机。无相同模型任务的独立 Token 节省量。
- **适用边界**　工具发现入口必须可达。少发说明也可能使必要工具难以找到。

### E.7.2 切换模型时，究竟换掉了什么？

提交　[781137f](https://github.com/LovenSar/Oi-Harness-SDK/commit/781137ffb4252e07749df60e3b1aafcb576c6bd9) · [4e465f4](https://github.com/LovenSar/Oi-Harness-SDK/commit/4e465f452927f03409bcdf695500bb3c84325a8e) · [c0d1741](https://github.com/LovenSar/Oi-Harness-SDK/commit/c0d1741d3c8e7b54b0be3e00698c78653d438a49)

- **原始问题**　运行时更新了模型对象，先前绑定的调用函数仍可能指向旧实例。
- **原有认识**　替换配置中的模型即可完成切换。
- **新增认识**　实际出站请求由当前绑定的调用函数决定；还要区分短期限流与额度耗尽。
- **设计决策**　用 RuntimeDeps 装配模型与压缩依赖，修复默认调用重绑定。12 月 25 日加入额度耗尽识别与显式备用切换。
- **消融证据**　可跟踪切换后下一次调用的接收实例。没有供应商侧节省金额的对照数据。
- **适用边界**　只有配置可用备用模型且符合运行策略才可切换。自定义调用仍要核对自身绑定。

## E.8 12.24—12.25　流式执行、成本与交付　·　75 条

### E.8.1 断流之前屏幕上的字算最终回答吗？

提交　[3ed533f](https://github.com/LovenSar/Oi-Harness-SDK/commit/3ed533f46fd27560748499bd3402a70f2e95d45a) · [103cf8b](https://github.com/LovenSar/Oi-Harness-SDK/commit/103cf8b466fc8b10824a4629a6ec33c2382eeb62) · [787394e](https://github.com/LovenSar/Oi-Harness-SDK/commit/787394e688cc9086f1c73a53088d7980304fe9d7) · [de8d9cb](https://github.com/LovenSar/Oi-Harness-SDK/commit/de8d9cb7558a70371f8440d4dcbc08aadcb16612) · [6ae973e](https://github.com/LovenSar/Oi-Harness-SDK/commit/6ae973eb9a3cabc69c0d20a5b3f9cb0bc50d602b) · [3500d8c](https://github.com/LovenSar/Oi-Harness-SDK/commit/3500d8cb979a8521986db67c82a0fe6672c0cdc3)

- **原始问题**　模型已输出部分推理、正文或工具片段，连接中断。再次生成会让界面残留旧文字。
- **原有认识**　收到增量就持续追加，流结束时展示全文。
- **新增认识**　展示、提交到会话、运行结束各有时机。用户继续追问时只能沿用已经确认的历史。
- **设计决策**　从前一日仅推理片段的恢复扩展到正文和工具片段，统一继续与终止决策，按消息 ID 提交或撤回草稿，多端共用事件与批次摘要。
- **消融证据**　`test_presentation_stream.py` 可核查重放只撤活动草稿、已提交消息不受影响。未测自然断流发生率。
- **适用边界**　撤回展示不会撤销已经发生的外部副作用，也不能据此冲销模型费用。

### E.8.2 读取可以提前到什么时候？

提交　[e977dba](https://github.com/LovenSar/Oi-Harness-SDK/commit/e977dba7de8859c5475e67fcd4b26ae9fba2a226) · [b636c3f](https://github.com/LovenSar/Oi-Harness-SDK/commit/b636c3fe4c09a20c85211bac2f976572e912d1bb) · [2089e09](https://github.com/LovenSar/Oi-Harness-SDK/commit/2089e09224f5d102edb80e6078fefe0d94419a03)

- **原始问题**　读取、写入、再读取同一路径时，提前执行第二次读取会拿到旧内容。业务钩子还可能拦截或修改参数。
- **原有认识**　操作本身只读就可以提前开始。
- **新增认识**　只读描述副作用，不能单独证明顺序安全或授权已经完成。
- **设计决策**　让预执行尊重写入顺序与 before_tool 拦截，给独立目录列举标明只读属性。
- **消融证据**　`test_streaming_runtime.py` 和 `test_parallel_scheduling_a8_a9.py` 可核对顺序与并发分支。无端到端加速比。
- **适用边界**　独立目录可以并发不等于所有读取都可越过前面的调用。

### E.8.3 只展示 20 行，为什么要分配十万行？

提交　[5944d04](https://github.com/LovenSar/Oi-Harness-SDK/commit/5944d04c160c8b2b19acb601b2ac2fc0f2bce777) · [f301f95](https://github.com/LovenSar/Oi-Harness-SDK/commit/f301f954853c5384558adcff8557eb304f56f7e0) · [3d04162](https://github.com/LovenSar/Oi-Harness-SDK/commit/3d04162e7dac0caf74395b0fc58a9193a682daed) · [cac2be8](https://github.com/LovenSar/Oi-Harness-SDK/commit/cac2be89f7ef582c32e7f76dd896dd3452f08337)

- **原始问题**　源码搜索为所有命中生成显示字符串，最后只返回一页。
- **原有认识**　先构建完整列表再分页，计数和展示可以共用一个列表。
- **新增认识**　统计需要遍历全部命中，格式化只需要当前页。
- **设计决策**　搜索时累计总数，仅格式化页内记录。后续独立优化无行号长词扫描和单次复核的引用复用。
- **消融证据**　相邻版实测。前两条提交分别作为 A、B。以 `a.py` 中十万行相同的 `hit abc def` 搜索 `hit` 第 3 页。预热后各 9 次单次调用，中位数 76.14 → 44.59 毫秒。另测一次 tracemalloc 临时峰值 7,091,676 → 3,117 字节。返回文本 SHA-256 相同。
- **适用边界**　只测 SourceReview._search，排除文件加载与模型。后两项优化不在该对照内，时间受机器负载影响。

### E.8.4 共请求三次，当前窗口该记几次输入？

提交　[3f85392](https://github.com/LovenSar/Oi-Harness-SDK/commit/3f85392855129f8fdecb32a1f13126f056a8b41c) · [d568076](https://github.com/LovenSar/Oi-Harness-SDK/commit/d5680767d02dab103e0edc8c4193736dedba6ff1) · [5973ffe](https://github.com/LovenSar/Oi-Harness-SDK/commit/5973ffeb6fa09a6de8b7204bee1aa1fc9beb0db7) · [9c1dbf4](https://github.com/LovenSar/Oi-Harness-SDK/commit/9c1dbf494d64271f23b58feb97beb1021bbc0e35) · [4334683](https://github.com/LovenSar/Oi-Harness-SDK/commit/43346830e0afad98456e9544a0c6c298545b22aa) · [240bdf6](https://github.com/LovenSar/Oi-Harness-SDK/commit/240bdf615b91c46ae6dfed0893abcf2df3a4f7d7) · [47ba202](https://github.com/LovenSar/Oi-Harness-SDK/commit/47ba2029dcc54ff87750f33647bd7dc53d19e85a) · [5592c8e](https://github.com/LovenSar/Oi-Harness-SDK/commit/5592c8ef7a314443a4d8be2b4efab6c58509ad61)

- **原始问题**　重试后只拿到末次回执会少算费用，把三次输入相加当成当前窗口又会提前触发压缩。
- **原有认识**　一个输入 Token 数足以表示本次操作的用量。
- **新增认识**　累计费用、末次窗口、缓存明细完整性要分别记录。首事件与首个有效输出也有不同的起点。
- **设计决策**　记录工具结果字符数，区分计时阶段。统一主请求、摘要和重试的记账规则；明细不全时标记未知，保留可确认的末次输入。
- **消融证据**　推演例。若三次各输入一万且回执完整，累计三万，末次一万；若 HTTP 仅返回最后一次用量，累计未知。可查 `test_web_chat_retry.py`。没有费用降幅实测。
- **适用边界**　示例只算输入。工具返回字符数不能直接换算成 Token；计量更完整也可能让报表显示更多消耗。

### E.8.5 退出码为零，任务就能验收吗？

提交　[6db0f52](https://github.com/LovenSar/Oi-Harness-SDK/commit/6db0f52ad19c35e3abbe04ef023d82bba3fa3252) · [20ad4d5](https://github.com/LovenSar/Oi-Harness-SDK/commit/20ad4d57dc647741ea6b60f26ac640b8048300ee)

- **原始问题**　本地检查可能含有歧义分隔符。另一个独立问题是，验证状态为 failed，命令却留下零退出码。
- **原有认识**　只查进程退出码就能判断验证成功。
- **新增认识**　先要确认实际执行了哪条检查，再核实最后一次修改之后的验证状态与退出码。
- **设计决策**　本地 Python 检查拒绝歧义输入。编程领域对已标为 failed 的验证拒绝验收，并检查重试后最后一条记录。
- **消融证据**　相邻版复测。把第二条提交中 `test_local_chat_domains.py` 的零码失败、重试末次结果两项测试固定到两版。旧版出现 3 处把 rejected 判为 accepted 的断言失败，新版 2 项测试及 2 个子测试通过。
- **适用边界**　此对照仅隔离第二条提交。第一条的分隔符处理另有测试。即使配置的验证全通过，检查没有覆盖的业务要求仍需另外核实。

## E.9 后续迭代

### 2027-01-01　显式 Goal verifier 的证据等级是否能决定完成状态？

定位　`harness/tools/web_chat/goal_bridge.py` 的 `WebGoalTaskAdapter.handle_result` · `harness/verification/tests/test_web_chat_goal_svip.py` 的离线回归

- **原始问题**　显式 `goal_verifier` 返回证据引用时，带 `contract_bundle` 的 Web Goal 只看引用非空，可能把不完整证据错误提升为 `completed`。
- **原有认识**　只要 verifier 声明 `verified=true` 并返回引用，就可以沿用引用完成；`BinaryGrade` 只用于记录。
- **新增认识**　合同绑定路径必须同时拥有 `BinaryGrade` 且其 `status=accepted` 才能完成；缺证据产生的 `rejected` grade 必须保留在 `paused/verification/verify/awaiting_verification` 决策中，并保留证据引用。无合同旧路径继续按 verifier 引用完成。
- **设计决策**　在 `handle_result` 的显式 verifier 分支增加合同绑定 Grade 门，完整证据完成，非 accepted 统一暂停；仅修改 Web bridge，未改内核契约。
- **消融证据**　新增离线回归使用同一合同和确定性 verifier，完整 `tool_success + path_allowlist` 生成 `accepted/completed`，只给 `tool_success` 生成 `rejected/paused`，并检查 `evidence_refs` 与 `binary_grade` 均保留；定向命令 `python -m pytest harness/verification/tests/test_web_chat_goal_svip.py -k "bundle_verifier_requires_accepted_binary_grade_before_completion or bundle_verifier_evidence_becomes_binary_grade_for_completion or goal_verifier_is_required_for_completed_status" -q` 结果为 `3 passed`、`348 deselected`。
- **适用边界**　本条只覆盖单合同显式 verifier 的离线决策，不代表真实模型、真实工具或多合同批次的完成率。

### 2026-12-29　工程师 Prompt profile 的启动前边界是否可直接证明？

定位　`harness/verification/tests/test_subagent_async_bridge.py` · 上一提交的 `harness/tools/web_chat/subagents.py`

- **原始问题**　已有 profile 解析、模板解析和模型校验，但缺少无效 profile 阻止 worker 创建的直接回归，也没有覆盖带 `resolve(profile)` 方法的 resolver 对象。
- **原有认识**　成功注入和部分 resolver 错误已有离线替身覆盖，其他 profile 边界可以沿用同一条路径。
- **新增认识**　malformed mapping、空白模板和缺少 `goal_engineer` 必须在 `ProcessWorkerRuntime.__init__` 之前分别失败；resolver 对象可通过 `resolve(profile)` 成功提供模板。
- **设计决策**　只扩展现有 Web session、`OpenAIChatAdapter` 和 `SubagentRequest` 测试夹具，不改生产代码；每个失败分支都断言 worker 未创建，并把成功模板注入断言落在 child system prompt 上。
- **消融证据**　新增回归定向结果为 `2 passed`、`6 subtests passed`，整个测试文件为 `29 passed`、`12 subtests passed`；覆盖 `ProtocolError`、`EmptyPromptTemplateError`、`PromptProfileTaskTypeError` 及 resolver 对象注入，证据来自本地确定性替身，未启动真实子进程。
- **适用边界**　本轮未验证真实 `SVIP_BASE_URL`、`SVIP_API_KEY`、`SVIP_MODEL_NAME` 网络请求、真实模型响应、真实 worker 进程或外部副作用。

### 2026-12-28　Web 工程师批次如何只对账运行态元数据？

定位　`harness/src/oi_core/storage/engineer_batches.py` · `harness/tools/web_chat/server.py` · `test_engineer_batch_storage.py` · `test_web_chat_goal_svip.py`

- **原始问题**　账本已经记录批次启动元数据并能在重启时发现未完成批次，但没有从仍在内存中的 `WebSubagentBridge.snapshot()` 受限回写 child 运行态的入口；旧对账结果晚到时也不能覆盖 `recovery_required` 或终态。
- **原有认识**　批次启动和重启标记足以提供恢复提示，child 状态可以由调用方直接提交。
- **新增认识**　运行态对账必须只匹配账本中已持久化的 `child_id`，只投影 allowlisted status；缺失或未知状态归一为 `needs_reconciliation`，并按全集确定性聚合批次状态。
- **设计决策**　新增 `reconcile_engineer_batch` 受限存储入口和同名 Goal action，客户端只能提交 `action` 与 `batch_id`；服务端校验当前 dispatcher 的 `parent_run_id`，读取 bridge snapshot 后将安全状态通过 CAS 写入 `children_json`。聚合规则固定为 `completed` 全集完成、`needs_reconciliation/timed_out/killed` 优先进入 `recovery_required`、`failed/cancelled` 进入 `failed`、其余为 `running`；`starting` 对账即使 child 全完成也先进入 `running`。新增 `engineer_batch_reconciled` Goal 事件只携带批次安全投影，并保持 `recovery_scope=metadata_discovery_only`。
- **消融证据**　A 为不增加对账入口：批次只能保留启动时的 `running` child 状态，无法利用当前内存快照完成跨连接元数据更新。B 为本次路径：存储测试覆盖聚合优先级、未知状态、CAS、终态幂等与变更拒绝、敏感字段剔除和跨连接读取；Web 测试覆盖安全事件投影、缺失 child、parent run 不匹配、无 snapshot 错误及重启发现不重放。
- **保留理由**　保留 metadata-only 对账可以补足当前进程仍可见的运行态证据，同时复用现有批次账本、状态闭锁和重启发现边界，不把子任务原文、summary、工具输出、凭据、child `run_id` 或 usage 写入 SQLite、Goal 快照或该事件。
- **适用边界**　本轮尚未实现子进程回接、跨进程重放、usage/token 账本、2PC 或 exactly-once；重启路径仍只标记 `recovery_required`，不会自动恢复或重放。snapshot 缺失、parent run 不一致和账本记录缺失只返回明确错误，未验证真实模型或外部副作用的最终状态。当前 CAS 仅按批次 `status` 条件写入，尚未覆盖同状态并发对账可能覆盖子状态；`recovery_required` 只保持阻塞，不会自动降级，本轮新产生的 `recovery_required` 尚未写入 `recovery_reason`；子状态快照缺失或未知状态保守归一为 `needs_reconciliation`。

### 2026-12-28　Web 工程师批次需要什么样的重启边界？

- **原始问题**　`harness/tools/web_chat/server.py` 只在内存中生成 `batch_id` 和 `children`，返回 `durability=parent_run_only`；Web 进程重启后，Goal 可以被标记为恢复所需，却没有批次记录可供前端发现。
- **原有认识**　父运行账本和 Goal 快照足以说明一次批次已经启动，子任务细节可以继续留在当前进程。
- **新增认识**　批次身份、绑定关系和受限子元数据需要单独的 SQLite 追加账本，才能跨连接读取并在重启时把 `starting/running` 变成 `recovery_required`；恢复发现不等于重放。
- **设计决策**　复用 `SQLiteRuntimeStore` 的 `_transaction`、条件写入和现有 Goal 恢复路径，新增职责单一的 `EngineerBatchStorageMixin` 及 `engineer_batches` 表；Web 启动在同一把会话锁内依次写入 `starting`、调用 `start_engineers`、以 `expected_status=starting` 条件更新 `failed/running`，账本写失败则拒绝启动。安全投影只保留批次绑定和 child id/task id/hash/profile/status，不写入 Prompt、工具输出或凭据。
- **消融证据**　A 为移除批次账本的旧路径：仍可启动，但只能返回 `parent_run_only`，跨 SQLite 连接和重启没有发现记录。B 为本次路径：`test_engineer_batch_storage.py` 验证创建幂等、绑定冲突、条件更新、终态闭锁、跨连接读取、恢复标记和安全投影；Web 定向用例验证 `starting → running/failed`、`sqlite_batch_metadata`、`recovery_scope=metadata_discovery_only` 和重启后的 `recovery_required`。无 journal 时继续返回 `parent_run_only`，不强制携带恢复范围。该消融只证明元数据可见性与发现行为，没有测量性能或真实模型收益。
- **保留理由**　保留 SQLite 元数据账本是为了让 Web 前端能看见待恢复批次，同时保持 Goal 主状态机、EventHub、Prompt profile 和父运行语义不变；`recovery_required` 只提示人工恢复边界，不自动再次执行旧子任务。
- **适用边界**　本轮只验证 SQLite 批次元数据的跨连接可见性和重启发现；`_engineer_batches_projection` 读取异常时通过现有 Hub 发布 warning log 并返回空列表，这是显式降级边界，不阻断 Goal 返回；未实现子进程重放、跨文件原子提交（2PC）和真实 SVIP 证据，也不声称已证明外部副作用的恰好一次执行。

### 2026-12-27　先把跨 beat Goal 约束收进 SDK 内核边界

- **原始问题**　TaskDriver 负责一次任务的持久生命周期，但跨 beat 的目标、验收门和停滞策略还没有一个场景无关的最小承载点。
- **原有认识**　可以让领域适配器自行保存下一步提示和完成标记。
- **新增认识**　Goal 需要复用 TaskDriver 的“一次 beat 一个 runtime、适配器解释结果”语义，同时只保存受限快照，才能在恢复时保留策略而不复制 SQLite 任务表或原始工具输出。
- **设计决策**　新增 `GoalSpec`、`GoalState`、`GoalDecision`、`GoalAdapter` 和 `GoalController`，把验证、进度修订、停滞/失败上限、取消/截止时间和原子 JSON 快照集中在 `harness/src/oi_core/goal.py`，并从 `oi_core` 公开导出。
- **消融证据**　**事实**　B 方案初始版本的离线确定性用例为 7 passed，覆盖 verified 完成、未验证完成拒绝、1000 beat 恢复、停滞/失败上限、取消/截止、上下文截断、损坏快照和适配器异常。
- **消融证据**　**推断**　若去掉 verified 门，未验证完成用例会失去拒绝条件；若去掉状态快照，恢复与损坏文件用例会失去检查对象。
- **消融证据**　**未验证**　本轮没有维护一个让适配器直接循环的独立 A 实现，也没有测量性能或 Token 差异。
- **复核修复事实**　`test_goal.py -q` 本轮为 16 passed。离线回归补上了 `paused`、`waiting_approval`、`needs_reconciliation` 在 `stop=False` 下仍停止当前 run 且保留非终态可恢复语义的边界；仅 `status=completed` 且 `verified=True` 才能进入 completed，`failed + verified=True` 保持 failed；证据引用限制为最多 64 条并校验每条非空且不超过 1024 个字符；`GoalAdapter.on_cancelled` 改为可选能力，`GoalSpec` 的三个目标字段拒绝空字符串。以上是本轮离线回归和静态检查覆盖的事实，未把多进程恢复或真实模型写成已验证。
- **压力验证事实**　同一个确定性适配器分两段运行 2000 个 beat，在第1000个 beat持久化为 `paused`，重新装配控制器后继续到第2000个 beat，最终为 `budget_exhausted`；`progress_revision=2000`、`stagnation_count=0`、状态文件343字节，总耗时约3.208秒。原始结果见 [`_temp/goal-pressure-20261227-2112/result.json`](../../_temp/goal-pressure-20261227-2112/result.json)。该批次证明状态快照和暂停恢复在单进程确定性夹具下可持续推进，不代表真实模型或多进程并发恢复。
- **长压验证事实**　同一夹具再分两段运行 10000 个 beat，在第5000个 beat暂停并恢复，最终 `budget_exhausted`，`progress_revision=10000`、`stagnation_count=0`、状态文件316字节，总耗时约18.951秒。原始结果见 [`_temp/goal-pressure-20261227-2114/result.json`](../../_temp/goal-pressure-20261227-2114/result.json)。状态大小没有随 beat 数增长，但该批次仍未覆盖真实模型请求、工具副作用和多进程并发写入。
- **OI内核压力事实**　当前HEAD用已有 `soak_driver.py` 以SQLite和确定性 `AgentRuntime` 完成2000轮，`completed=true`、`messages=4003`、`tokens_used=200100`，2000次工具调用与2000次工具结果提交均闭合。原始终态见 [`_temp/goal-pressure-oi-soak-20261227-2116/done.json`](../../_temp/goal-pressure-oi-soak-20261227-2116/done.json)。这证明当前内核基线可持续推进，不证明真实模型长任务的完成率、Token效率或跨进程恢复。
- **适用边界**　**事实**　当前实现是 SDK GoalController 的第一步，状态只包含目标文本、阶段、下一步、证据引用、检查点、计数和原因。
- **适用边界**　**推断**　它可作为后续领域装配的通用策略层，但不能替代 TaskDriver 的任务账本、条件写入或领域验收。
- **适用边界**　**未验证**　当前尚未接入 Web API/SSE、真实模型、真实平台回执或多进程并发恢复。

### 2026-12-25　把设计取舍和功能一起维护

定位　[仓库维护规则](../../AGENTS.md) · [书籍目录](../README.md) · 本附录首次入库

- **原始问题**　只看当前提示，看不到曾经添加又撤回的版本，也很难知道当时缺什么证据。
- **原有认识**　保留 Git 历史，需要时从提交说明逐次还原。
- **新增认识**　改动可以从差异重建，实验条件和放弃原因却容易散失。
- **设计决策**　每次迭代同步记录六项，追踪改变判断的反例。同一问题的多次提交可以合记。
- **消融证据**　文档流程变更，暂无维护成本或复查耗时的对照。可核对每条记录是否能定位提交或文件，以及证据是否与结论相称。
- **适用边界**　规则依靠贡献者执行，未安装自动生成器或持续集成检查。纯同步维护不另起条目。

### 2026-12-25　如何确认验证结果属于最终状态？

定位　[编程适配器](../../harness/src/adapters/programming.py) · [回执归属与最终状态回归测试](../../harness/verification/tests/test_local_chat_domains.py)

- **原始问题**　验证结果的调用标识相同但工具名称错误，或者存在重复回执时，旧版可能使用这条结果判定任务通过。末次检查缺少回执，也可能沿用之前的成功。
- **原有认识**　根据调用标识取结果，再比较调用位置、执行状态和退出码。
- **新增认识**　回执需在调用序列和结果序列中唯一对应，并匹配工具名。最后一次检查不能借用早期成功，可能发生的文件改动之后也需要重新取得可归属的检查结果。
- **设计决策**　在编程适配器收集验收证据时处理这些情况，未确认的末次检查记为无法判定，未确认写入纳入检查时序。早期歧义允许由后续有效证据覆盖；未知副作用仍需对账。
- **消融证据**　固定32个合成回执用例，对比原版、三个单因素、三个双因素及完整方案。正确状态数依次为20、22（名称）、25（唯一性）、23（时序）、27（名称与唯一性）、27（名称与时序）、28（唯一性与时序）、32。错误证据引用从13降为0，14个正常对照的完整事件一致。新增回归测试在旧版有6个失败项，候选通过15项测试及11个子测试。
- **适用边界**　用例覆盖编程结果判定层的静态回执，尚无这些异常在真实模型任务中出现频率或性能收益的测量。一次缺少回执的检查现在报告结果无法判定，验收状态保持不变。

### 2026-12-25　提示约束能否迁移到新的普通编程题？

定位　[留出实验汇总](../../_temp/bench/results/oi30_20261225_1550_oraclefresh_summary_v2.json) · [离线判错重放](../../_temp/bench/results/oi30_20261225_1550_oraclefresh_manual_replay.json)

- **原始问题**　F候选只在先前的两道算法题上测过，不能据此断言判错能力或用量收益可以迁移。
- **原有认识**　同一模型下旧题表现良好即可继续沿用。
- **新增认识**　graph_dijkstra和json_merge两道未参与旧实验的普通题上，F、CC和原版OI均完成外部WASI判题，F的实际件、独立正确件和三种单因素错误件都通过12题次的同一套离线重放。
- **设计决策**　保留F为待迁移候选，不直接修改生产提示。继续使用逐题、逐序和整组双线费用及含缓存Token门槛。
- **消融证据**　F两序合计83,850Token、5,638,398纳美元、88.241秒、工具16/17成功；CC为134,692Token、9,812,910纳美元、114.313秒、工具12/16成功。F逐题和整序成本、Token均在CC的1.5倍内，12题次判错Binary Rubric为1。
- **适用边界**　只有两道新题和一次服务波次，不能证明稳定请求时延、通用正确率或生产提示应立即替换。JSON面板也没有覆盖所有返回别名形式。

### 2026-12-25　引用容量与验收状态是两个问题

定位　[编程适配器](../../harness/src/adapters/programming.py) · [引用容量控制](../../_temp/bench/results/oi30_20261225_1550_program_cap_current_plan.json)

- **原始问题**　超过64条证据引用时，运行引用仍在，但验证和未知副作用引用可能被前面的写入引用挤出。状态仍可能是accepted，事件却失去决定性回执的可追溯性。
- **原有认识**　统一保留前64条即可满足DomainOutcome上限。
- **新增认识**　固定11个静态用例复现了62个写入只剩1条验证、63个写入没有验证引用、失败末项和未知副作用也可能丢失的情况。DomainOutcome只规定最多64条唯一引用，没有类别优先级。
- **设计决策**　复用现有写入、验证和未知副作用回执，只在 `programming_outcome_event` 的引用组装处增加局部选择逻辑。去重后不超过64条保持旧顺序，超限时按运行引用、未知副作用、末次确认写入、决定性检查、其他最终检查和普通引用的顺序取舍，再按原序输出。不改变状态判定或事件结构。
- **消融证据**　A为旧版前64条截断，固定11例中7例丢失关键引用。B为候选方案，11/11例通过。62个写入加2个检查保留两个检查，63个写入时检查输出变化改变事件哈希，失败末项、超时末项、未知副作用、65个未知回执和恰好64条均通过；定向回归17个测试和11个子测试全绿，架构检查7条全绿。
- **适用边界**　本条只讨论普通编程领域的DomainOutcome证据引用，不扩展到工具执行器、消息压缩或其他领域。未知副作用引用本身超过64条时，契约无法保留全部类别，候选优先保留容量内的未知回执前缀；真实模型任务中的极端频率尚未测量。旧RunResult被外部直接重算的路径尚未验证。

### 2026-12-26　候选提示和阶段计时是否已经具备合入证据？

定位　[留出实验汇总](../../_temp/bench/results/oi30_20261225_1550_oraclefresh_summary_v2.json) · [阶段表](../../_temp/bench/results/oi30_20261225_1550_visible_oracle.json) · [CC提示源码](../../../../claude-code/src/constants/prompts.ts)

- **原始问题**　F候选只在两类新普通算法题上表现出较低用量和较高工具成功率，模型请求阶段表也可能把首请求、后续请求和服务端等待混为一个总时长。
- **原有认识**　F在一次新波次中优于CC，阶段总耗时可以解释请求等待原因。
- **新增认识**　旧批次F强判3/4，新留出批次严格判错4/4，合计8题次中7题次通过，仍只有两类题族。新留出组F/CC含缓存Token和参考费用按graph_dijkstra为0.577/0.492，按json_merge为0.686/0.693；SDK已有准备、发送、发完到响应头、TTFT和完整请求字段，缺少HTTPX事件时会省略细分，不能由总耗时推断服务端内部阶段。
- **设计决策**　F继续作为待迁移候选，不进入正式提示；下一次真实波次只选择未参与调参的第三题族，先做CC/F同口径判错与阶段计时，再决定交叉消融。没有凭据时不重跑旧题，也不把离线回放当成新的模型证据。
- **消融证据**　离线合并两批已完成数据，不新增付费请求。F候选与生产提示的唯一实验差异仍是run_python函数描述中的三句判错约束；生产源码、状态契约和阶段计时实现均未修改。
- **适用边界**　结论不能外推到第三题族、长上下文或网关波动场景。当前环境缺少SVIP_BASE_URL、SVIP_API_KEY和SVIP_MODEL_NAME，新的真实任务与费用比尚未验证。

### 2026-12-26　验证脚本的判错能力来自哪里？

定位　[OI Python工具](../../harness/src/adapters/harnessbench/tools.py) · [编程验收](../../harness/src/adapters/programming.py) · [OI回归测试](../../harness/verification/tests/test_local_chat_domains.py) · [CC命令语义](../../../../claude-code/src/tools/BashTool/commandSemantics.ts)

- **原始问题**　需要区分工具层能否识别验证脚本的错误，和模型是否写出了真正会失败的验证脚本。
- **原有认识**　工具可以通过输出中的“FAIL”等文字补足退出码的语义。
- **新增认识**　CC的Bash语义和OI的run_python都把退出码作为执行成功信号，不解析任意输出文本。固定离线矩阵中，输出“FAIL”但退出码为0的脚本在OI验收中仍为accepted；退出码为1或显式AssertionError才进入failed或rejected。OI还会把状态为failed但退出码为0的回执拒绝验收，避免回执状态被零退出码覆盖。
- **设计决策**　不增加输出字符串启发式。继续把“对期望值或性质使用断言，任何不匹配都必须让脚本失败”作为F候选的上游提示约束，生产提示仍等待第三题族真实波次后再决定是否迁移；工具层只负责可靠传递非零退出、failed状态和证据哈希。
- **消融证据**　四个固定用例覆盖“FAIL/0”“ok/0”“ok/1”“AssertionError/1”，前两者均完成，后两者分别被工具标为failed并在编程验收中rejected。F的三句约束使run_python函数描述增加175字节，按cl100k_base计33Token；这是随工具Schema传入的最小上游增量。阶段计时回归另有8个测试通过、6个环境相关用例跳过；本轮没有新增付费模型请求。
- **适用边界**　矩阵是执行器与验收层的离线判定，不代表模型一定会生成断言。真实任务仍需用同一模型比较CC、生产OI和F候选，并记录误判、Token、请求阶段和费用。

### 2026-12-26　还有纠偏次数时，为什么不能说这是最后一次？

定位　[编程任务的方向确认](../../harness/src/adapters/harnessbench/intent.py) · [重复失败后的决策](../../harness/src/oi_core/engine/loop.py) · [提示回归](../../harness/verification/tests/test_harnessbench_intent.py) · [运行时回归](../../harness/verification/tests/test_engine_arbitration.py)

- **原始问题**　入口允许两次方向确认时，第一次提示一边显示 `1/2`，一边说不会再问、再次使用相同参数就结束。连续失败时，运行时确实可能发出第二次提示。
- **原有认识**　默认只允许一次，提示沿用了最后一次的说法。
- **新增认识**　运行时已有本次序号和允许次数。有余额时，下一次失败是否能继续还取决于全局终止条件及领域判断。
- **设计决策**　编程适配器只在最后一次保留原来的两句结束说明。此前仍要求模型自行判断并换方法继续。保持内核、权限、记账、注入方式和默认值不变。
- **消融证据**　用同一失败调用连续触发，预算从0到4，前后均分别提问0至4次。六条提前断言次数用尽的提示全部消失。非末次回归用例在旧实现失败，改后两组定向测试共29项通过。两种触发方式的360个输入中，280个仍不提问，32条末次提示逐字相同，48条非末次提示仅去掉两处断言。
- **适用边界**　影响显式启用且允许多次方向确认的调用。单次预算的问法逐字不变。两条同题历史仅用于核对模型的下一步选择，无法说明完整任务的交付率或速度变化。

### 2026-12-26　Python 验证工具能接受哪些命令？

定位　[Python 工具说明和入口](../../harness/src/adapters/harnessbench/tools.py) · [工具说明回归](../../harness/verification/tests/test_harnessbench_tools.py) · [命令边界回归](../../harness/verification/tests/test_harnessbench_python_feedback.py)

- **原始问题**　工具说明推荐用 `set -e` 或 `&&` 保护验证状态。两种带 `set -e` 前缀的请求都在进入解释器前被拒绝。
- **原有认识**　在命令行里控制失败传播的惯例可以直接用于编程任务。
- **新增认识**　这里接收 Python 源码和受限的解释器命令。文件脚本之间支持部分连接形式，内联代码后的连接符会被拒绝。
- **设计决策**　从说明的共同来源去掉这两项建议，保留断言、非零退出和禁止用后续命令覆盖验证状态的要求。执行器和权限不变。
- **消融证据**　新增断言同时检查会话引导和工具描述。旧版仅该用例失败，修订后两组测试共233项通过。119条历史调用在两版预检中得到相同结论。
- **适用边界**　只涉及受限 Python 工具。历史样本没有使用该前缀，无法据此推断工具成功率或速度提升。

### 2026-12-26　文件已在外部变化，复制上次的摘要能重试吗？

定位　[编程文件工具](../../harness/src/adapters/harnessbench/tools.py) · [同大小改动回归](../../harness/verification/tests/test_harnessbench_tools.py)

- **原始问题**　读过文件后，其他写入者改了内容。工具拒绝覆盖，却提示可以复制上次返回的摘要。照做仍会遇到相同冲突。
- **原有认识**　传错摘要和磁盘内容变化都能用同一段提示解释。
- **新增认识**　如果传入的摘要与工具记录一致，磁盘却已变化，先要重新读取。即使知道新摘要，直接传入也不能更新工具保留的读取记录。
- **设计决策**　复用写入前已有的比较。只在确认磁盘版本不符时提示先用 `read_file` 重读。保留原有错误分类、参数冲突提示和写入保护。
- **消融证据**　8项定向检查中旧版5项未给出重读指引，修订后全部通过。相同模型在两类模拟冲突中各版均有4次重读提议，其中3次仅提议重读。
- **适用边界**　仅改善已确认冲突时的恢复指引。两版都能拒绝过期写入，单步实验没有显示工具往返减少。

### 2026-12-27　提供商配置版本化能否先独立落地？

定位　[Web提供商配置](../../harness/tools/web_chat/providers.py) · [提供商回归测试](../../harness/verification/tests/test_web_chat_providers.py) · 提交 `fe33426`

- **原始问题**　Web控制台的 `providers.json` 没有版本标记，旧格式、未知格式和敏感字段混入时，重启后的配置边界不清晰。
- **原有认识**　只保存当前提供商布局，缺失字段按默认值读取即可。
- **新增认识**　配置迁移必须区分可识别的旧版本和未知版本；未知版本不能挑选任意旧自定义提供商。持久化应只保留公开白名单，API Key仍只在进程内。
- **设计决策**　增加整数 `schema_version=1`，兼容无版本的旧布局，未知版本安全回退为默认提供商，并复用原子JSON写入。新增回归检查版本归一化、未知版本丢弃和敏感字段不落盘。
- **消融证据**　定向Web会话与提供商测试在提交前 `35 passed`，`git diff --check` 和目标模块编译通过。会话级模型隔离包装在同一轮审查中撤回，未把未验证行为混入提交。
- **适用边界**　该变更只证明提供商布局的迁移和隐私边界，不证明多会话模型隔离、重启后按会话恢复或模型缓存命中率；这些仍需独立设计与测试。

### 2026-12-27　有界 Web SSE 发生断档时如何恢复？

定位　[Web事件流服务](../../harness/tools/web_chat/server.py) · [前端事件处理](../../harness/tools/web_chat/page.py) · [定向回归](../../harness/verification/tests/test_web_chat.py) · 提交 [1944746](https://github.com/LovenSar/Oi-Harness-SDK/commit/1944746ac57ee1a4e3706e0e13e25d923a3be4fa)

- **原始问题**　**事实**　有界事件环会淘汰旧事件，过期 cursor 仍可能建立 SSE 连接却没有明确缺口信号。**推断**　前端若继续接收或静默跳过，当前画面可能与事件历史不一致。
- **原有认识**　**事实**　已有 cursor、generation 重连和历史接口。**推断**　重连到当前流即可覆盖断档，未把窗口淘汰视为需要恢复的协议状态。
- **新增认识**　**事实**　服务端在 cursor 落后于保留窗口时发出 `event_gap`，带 `requested_cursor`、`oldest_sequence`、`current_sequence` 和 `recovery=history_reload`；前端只启动一次完整历史重载，成功后用新 cursor 重连；generation 不同的 cursor 关闭缺口检测。**推断**　前端不能再静默丢事件，跨 generation 不会把正常重启误报成缺口；恢复失败会显示错误并保留当前画面。
- **设计决策**　把缺口定义为 SSE 事件契约，而不是让客户端猜测序号；用恢复进行中标记抑制重复恢复，历史成功后才切换流，失败只更新日志和状态，不清空已有画面。
- **消融证据**　`test_web_chat.py` 定向记录为 `75 passed, 2 skipped`；新增用例覆盖一次性历史恢复、恢复失败可见、真实窗口缺口事件以及缺口后的保留事件重放。
- **适用边界**　**事实**　覆盖 bounded EventHub、HTTP SSE 和页面恢复脚本。**未验证假设**　尚未证明真实网络断线、乱序或重复事件、跨多次 generation 的长时间恢复都能保持一致，也未测真实模型任务的画面恢复率或耗时。

### 2026-12-27　四类运行时 Hook 能否在真实触发点留下事件？

定位　[Hook扩展](../../harness/src/oi_core/extensions/hooks.py) · [运行时触发点](../../harness/src/oi_core/engine/adapters.py) · [循环与工具触发](../../harness/src/oi_core/engine/loop.py) · [定向回归](../../harness/verification/tests/test_hooks_b10_b12.py) · [插槽回归](../../harness/verification/tests/test_hook_slots.py) · 提交 [74c8e35](https://github.com/LovenSar/Oi-Harness-SDK/commit/74c8e3530962418293e37119bd771d92f42ba856)

- **原始问题**　**事实**　工具批次结束、权限拒绝、停止失败和中断这四类运行时结果没有全部在真实触发点形成对应 Hook 事件。**推断**　只检查插槽名称或兼容导出，可能把“能注册”误判成“运行时可观测”。
- **原有认识**　**事实**　已有通用 Hook 接口和部分事件。**推断**　补齐事件名称或用一个通用停止事件代替细分结果，就足以覆盖审计需要。
- **新增认识**　**事实**　真实运行时现在分别派发 `post_tool_batch`、`permission_denied`、`stop_failure`、`interrupt`，并传递结构化上下文；测试同时检查插槽和触发路径。**推断**　Hook 的语义由实际副作用发生的位置决定，不能只由注册表或测试替身推断。
- **设计决策**　保留兼容导出，集中定义结构化上下文，在工具批次、权限判定、停止失败和中断的最近触发点派发各自事件；不把子代理或团队运行时的装配伪装成已完成。
- **消融证据**　`test_hooks_b10_b12.py` 与 `test_hook_slots.py` 定向回归为 `23 passed`、`37 subtests passed`，覆盖四个事件的插槽、上下文和真实触发断言。
- **适用边界**　**事实**　当前证据覆盖主运行时的离线触发路径。**未完成**　subagent/team 运行时装配仍未完成，因此不能据此声称子代理、团队或跨进程运行已继承四类事件；真实模型任务中的触发频率也未测量。

### 2026-12-27　MCP 协议层能否统一处理协商和服务端消息？

定位　[MCP生命周期与方法](../../harness/src/oi_core/extensions/mcp_lifecycle.py) · [HTTP/SSE/WS传输](../../harness/src/oi_core/extensions/mcp_http.py) · [协议回归](../../harness/verification/tests/test_mcp_protocol.py) · 提交 [b9706e7](https://github.com/LovenSar/Oi-Harness-SDK/commit/b9706e7c6581311ca7cf852224139549fc3066e1)

- **原始问题**　**事实**　原有 MCP 客户端主要覆盖初始化、工具列表和调用，协议版本协商、服务端通知及服务端请求在不同传输上的处理不完整。**推断**　只要请求响应能返回，忽略服务端消息也不会影响协议边界。
- **原有认识**　**事实**　HTTP、SSE、WebSocket 和 stdio 各自维护最小请求路径。**推断**　把新增方法分别补到各传输实现即可，不需要共享生命周期和分派语义。
- **新增认识**　**事实**　能力注入和版本协商已统一，HTTP、SSE、WS 可分派 notification/request；方法面覆盖 `resources`、`prompts`、`completion`、`ping` 和 `cancel`。**推断**　服务端消息必须进入统一分派层，传输层只负责解码、发送和连接生命周期。
- **设计决策**　复用协议生命周期混入层注入 client capabilities、client info 和 protocol version，协商后发送 `MCP-Protocol-Version`；各传输复用通知与请求处理器，并保留原有工具调用入口。
- **消融证据**　提交验收记录为 66 项定向测试通过，覆盖版本头、HTTP/SSE/WS 消息分派、resources、prompts、completion、ping 和 cancel 的协议路径。
- **适用边界**　**事实**　stdio 服务端消息、OAuth、tasks、elicitation 以及完整 resources 订阅流未覆盖。**未验证假设**　不能把当前协议层测试外推为完整 MCP 生态兼容，也未证明长连接重连、认证刷新或订阅生命周期在真实服务端上无缺口。

### 2026-12-27　`post_tool_batch` 是否只代表成功？

定位　[Hook上下文](../../harness/src/oi_core/extensions/hooks.py) · [工具批次循环](../../harness/src/oi_core/engine/loop.py) · [定向回归](../../harness/verification/tests/test_hooks_b10_b12.py)

- **原始问题**　**事实**　`post_tool_batch` 原来只在工具结果格式化和 journal 提交成功后触发；journal 启动/完成失败、工具执行 `break`、格式化失败和 commit 失败会直接返回。**推断**　已有事件名称不足以证明每个批次终态都可审计。
- **原有认识**　**事实**　六参数 `ToolBatchHookContext` 能描述成功批次的数量。**推断**　继续沿用数量字段即可覆盖失败批次。
- **新增认识**　**事实**　批次终态必须携带 `outcome`、`status` 和 `error`；同一 `post_tool_batch` 事件现在表示批次到达成功或失败终态，而不是只表示成功。**推断**　失败 Hook 只能观察原始收口信息，不能参与改变主循环返回值。
- **设计决策**　在上下文末尾增加带默认值的三个字段，保留旧六参数构造；loop 通过集中辅助方法在 journal 启动/完成失败、执行 `break`、格式化失败、commit 失败和成功收口处各派发一次事件，成功路径仍保持原触发位置。
- **消融证据**　`test_hooks_b10_b12.py` 定向回归为 `12 passed, 34 subtests passed`，相邻 Hook/journal 回归为 `18 passed, 6 subtests passed`；全量 `harness/verification/tests` 为 `5279 passed, 21 skipped, 1385 subtests passed`。`arch_guard.py` 的 7 条规则、目标文件 `py_compile` 和 `git diff --check` 均通过；测试覆盖成功、格式化失败、journal 启动/完成/commit 失败和工具执行 `break`，并断言 `outcome/status/error`。
- **适用边界**　**事实**　当前证据是离线替身运行，不涉及真实网络或模型；`post_tool_batch` 观察的是工具批次执行/格式化/提交管线的终态，不替代运行级 `session_end` 或 `task_completed` 事件。

### 2026-12-27　Web文件编辑后端契约

定位　[Web文件工具](../../harness/tools/web_chat/tools.py) · [Web文件路由](../../harness/tools/web_chat/server.py) · [离线契约测试](../../harness/verification/tests/test_web_chat_files.py)

- **原始问题**　Web会话已有受工作区约束的文件工具，却没有供编辑器读取树、读取正文和条件写回的独立HTTP契约。
- **原有认识**　复用现有工具路径和哈希检查即可由前端自行拼接文件视图，额外的会话绑定和journal边界可以留给调用方处理。
- **新增认识**　文件视图必须与当前会话同时确定；相对路径、有限树、UTF-8截断、`expected_sha256`冲突、journal保护和写入关闭都需要由后端给出可判定回执。
- **设计决策**　`WebToolExecutor`新增结构化树、读取和条件写入公共方法，继续通过同一个`_resolve`、UTF-8读取限制和哈希比较；`server.py`新增`GET /api/files`、`GET /api/file`和`POST /api/file`，统一映射400/403/404/409并在成功写入后发布不含正文和绝对路径的`file_saved`事件。
- **消融证据**　离线契约覆盖正常树、500项上限、有限深度、读取截断、新建、正确哈希覆盖、错误哈希409、越界路径、符号链接越界（环境不支持时跳过）、journal保护、写入关闭、session mismatch和`file_saved`；新增测试首轮为`6 passed`。
- **适用边界**　**已实现**　后端公共方法、三个HTTP端点、会话绑定、哈希冲突保护和离线测试。**未实现**　前端编辑器、diff/合并界面和真实浏览器压力测试；本条也未证明真实网络抖动、并发外部写入或模型运行期间的浏览器交互性能。

### 2026-12-27　Web文件视图如何避免旧会话响应污染编辑器？

定位　[Web页面](../../harness/tools/web_chat/page.py) · [视图切换](../../harness/tools/web_chat/page_worker.py) · [页面样式](../../harness/tools/web_chat/page_theme.py) · [前端回归](../../harness/verification/tests/test_web_chat.py)

- **原始问题**　后端文件契约已经具备，但页面没有文件树、正文编辑和条件保存入口；文件请求若跨会话或乱序返回，可能把旧内容写入当前编辑器。
- **原有认识**　可以在文件视图另起一套切换与请求逻辑，保存冲突也可直接重新读取覆盖当前文本。
- **新增认识**　现有 `setView`、`resetView` 和 `cancelPendingViewRequests` 已经是视图生命周期边界；文件请求应复用这些边界，并同时检查请求序号、当前会话和响应 `session_id`。409 `file_conflict` 必须保留本地文本，等待用户显式重新加载。
- **设计决策**　在 `page.py` 增加 `files` 视图和最小文件状态机，在 `page_worker.py` 扩展既有 `setView`，在 `page_theme.py` 增加树与编辑器样式；GET/POST 均携带当前 `activeHistorySession`，使用 `AbortController` 取消旧请求，SSE `file_saved` 只按 session/path 更新 sha 或提示，不读取正文。
- **消融证据**　Node 页面行为回归覆盖文件端点标记、`session_id`、请求取消与旧响应丢弃、冲突不覆盖本地文本和保存后 sha 更新；删除请求序号或取消步骤会使对应断言失败。后端接口未改动，复用上一提交的契约。
- **适用边界**　当前证据是页面脚本 Node harness 和静态/定向检查；未覆盖真实浏览器布局、真实网络断线、目录多级交互和并发外部写入下的用户体验。

### 2026-12-27　Web会话模型绑定能否跨重启保持且不泄露凭据？

定位　[Web会话索引](../../harness/tools/web_chat/sessions.py) · [Web会话模型切换](../../harness/tools/web_chat/server.py) · [会话回归](../../harness/verification/tests/test_web_chat_sessions.py)

- **原始问题**　**事实**　`index.json` 只记录会话身份和工作区，模型切换只修改共享 `ProviderStore` 的当前 provider；同一进程已有模型隔离测试，但重启后没有按会话恢复的依据。**推断**　直接持久化完整 provider 会把 API Key 等敏感字段带入会话索引。
- **原有认识**　**事实**　provider 布局已经只保存公开字段，adapter 在构造时从共享 provider 读取默认模型。**推断**　只要重建 `SessionManager`，所有会话继续使用当前 provider 模型即可。
- **新增认识**　**事实**　每个会话只需要一个非敏感模型 ID 就能重放选择结果；已有会话缺失该字段时可以回退当前 provider 默认模型。**推断**　会话模型记录必须在 `select_model` 成功后由会话自身回调更新，不能把共享 provider 的模型变化当成所有已打开会话的状态。
- **设计决策**　给每条会话记录增加 `model`，新记录取显式 `SessionManager.model` 或当前 provider 默认模型；实例化时用记录模型覆盖当前 adapter 并刷新 capabilities/limits；切换成功后通过异常隔离的回调原子保存对应记录。snapshot 同步返回模型 ID，未保存 key、token 或其他 provider 私密字段。
- **消融证据**　新增回归覆盖 `qa-a`/`qa-b` 两会话切换、`close_all` 后分别恢复、旧 index 缺少 `model`、索引不含 `key`/`api_key`/`token`；实现复用既有 `_atomic_write_json`，未引入新的持久化格式或 provider 绑定层。
- **适用边界**　本轮定向会话/Provider/Web 回归为 `111 passed, 2 skipped`，目标文件 `py_compile`、`arch_guard.py`（7 条规则）和 `git diff --check` 均通过；未验证真实远程模型调用、跨进程并发写索引、provider 格式切换时的历史模型可用性，以及前端对 snapshot 新字段的展示。

### 2026-12-27　模型请求真正开始能否与响应前等待区分？

定位　[Web会话服务](../../harness/tools/web_chat/server.py) · [Web页面](../../harness/tools/web_chat/page.py) · [定向回归](../../harness/verification/tests/test_web_chat.py)

- **原始问题**　**事实**　`ChatSession._on_response()` 只在模型响应返回后发布 `model_request`，时间线不能直接定位模型请求真正开始的时刻。**推断**　前端把模型阶段显示成一个连续状态时，无法区分请求前等待与响应处理。
- **原有认识**　**事实**　已有 `before_model` 钩子会在内核发起模型调用前执行，`model_request` 仍由响应回调发布。**推断**　只保留响应后的事件也足以满足旧消费者，但不能提供等待阶段证据。
- **新增认识**　**事实**　在 Web 适配层包装 `before_model` 后，可以先复用 `_splice_steers`，再发布只含 `run_id`、`attempt`、`count` 的 `model_request_started`；前端用 started/response 的 Unix 秒 `ts` 差值计算 `wait_ms`。**推断**　等待时长应由同一事件流的时间戳计算，后端不应猜测网络或供应商耗时。
- **设计决策**　每次 `start_run` 将 attempt 归零，包装回调递增并隔离事件发布异常；保留原 `model_request` 及消息详情，未修改 `oi_core` 或工具顺序。页面收到 started 显示 `waiting for model`，收到 response 记录 `wait_ms`，在 `run_finished`、`stop_requested` 和视图重置时清理等待状态。
- **消融证据**　离线 `ChatSession` 回归断言 `run_started → model_request_started → model_response → run_finished`、started 字段和多次回调的 attempt/steer 行为；Node 页面 harness 断言等待状态、`wait_ms=1250` 及 `run_finished` 后不沿用旧等待值。未做移除包装回调的性能对照，因该变更的目标是事件语义而非性能收益。
- **适用边界**　**事实**　当前证据覆盖离线替身、EventHub 时间戳和页面 Node harness。**未验证范围**　真实远程模型的网络排队、浏览器断线重放、事件乱序或跨进程时钟偏差；`wait_ms` 仅表示两个 Web 事件时间戳之间的墙钟差。

### 2026-12-27　`providers.json` 配置契约的文档对齐

定位　[Web控制台说明](../../harness/tools/web_chat/README.md) · [ProviderStore实现](../../harness/tools/web_chat/providers.py) · 本次文档差异与 `git diff --check`

- **原始问题**　源码已经固定 `schema_version=1`、可识别的版本范围、provider 持久化白名单和内存中的 API Key，但 README 只说明“不落盘”，没有公开顶层字段、运行时字段边界、旧布局兼容、未知版本回退、检查方式和 Key 重新注入方式。
- **原有认识**　说明 `providers.json` 保存 id、名称、地址、当前模型和 `api_format`，并提示重启后重新输入 Key，即可覆盖配置契约。
- **新增认识**　稳定契约还必须明确 `schema_version`、`active`、`providers` 三类顶层字段及 `active` 的 provider id 语义；provider 只保存 `id/name/base_url/model/api_format`；`api_key`、`has_key`、`api_key_hint`、`models`、`catalog`、`last_test` 等运行时信息不写入；无版本按 0 兼容并保存为 1；未知版本或损坏 JSON 回退默认 provider，无效条目被跳过，若无有效 provider 或 `active` 无效则回退默认 provider，不猜测迁移。
- **设计决策**　在 README 的“供应商与模型”段增加配置契约小节、占位 JSON 示例、重启后的面板检查和环境变量重新注入说明；不新增 CLI，不把未来版本自动迁移写成现状。本条是文档与现有实现对齐，不是新增运行能力。
- **消融证据**　逐项对照 `providers.py` 的 `PROVIDER_SCHEMA_VERSION`、`_load` 和 `save` 局部实现补写；删除本小节会使上述公开契约再次缺项。没有源码行为变化，因此不运行运行时 A/B 或迁移实验；本次只做目标文档的字符串自查和 `git diff --check`。
- **适用边界**　只覆盖当前实现支持的版本 0/1 读取和版本 1 保存，不承诺未来版本自动迁移；不改变损坏配置的回退逻辑、API Key 内存边界、Web 面板或环境变量的既有运行方式，也不证明真实供应商连接成功。

### 2026-12-27　Web会话工作区是否能安全暴露 Git 元数据？

定位　[Web会话服务](../../harness/tools/web_chat/server.py) · [Git元数据读取](../../harness/tools/web_chat/worktree.py) · [只读契约回归](../../harness/verification/tests/test_web_chat_worktree.py)

- **原始问题**　**事实**　Web 会话各自使用独立目录，但 API 没有说明当前目录是否位于 Git、分支、HEAD 或 dirty 状态。**推断**　如果直接称其为 Git worktree，容易把普通目录和真实 worktree 的创建、分支管理能力混为一谈。
- **原有认识**　**事实**　会话目录可作为文件工具的 workspace。**推断**　前端可以从 workspace 路径自行推断 Git 状态，或由接口返回完整仓库路径来辅助判断。
- **新增认识**　**事实**　`rev-parse`、`status --porcelain --untracked-files=no` 足以在不写入仓库的情况下给出最小元数据；普通目录、Git 命令失败和超时需要分别可判定。**推断**　状态契约必须隐藏绝对路径，并把检查失败降级为不可用，不能阻断聊天。
- **设计决策**　新增 `GET /api/worktree?session_id=...` 和独立 `worktree.py`，只调用允许的 Git 只读命令，固定返回 `available`、`mode`、`branch`、`head`、`dirty`，`unavailable` 时才附短 `reason`；复用现有活动会话锁与 409 `session_mismatch`，暂不创建真实 Git worktree、分支或管理工作树。
- **消融证据**　离线回归覆盖普通临时目录、真实本地仓库提交、已跟踪文件修改、Git 缺失/超时替身和会话不匹配；删除 `--untracked-files=no` 会使未跟踪文件语义失去证据，删除会话绑定会使 409 断言失败。
- **适用边界**　当前证据只覆盖本地离线 Git 与 HTTP fixture，不覆盖真实远程仓库、真实 worktree 生命周期、分支管理、并发外部改写或前端展示；普通目录不会被误称为 Git worktree。

### 2026-12-27　模型切换事件能否即时反映到 Web 页面？

定位　[Web页面](../../harness/tools/web_chat/page.py) · [Web前端回归](../../harness/verification/tests/test_web_chat.py) · [Provider事件](../../harness/tools/web_chat/server.py)

- **原始问题**　后端已经发布 `provider_changed`，页面却不消费该事件；模型选择请求也忽略 HTTP 或 JSON 失败，用户只能等刷新或看不到错误。
- **原有认识**　模型切换后调用 `refresh()` 足以同步页面，失败可由下一次状态刷新暴露。
- **新增认识**　页面可以在同一 SSE 事件流中即时更新 `currentModel` 和选择器，并把 provider、地址和模型写入事件面板；模型选择需要同时检查 `Response.ok` 和 JSON 的 `ok`，网络异常也要可见。
- **设计决策**　复用现有 `onEvent`、`syncModelPicker`、`addEvent`、`addLog` 和 `pvStatus`，不新增后端事件、会话字段或组件；成功路径保持原有刷新顺序。
- **消融证据**　Node 离线回归覆盖 `provider_changed` 的模型选择器和事件面板更新，以及 HTTP 200/JSON `ok:false` 时快捷选择和设置页选择的可见错误。删除事件分支会使模型和事件断言失败，删除响应检查会使错误可见性断言失败。
- **适用边界**　只证明页面脚本在离线 Node harness 中的确定性行为，未覆盖真实浏览器布局、网络断线重连、事件乱序或真实供应商请求。

### 2026-12-27　`run_finished` 的错误类型和消息数能否在页面留证？

定位　[Web页面](../../harness/tools/web_chat/page.py) · [Web前端回归](../../harness/verification/tests/test_web_chat.py) · [运行结束事件](../../harness/tools/web_chat/server.py)

- **原始问题**　后端已经发布 `error_kind` 和 `messages`，页面的结束事件详情却只保留通用错误文本和 Token 字段，失败分类与最终消息数无法从前端事件面板复核。
- **设计决策**　复用现有 `run_finished` 事件和 `addEvent`，只把后端已有的两个字段加入页面 payload，不新增事件、不暴露异常分支的 `traceback`。
- **消融证据**　Node 离线回归在同一条 `run_finished` 事件中注入 `budget_exceeded` 和 `7`，删除任一字段映射都会使详情断言失败，同时保留模型等待清理断言。
- **适用边界**　只验证前端事件面板的字段消费，不证明真实浏览器渲染、远程模型错误分类或后端字段始终存在。

### 2026-12-27　非当前会话的状态能否保持真实？

定位　[会话管理](../../harness/tools/web_chat/sessions.py) · [会话回归](../../harness/verification/tests/test_web_chat_sessions.py)

- **原始问题**　侧栏对未实例化会话只读取消息数，却把 SQLite 中的 `interrupted` 等状态统一显示为 `idle`，用户可能错过恢复或对账提示。
- **设计决策**　复用已有只读 journal 查询，顺带读取 `sessions.status`，读取失败或没有 journal 时回退 `idle`；未实例化会话仍保持 `busy=False`，不改变恢复动作。
- **消融证据**　回归先关闭内存会话，再把 journal 状态写成 `interrupted`，快照能保留该状态且不报告运行中；删除状态读取会使断言回到 `idle`。
- **适用边界**　只覆盖本地 SQLite journal 和侧栏快照，不覆盖真实进程崩溃时的并发写入、前端样式或恢复操作本身。

### 2026-12-27　非流式运行的实时指标能否到达主性能条？

定位　[Web页面](../../harness/tools/web_chat/page.py) · [前端回归](../../harness/verification/tests/test_web_chat.py) · [状态快照](../../harness/tools/web_chat/server.py)

- **原始问题**　后端状态快照已经提供 `live.tok_per_s` 和 `live.est_tokens`，页面却只在 SSE `token` 事件中更新主性能条，阻塞请求或事件缺口时会显示 0 或旧值。
- **设计决策**　复用 `refresh()` 和现有 `#tps`、`#tasktok`，只在 `busy=true` 时消费 `data.live`；运行结束后的刷新不覆盖已经完成的显示，历史轨迹仍由独立统计读取。
- **消融证据**　Node 回归先用 busy 快照注入 12.3 tok/s 和 17.6 个估算 Token，再用 completed 快照刷新，前者显示为 12.3/18，后者不覆盖；删除 busy 分支会使第一组断言失败。
- **适用边界**　只验证页面状态快照到主性能条的投影，不覆盖真实浏览器布局、SSE 乱序或后端运行结束后 `run_seconds` 的清零语义。

### 2026-12-27　状态面板是否保留恢复和持久化诊断？

定位　[Web页面](../../harness/tools/web_chat/page.py) · [状态快照](../../harness/tools/web_chat/server.py) · [前端回归](../../harness/verification/tests/test_web_chat.py)

- **原始问题**　后端状态快照已经返回默认模型、持久化状态、队列状态和恢复状态，页面状态 JSON 却没有保留它们，用户只能看到经过处理的状态标签。
- **设计决策**　复用现有状态面板 JSON，加入 `default_model`、`store_status`、`queue_state` 和 `recovery` 四个已有字段，不新增接口、组件或恢复逻辑。
- **消融证据**　Node 回归用 `interrupted` 快照注入四类诊断值并逐项检查页面文本；删除任一字段映射会使对应关键字断言失败。
- **适用边界**　只证明字段进入状态面板，不覆盖真实浏览器样式、字段缺失时的展示文案或恢复动作本身。

### 2026-12-27　供应商切换事件能否同步模型列表来源？

定位　[Web页面](../../harness/tools/web_chat/page.py) · [前端回归](../../harness/verification/tests/test_web_chat.py) · [Provider事件](../../harness/tools/web_chat/server.py)

- **原始问题**　页面收到 `provider_changed` 时只更新当前模型，仍可能用旧的 provider id 查找模型列表，跨供应商切换后选择器会短暂显示错误来源。
- **设计决策**　复用事件中的 provider id，在现有 `syncModelPicker` 前仅对已知 provider 更新 `providerData.active`；不新增请求，不改变 provider 列表加载和后端绑定。
- **消融证据**　Node 回归用 p1→p2 的两个模型列表触发事件，断言 active provider、当前模型、选择器和事件面板同时切换；删除 active 更新会使跨供应商断言失败。
- **适用边界**　只覆盖已有 provider 列表和离线事件顺序；事件到达前 provider 列表尚未加载时不会强行改写 active，不覆盖网络重连或真实浏览器布局。

### 2026-12-27　运行结束后实时计时是否归零？

定位　[Web会话服务](../../harness/tools/web_chat/server.py) · [单轮回归](../../harness/verification/tests/test_web_chat.py)

- **原始问题**　运行开始时记录的 `_run_started` 没有在统一收尾处清零，结束后的 `snapshot.live.run_seconds` 会继续增长，页面状态 JSON 因此保留过期的运行时长。
- **设计决策**　在已有 `finally` 收尾锁内和 `busy=False` 一起清零，不改变 `last_run.seconds` 或轨迹中的历史耗时。
- **消融证据**　单轮 FakeModel 回归在 `run_finished` 后读取快照并断言 `live.run_seconds == 0.0`；删除清零会使断言回到持续增长的非零值。
- **适用边界**　只覆盖单进程正常收尾，不覆盖进程被强制终止、系统时钟异常或新队列任务紧接启动的跨运行观测。

### 2026-12-27　重启后活动会话是否保留可恢复状态？

定位　[Web会话服务](../../harness/tools/web_chat/server.py) · [会话回归](../../harness/verification/tests/test_web_chat.py)

- **原始问题**　`ChatSession` 读取 journal 后又无条件把内存状态设为 `idle`，重启后的 `interrupted`、`running`、待审批和待对账会话在顶部状态中被伪装成空闲。
- **设计决策**　在 `_ensure_session()` 前设置默认 `idle`，已有 journal 则恢复其持久化状态；保持 `busy=False`，让 `running` 继续走 `stale_running` 恢复分支，不直接启动新任务。
- **消融证据**　四种状态分别写入 journal 后重建会话，回归同时断言快照状态、`busy` 和恢复种类；删除 durable status 赋值会使四组状态都回到 `idle`。
- **适用边界**　只覆盖单进程重建和 SQLite 状态，未覆盖强制终止时的写入竞态、未知状态值或实际恢复动作执行。

### 2026-12-27　强杀进程与跨进程 Journal 写入是否需要新增保护？

定位　[进程强杀证据](_temp/20261227-process-kill-probe/result-v2.json) · [Journal 并发证据](_temp/20261227-journal-concurrency)

- **原始问题**　需要确认 Windows 强制终止父进程时是否残留子进程，以及多个进程同时追加 UI 事件和消息时是否出现丢失、重复或序号断裂。
- **原有认识**　已有 Job Object 和 SQLite 事务路径可能足够，但缺少真实强杀和跨进程压力证据，不能把实现推断当作结论。
- **新增认识**　真实 Windows 测试中，3次 `taskkill /PID /T /F` 后等待2秒均未发现残留 `sleep.exe`；4进程×200次追加得到800条连续序号，8进程×500次压力追加得到2000条连续序号，4进程×200次消息追加得到801条消息且包含初始系统消息，所有进程均成功退出。
- **设计决策**　暂不新增生产保护代码，复用现有 Job Object 的 `KILL_ON_JOB_CLOSE` 和 Journal 事务写入路径。当前证据已经证明本机单文件 SQLite 场景的基本边界，新增锁或重试会扩大复杂度而没有测得收益。
- **消融证据**　强杀批次记录 `_temp/20261227-process-kill-probe/result-v2.json`；UI事件并发批次记录 `_temp/20261227-journal-concurrency/run-20261227-144614534/result.json`；压力批次记录 `_temp/20261227-journal-concurrency/run-20261227-144633702-stress/result.json`；消息批次记录 `_temp/20261227-journal-concurrency/run-20261227-144810333-messages/result.json`。删除现有 Job Object 或事务边界没有作为生产改动实施，因此没有把假设写成对照结论。
- **适用边界**　只覆盖本机 Windows、本地文件和现有 `append_ui_event`、`append_messages` 路径，不覆盖 NFS 或多主机共享、进程在事务中途崩溃、断电、磁盘损坏及超大规模长时间压力。

### 2026-12-27　统计弹层在真实浏览器窄屏下是否会横向溢出？

定位　[统计弹层脚本](../../harness/tools/web_chat/page_worker.py) · [主题样式](../../harness/tools/web_chat/page_theme.py) · [初始Chromium证据](_temp/browser-layout-probe/layout-matrix.json) · [阈值修正后的Chromium证据](_temp/browser-layout-probe-fixed-20261227-0712/layout-matrix-threshold-fixed.json)

- **原始问题**　真实 Chromium 1440px 桌面宽度正常，但 768、680、440、390、320px 下隐藏的 `#stats-popover` 绝对定位会把文档撑宽，390px 截图右侧出现明显空白；第一次只覆盖 `<=680px` 后，768px 仍然失败。
- **原有认识**　把打开状态改成 fixed 并在窗口变化时重定位即可解决窄屏问题，`680px` 断点看起来足够覆盖移动布局。
- **新增认识**　问题在弹层隐藏时已经存在，关闭时清理内联样式还会恢复 absolute；真实测量证明必须让 `<=920px` 默认使用 fixed。断点附近的 900、920、921、1000px 也必须实测，不能凭主布局断点推断。
- **设计决策**　在 `page_theme.py` 的 `max-width:920px` media 规则中固定弹层左右边界和宽度，在 `page_worker.py` 中将动态定位清理阈值同步为 `>920px`；`<=680px` 仅保留最大高度和滚动规则，宽屏 `>920px` 继续使用原 absolute 行为。
- **消融证据**　原始矩阵记录 768px 为 `887/768`；第一次修复后记录 768px 仍失败；阈值修正后的真实 Chromium 矩阵中 1440、1000、921 使用 absolute，920、900、768、680、440、390、320 使用 fixed，所有宽度均满足 `scrollWidth == clientWidth` 且弹层无裁剪。worker 测试35项、8个子测试、Node DOM行为模拟、`py_compile` 和 `git diff --check` 均通过。
- **适用边界**　证据覆盖当前 Web 页面、当前 Chromium headless 和给定宽度矩阵，不覆盖其他浏览器引擎、系统缩放、动态字体加载、超长本地化文本或真实触控设备；SSE乱序和网络重连另行验证。

### 2026-12-27　SSE 乱序事件能否避免污染 Web 页面？

定位　[Web页面](../../harness/tools/web_chat/page.py) · [Web前端回归](../../harness/verification/tests/test_web_chat.py) · [离线复现脚本](../../_temp/sse-order-20261227-1444/repro_sse_order.py)

- **原始问题**　页面此前不消费事件 `seq` 或 `lastEventId`，迟到的 `run_started`、`model_request_started`、`state busy` 和旧 `run_id` 事件可以回写当前页面。
- **原有认识**　`EventSource` 的连接代次检查能够挡住被替换连接，但同一连接内的乱序事件仍会按到达顺序渲染。
- **新增认识**　需要同时维护 SSE generation、同代最后接受的序号和当前 `run_id`；事件游标及运行代次过滤必须在页面消费层完成，不能依赖事件到达顺序或模型自述。
- **设计决策**　复用已有 `streamCursor`、`EventSource` 连接序号和页面事件分支，新增单调序号判断、generation 游标建立/推进、运行事件 `run_id` 过滤及完成态保护；活动运行期间，缺少 `run_id` 的 `state` 事件直接丢弃，完成后仍保留无 `run_id` 的 `busy=true` 防护，无当前运行时继续兼容消费；不增加后端字段。
- **消融证据**　已有离线 Node 页面脚本先复现 seq 乱序、迟到旧运行事件和完成后 busy 回退；新增 Node 页面回归覆盖 seq 10、11、9、`lastEventId` generation:seq、无序号兼容、r1/r2 运行过滤、r2 活动期间迟到 `state{busy:false,status:'idle'}` 仍保持 busy 且显示 `waiting for model`、完成态 busy 防回退及旧 refresh/history 游标不回退。删除序号判断、运行代次判断或游标单调更新中的任一项会使对应断言失败。
- **适用边界**　**事实**　证据只来自 `_temp/sse-order-20261227-1444/` 的离线脚本复现和 `test_web_chat.py` 的 Node 页面回归，不是真实浏览器验收，也不是真实网络 SSE 重连验收。真实 `server.py` 当前的 `model_request`、`model_response`、`token`、`compaction`、`log` 事件没有 `run_id`，因此运行级隔离只对带 `run_id` 的事件成立；这是尚未覆盖的契约缺口，不能据此声称 SSE 乱序与运行隔离已经完全解决。**未覆盖**　真实浏览器事件调度、跨进程连接切换或网络断线时序。

### 2026-12-27　EventSource 自动重连遇到新 generation 时能否恢复事件流？

定位　[Web页面](../../harness/tools/web_chat/page.py) · [Web前端回归](../../harness/verification/tests/test_web_chat.py) · [SSE服务端](../../harness/tools/web_chat/server.py)

- **原始问题**　EventSource 断线后自动重连会继续携带旧的 `Last-Event-ID`；服务端 generation 变化时，页面仍保留旧 generation，`refresh()` 和事件序号过滤都会拒绝新流，重连后页面不再消费事件。
- **原有认识**　`connectionSeq/source` 可以阻止被替换连接的回调污染页面，同代 `seq` 也需要单调递增；但只刷新状态元数据不足以处理服务端 generation 轮换。
- **新增认识**　`onopen` 的状态刷新必须先跳过游标写入，等待响应后再次检查连接身份；同代响应继续走原有单调推进，新 generation 只在当前连接仍有效时建立新游标并重建 EventSource。
- **设计决策**　在 `refresh()` 增加仅供 SSE `onopen` 使用的 `skipEventCursor` 选项，复用 `parseStreamCursor`、`establishStreamCursor`、`advanceStreamCursor` 和 `connectionSeq/source` 防护；检测到新 generation 后以服务端 `event_cursor` 重新连接，不改变后端协议。
- **消融证据**　Node 页面回归覆盖同代 `onopen` 保持同一 source、游标单调推进，以及新 generation `onopen` 关闭旧 source、使用新游标重连、拒绝迟到旧回调并接受新代序号 2；删除异步后的连接身份检查或 generation 重建断言会失败。
- **适用边界**　证据来自当前 Node DOM harness 和页面脚本，不是真实浏览器网络重连验收；新 generation 重连只保证从新游标继续接收后续事件，不补放断线窗口内的事件；不覆盖代理缓存、跨进程事件丢失、刷新期间的大量新事件或浏览器重连退避策略，真实网络、代理与浏览器重连退避仍未验证。

### 2026-12-27　多个 Web Chat 会话的日志能否保持会话隔离？

定位　[Web会话服务](../../harness/tools/web_chat/server.py) · [会话回归](../../harness/verification/tests/test_web_chat.py)

- **原始问题**　多个 `ChatSession` 向同一 `oi_core` 或 `harness.tools.web_chat` logger 挂载时，按 marker 去重会让后创建的会话复用首个会话的 handler，Python 日志因此进入错误的 `EventHub`；会话关闭也没有移除 handler，`reset()` 更换 `session_id` 后还可能保留旧的会话标识。
- **原有认识**　全局复用一个 Web Chat handler 足够，`run_id_getter` 可以区分活动运行；空闲日志没有 `run_id`，但直接 `hub.publish` 的事件已有会话归属，因此日志不需要额外的会话上下文。
- **新增认识**　`run_id` 只覆盖活动运行，不能在多个会话之间提供归属；每个会话必须用当前执行上下文中的 `session_id` 先筛选日志，再按原有逻辑补充可用的 `run_id`。handler 还必须由会话独立持有并随会话解绑，`reset()` 更换会话标识时同步更新绑定。
- **设计决策**　定义默认空字符串的模块级 `SESSION_LOG_CONTEXT`；为 `HubLogHandler` 增加可选 `session_id` 与 `session_context_getter`，上下文不匹配或 getter 异常时直接忽略记录；每个 `ChatSession` 创建并挂载自己的 handler 到两个 logger，重置时更新其 `session_id`，关闭时移除并关闭且可重复执行；`_run_once` 用 `ContextVar.set()` 绑定会话并在 `finally` 中 reset，保持原有 `run_id`、直接 `hub.publish` 和收尾事件语义。
- **消融证据**　新增 `SessionTests` 使用临时目录、`FakeModel` 和 `FakeExecutor` 创建两个会话，在不同日志上下文中向 `oi_core` 写入日志，验证两个 hub 只收到各自记录、切换上下文后第二会话仍可收到、关闭第一个会话后其 hub 不再收到而第二个仍可收到；原有空闲与活动 `run_id` 回归保持不变，测试不访问真实网络。
- **适用边界**　证据覆盖同一进程内、通过 `SESSION_LOG_CONTEXT` 正确绑定的两个会话及指定 logger 层级；未覆盖跨进程日志转发、未继承该上下文的独立后台线程、其他未挂载 logger，以及直接 `hub.publish` 事件的跨会话误用。

### 2026-12-27　Web Chat 后台线程是否继承会话日志上下文？

定位　[Web会话服务](../../harness/tools/web_chat/server.py) · [会话回归](../../harness/verification/tests/test_web_chat.py)

- **原始问题**　`SESSION_LOG_CONTEXT` 是 `ContextVar`，`ChatSession.start_run` 直接把 `_run_once` 交给新线程；新线程不会自动继承创建线程的上下文，后台的 `oi_core` 日志读取到默认空字符串，因而可能无法进入该会话的 `EventHub`。
- **原有认识**　`_run_once` 内已有 `set/reset`，因此认为后台线程已经具备会话日志归属；但这只覆盖进入 `_run_once` 后的代码，线程入口在新线程上下文中仍然为空。
- **新增认识**　必须在生产线程入口显式复制创建时的上下文，并在 `Thread.start()` 前将复制出的上下文中的 `SESSION_LOG_CONTEXT` 强制设置为该 `ChatSession.session_id`，再用 `Context.run()` 调用 `_run_once`；这样保留现有 `set/reset` 的异常安全，也不改变 `run_id` 或事件顺序。
- **设计决策**　在 `server.py` 引入 `copy_context`，`start_run` 创建 `run_context = copy_context()`，先执行 `run_context.run(SESSION_LOG_CONTEXT.set, self.session_id)`，线程目标使用 `run_context.run(self._run_once, ...)`；不使用 Python 3.14 专属的 `Thread(context=...)`，不改 `oi_core`，不做全局 monkey patch。
- **消融证据**　基线用普通 `threading.Thread` 新建线程读取该 `ContextVar`，结果为空字符串；修复后的 `SessionTests.test_start_run_propagates_session_log_context_to_thread` 通过生产 `ChatSession.start_run` 线程入口读取到该会话 `session_id`，并向 `oi_core` 写日志，日志只出现在该会话 Hub，不出现在同进程的另一个会话 Hub。
- **适用边界**　证据覆盖同一进程内由 `ChatSession.start_run` 创建的后台线程和挂载到 `oi_core` 的 Web Chat 日志 handler；直接调用 `_run_once` 仍依赖其现有 `set/reset`，其他自行创建且未使用该生产入口的线程、跨进程日志及其他 logger 未覆盖。

### 2026-12-27　持锁日志回调会不会触发 ChatSession 自锁？

定位　[Web会话服务](../../harness/tools/web_chat/server.py) · [会话回归](../../harness/verification/tests/test_web_chat.py)

- **原始问题**　**事实**　`ChatSession.lock` 使用普通 `threading.Lock`，`HubLogHandler.emit` 在 `SESSION_LOG_CONTEXT` 匹配后同步调用 `_locked_run_id`；若同一线程已持有会话锁，读取 `run_id` 会再次获取同一把锁并卡住。**推断**　日志回调可以出现在持锁路径的同步调用栈中，因此这是潜在的同线程自锁。
- **原有认识**　**事实**　普通锁可以覆盖现有会话状态的互斥访问，日志处理器只在读取活动运行标识时短暂加锁。**推断**　原有路径没有把持锁期间再次进入日志回调视为可达情况。
- **新增认识**　**事实**　同一线程持有 `session.lock` 后直接调用匹配上下文的日志 handler，会进入 `_locked_run_id` 的再次加锁；普通 `Lock` 在该处超时，允许同线程重入的 `RLock` 可以继续完成并写入带预期 `run_id` 的 Hub 日志。
- **设计决策**　只将 `ChatSession.lock` 改为 `threading.RLock`，保留 `_locked_run_id` 的锁内读取语义，不新增全局锁，不调整事件顺序，也不改其他锁。
- **消融证据**　新增回归在线程中设置 `SESSION_LOG_CONTEXT`，先持有 `session.lock` 再调用 `session._log_handler.emit(logging.LogRecord(...))`；基线普通 `Lock` 在短超时内未完成，`RLock` 版本通过并在 Hub 中记录 `oi_core: locked log` 与 `run-lock`。未做性能对照，不能把该修复写成性能收益。
- **适用边界**　证据覆盖同一进程、同一线程持锁并同步触发匹配日志回调的 ChatSession 路径；未覆盖跨线程锁竞争、跨进程日志、其他 handler 或真实远程模型调用，也未证明所有日志调用栈都不存在其他死锁。

### 2026-12-27　Web Chat 运行事件是否都带有 run_id？

- **原始问题**　真实 HTTP/SSE 证据显示 `token`、`model_request`、`model_response`、`compaction` 和相关 `log` 事件缺少 `run_id`，页面无法稳定按运行代次关联它们。
- **新增认识**　运行标识必须从活动会话状态读取，并覆盖回调事件与 Python 日志转发；收尾时还要避免旧运行清空新运行的标识。
- **设计决策**　为 `HubLogHandler` 注入可选 `run_id_getter`，为回调事件统一补充锁内读取的 `run_id`，并在 `_run_once` 收尾条件清空当前运行标识。
- **消融证据**　新增 `SessionTests` 回归检查活动事件、活动/空闲日志和 FakeModel 收尾后的 `active_run_id`。修复前的真实SSE原始事件在 `_temp/real-sse-backend-20261227-0851/events.json`，修复后的真实SSE分段事件在 `_temp/real-sse-backend-20261227-0915/events-fixed-tail.json`，真实服务状态快照在 `_temp/real-sse-backend-20261227-0915/state-fixed.json`，真实Chromium交互结果在 `_temp/real-sse-backend-20261227-0915/real-chromium-result.json`。后者记录了页面从等待模型到 `completed`、助手文本出现和用量显示的完整过程。
- **适用边界**　当前修复覆盖单个 `ChatSession` 的真实HTTP/SSE和浏览器链路。日志处理器仍按 marker避免重复挂载，多个同时创建的会话可能复用首个会话的处理器，这一交互缺口尚未修复；也未覆盖真实浏览器重连、跨进程事件转发、强制终止或网络乱序下的完整运行隔离。

### 2026-12-27　Goal 是否能复用 TaskDriver 的条件写入？

- **原始问题**　Goal 已能把跨 beat 的受限策略快照写入 JSON，但还没有接入 TaskDriver 的任务代次、checkpoint、条件提交和恢复阻塞语义。
- **原有认识**　可以在 Goal 层另建一张任务表或复制 TaskDriver 的主循环，分别维护 Goal 和任务状态。
- **新增认识**　每个 Goal beat 只需通过一个内部桥接适配器交给现有 TaskDriver，Goal 状态继续保存领域语义，SQLite 任务状态继续由 TaskDriver 条件写入持有。
- **设计决策**　新增 `harness/src/oi_core/goal_durable.py` 的 `DurableGoalRunner` 与 `_GoalTaskBridge`，每次 `TaskDriver.run()` 强制只完成一个 beat；`GoalController.run_durable()` 采用惰性导入，普通 `GoalController.run()` 保持原行为。
- **设计决策**　显式把 `completed`、`failed`、`cancelled`、`waiting_approval`、`needs_reconciliation`、`paused`、`deadline` 和 `budget_exhausted` 映射到 SQLite 允许的任务状态；只有 `completed` 且 `verified=True` 才能写入 SQLite `completed`，`paused` 保持 Goal 为 `paused` 而任务为 `running`。
- **消融证据**　**事实**　`harness/verification/tests/test_goal_durable.py` 覆盖同一任务从 generation 1 到 2 的两 beat 完成、paused 后恢复、临时 SQLite 中真实 pending approval/未完成调用账的恢复阻塞、stale generation 条件写入、未验证完成拒绝、TaskDriver checkpoint_ref 进入 Goal 状态以及适配器异常后的失败快照恢复读取。
- **消融证据**　**事实**　本迭代复用了现有 `TaskDriver`、`TaskAdapter`、`SQLiteRuntimeStore.commit_task_turn()` 和 `build_resume_plan()`，没有新增任务表，也没有复制 TaskDriver 主循环。
- **消融证据**　**推断**　去掉桥接适配器的单 beat `TurnDecision(stop=True)` 会重新引入 TaskDriver 在一次调用内推进多个 runtime 的风险；去掉条件提交会使旧 generation 的结果可能覆盖接管后的任务状态。
- **适用边界**　**事实**　当前只验证临时 SQLite 与确定性 Goal 适配器的离线路径，未覆盖真实 SVIP、真实模型调用、Token 预算强制、多进程 Goal JSON 文件锁和 Web/SSE。
- **适用边界**　**未验证**　任务账本的 SQLite 条件写入沿用单连接存储现有边界，Goal JSON 的跨进程并发文件锁、真实平台回执和长任务模型行为仍需后续单独验证。
- **恢复门与原子性**　**事实**　恢复门已验证：首次进入 `waiting_approval` 或 `needs_reconciliation` 后，由新的 `GoalController` 实例调用 `run(resume=True)` 不会推进 generation、构造 runtime 或增加 beat_count；**未验证**　跨 Goal JSON 与 SQLite 的崩溃原子性未验证。
- **终态冲突边界**　**事实**　终态 Goal 与阻塞 SQLite 任务状态不再互相降级，恢复时统一进入 `needs_reconciliation`，且不推进 generation、构造 runtime 或增加 beat_count；回归覆盖 5 种 Goal 终态与 2 种阻塞任务状态。
- **恢复冲突矩阵**　**事实**　Goal 为 blocked 而任务已终态、Goal 与任务均为终态但规范化状态不一致，以及 running/paused Goal 遇到终态任务时，恢复统一进入 `needs_reconciliation` 且保留终态任务原值；同态 blocked 维持原 blocked 状态，规范化一致的终态则直接返回，不推进 generation、构造 runtime 或增加 beat_count。

### 2026-12-27　模型拒答、供应商过滤和不完整推理能否被区分？

定位　[模型适配器](../../harness/src/adapters/model/openai_chat.py) · [Anthropic适配器](../../harness/src/adapters/model/anthropic_messages.py) · [响应意图分类](../../harness/src/oi_core/engine/intent.py) · [传输回归](../../harness/verification/tests/test_model_transport_contract.py)

- **原始问题**　模型拒答、供应商内容过滤和只返回推理内容的响应此前可能共享 `blocked`、`stop` 或空文本，Web层和运行循环无法稳定区分后果。
- **原有认识**　只要把响应标记为 blocked，调用方就可以统一处理。这个做法会丢失拒答来源，也无法区分可重试的协议不完整和明确的内容过滤。
- **新增认识**　响应契约需要携带供应商无关的 `error_kind`，至少区分 `MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER` 和 `INCOMPLETE_REASONING`。适配器负责把原始字段归一化，意图分类器负责决定 BLOCKED 或 INCOMPLETE，循环只处理分类后的后果。
- **设计决策**　在 `ModelResponse` 增加兼容旧位置参数的 `error_kind` 字段；OpenAI流式和非流式响应、Anthropic消息和流式响应分别映射三类状态；Web事件保留分类字段，不用模型自述替代机制证据。
- **消融证据**　删除归一化分类会使同一拒答样本退化为普通 `stop`，删除意图层分支会使推理-only样本被当作空回复。定向传输与意图回归为94项通过，Web Chat相关回归为174项通过、2项既有POSIX条件跳过，架构检查7/7通过。
- **适用边界**　当前证据覆盖适配器替身和离线Web回归，不代表每个供应商都提供同名原始字段，也未完成真实SVIP拒答率测量；全量测试仍需以最终结果为准。

### 2026-12-27　Web层能否以同一条SSE链路表达Goal控制和拒答分类？

定位　[Web会话服务](../../harness/tools/web_chat/server.py) · [Provider配置](../../harness/tools/web_chat/providers.py) · [会话管理](../../harness/tools/web_chat/sessions.py) · [Web回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　Web接口已有普通会话和事件流，但没有Goal控制入口、Goal事件筛选或SVIP环境变量优先级，前端只能拼接普通聊天事件，无法准确反映接管、检查点和拒答类别。
- **原有认识**　复用 `/api/chat` 并让页面自行猜测Goal状态即可，模型配置仍可沿用本地默认值。
- **新增认识**　Goal控制需要明确的HTTP契约和命名事件；SSE应保留现有游标与断线恢复，并在服务端按事件种类筛选。SVIP只作为未显式配置时的默认来源，持久化Provider仍优先。Goal投影当前是会话内存状态，不能冒充JSON/SQLite恢复能力。
- **设计决策**　新增 `GET/POST /api/goal`、`GET /api/goal/events`，覆盖 start、checkpoint、takeover、resume、recover、stop；Goal事件携带受限字段、代次和运行标识；`resolve_svip_config()` 只读取 `SVIP_BASE_URL`、`SVIP_API_KEY`、`SVIP_MODEL_NAME`，凭据仅留在进程内；拒答分类事件沿用 `MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER`、`INCOMPLETE_REASONING`。
- **消融证据**　新增Web夹具验证SVIP显式参数优先级、凭据不进入公开Provider投影、Goal HTTP状态转换、普通聊天不污染Goal SSE、Goal事件筛选和错误边界。专用Web/Provider回归为121项通过、2项既有条件跳过、4个子测试通过；与既有Web回归合计178项通过、2项跳过、17个子测试通过；架构检查7/7通过。
- **适用边界**　当前未验证真实SVIP网络调用、浏览器端真实断线重连和跨进程Goal恢复；Goal持久化、Token预算和JSON/SQLite崩溃原子性由后续内核迭代负责。

### 2026-12-27　SVIP默认模型接入是否破坏了轻量测试替身？

定位　[会话管理](../../harness/tools/web_chat/sessions.py) · [Web会话服务](../../harness/tools/web_chat/server.py) · [兼容回归](../../harness/verification/tests/test_cli_inline_prompt.py)

- **原始问题**　SVIP环境变量启用后，新会话记录会带默认模型。轻量测试替身没有真实适配器，却仍被会话恢复逻辑强行访问 `adapter.model`，导致CLI回归失败；同样，最小化的 `ChatSession` 替身没有锁，拒答事件回传时不应因观测字段缺失而崩溃。
- **设计决策**　会话恢复只在存在适配器时同步模型，运行标识读取在缺少锁或活动运行字段时返回空值，保留真实会话路径的锁保护。
- **消融证据**　删除适配器存在性判断或缺锁回退会重现替身测试异常；定向CLI、页面、Web Goal和SSE回归为126项通过、2项既有条件跳过、4个子测试通过。
- **适用边界**　回退只服务测试替身和最小构造对象，真实 `ChatSession.__init__` 仍建立完整锁与适配器；未把缺字段静默扩展到其他状态写入路径。

### 2026-12-27　Goal预算和快照写失败能否安全收敛？

定位　[Goal快照](../../harness/src/oi_core/goal.py) · [持久Goal运行器](../../harness/src/oi_core/goal_durable.py) · [Goal回归](../../harness/verification/tests/test_goal.py) · [持久Goal回归](../../harness/verification/tests/test_goal_durable.py)

- **原始问题**　`GoalSpec.max_tokens`此前只在规格层存在，未必进入实际运行器；Goal JSON使用原子替换，但跨进程旧内存快照可能覆盖新快照，JSON写失败也可能让SQLite任务已经前进而Goal状态停在旧值。
- **原有认识**　已有 `RequestAttemptBudget` 和TaskDriver条件写入足以覆盖Goal，不需要在Goal桥接层重复传递；JSON临时文件替换可以自然解决并发覆盖。
- **新增认识**　Goal桥接层必须创建并传递共享 `RequestAttemptBudget`，检测运行时预算耗尽后把Goal收束为 `budget_exhausted`；快照需要sidecar文件锁和revision，检测旧代写入；Goal写失败时不能把任务当作普通adapter错误，而要进入 `needs_reconciliation`，等待恢复门处理。
- **设计决策**　在 `DurableGoalRunner` 合并 `max_tokens` 到任务预算，向声明 `request_budget` 的适配器传入共享预算；在 `GoalController` 增加跨进程sidecar锁、revision兼容读取和旧代拒写；在写失败路径将SQLite任务和Goal结果映射到 `needs_reconciliation`。这提供崩溃后的安全收敛和可恢复边界，仍不宣称跨文件系统事务级原子提交。
- **消融证据**　删除共享预算传递会使预算适配器继续报告 `completed`；删除revision检查会让stale控制器覆盖fresh快照；删除写失败收敛会把任务留在终态而Goal文件无法解释。Goal与DurableGoal定向回归71项通过，`py_compile`和架构检查7/7通过。
- **适用边界**　当前验证了同机跨进程锁语义的代码路径、旧快照冲突和注入式写失败；未覆盖断电、文件系统损坏、NFS锁语义或严格两文件事务原子性。恢复门将不一致状态安全阻塞为 `needs_reconciliation`。

### 2026-12-27　SVIP真实模型是否能从环境配置完成一次最小请求？

定位　[在线探针](_temp/svip-goal-online-probe.json) · [Provider配置](../../harness/tools/web_chat/providers.py)

- **原始问题**　文档已经规定使用SVIP变量，但此前只有离线配置测试，不能证明当前端点、模型和适配器真的连通。
- **新增认识**　从 `.env` 注入进程环境后，`OpenAIChatAdapter` 使用 `SVIP_BASE_URL`、`SVIP_MODEL_NAME` 和进程内API Key完成一次真实请求，返回正常 `stop` 响应，未触发拒答或过滤分类。
- **消融证据**　真实探针记录 `configured=true`、模型名、请求成功、输入Token 35、输出Token 12、耗时约2.99秒；探针文件不含API Key、原始请求正文或响应密钥字段。
- **适用边界**　只证明一次最小在线连通性，不代表长程Goal成功率、工具调用成功率或稳定延迟；真实SVIP批量实验仍需单独记录。

### 2026-12-27　SQLite已提交而Goal JSON尚未落盘时能否安全恢复？

定位　[持久Goal回归](../../harness/verification/tests/test_goal_durable.py)

- **原始问题**　需要验证进程在SQLite任务提交后、Goal JSON写入前被强杀时，恢复逻辑不会继续执行或把已完成任务降级。
- **消融证据**　注入 `KeyboardInterrupt` 使任务账本保持 `completed`、Goal JSON保持 `running`。新的控制器恢复时直接返回 `needs_reconciliation`，不构造适配器runtime，SQLite终态保持不变。该测试与写失败注入一起证明了安全收敛边界。
- **适用边界**　这是同机故障注入和恢复门证据，不是跨文件系统的严格原子事务证明；断电、磁盘损坏和网络文件系统仍未覆盖。

### 2026-12-28　Goal跨进程恢复时累计Token是否会归零？

定位　[持久Goal运行器](../../harness/src/oi_core/goal_durable.py) · [跨实例预算回归](../../harness/verification/tests/test_goal_durable.py)

- **原始问题**　新进程恢复Goal时，如果只按 `GoalSpec.max_tokens` 新建预算，之前已经消费的Token会被重置，长任务可能超过总预算。
- **新增认识**　TaskDriver的Checkpoint已经保存 `RequestAttemptBudget` 的上限和已用计数。Goal桥接层在恢复计划中读取并校验 `max_tokens`、`tokens_used`、`max_attempts` 和 `attempts_used`，用已用计数重建预算，再传给适配器。
- **消融证据**　跨实例回归先运行一轮并落盘2个Token，再用新的GoalController恢复，适配器构造时观测到 `tokens_used == 2`，不会从0开始；Goal与DurableGoal回归73项通过，架构检查7/7通过。
- **适用边界**　恢复依赖Checkpoint存在且可解析，缺失或非法预算字段按安全默认处理；仍不覆盖外部Provider账单与本地账本之间的费用核对。

### 2026-12-28　SVIP配置能否沿着Web Chat真实入口完成一次请求？

定位　[Web在线探针](_temp/svip-web-online-probe.json) · [ChatSession](../../harness/tools/web_chat/server.py)

- **原始问题**　底层适配器的单请求成功还不能证明Web会话装配、后台线程、状态收尾和事件游标都使用了同一套SVIP配置。
- **消融证据**　通过进程环境注入三项SVIP变量，`ChatSession` 自动装配端点和模型，`start_run` 接受请求并完成一次真实会话。结果为 `status=completed`，模型输入Token 1714、输出Token 2，模型阶段约2.839秒，总墙钟约4.525秒，事件游标正常产生。
- **适用边界**　这是一次最小文本请求，未覆盖真实工具调用、长Goal、多轮压缩或网络抖动；探针文件只保留安全汇总，不含凭据和原始密钥。

[附录D　术语表](D-术语表.md) · [返回目录](../README.md)

### 2026-12-28　模型专属Prompt是否需要进入运行契约？

定位　[运行时契约](../../harness/src/oi_core/contracts.py) · [契约回归](../../harness/verification/tests/test_runtime_contracts.py) · [公开导出](../../harness/src/oi_core/__init__.py)

- **原始问题**　目标要求同一任务可以使用模型专属Prompt档案，并记录Prompt标识、版本、模型和模板哈希。此前SessionSpec没有稳定的Prompt档案字段，实验无法从会话快照复算所用模板身份。
- **原有认识**　只记录模型配置指纹或每轮动态system_sha256就足够。前者不能说明模板版本，后者会混入任务和工具上下文，不能作为稳定模板身份。
- **新增认识**　Prompt档案应是独立的、无秘密的值对象，和动态请求正文分开。旧SessionSpec和旧JSON必须继续可读，便于长任务从历史检查点恢复。
- **设计决策**　新增frozen `PromptProfile`，记录`prompt_id`、`prompt_version`、`model_id`、排序后的任务类型和小写SHA-256模板哈希；SessionSpec以可选嵌套字段保存，并从`oi_core`公开导出。暂不把领域Prompt正文写入账本，也不把该契约冒充成已经完成的运行时注入。
- **消融证据**　删除嵌套profile字段时，旧快照无法表达模型专属Prompt身份；使用动态system哈希替代模板哈希时，同一模板在不同任务间无法稳定比较。定向契约回归18项通过、42个子测试通过；local_chat与CTF相关回归59项通过。
- **适用边界**　当前只验证值对象、SessionSpec序列化和公开导出。生产入口生成profile、每轮`model_started`账本记录、动态切模和子代理传播仍未实现，不能据此宣称Prompt专属运行链路已完成。

### 2026-12-28　如何把全局工程拆成安全可验收的小闭环？

定位　[意图切片契约](../../harness/src/oi_core/intent_contract.py) · [离线契约回归](../../harness/verification/tests/test_intent_sparse_contract.py)

- **原始问题**　长任务如果把完整工程上下文直接交给执行模型，Token会累积，权限边界变宽，单个工程师的误判可能影响整个工程。若只截短文本，又可能把授权、禁止事项和验收标准一起删掉。
- **原有认识**　让执行模型自己理解全局并自行拆分即可。这个方案难以审计小步是否真的完成，也无法阻止旧代次或未授权文件结果推进父Goal。
- **新增认识**　DeepSeek顾问应持有全局意图，工程师只接收当前闭环的稀疏切片。切片必须保留当前目标、授权范围、禁止事项、验收标准、证据、代次和父意图哈希，删除无关历史和原始工具输出。安全属性不能通过删字段获得。
- **设计决策**　新增领域无关的`IntentSlice`值对象和`can_merge_intent_slice`合并门。只有`verified`、有证据、无未解决项、父哈希一致且代次一致的小闭环才能推进父Goal。当前只完成契约层，尚未把它接入Goal恢复、上下文压缩或Web工程师工具权限。
- **消融证据**　离线回归覆盖哈希稳定、严格序列化、投影字段白名单和合并失败路径。后续实验固定比较`full_intent`、`necessary_projection`和删除必需安全字段的`wrong_delete`三臂，观察小闭环完成率、合并正确性、工具成功率、Token、隐私泄漏和安全属性保持。
- **适用边界**　当前没有真实SVIP运行证据，也没有证明顾问模型能稳定生成正确切片。下一步先实现可脱敏的三臂离线夹具，再接入真实SVIP，最后接Goal恢复与工程师文件白名单。

### 2026-12-28　模型切换时缓存Token能否直接交接？

定位　[ContextHandoff契约](../../harness/src/oi_core/context_handoff.py) · [交接回归](../../harness/verification/tests/test_context_handoff.py)

- **原始问题**　上下文接近80%时需要从顾问切到工程师。把交接写成一条新Prompt会丢失代次、稀疏意图哈希、压缩摘要和缓存命中信息；把供应商内部KV Cache当成跨模型可搬迁对象又会产生错误能力假设。
- **原有认识**　只要把工作区文本和旧Prompt重新发给新模型即可。这个方案无法区分同模型缓存复用与跨模型回放，也无法审计缓存Token和上下文指纹。
- **新增认识**　ContextHandoff是Goal控制面的连续性记录。相同Provider和相同模型在供应商明确提供句柄时可以复用缓存；跨模型只能交接可序列化前缀或稀疏投影，并重新建立目标模型缓存。交接记录只保存句柄、哈希、Token计数、代次、阈值和原因，不保存原始Token或工程全文。
- **设计决策**　新增frozen `ContextHandoff`，强制校验80%阈值、同模型`provider_cache`边界和其他模式不得携带缓存句柄。该值对象暂不接入模型请求循环，避免把不可验证的供应商内部缓存语义写进内核。
- **消融证据**　同Provider同模型句柄样本可以通过复用门；跨模型携带句柄被拒绝；跨模型稀疏投影和前缀回放只保留哈希与计数。定向回归8项通过、20个子测试通过，架构检查7/7通过。
- **适用边界**　当前只验证契约边界，没有真实SVIP缓存句柄接口证据，也没有测量缓存命中收益。下一步接入现有context_prep和Goal代次切换，先用真实SVIP记录Provider是否返回可复用句柄，再做同模型/跨模型五次对照。

### 2026-12-28　顾问如何把全局Goal交给受限工程师？

定位　[EngineerTaskEnvelope契约](../../harness/src/oi_core/engineer_envelope.py) · [信封回归](../../harness/verification/tests/test_engineer_envelope.py) · [IntentSlice](../../harness/src/oi_core/intent_contract.py)

- **原始问题**　IntentSlice已经能表达一个小闭环，但还没有把工具白名单、路径白名单、Binary验收条目和报告格式绑定到同一个不可变任务边界。工程师可能拿到过宽上下文，或把自评结果当成验收结论。
- **原有认识**　复用SubtaskGrant或RoleProfile就足够。它们只覆盖子任务资源和工具角色，不能表达当前闭环的授权文件、验收证据和顾问任务哈希。
- **新增认识**　顾问需要下发一个带IntentSlice、代次、工具/路径白名单、BinaryRubric、必需证据和报告Schema的EngineerTaskEnvelope。工程师只返回结果和证据，是否通过由顾问或确定性验证器判断。
- **设计决策**　新增frozen `BinaryRubric`和`EngineerTaskEnvelope`，对嵌套意图、代次、目标、排序后的allowlist和canonical envelope hash做严格校验。当前只完成契约层，尚未把path_allowlist映射到实际文件解析器，也尚未实现BinaryGrade落账。
- **消融证据**　删除代次/父Goal绑定会允许旧工程师结果进入新Goal；删除allowlist会使工程师信封无法表达最小权限；篡改Rubric或IntentSlice会被envelope hash检测。定向回归12项通过、20个子测试通过，架构检查7/7通过。
- **适用边界**　当前没有真实SVIP工程师执行证据，也没有证明工具运行时已经拒绝越界路径。下一步补独立BinaryGrade和证据门，再接现有SubagentDispatcher与path resolver做离线强制测试。

### 2026-12-28　工程师结果如何避免自评污染Goal？

定位　[工程师信封与BinaryGrade](../../harness/src/oi_core/engineer_envelope.py) · [验收回归](../../harness/verification/tests/test_engineer_envelope.py)

- **原始问题**　工程师执行结果不能直接等价于任务通过。若让工程师自己提交grade，模型自述会覆盖证据缺口，失败、拒答和未完成容易被误记成成功。
- **原有认识**　SubtaskReceipt的completed状态可以直接作为验收结果。它只表达运行终态，不表达每条验收标准是否有证据。
- **新增认识**　Binary Grading必须绑定task、Goal、代次、envelope哈希、rubric哈希和证据引用，并由顾问或确定性验证器产生。缺少必需证据时只能是`needs_reconciliation`，分数只能是0或未决，不能由工程师自评通过。
- **设计决策**　新增frozen `BinaryScore`和`BinaryGrade`，逐条限制score为0/1，要求覆盖完整rubric，自动计算accepted/rejected/needs_reconciliation，并禁止`engineer`作为评分authority。
- **消融证据**　删除证据门会让“score=1但没有file_sha256”错误进入accepted；删除authority限制会允许工程师自评污染顾问账本。定向回归6项通过，架构检查7/7通过。
- **适用边界**　当前grade仍是契约层，尚未接入SubtaskReceipt、GoalState或真实文件验证器；下一步把envelope哈希和grade引用写入现有TaskDriver/SQLite检查点，并用一个真实SVIP小闭环验证四项Binary条件。

### 2026-12-28　真实SVIP能否执行顾问到工程师的稀疏切片链路？

定位　[真实探针](_temp/svip-intent-slice-real-probe.json) · [IntentSlice](../../harness/src/oi_core/intent_contract.py) · [EngineerTaskEnvelope](../../harness/src/oi_core/engineer_envelope.py)

- **原始问题**　离线契约通过还不能证明顾问拆分和工程师受限上下文在真实模型请求中成立。
- **消融证据**　同一SVIP模型完成两次真实请求。第一次顾问请求输入106、输出277Token、耗时约4.008秒。第二次工程师请求只携带IntentSlice投影和当前闭环约束，输入299、输出765Token、耗时约6.858秒。两次均为`stop`，未出现`MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER`或`INCOMPLETE_REASONING`。记录只保存模型名、耗时、Token、分类和响应哈希，没有保存密钥或原始响应正文。
- **设计结论**　真实请求链能承载“顾问先拆分、工程师后执行”的稀疏投影，但这只是同模型的分工探针。当前没有把工具执行、文件白名单、Goal恢复或Astra/Fable跨模型缓存接入。
- **适用边界**　SVIP端点可能随时变化，单次探针不代表完成率或性能收益。跨模型切换只能在供应商提供可验证缓存句柄时复用，否则必须走回放或稀疏投影。

### 2026-12-28　工程师路径白名单是否真的能挡住越界读取？

定位　[EngineerTaskEnvelope](../../harness/src/oi_core/engineer_envelope.py) · [工作区路径解析](../../harness/src/oi_core/file_versions.py) · [路径回归](../../harness/verification/tests/test_engineer_envelope.py)

- **原始问题**　信封中保存path_allowlist还只是声明。如果执行层直接拼接字符串，`..`、绝对路径或未列出的文件仍可能被工程师访问。
- **复用与位置取舍**　不在Envelope里另造路径解析器，复用已有`resolve_workspace_path`，把白名单校验放在顾问信封到工具执行之间的共同入口。
- **设计决策**　新增`envelope_path_allowed`，先把请求路径和允许路径都解析到同一workspace，再要求规范化后的精确路径命中。越界、非法路径或未列路径均返回False。
- **消融证据**　删除工作区安全解析会让`../outside.txt`有机会进入比较；删除精确命中会放宽到未授权文件。定向回归7项通过，架构检查7/7通过。
- **适用边界**　当前是可复用的权限纯函数，尚未接入SubagentDispatcher或每个文件工具的实际调用点，因此不能宣称生产工程师已经被完全隔离。

### 2026-12-28　工程师信封如何复用现有并行子代理？

定位　[EngineerTaskEnvelope适配器](../../harness/src/oi_core/engineer_envelope.py) · [SubagentDispatcher](../../harness/src/oi_core/tasks/subagent.py) · [适配回归](../../harness/verification/tests/test_engineer_envelope.py)

- **原始问题**　已有SubagentDispatcher能并行运行并共享父预算，但普通SubagentRequest没有Goal意图哈希、路径白名单和报告Schema。另造并行循环会产生第二套预算和取消语义。
- **复用与位置取舍**　保留SubagentDispatcher作为唯一调度器，只增加从EngineerTaskEnvelope到SubagentRequest的适配函数。信封投影放入task和metadata，父预算、Future、取消和journal继续由现有实现负责。
- **设计决策**　`engineer_subagent_request`只下发IntentSlice稀疏投影、工具/路径白名单、代次和envelope哈希，不注入全局Goal或其他工程师上下文。它不宣称已经在所有Web/本地入口自动启用。
- **消融证据**　删除适配层会让并行子代理无法携带当前闭环边界；替换现有调度器会重复预算与取消状态。适配器和并行回归16项通过，架构检查7/7通过。
- **适用边界**　当前只证明请求装配和现有Dispatcher兼容，实际子运行时仍需在builder中把tool_allowlist接入RoleProfile，把path_allowlist接入文件工具，并把BinaryGrade引用写入Goal检查点。

### 2026-12-28　工具白名单如何进入工程师实际启动配置？

定位　[EngineerTaskEnvelope适配](../../harness/src/oi_core/engineer_envelope.py) · [RoleProfile](../../harness/src/oi_core/tasks/kernel.py) · [工程师回归](../../harness/verification/tests/test_engineer_envelope.py)

- **原始问题**　只在Envelope里保存tool_allowlist不能保证子代理真的只看到这些工具。
- **复用与位置取舍**　复用已有RoleProfile和`filter_tools_for_profile`，不新增工具注册表或第二套权限状态机。
- **设计决策**　新增`engineer_role_profile`，把信封工具白名单映射成RoleProfile并设置`omit_context=True`。工程师仍需通过文件工具调用`envelope_path_allowed`，路径权限不混入工具角色。
- **消融证据**　删除映射会让请求装配和实际工具过滤脱节；新建独立工具表会重复已有内核语义。定向回归17项通过，架构检查7/7通过。
- **适用边界**　当前完成可复用装配函数，尚未把所有Web/local子代理builder强制改为使用它，也未完成真实工具调用的越权拒绝证据。

### 2026-12-28　Goal恢复如何绑定意图、工程师信封和交接代次？

定位　[Goal控制器](../../harness/src/oi_core/goal.py) · [Goal回归](../../harness/verification/tests/test_goal.py) · [持久Goal回归](../../harness/verification/tests/test_goal_durable.py)

- **原始问题**　IntentSlice、EngineerTaskEnvelope和ContextHandoff已有独立哈希或标识，但Goal JSON没有绑定这些边界。进程重启后如果只按目标文本恢复，旧意图、旧信封或错误交接可能被误接入当前Goal。
- **复用与位置取舍**　复用现有GoalController的原子JSON快照和严格`GoalState.from_dict`，只增加可选的`intent_hash`、`envelope_hash`和`handoff_id`字段，不另造第二套Goal账本。恢复时由GoalSpec对非空绑定做一致性校验。
- **设计决策**　新建Goal状态会携带这三个绑定。严格字段白名单允许新字段，旧JSON缺少字段时使用空默认值。任一已声明绑定与磁盘快照不一致，恢复直接报告`corrupt goal state`，不继续构造运行时。
- **消融证据**　新增字段写入后由新Controller恢复成功；删除三个字段的旧状态仍可加载并得到空值；篡改`intent_hash`时恢复被拒绝。Goal与持久Goal定向回归76项通过，运行时、IntentSlice、ContextHandoff和EngineerEnvelope回归36项通过，架构检查7/7通过。
- **适用边界**　当前绑定的是哈希和交接标识，不包含供应商内部KV Cache，也未把BinaryGrade和证据账本写入GoalState。下一步仍需把Envelope/Grade引用接入TaskDriver检查点，并在真实SVIP多工程师任务中验证恢复和回滚。

### 2026-12-28　完整SVIP配置如何避免被旧Provider布局覆盖？

定位　[Provider配置](../../harness/tools/web_chat/providers.py) · [ChatSession装配](../../harness/tools/web_chat/server.py) · [SVIP回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　Web入口虽然读取`SVIP_BASE_URL`、`SVIP_MODEL_NAME`和`SVIP_API_KEY`，但旧`providers.json`的default仍会在后续装配阶段覆盖base_url、model和api_format，真实请求可能被导向旧本地端点。部分环境变量还会形成混合配置。
- **复用与位置取舍**　复用现有`resolve_svip_config`、`ProviderStore`和`ChatSession`共同入口，不增加第二套Provider状态机。只有三项SVIP变量齐全时才启用SVIP，部分配置清空为不可用并回落现有Provider。
- **设计决策**　完整SVIP且active provider为default时，在内存中优先覆盖base_url、model、api_key并固定OpenAI兼容格式，不改写providers.json，也不影响非default显式Provider。
- **消融证据**　旧default为本地端点和Anthropic格式时，修复前会覆盖SVIP，修复后adapter使用SVIP端点和模型，内存密钥有效，公共布局仍不含密钥；完整配置、部分配置和旧布局回归5项通过。
- **适用边界**　当前验证的是Web装配和配置优先级，不等同于真实SVIP五次任务成功率。模型请求阶段耗时、工具事件和长Goal恢复仍需真实服务批次验证。

### 2026-12-28　SQLite故障回退如何保留WAL中的已提交数据？

定位　[SQLite运行时存储](../../harness/src/oi_core/storage/_core.py) · [存储回归](../../harness/verification/tests/test_runtime_storage.py)

- **原始问题**　主库因WAL侧的文件锁或权限问题暂时无法打开时，旧回退只复制`runtime.sqlite3`主文件。WAL中已提交但尚未checkpoint的schema和行不在主文件里，恢复库可能看似存在却丢数据。
- **复用与位置取舍**　继续复用现有`SQLiteRuntimeStore.default_path`回退入口，不把JSON和SQLite强行包进跨文件事务。复制主文件时在临时目录同时复制匹配的`-wal`和`-shm`，再按文件替换为稳定恢复前缀。
- **设计决策**　回退数据库只在主文件不存在恢复副本时创建，缺少某个sidecar时保持主文件回退行为。该方案保留SQLite单库事务语义，不宣称跨进程复制期间能抵御持续写入竞态。
- **消融证据**　故障注入让主库连接返回`unable to open database file`，WAL中仅有的`marker='wal-only'`在修复前恢复库查询不到，修复后可读。存储回归50项、Goal持久回归42项和架构检查7/7通过。
- **适用边界**　这是WAL sidecar回退证据，不是断电或网络文件系统的全局原子性证明。下一步仍需把Goal JSON快照与SQLite task的`task_id/generation`做恢复一致性校验，避免跨文件提交顺序造成旧代次继续运行。

### 2026-12-28　意图稀疏是否真的能把大工程拆成可合并的小闭环？

定位　[意图稀疏夹具](../../harness/verification/bench/intent_sparsity.py) · [离线回归](../../harness/verification/tests/test_intent_sparsity_bench.py) · [夹具说明](../../harness/verification/bench/README.md)

- **原始问题**　只说“删掉无关上下文”无法证明拆分真的保留了授权、禁止事项、验收和证据，也无法说明误删安全字段时系统会如何处理。
- **复用与位置取舍**　复用`IntentSlice.sparse_projection`、`EngineerTaskEnvelope`、`envelope_path_allowed`和`can_merge_intent_slice`，只在验证层增加固定三臂夹具，不改生产循环或工具注册表。
- **设计决策**　同一授权工程固定四个小闭环，比较完整意图、必要投影和误删授权/禁止字段三臂。每个小闭环独立验证路径、工具和证据，只有verified且有证据的切片才能合并。
- **消融证据**　离线夹具中完整意图与必要投影均为4/4完成、4/4合并、工具成功率1。必要投影隐私canary为0，完整意图为1，估算输入Token由1770降至816。误删臂4次均分类`MISSING_AUTHORIZATION`并安全失败，没有工具调用或父Goal合并。
- **适用边界**　Token是JSON长度除以4的确定性估计，不是真实模型账单；夹具没有执行真实工具，也没有真实SVIP拒答。下一步固定同一任务和验收标准，接入真实SVIP顾问与工程师各跑5次，再验证路径白名单和Goal恢复。

### 2026-12-28　Web进程重启后Goal是否还能继续？

定位　[Web ChatSession](../../harness/tools/web_chat/server.py) · [Goal持久化回归](../../harness/verification/tests/test_web_goal_persistence.py)

- **原始问题**　Web API和Goal SSE已经能展示内存中的Goal，但`ChatSession._goal`没有落盘。进程重启后目标、代次、checkpoint和证据全部消失，长任务无法从同一会话继续。
- **复用与位置取舍**　复用现有journal目录和`atomic_json`，只保存受限Goal投影，不把消息历史、工具原始输出或模型密钥写入Goal文件。不另造第二套任务账本，SQLite仍负责运行和消息事件。
- **设计决策**　每次Goal状态发布前原子写入`journal/goal.json`。新进程只接受schema、session_id和字段类型正确的快照，发现上次处于运行中状态时改为`recovery_required`并把下一步设为`recover`，避免静默执行旧代次。
- **消融证据**　完成态Goal由新`ChatSession`恢复目标和状态；人为留下running快照后重启会进入`recovery_required`，不会伪装成仍在执行。Web Goal、SVIP和相关Web回归111项通过，架构检查7/7通过。
- **适用边界**　当前持久化的是Web安全投影，恢复动作仍需调用现有`/api/goal` recover流程；Goal JSON与SQLite task的`task_id/generation`一致性门另行实现，不能把本测试写成跨文件事务证明。

### 2026-12-28　Goal JSON如何识别SQLite task的旧代次？

定位　[GoalState绑定](../../harness/src/oi_core/goal.py) · [DurableGoalRunner恢复门](../../harness/src/oi_core/goal_durable.py) · [代次回归](../../harness/verification/tests/test_goal_durable.py)

- **原始问题**　Goal JSON和SQLite task分别有原子写入与条件提交，但恢复前没有证明它们属于同一个`task_id/generation`。跨进程接管后，旧Goal快照可能继续驱动已经被新代次拥有的任务。
- **复用与位置取舍**　复用TaskDriver现有`task_by_request`、`renew_task_generation`和条件提交，不把两个存储强行放入跨文件事务。只在GoalState增加成对的可选绑定字段，由DurableGoalRunner共同入口做恢复一致性检查。
- **设计决策**　成功TaskDriver结果写Goal快照时同步当前task绑定。恢复时只要快照绑定与SQLite当前任务不一致，Goal写入`needs_reconciliation/task_binding_mismatch`并在构造runtime前返回，旧代次不执行。旧快照缺少绑定字段时保持兼容，首次成功写入后补齐。
- **消融证据**　正常运行后Goal快照与task代次一致；外部renew一次后恢复立即进入`needs_reconciliation`且工程师适配器构造次数为0；删除绑定字段的旧快照仍可加载。Goal与持久Goal回归79项、运行时/IntentSlice/交接/信封回归36项通过，架构检查7/7通过。
- **适用边界**　该门只验证Goal JSON与SQLite task的身份和代次，不覆盖SQLite WAL复制期间的并发写入，也不替代审批、证据和BinaryGrade校验。

### 2026-12-28　真实SVIP中的必要投影能否保持工具执行并减少Token？

定位　[真实工具批次](../../_temp/intent-sparsity-svip-tools-20261228-020702/summary.json) · [开发说明](../../docs/work/20261228-意图稀疏真实SVIP小闭环验证.md) · [离线夹具](../../harness/verification/bench/intent_sparsity.py)

- **原始问题**　离线夹具只能说明字段删除和投影逻辑，不能证明真实模型会继续调用受限工具，也不能证明压缩上下文后验收证据仍然完整。
- **实验口径**　固定一个授权读取任务、同一`deepseek-v4.1-flash-1214`、同一`read_file`工具和路径白名单，`full_intent`与`necessary_projection`各5次。输出只保存安全摘要、Token、耗时、事件分类和响应哈希。
- **消融证据**　两臂均为5/5真实发起`read_file`，5/5通过路径白名单且工具成功。必要投影工程师输入Token为3795，完整意图为5965，减少约36.4%；输出Token为1933对6116，减少约68.4%；平均工程师耗时为6.639秒对8.882秒。本批次没有拒答、Provider过滤或传输错误。
- **新增认识**　工具成功不等于小闭环完成。full臂和sparse臂结构化验收均为0/5，模型返回的第二轮状态包含`completed`、`partial`或`blocked`，但没有稳定给出Rubric要求的`sha256:A`证据。证据必须由顾问或确定性验证器从工具结果生成，不能采信模型自述。
- **适用边界**　这是同模型顾问/工程师角色链路，未验证跨模型接管、缓存句柄、并行工程师和父Goal合并。Token为Provider真实usage字段，耗时为请求墙钟；单批五次不能代表长期性能。

### 2026-12-28　真实工具成功如何进入确定性BinaryGrade？

定位　[工程师信封](../../harness/src/oi_core/engineer_envelope.py) · [工程师回归](../../harness/verification/tests/test_engineer_envelope.py) · [真实SVIP批次](../../docs/work/20261228-意图稀疏真实SVIP小闭环验证.md)

- **原始问题**　真实SVIP批次中两臂都完成了`read_file`工具调用，但模型返回的`status`和`sha256`字段不稳定。直接采信工程师自述会把工具成功误记成小闭环完成。
- **复用与位置取舍**　复用现有`EngineerTaskEnvelope`、`envelope_path_allowed`和`BinaryGrade.from_envelope`，只在信封模块增加工具结果到证据引用的确定性桥接。不新建评分状态机，不把文件版本判断塞进普通`read_file`文本结果。
- **设计决策**　新增`tool_evidence_refs`和`binary_grade_from_tool_result`。前者只在调用ID和工具名匹配、工具位于`tool_allowlist`、结果成功、退出码正常且副作用已知时生成工具成功、白名单路径和输出摘要SHA-256证据。后者固定`automated_check` authority并逐条按Rubric证据生成0/1分数。普通输出摘要不会冒充`file_sha256`。
- **消融证据**　保留三类证据时，allowlisted`read_file`可得到`accepted`；删除任一必需证据、改用失败结果、换成未授权工具或使用成功但越界的路径时不能通过；要求`file_sha256`时普通`read_file`结果保持`rejected`。工程师信封回归14项、架构检查7/7通过。
- **适用边界**　当前桥接仍是可调用的SDK契约函数，尚未强制接入所有Web、子代理和Goal检查点，也未提供真实文件哈希观察者。真实SVIP批次仍需复跑，才能确认证据完整率和父Goal合并率。

### 2026-12-28　真实SVIP工具回执能否被确定性验收？

定位　[真实桥接批次](../../_temp/intent-sparsity-svip-tools-20261228-022346/summary.json) · [开发说明](../../docs/work/20261228-意图稀疏真实SVIP小闭环验证.md) · [证据桥接](../../harness/src/oi_core/engineer_envelope.py)

- **原始问题**　离线测试通过后仍需确认真实模型的工具回执可以被SDK确定性评分，并且模型自述不会污染结果。
- **实验口径**　固定`deepseek-v4.1-flash-1214`、同一授权读取任务、同一`read_file`工具和路径白名单，`full_intent`与`necessary_projection`各运行5次。每次同时记录工具结果、模型自述和`BinaryGrade`。
- **消融证据**　两臂工具成功均为5/5，确定性`Grade accepted`均为5/5，模型自述`accepted`均为0/5。完整意图平均总Token为8498、平均总请求耗时41.037秒；必要投影平均总Token为7773、平均总请求耗时42.092秒。必要投影Token减少约8.5%，耗时增加约2.6%，本批次不支持速度收益结论。
- **设计结论**　工具成功和验收证据可以由运行时回执稳定重建，模型没有按要求返回证据时仍不会阻塞确定性评分。输出摘要只作为`tool_output_sha256`，不会冒充文件版本哈希。
- **适用边界**　当前桥接还未强制接入Web、Subagent和Goal检查点。该批次原始摘要顶层验收描述沿用了前一夹具文字，实际评分使用代码中的三项运行时证据，后续夹具需修正元数据并继续测父Goal合并率、长尾Token和跨模型接管。

### 2026-12-28　Goal JSON写失败后能否在新进程安全恢复？

定位　[持久Goal回归](../../harness/verification/tests/test_goal_durable.py) · [DurableGoalRunner](../../harness/src/oi_core/goal_durable.py) · [GoalController](../../harness/src/oi_core/goal.py)

- **原始问题**　Goal JSON与SQLite task不是同一个事务。若task已提交而Goal快照写失败，进程重启可能把旧Goal误当成可继续执行的状态。
- **复用与位置取舍**　复用现有`_goal_state_write_failure`、`commit_task_turn(..., "needs_reconciliation")`和`_resume_gate`，只补跨进程回归，不另造双写账本或伪两阶段提交。
- **设计决策**　故障发生时保留旧JSON，SQLite task降为`needs_reconciliation`。新Controller恢复先做Goal与task状态对账，发现未决状态就返回`needs_reconciliation`且不构造adapter runtime。再次恢复保持同一generation和checkpoint。
- **消融证据**　新增测试注入Goal写失败后创建两个全新的Controller。首个恢复不调用runtime，第二次恢复仍不调用runtime，task generation和checkpoint均保持不变。`test_goal_durable.py`共59项、架构检查7/7通过。
- **适用边界**　这证明的是失败后的可恢复对账和幂等性，不是跨文件原子事务证明。SQLite WAL sidecar复制期间的持续并发写入、断电时序和Web多进程抢占仍未覆盖。

### 2026-12-28　外部task_budget是否真的约束Goal运行时？

定位　[DurableGoalRunner预算合并](../../harness/src/oi_core/goal_durable.py) · [Goal预算回归](../../harness/verification/tests/test_goal_durable.py)

- **原始问题**　外部`task_budget`会写入任务账本，但此前只有`GoalSpec.max_tokens`会初始化运行时`RequestAttemptBudget`。当GoalSpec没有token上限时，适配器可能收到`None`，外部任务预算没有实际强制力。恢复路径也只限制GoalSpec上限，可能突破外部上限。
- **复用与位置取舍**　继续复用`RequestAttemptBudget`和现有恢复快照，不新建预算状态机。只在`DurableGoalRunner`初始装配和`_GoalTaskBridge._restore_request_budget`共同入口取快照、GoalSpec与外部task_budget的非空最小值。
- **设计决策**　初始运行同时合并`max_attempts`和`max_tokens`。恢复时再次把快照上限与外部上限取最小值，已使用计数原样保留。没有任何上限时保持`request_budget=None`。
- **消融证据**　`GoalSpec.max_tokens=None`且外部`max_tokens=1`时，适配器收到1 token上限并以`budget_exhausted/model_tokens`终止。快照上限10、恢复外部上限4时，适配器只收到4且在达到上限后终止。`test_goal_durable.py`61项、运行时预算15项、TaskDriver22项加4个子测试、架构检查7/7通过。
- **适用边界**　尚未用真实provider测量外部Goal预算，只证明SDK预算对象和恢复门的强制关系。快照已使用Token已经超过新的外部上限时保持原有计数语义，未新增截断或回退策略。

### 2026-12-28　配置Goal预算时能否被旧适配器绕过？

定位　[DurableGoalRunner预算门](../../harness/src/oi_core/goal_durable.py) · [预算回归](../../harness/verification/tests/test_goal_durable.py)

- **原始问题**　运行时预算对象虽然会在符合签名的适配器中生效，但旧适配器若不声明`request_budget`，此前仍会被构造并执行，正数Token上限因此可能被静默绕过。
- **复用与位置取舍**　复用已有`RequestAttemptBudget`和`_accepts_request_budget`反射检查，把约束放在Goal到TaskAdapter的共同装配入口，不新造运行时代理或事后拦截器。
- **设计决策**　只要Goal或外部任务预算形成非空预算，适配器必须显式接受`request_budget`，否则在构造runtime前失败并写入`adapter_error`。没有预算时保持旧适配器兼容，已有预算适配器继续收到同一个对象。
- **消融证据**　带`max_tokens=1`的普通旧适配器构造次数为0且不执行runtime，结果为`failed/adapter_error`；无预算的同一旧适配器仍完成并执行一次；预算适配器原有预算耗尽回归保持通过。定向Goal、运行时预算和TaskDriver共100项、架构检查7/7通过。
- **适用边界**　这是SDK装配层失败闭锁，不等于provider本身一定遵守Token上限。快照缺失累计用量和SQLite账本预算归一化仍需独立修复与验证。

### 2026-12-28　Goal账本是否记录了真正生效的Token上限？

定位　[DurableGoalRunner预算装配](../../harness/src/oi_core/goal_durable.py) · [账本预算回归](../../harness/verification/tests/test_goal_durable.py)

- **原始问题**　GoalSpec与外部`task_budget`会分别参与运行时预算合并，但SQLite任务账本此前保留外部原值。GoalSpec上限10、外部上限100时，运行时只允许10，账本却记录100，恢复和审计口径不一致。
- **复用与位置取舍**　复用已有`_min_non_none`和`DurableGoalRunner.task_budget`，在Goal共同装配入口一次归一化。`_resume_gate`和`_GoalTaskBridge`继续读取同一份预算，不新增第二个账本转换层。
- **设计决策**　`max_tokens`只在有效非空最小值存在时回写到账本；没有任何上限时保持原有键形态和兼容行为。其他预算字段不改变。
- **消融证据**　GoalSpec10/外部100、GoalSpec10/外部None、仅外部4三组均让请求预算、运行器预算和SQLite账本一致；恢复门创建阻塞任务时也记录10。Goal、运行时预算和TaskDriver共104项、架构检查7/7通过。
- **适用边界**　本修复只统一账本与运行时的Token上限，不处理快照缺少`attempts_used`或`tokens_used`时的累计预算恢复风险，该风险仍需独立失败闭锁。

### 2026-12-28　损坏预算快照能否把累计用量清零后继续执行？

定位　[Goal恢复边界](../../harness/src/oi_core/goal_durable.py) · [跨进程预算回归](../../harness/verification/tests/test_goal_durable.py)

- **原始问题**　通用checkpoint存储为了兼容历史快照，会把缺失或非法的累计计数折算为0。Goal恢复若直接使用这个折算结果，有限Token预算在跨进程重启后可能重新获得全部额度。
- **复用与位置取舍**　保留通用`CheckpointMixin`的历史兼容口径，只在Goal到TaskDriver的共同边界检查原始checkpoint预算。不新增全局checkpoint版本或第二套预算账。
- **设计决策**　有限`max_tokens`必须伴随严格非负整数`tokens_used`，有限`max_attempts`必须伴随`attempts_used`或`request_attempts`。缺失、`None`、`bool`、负数或非整数都进入`needs_reconciliation/budget_snapshot_incomplete`，不构造适配器runtime。恢复前先做同一检查，避免TaskDriver先推进generation。
- **消融证据**　真实SQLite回归先运行到`tokens_used=2`，再删除checkpoint中的`tokens_used`。新Controller返回`needs_reconciliation/budget_snapshot_incomplete`，适配器构造次数为0，task状态变为`needs_reconciliation`且generation保持不变。完整快照恢复回归仍通过。Goal、运行时预算和TaskDriver共105项、架构检查7/7通过。
- **适用边界**　这里只处理Goal恢复边界，通用checkpoint仍允许无上限历史快照按0兼容。多进程Goal执行租约尚未接入，当前并发副作用隔离仍是后续缺口。
- **执行说明**　本轮曾尝试由Codex CLI落笔，但执行器初始化和网络检索连续阻塞，未产生代码改动；最终依据已完成只读审计和既有备份做了同样范围的最小补丁，并独立复核全部定向测试。

### 2026-12-28　同一个Goal的两个进程会不会同时执行副作用？

定位　[DurableGoalRunner](../../harness/src/oi_core/goal_durable.py) · [Goal租约回归](../../harness/verification/tests/test_goal_durable.py) · [SQLite运行租约](../../harness/src/oi_core/storage/_core.py)

- **原始问题**　SQLite事务和task generation只能保护单次提交。两个进程首次看到同一generation时都可以进入runtime，已有Goal快照冲突只能在副作用执行后发现，无法阻止重复工具调用。handle_skip路径也没有runtime自带的运行租约。
- **复用与位置取舍**　复用现有`SQLiteRuntimeStore.try_acquire_run_lease/release_run_lease`及`SessionLeaseRegistry`文件锁，在`DurableGoalRunner`外层包装整个Goal运行，不新增锁表、线程锁或第二套调度器。无租约能力的测试桩继续保持旧兼容。
- **设计决策**　租约键固定为`goal:{session_id}:{goal_id}`。获取失败时在读取Goal状态和创建task之前返回`paused/goal_lease_busy`，不落盘、不调用适配器、不执行runtime。获取成功后递归进入原有run体，finally无条件释放，覆盖多beat、handle_skip和异常路径。
- **消融证据**　预占同一Goal租约时，runner不创建task、不写Goal JSON且适配器构造次数为0；释放后同一runner可以正常完成。适配器构造失败后租约仍可再次获得。Goal、运行时预算和TaskDriver共107项、架构检查7/7通过。底层SQLite跨进程租约测试另有2项通过。
- **适用边界**　本次回归在同一进程预占租约，依赖的OS文件锁跨进程语义由现有存储租约测试覆盖。`goal_lease_busy`是暂态暂停结果，调用方应在租约释放后重试，不应把它当作证据对账失败。
- **执行说明**　本轮实现代理的Codex CLI长时间无输出并被停止，未产生代码改动；最终依据Astra只读并发复现和现有租约契约做最小包装，并独立通过定向测试。

### 2026-12-28　Web Goal状态是否会吞掉预算和对账语义

定位　[harness/tools/web_chat/server.py](../../harness/tools/web_chat/server.py) · [Web Goal回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　Web会话收到`budget_exceeded`或`needs_reconciliation`后，Goal投影统一变成`failed`，恢复和对账结果只出现在普通状态流，Goal-only SSE无法完整表达控制面状态。
- **复用与位置取舍**　复用现有`ChatSession`、`EventHub`和`goal.json`投影，只补充状态映射和事件投影，不在Web层另造DurableGoalRunner或第二套恢复状态机。
- **设计决策**　预算超限、需要对账和租约忙分别保留为Goal状态，并映射到预算、对账和租约阶段。恢复和对账结果统一发布为有界的`goal_recovery_result`事件，新增状态事件进入Goal-only SSE白名单。
- **消融证据**　删除状态映射时同一回归会把预算和对账状态重新吞成`failed`。保留映射后，两个状态及其原因、阶段和Goal事件均可从Hub快照复算。Web Goal、持久化和基础Web测试共104项通过，2项跳过，4个子测试通过，架构检查7/7通过。
- **适用边界**　Web Goal仍未绑定`DurableGoalRunner`，真实SVIP请求也尚未经过`/api/goal`进入Goal账本。本次只闭合Web状态可观测性，后续需要继续完成共享Goal控制链和真实SVIP五次恢复验证。
- **执行说明**　本轮先尝试由Codex CLI落笔，执行器长时间无产出，未形成文件修改。随后依据只读审计和现有备份完成同范围最小补丁，并独立复核测试。

### 2026-12-28　Web Goal是否记录了可复核的执行配置

定位　[harness/tools/web_chat/server.py](../../harness/tools/web_chat/server.py) · [Web Goal回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　真实SVIP普通会话虽然能请求成功，但Web Goal快照只保存目标和运行状态，无法判断模型来源、Prompt profile是否配置以及请求预算是否进入了Goal证据面。
- **复用与位置取舍**　复用已有`PromptProfile`契约和`goal.json`有界投影，在`ChatSession`构造和Goal启动的共同入口生成`execution`对象，不把base URL、API key或原始上下文写入快照。
- **设计决策**　`execution`只保存provider来源、模型名、Prompt profile序列化值、profile状态、白名单预算字段和`budget_enforced`标记。当前Web普通路径尚未接入`DurableGoalRunner`，所以预算标记保持为false，避免把配置记录冒充强制执行。
- **消融证据**　移除execution投影时，Goal JSON无法复算profile和预算。保留后，配置、哈希和预算可从HTTP返回与goal.json重建，密钥字符串不会进入快照。Web Goal、持久化和基础Web测试共105项通过，2项跳过，4个子测试通过。
- **适用边界**　这一步只证明配置证据投影，不证明预算已强制，也不证明真实SVIP请求已经经过DurableGoalRunner。下一步仍需接入薄TaskAdapter桥接和真实五次/api/goal验证。

### 2026-12-28　Web Goal是否真正进入共享DurableGoal控制链

定位　[Web Goal桥接](../../harness/tools/web_chat/goal_bridge.py) · [Web Goal装配](../../harness/tools/web_chat/server.py) · [桥接回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　此前`/api/goal`只调用普通`start_run`，Goal状态、SQLite任务代次、租约和预算没有共同控制面。真实SVIP Web探针只能证明普通会话成功，不能证明Goal可恢复。
- **复用与位置取舍**　新增一个薄`WebGoalTaskAdapter`，复用`GoalController`、`DurableGoalRunner`、`SQLiteRuntimeStore`和现有`ChatSession._runtime`。普通`/api/chat`路径保持不变，不在Web层再造循环、账本或租约。
- **设计决策**　每个Goal beat只装配一个已有`AgentRuntime`。首个beat使用原始Goal输入，后续beat使用受控续接语句。`request_budget`由DurableGoalRunner传入runtime。模型返回`completed`时不直接判定Goal完成，而是进入`paused/awaiting_verification`，等待确定性验收。租约忙、预算耗尽、待审批和对账状态沿用内核语义。
- **消融证据**　移除桥接时，Goal启动不会创建`goal-state.json`或SQLite task，也无法在同一request_id下恢复代次。保留桥接后，Web Goal启动创建共享任务账本和Goal状态快照，租约预占时不构造runtime，普通模型完成时安全停在验证阶段。Goal、Web和持久化回归共177项通过，2项跳过，4个子测试通过，架构检查7/7通过。
- **适用边界**　当前桥接已经进入真实Web调用链，但尚未用真实SVIP经`/api/goal`完成五次重复验证，也没有接入确定性验收器、Prompt profile强制校验或工程师子代理隔离。未把这些能力写成已完成。
- **执行说明**　本轮先由Astra只读审计确定复用边界，再由主进程完成最小桥接和回归。未将未产生的Codex CLI输出或模拟结果当作真实证据。

### 2026-12-28　真实SVIP是否能经过Web Goal并留下可复算证据

定位　[真实五次摘要](../../_temp/web-goal-svip-deepseek-v4.1-flash-1214-20261228-041202/summary.json) · [Web Goal桥接](../../harness/tools/web_chat/goal_bridge.py) · [Web Goal回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **实验口径**　固定`deepseek-v4.1-flash-1214`、同一无工具任务、同一Prompt profile、同一`max_tokens=4096/max_attempts=2`预算，Web `/api/goal`连续运行5次。每次保存Goal JSON、Durable task记录、runtime.db、事件类型、输入输出Token和墙钟耗时。
- **真实结果**　5/5请求经过Web Goal并到达真实SVIP。5/5进入`paused/awaiting_verification`，没有把模型返回直接判成完成。输入Token均为1792，输出Token分别为22、34、4、4、18，墙钟耗时分别为3.386、2.933、2.879、2.479、2.427秒。Durable task均保留为`running`，等待后续确定性验收或显式恢复。
- **预算消融**　同一夹具把`max_tokens`降为512后，5/5进入`budget_exceeded/model_tokens`，说明预算已实际传入runtime并被内核阻止继续执行。该批次摘要在`_temp/web-goal-svip-deepseek-v4.1-flash-1214-20261228-041100/summary.json`。
- **设计结论**　Web Goal、SQLite task、真实SVIP和Token预算已经形成一条可观测链路。`paused/awaiting_verification`是有意保留的安全边界，不能把它计作任务完成率。
- **适用边界**　本次任务没有工具调用，没有验证工程师权限投影、确定性验收器、跨进程恢复或上下文接管。真实SVIP证据保存于`_temp`，不进入提交。

### 2026-12-28　前端是否能反映真实Goal控制面状态

定位　[Web页面](../../harness/tools/web_chat/page.py) · [页面回归](../../harness/verification/tests/test_web_chat.py)

- **原始问题**　后端已经发出`goal_state`、`goal_runner_result`、恢复结果和预算状态，但页面只消费通用运行事件，顶部状态、状态JSON和日志面板看不到Goal阶段与原因。
- **复用与位置取舍**　复用现有EventSource、事件列表和状态JSON，只增加一个Goal状态投影函数和顶部状态徽标，不新建第二条SSE连接或独立前端状态机。
- **设计决策**　页面消费Goal状态、恢复结果、租约忙、预算超限和对账事件。徽标标题保留目标、阶段、原因和可恢复性，状态JSON同步保存Goal投影，事件列表保留原始事件摘要。
- **消融证据**　移除`renderGoalState`时，真实Goal事件仍可到达浏览器但无法在顶部或状态JSON呈现。保留后，页面源码回归命中全部Goal事件标记，Web页面和Goal接口测试共106项通过，2项跳过，4个子测试通过。
- **适用边界**　本次只验证页面的事件投影和源码契约，没有替代真实浏览器布局测试，也没有实现Goal操作按钮或工程师权限可视化。浏览器端仍需用真实SSE和窄屏布局继续验证。

### 2026-12-28　Goal恢复是否会重复首轮用户意图

定位　[Web Goal桥接](../../harness/tools/web_chat/goal_bridge.py) · [恢复回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　新的Goal代次恢复时，桥接器默认把原始prompt再次作为首轮输入，可能重复用户意图并增加Token，还会让恢复语义脱离已有检查点。
- **复用与位置取舍**　复用`DurableGoalRunner`传入的resume标志和现有runtime装配，只在`WebGoalTaskAdapter`保留首beat开关，不新增恢复循环或消息账本。
- **设计决策**　首次启动发送原始任务，恢复启动直接发送受控续接语句，同时把Durable Goal context注入当前runtime。普通聊天路径继续使用原有输入。
- **消融证据**　恢复桥接单测确认`first_beat=False`时不会出现原始prompt，只发送续接语句。Goal Durable和Web Goal回归共80项通过。
- **适用边界**　该修复只处理恢复输入的重复问题，仍未证明跨进程实际中断后能自动重建模型缓存，也未接入Provider缓存句柄迁移。

### 2026-12-28　Web Goal恢复动作是否真的续上Durable代次

定位　[Web恢复桥接](../../harness/tools/web_chat/server.py) · [跨会话恢复回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　`/api/goal recover`此前只处理普通会话的中断状态，恢复后没有重新进入Goal Runner。同一Goal的`goal-state.json`和SQLite task可能停在不同的控制面。
- **复用与位置取舍**　复用`recover_session`、`GoalController.run_durable`和稳定的`request_id`，在恢复动作满足条件时调用已有`_start_durable_goal(resume=True)`。`needs_reconciliation`仍然禁止自动继续。
- **设计决策**　跨会话恢复会先完成会话级恢复，再以原Goal目标和预算重建薄桥接，TaskDriver负责续代。恢复成功后页面状态进入running，模型beat结束后再次停在等待确定性验收的paused状态。
- **消融证据**　两个ChatSession先后打开同一workspace时，恢复动作使同一request_id的task generation从1变为2，且没有重复首轮输入。加入恢复桥接后，Goal、Web、持久化回归共180项通过，2项跳过，4个子测试通过，架构检查7/7通过。
- **适用边界**　测试覆盖的是正常退出后新进程续代，不等于断电时Goal JSON和SQLite同时原子提交。待对账、真实工具副作用和多进程同时恢复仍需单独验证。

### 2026-12-28　真实SVIP Web Goal工具闭环是否能稳定收束

定位　[严格工具五次摘要](../../_temp/web-goal-svip-tool-tool-deepseek-v4.1-flash-1214-20261228-042209/summary.json) · [审批阻塞摘要](../../_temp/web-goal-svip-tool-tool-deepseek-v4.1-flash-1214-20261228-042107/summary.json) · [预算阻塞摘要](../../_temp/web-goal-svip-tool-tool-deepseek-v4.1-flash-1214-20261228-042006/summary.json)

- **实验口径**　固定真实`deepseek-v4.1-flash-1214`、同一`read_file README.md`任务、同一Prompt profile和`max_tokens=4096/max_attempts=4`预算，Web Goal连续运行5次。
- **真实结果**　5/5只发生一次`read_file`，工具授权、启动、完成和批次摘要事件均存在，5/5进入`paused/awaiting_verification`。输入Token为3696、3696、3696、3696、3742，输出Token为148、187、127、113、131，墙钟耗时为6.764、6.509、7.314、5.750、5.952秒。没有把模型自述当作完成判定。
- **安全消融**　同一工具任务在`max_attempts=2`下五次均进入`budget_exceeded/request_attempts`，每次已出现两次工具调用。把预算提高到6后，模型追加`list_dir`和`bash`，五次均因未授权副作用进入`waiting_approval`。这说明预算和审批边界都在真实链路中生效。
- **设计结论**　Web Goal当前可以把真实SVIP、工具事件、审批停机、预算停机、SQLite task和Goal暂停状态放到同一条可追溯链路。工具成功仍需确定性验收器才能转成Goal完成。
- **适用边界**　本批次只验证单个只读工具和审批边界，未覆盖多工具并行、工程师路径隔离、跨模型缓存接管和人工验收后的completed状态。原始日志只保存在`_temp`，未进入提交。

### 2026-12-28　Web Goal投影是否会落后于Durable状态

定位　[Web Goal投影](../../harness/tools/web_chat/server.py) · [Durable结果](../../harness/src/oi_core/goal_durable.py) · [投影回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　真实SVIP运行中，`goal-state.json`已经有beat、checkpoint和task绑定，但Web`goal.json`仍保留旧的零值投影。进程崩溃或重启后，这种错位会掩盖真正的恢复位置。
- **复用与位置取舍**　复用`DurableGoalRunner._result`的公开字段，在Web桥接完成处一次性回填，不读取runtime原始工具输出，也不建立第二份task账本。
- **设计决策**　Web Goal投影新增`task_id`、`task_status`和`task_generation`，并同步Durable返回的beat、checkpoint和task绑定。字段严格做类型归一化，缺失值保持安全空值。
- **消融证据**　未同步时真实摘要对应的两份JSON出现beat_count和checkpoint差异。同步后Fake runtime回归能从`goal.json`复算同一beat和task generation。Goal、Web和持久化回归共83项通过，架构检查7/7通过。
- **适用边界**　这是投影一致性修复，不是跨文件事务。若进程在Durable写入和Web投影之间崩溃，下一步仍需用启动时对账和显式`needs_reconciliation`处理残留差异。

### 2026-12-28　新进程启动时能否修复Web Goal投影漂移

定位　[启动对账](../../harness/tools/web_chat/server.py) · [跨进程投影回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　Durable Goal和SQLite task已经前进时，Web`goal.json`可能仍是旧的beat、checkpoint和task绑定。单独读取UI投影会误报恢复位置。
- **复用与位置取舍**　启动时复用`goal-state.json`、`SQLiteRuntimeStore.task_by_request`和现有有界Goal投影，只做同一Goal的字段回填，不把UI JSON提升为第二权威账本。
- **设计决策**　新进程读取Durable状态和task代次，若它们不落后于UI投影，就同步beat、checkpoint、task id、task状态和task generation。task进入`needs_reconciliation`时，UI直接显示对账状态。Durable状态损坏或目标不一致时保持原投影并等待显式恢复。
- **消融证据**　先完成真实桥接，再故意把`goal.json`改回零步和空task字段。新ChatSession启动后能从`goal-state.json`与SQLite恢复beat=1、task generation=1和task状态。相关Goal、Web和持久化回归共84项通过，架构检查7/7通过。
- **适用边界**　这解决的是启动后的投影修复，不是两个文件的同事务写入。若Durable状态本身写失败，仍由SDK的`needs_reconciliation`闭锁处理，Web层不能自动猜测缺失证据。

### 2026-12-28　Goal何时才允许从paused进入completed

定位　[Web Goal验收桥接](../../harness/tools/web_chat/goal_bridge.py) · [验收回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　真实SVIP和工具调用完成后，模型运行状态只能说明请求结束，不能说明用户验收标准已经满足。若直接映射completed，会把模型自述当作证据。
- **复用与位置取舍**　复用`GoalDecision`的`verified`和`evidence_refs`字段，在Web桥接处增加可选`goal_verifier`注入。不新增评分状态机，不从模型文本猜测验收结果。
- **设计决策**　没有验收器或验收器没有返回明确证据时，Goal保持`paused/awaiting_verification`。只有验收器返回`verified=true`且至少一个证据引用时，才写入`completed`和证据引用。验收器异常按未验证处理。
- **消融证据**　移除验收器时Fake runtime保持paused。注入确定性验收器后同一运行进入completed，并把`host:response:1`写入Goal证据。Goal、Web和持久化回归共85项通过，架构检查7/7通过。
- **适用边界**　当前Web HTTP入口没有自动生成验收器，真实SVIP工具批次仍按未验证处理。后续应把Binary Grading和文件哈希、测试命令回执等确定性证据接入该注入点。

### 2026-12-28　Goal是否把工程师契约投影成最小闭环

定位　[GoalController](../../harness/src/oi_core/goal.py) · [契约回归](../../harness/verification/tests/test_goal.py)

- **原始问题**　IntentSlice、EngineerTaskEnvelope和ContextHandoff各自已有校验，但Goal只保存字符串引用，适配器没有一个可信入口同时检查目标、代次、哈希和交接绑定。工程师若直接收到Goal全文，稀疏意图边界也无法成为执行约束。
- **复用与位置取舍**　复用三个现有值对象的构造校验和`IntentSlice.sparse_projection()`，在Goal控制层增加不可变`GoalContractBundle`。Goal JSON仍只保存`intent_hash`、`envelope_hash`和`handoff_id`，不复制原始输出或供应商缓存内容。
- **设计决策**　`GoalSpec.contract_bundle`在装配时验证Goal、代次和交接哈希。显式声明`engineer_context`参数的适配器才会收到只含意图投影、工具/路径白名单、Binary Rubric和交接公共元数据的上下文，旧适配器继续使用原有Goal上下文。
- **消融证据**　不提供bundle时旧Goal测试保持通过。提供bundle后，授权范围和Rubric能进入工程师投影，`RAW_TOOL_OUTPUT`与`cache_handle`不会进入投影，目标或代次不一致以及交接意图哈希不一致都会在装配阶段失败。Bundle模式不给适配器完整`goal_context`，不接受`engineer_context`的旧适配器会fail closed。Goal与契约定向回归119项通过，20个子测试通过，架构检查7/7通过。
- **适用边界**　这一步只完成契约绑定和稀疏投影，尚未让Web自动生成Envelope，也未接入Astra/Fable并行工程师、BinaryGrade落账、80%压缩触发或Provider缓存句柄复用。真实SVIP只证明现有Web Goal链路，不能把本步写成多工程师能力。

### 2026-12-28　Binary Grade能否成为Goal完成门

定位　[GoalController](../../harness/src/oi_core/goal.py) · [BinaryGrade契约](../../harness/src/oi_core/engineer_envelope.py) · [Goal回归](../../harness/verification/tests/test_goal.py)

- **原始问题**　请求结束、工具返回或模型自述都不能单独证明小闭环已经满足验收。只依赖`GoalDecision.verified`会把执行结果误当成验收结果。
- **复用与位置取舍**　复用`BinaryGrade.from_envelope`的全量Rubric覆盖、证据门和哈希校验，不新建第二套评分状态机。GoalState只保存受控的`last_grade`，不保存原始工具输出。
- **设计决策**　契约模式下，Grade必须与当前Envelope的task、Goal、代次、Rubric哈希完全一致。`accepted`之外的Grade进入`needs_reconciliation`。即使Grade accepted，IntentSlice还必须是`verified`、有证据且没有未解决项，Goal才允许从completed请求写入completed。
- **消融证据**　删除Grade时，同一verified IntentSlice只能停在`needs_reconciliation/binary_grade_required`。注入全量证据的确定性Grade后，Goal完成并可恢复`last_grade`。rejected Grade不能完成。Goal定向回归30项通过，20个子测试的契约回归保持通过。
- **适用边界**　当前Grade仍由可信适配器或确定性验证器注入，Web HTTP入口尚未自动生成Grade。模型自评、普通文本响应和单次工具成功都不会被自动升级为accepted。跨文件Goal JSON与SQLite的原子一致性仍依赖现有对账机制。

### 2026-12-28　Binary Grade恢复快照是否可被手工改成completed

定位　[Goal恢复校验](../../harness/src/oi_core/goal.py) · [恢复反例回归](../../harness/verification/tests/test_goal.py)

- **原始问题**　只校验`last_grade`自身的哈希还不够。攻击者或损坏写入可能把状态改成`completed`，让恢复逻辑在看到终态后直接返回，绕过accepted Grade和已验证Intent门。
- **设计决策**　Bundle模式恢复`completed`时强制检查accepted Grade、task/Goal/代次和Envelope哈希、verified Intent、有证据且无未解决项。Grade证据引用沿用Goal快照的数量和单项1024字符上限，超限直接拒绝构造。
- **消融证据**　把已落盘快照的`last_grade`置空并保留`completed`会被恢复拒绝。超长Grade证据无法进入GoalState。核心与契约回归124项通过，20个子测试通过，架构检查7/7通过。
- **适用边界**　这是单个Goal JSON的恢复门，不能证明Goal JSON与SQLite跨文件原子提交。两者不一致仍由现有`needs_reconciliation`和启动对账处理。

### 2026-12-28　Web工程师接入是否会泄漏完整会话

定位　[Web Goal桥接](../../harness/tools/web_chat/goal_bridge.py) · [Web Goal会话](../../harness/tools/web_chat/server.py) · [桥接回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　Goal已经能接收可信Bundle，但Web桥接器此前总是复制完整`session.messages`。即使控制层生成了稀疏Intent，工程师仍可能看到顾问掌握的全局历史。
- **复用与位置取舍**　复用现有`WebGoalTaskAdapter`、`GoalController`和`ChatSession._runtime`，只增加可信`GoalContractBundle`注入和`engineer_context`参数，不新增Web循环或第二份消息账本。
- **设计决策**　带Bundle的Web Goal由控制层传入工程师稀疏上下文。桥接器在该模式只建立一条包含当前闭环的系统消息，不复制完整会话历史。没有Bundle的普通Web Goal继续保持原路径。
- **消融证据**　带有`GLOBAL GOAL`历史的夹具在工程师运行消息中只留下`task_id`和当前投影，完整历史被排除。Web Goal与恢复回归16项通过，核心架构检查7/7通过。
- **适用边界**　当前HTTP入口没有让用户提交任意Bundle，Bundle必须由可信宿主注入。Astra/Fable模型选择、工具白名单在Broker的强制过滤和真实多工程师并行仍未接线。

### 2026-12-28　Durable桥接是否真的把稀疏上下文交给工程师

定位　[Durable Goal桥接](../../harness/src/oi_core/goal_durable.py) · [Web工程师桥接](../../harness/tools/web_chat/goal_bridge.py) · [Web契约回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　Web桥接已经要求Bundle模式必须提供`engineer_context`，但Durable Goal桥接仍只传`goal_context`。因此真实执行在构造runtime前被适配器拒绝，外层只能看到`adapter_error`，稀疏上下文契约没有进入实际执行链。
- **复用与位置取舍**　复用`GoalController.engineer_context()`和已有`WebGoalTaskAdapter`，只在`_GoalTaskBridge.build_runtime`按Bundle分支选择参数，不改TaskDriver循环、Web消息账本或普通Goal路径。
- **设计决策**　Bundle模式显式传入工程师投影并将完整`goal_context`置空。无Bundle模式继续传完整Goal上下文。这样完整工程全貌仍由顾问控制，Durable层不会把全局上下文误送给工程师。
- **消融证据**　修复前同一Bundle+verifier夹具在beat=0时以`adapter_error`失败。修复后该夹具进入`completed`并落下BinaryGrade，相关3个Web契约用例通过，Goal、Durable和Web持久化回归104项通过。
- **适用边界**　本修复只证明参数投影和单工程师闭环可达，未证明Astra/Fable真实角色路由、多工程师并行、工具白名单强制过滤、80%上下文接管或Provider缓存复用。

### 2026-12-28　契约缺失或具体证据出现时是否仍能安全恢复

定位　[Web恢复闭锁](../../harness/tools/web_chat/server.py) · [证据引用归一化](../../harness/src/oi_core/engineer_envelope.py) · [安全回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　缺少Bundle的进程重启原本会先标成`needs_reconciliation`，随后又可能被Durable的`paused`或`completed`投影覆盖。UI`goal.json`也不是权威账本，手工清掉绑定字段可能让恢复重新读取完整会话。另一个问题是Web verifier返回`tool_success:tool:call`时，展示匹配支持前缀而评分门只认精确字符串。
- **复用与位置取舍**　以Durable`goal-state.json`中的契约哈希作为恢复事实来源，复用已有`_goal_result`统一拒绝`resume`、`recover`和审批恢复入口。证据匹配抽成`evidence_ref_satisfies`，核心工具证据和Web Grade共用同一规则。
- **设计决策**　Bundle缺失时强制保持`needs_reconciliation/reinject_contract_bundle`，不受Durable终态覆盖，也不允许审批路径用完整journal继续运行。Web装配时强制Envelope task_id与桥接TaskDriver task_id一致。Intent/Envelope generation继续表示控制代次，TaskDriver generation保持独立，避免恢复时误把正常新代次判成契约损坏。
- **消融证据**　篡改`goal.json`绑定字段后，新进程仍从Durable哈希恢复闭锁；缺Bundle的resume、recover和approve均被拒绝。具体调用证据能补入规范rubric引用并通过BinaryGrade。相关Web、Goal、Durable和Envelope回归138项通过，架构检查7/7通过。
- **真实SVIP边界**　对齐契约的`deepseek-v4.1-flash-1214`五次真实运行均进入真实预算或模型工具错误路径，没有出现`adapter_error`。`max_attempts=2`批次5/5触发请求预算，`max_attempts=4`批次主要触发模型Token预算，另有一次模型重复读取不存在的夹具文件。该批次证明了桥接可达和预算闭锁，不能宣称模型完成率提升。

### 2026-12-28　Web API是否能反映真实BinaryGrade而不是只显示completed

定位　[Web Goal投影](../../harness/tools/web_chat/server.py) · [Web契约回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　核心`GoalState`已经持久化`last_grade`，但Web`goal.json`、`GET /api/goal`和Goal-only SSE只投影状态、步数和证据引用，用户看不到rubric分数、Grade状态和哈希。进程重启后Web投影还会丢掉这些验收信息。
- **复用与位置取舍**　复用`BinaryGrade.from_dict().to_dict()`作为唯一安全序列化入口，在Web投影层读取权威`journal/goal-state.json`，不改核心Goal状态机，不复制原始模型或工具输出，也不创建第二份账本。
- **设计决策**　Goal快照和终态`goal_state`事件新增受限`last_grade`字段，包含task/Goal/generation、Envelope和rubric哈希、逐项0/1分数、证据引用、authority和status。持久化Grade损坏时清空投影并进入`needs_reconciliation`，不会把旧UI缓存当成有效完成证据。
- **消融证据**　没有该投影时，completed只能看到状态，无法从Web复算Grade。加入投影后，Bundle verifier完成、重启恢复、损坏Grade和损坏Durable文件闭锁四个用例均通过。Web、Goal、Durable和Envelope相关回归共141项通过，架构检查7/7通过。
- **适用边界**　本步只补安全投影和重启后的当前快照。Goal SSE仍主要依赖进程内EventHub，跨进程旧事件回放、每个beat的持久事件流和SQLite与Goal JSON跨文件原子提交仍未实现。真实SVIP批次证明过预算与桥接路径，未证明模型完成率提升。

### 2026-12-28　跨文件不一致时能否给出可审计的对账证据

定位　[Durable Goal恢复](../../harness/src/oi_core/goal_durable.py) · [对账回归](../../harness/verification/tests/test_goal_durable.py)

- **原始问题**　Goal JSON与SQLite task账本各自具备原子写入，但跨文件提交仍有崩溃窗口。已有恢复逻辑会闭锁为`needs_reconciliation`，返回结果却只有状态和原因，无法直接看出Goal/task的代次、状态和checkpoint差异。
- **复用与位置取舍**　复用现有`_resume_gate`、task binding和`needs_reconciliation`状态，不新建事务、表或第二套恢复循环。只在Durable结果上增加一个有界`reconciliation_evidence`对象。
- **设计决策**　对账证据包含Goal ID、task ID、Goal/task generation、Goal/task status、checkpoint_ref和固定原因。文本字段有长度上限，不包含模型回复、工具输出、凭据或未验证推断。状态决策仍保持原有fail-closed，冲突时不调用runtime、不覆盖terminal task。
- **消融证据**　没有该字段时，task generation mismatch只能看到`task_binding_mismatch`。加入后可直接复算冲突双方和checkpoint。已有“SQLite task已提交、Goal JSON写入前收到KeyboardInterrupt”的崩溃夹具现在也验证同一证据门，相关Goal/Durable/Web持久化回归保持通过，架构检查7/7通过。重复恢复仍保持闭锁，不自动推断completed。
- **适用边界**　这只是跨文件冲突的可观测证据，不是跨文件原子提交。当前仍需后续设计单一SQLite事务内的提交意图或确定性对账标记，才能减少而不是隐藏崩溃窗口。

### 2026-12-28　Web进程重启后只剩Durable快照时能否恢复Goal首帧

定位　[Web Goal加载](../../harness/tools/web_chat/server.py) · [持久化回归](../../harness/verification/tests/test_web_goal_persistence.py)

- **原始问题**　Goal SSE和`GET /api/goal`依赖派生的`journal/goal.json`。如果进程崩溃后只留下权威`goal-state.json`，新`ChatSession`不会建立Goal对象，首帧和状态查询都为空。
- **复用与位置取舍**　复用现有`_load_goal_snapshot`、`_reconcile_goal_projection`和`GoalState.to_dict()`字段，把`goal-state.json`作为缺失或损坏UI投影时的只读回退来源，不创建第二份状态机或事件账本。
- **设计决策**　回退只接受有Goal ID、目标、验收、状态和非负计数器的结构。UI投影缺失或Goal节点损坏时可从Durable恢复。Durable JSON、类型或必需字段损坏时直接拒绝加载，不启动模型运行。已有Bundle缺失的`needs_reconciliation`闭锁优先级不变。
- **消融证据**　移走`goal.json`时旧实现首帧为空。加入回退后能恢复Goal状态、checkpoint和证据引用。缺失缓存、损坏缓存、损坏Durable三类夹具与原有Web Goal回归共28项通过，架构检查7/7通过。
- **适用边界**　此步保证重启后的当前快照可见，不提供跨进程历史事件回放。Goal SSE仍主要依赖内存EventHub，旧cursor的中间事件和SQLite与Goal JSON的跨文件原子提交仍未完成。

### 2026-12-28　Web桥接是否会丢掉顾问下发的工程师边界

定位　[Web子代理桥接](../../harness/tools/web_chat/subagents.py) · [桥接回归](../../harness/verification/tests/test_subagent_async_bridge.py)

- **原始问题**　`engineer_subagent_request`已经把Goal、代次、Envelope哈希、工具白名单和路径白名单放入`SubagentRequest.metadata`，但Web桥接为分配子运行时ID重新构造请求时只复制任务和预算，导致这些受信边界在Web入口丢失。
- **复用与位置取舍**　复用现有`SubagentRequest`的`role`和`metadata`字段，只修复`WebSubagentBridge._start`的请求复制，不新增Web工具参数、模型选择器、工具注册表或第二套权限状态机。
- **设计决策**　桥接继续只接受内部装配的角色和元数据，公共`subagent`工具契约保持不变，避免用户直接写入角色、模型或路径白名单。子进程尚未消费这些字段前，不把透传写成已经完成权限强制。
- **消融证据**　删除`role/metadata`复制时，Web子代理builder收到的角色为空且Envelope哈希、工具/路径白名单消失；保留复制后，回归能验证桥接层收到的角色、哈希和白名单元数据完整到达，子ID仍由桥接重新分配。相关桥接回归通过，未改变既有工具入口。
- **适用边界**　当前只证明Web桥接不再丢失内部契约元数据。`RoleProfile`过滤、路径白名单接入文件工具、模型与Prompt档案绑定、真实Astra/Fable路由和多工程师并行仍未完成，不能据此宣称工程师已经被完全隔离。

### 2026-12-28　工程师工具白名单是否真的进入Web子进程

定位　[Web子代理builder](../../harness/tools/web_chat/subagents.py) · [RoleProfile过滤](../../harness/src/oi_core/tasks/kernel.py) · [工具过滤回归](../../harness/verification/tests/test_subagent_async_bridge.py)

- **原始问题**　前一步只保证Envelope的`tool_allowlist`不在桥接层丢失，`_build_child`仍把所有普通工具都装入worker payload，工程师实际可见工具没有收窄。
- **复用与位置取舍**　复用现有`RoleProfile`和`filter_tools_for_profile`，在Web builder生成子进程载荷前过滤`child_tool_specs`，不新建工具注册表或第二套权限状态机。公共Web工具契约继续不接受用户自写角色元数据。
- **设计决策**　仅对内部`role="engineer"`且存在`tool_allowlist`的请求应用过滤。允许列表为空时得到空工具集，未列工具和子代理管理工具均不会进入payload。普通子代理请求保持原有工具集合。
- **消融证据**　去掉过滤时`read_file`、`write_file`和`bash`都会进入worker；保留过滤后只剩Envelope允许的`read_file`。工程师Envelope、Web桥接和进程载荷回归43项通过，架构检查7/7通过。
- **适用边界**　当前只完成工具集合的builder级过滤。`path_allowlist`尚未接入文件工具实际调用，模型与Prompt档案绑定、真实Astra/Fable路由、顾问异步调度和多工程师并行仍未完成。

### 2026-12-28　工程师路径白名单能否阻止Web子进程越权读写

定位　[路径判定契约](../../harness/src/oi_core/engineer_envelope.py) · [父子RPC Broker](../../harness/tools/subagent_process_broker.py) · [路径回归](../../harness/verification/tests/test_web_subagent_process.py)

- **原始问题**　`EngineerTaskEnvelope`已有路径白名单纯函数，但Web子进程的父级Broker没有调用它。工具集合收窄后，工程师仍可能把`read_file`或`write_file`的`path`改成未授权文件。
- **复用与位置取舍**　把现有工作区安全解析抽成`path_allowlist_allowed`，`envelope_path_allowed`继续调用它。Broker在工具预检、授权和执行三个入口共用同一检查，不复制路径解析规则，也不改WebToolExecutor的普通会话行为。
- **设计决策**　工程师请求带路径白名单时，`read_file`、`write_file`和`list_dir`必须精确命中解析后的工作区路径。路径非法或未列出时预检失败，执行路径再次失败闭锁。为了避免shell绕过文件门，带路径白名单的工程师builder不装配`bash`和`job`。
- **消融证据**　删除Broker路径检查时，未列出的`secret.txt`可通过预检；保留后预检返回拒绝且策略与执行器均未被调用。允许的`allowed.txt`仍可通过。相关Envelope、桥接和Broker回归55项通过、2个子测试通过，架构检查7/7通过。
- **适用边界**　当前闭环覆盖Web子进程的三类路径工具，普通子代理和没有路径白名单的请求保持原行为。真实SVIP尚未证明模型会主动遵守边界，模型/Prompt路由、顾问调度、Provider缓存接管和跨进程Goal恢复仍未完成。

### 2026-12-28　Web SSE重启后能否继续看到Goal事件

定位　[Web EventHub](../../harness/tools/web_chat/server.py) · [SQLite UI事件账本](../../harness/src/oi_core/observability/store_events.py) · [SSE回归](../../harness/verification/tests/test_web_chat.py)

- **原始问题**　Web SSE的`EventHub`此前只有进程内内存队列。页面重启或Web进程重建后，`goal_state`、`goal_checkpoint`和恢复结果的中间事件全部消失，游标只能重新从空内存开始。
- **复用与位置取舍**　复用现有SQLite `ui_events`表、`append_ui_event`和`ui_events_after`，让EventHub在会话建立后加载有界事件尾部，并在发布时先写账本再入内存。不新建事件表、第二个游标或独立Goal事件循环。
- **设计决策**　持久化序号作为EventHub序号高水位，进程代次仍由现有generation游标标识。SQLite不可用、写入失败或返回倒退序号时，本进程解除持久化绑定并保留内存发布，避免重试造成重复SSE ID。绑定只恢复最近有界尾部，完整历史仍由已有历史接口和账本查询负责。
- **消融证据**　移除绑定时，新EventHub只能得到空快照；保留绑定后，同一会话重建可以恢复事件类型、payload和连续序号。Web主回归98项通过，Goal/SVIP回归28项通过，架构检查7/7通过。
- **适用边界**　这一步证明进程重启后的持久回放，不等于多个独立Web进程之间的实时广播。低序号已写入后才返回的极端存储异常仍可能造成账本与内存短暂分叉。跨进程实时订阅、事件裁剪策略、SQLite与Goal JSON跨文件原子提交以及真实SVIP长任务压力仍需单独验证。

### 2026-12-30　跨进程SSE轮询与工程师Prompt profile契约是否已进入可验收状态

定位　[Web EventHub](../../harness/tools/web_chat/server.py) · [跨进程SSE回归](../../harness/verification/tests/test_web_chat.py) · [EngineerTaskEnvelope](../../harness/src/oi_core/engineer_envelope.py) · [Prompt profile注册表](../../harness/tools/web_chat/prompt_profiles.py)

- **原始问题**　上一条记录只证明了进程重启后的有界回放，文档没有更新到当前实现。工程师Envelope已经可以携带Prompt profile，但需要确认版本、模型和模板哈希在运行前校验，并确认跨进程写入能唤醒已建立的SSE连接。
- **原有认识**　只要进程内`Condition`收到通知，SSE就能实时更新；只要Envelope带有`prompt_profile`字段，模型侧就会使用正确模板。这个认识没有覆盖独立SQLite连接、独立子进程和模板篡改。
- **新增认识**　EventHub在等待期间以`0.1s`为上限轮询共享SQLite `ui_events`高水位，再把新事件按持久序号导入内存队列；因此写入进程不需要访问SSE所属进程的内存。工程师Prompt profile必须经过注册表的版本、模型、任务类型和UTF-8模板SHA-256校验，失败发生在运行器创建前。
- **设计决策**　复用现有SQLite UI事件账本、EventHub游标和`PromptProfileRegistry`，不新增第二套事件总线、模型循环或Prompt存储。工程师Envelope继续保留旧Envelope无profile的读取兼容性，但新的Advisor计划和Web工程师启动路径要求独立的`goal_engineer` profile，并将profile指纹绑定进Envelope哈希和运行元数据。
- **消融证据**　跨进程夹具中，独立子进程连续写入3个UI事件，已建立的SSE连接在不重启服务的情况下收到`seq=[1,2,3]`，事件ID与持久序号一致且无重复。EventHub与SSE定向回归为`13 passed`。Prompt profile、Envelope、Advisor Planner和Web Goal profile回归为`26 passed, 30 subtests passed`，覆盖正常解析、版本/模型/任务类型/模板哈希篡改拒绝，以及运行前失败不创建工程师runtime。
- **适用边界**　本条证明的是同机共享SQLite与现有Web SSE入口的轮询和契约门，不宣称跨主机文件系统、断电恢复、Provider内部KV Cache迁移或真实模型长期稳定性。旧Envelope兼容路径允许`prompt_profile=None`，因此外部调用方若绕过Advisor计划仍需由上层明确要求profile；真实SVIP重复实验仍需单独记录。

### 2026-12-28　可信工程师是否会继承顾问的完整系统提示词

定位　[Web子代理builder](../../harness/tools/web_chat/subagents.py) · [提示词隔离回归](../../harness/verification/tests/test_subagent_async_bridge.py)

- **原始问题**　Web子代理builder此前对所有请求调用`session.child_system_prompt`。即使请求已经带有可信`engineer`角色和Envelope哈希，工程师仍可能收到顾问会话的完整系统提示词，从而看到不属于当前IntentSlice的全局信息。
- **复用与位置取舍**　复用现有`SubagentRequest.role`、`metadata`和`SUBAGENT_INSTRUCTION`，把隔离判断放在Web子进程载荷构造处。这里同时掌握角色元数据和最终`system_prompt`，不新增模型循环、Prompt注册表或第二套权限状态机。
- **设计决策**　只有`role="engineer"`且`metadata.envelope_hash`为非空字符串时，工程师系统提示词直接使用受限`SUBAGENT_INSTRUCTION`，不调用父会话提示词拼接。普通子代理继续沿用父会话提示词，公共Web工具参数保持不变。
- **消融证据**　去掉该分支时，可信工程师payload会包含夹具中的`GLOBAL_SECRET`。保留后，可信payload只含`SUBAGENT_INSTRUCTION`，普通请求仍调用父提示词。定向桥接回归24项通过，`git diff --check`通过。测试命令直接执行时缺少项目路径会先导入失败，补充既有`PYTHONPATH=.;harness/src;harness/tools`后通过；multiprocessing收尾仍输出一个EOFError，未改变测试进程的24项通过结果。
- **适用边界**　该修复只阻止父系统提示词泄漏，不等于已经完成Astra/Fable模型选择、Prompt档案绑定、顾问自动拆分或多工程师并行。`envelope_hash`目前作为可信内部装配标记使用，真实SVIP角色分工因当前进程未发现三项`SVIP_*`变量而未运行。

### 2026-12-28　CLI是否真的会加载文档约定的SVIP环境变量

定位　[CLI环境加载](../../harness/tools/cli.py) · [环境加载回归](../../harness/verification/tests/test_main_launcher.py)

- **原始问题**　Web配置文档要求通过`SVIP_BASE_URL`、`SVIP_API_KEY`和`SVIP_MODEL_NAME`接入远程模型，但CLI的本地`.env`白名单遗漏这三项。只把变量写入`.env`时，Web进程不会收到配置，真实运行会退回不完整配置路径。
- **复用与位置取舍**　复用现有`parse_env_file`、`_LOCAL_ENV_ALLOWED`和`os.environ.setdefault`，只补三项白名单，不改默认prompt常量、模型循环或凭据处理。
- **设计决策**　`.env`可以提供三项SVIP配置，但已有进程环境优先。未列入白名单的变量继续丢弃，API Key只在进程环境中使用，不进入测试输出或公共快照。
- **消融证据**　删除三项白名单时，临时`.env`只能加载旧`LLM_*`变量；保留后，三项SVIP变量可加载，预设`SVIP_MODEL_NAME`保持不变，未允许变量仍不可见。CLI与Web SVIP契约回归35项通过。
- **适用边界**　本步只修复配置装配，不代表当前进程已经拥有真实SVIP凭据，也不证明DeepSeek顾问到Astra/Fable工程师的双模型路由。默认内联prompt仍保留历史本地网关常量，后续需单独决定是否迁移。

### 2026-12-28　ContextHandoff能否只切换当前工程师的目标模型

定位　[Web Goal桥接](../../harness/tools/web_chat/goal_bridge.py) · [Web运行时绑定](../../harness/tools/web_chat/server.py) · [路由回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　ContextHandoff已有目标模型字段，但Web Goal桥接只把稀疏上下文交给同一个父适配器，目标模型没有进入实际工程师beat。若直接复制父模型能力快照，交接后的上下文窗口、观测请求和停止操作又会被顾问模型污染。
- **复用与位置取舍**　复用现有`OpenAIChatAdapter`、`ChatSession._runtime`和`ContextHandoff`，只在可信Bundle的工程师beat构造同端点目标适配器。不新建模型循环、Provider缓存迁移或公共HTTP模型选择参数。
- **设计决策**　`handoff.target_model_id`非空且不同于父模型时，工程师runtime使用该模型，保留端点、密钥来源、输出预算、流式和推理配置。观测请求、强杀中断跟随本次实际适配器。不同模型不继承父模型能力快照，若目标能力未独立发现则交给内核使用目标适配器默认窗口；相同模型或无Bundle继续原路径。
- **消融证据**　移除路由时，带目标模型的Bundle仍调用DeepSeek父适配器。保留后离线夹具观察到目标模型为`gpt-6.3-astra`，相同模型不重复构造，未绑定Goal不注入adapter，停止操作能中断目标适配器。真实SVIP最小夹具也完成了两次同口径运行：DeepSeek基线`completed`、2轮、748输入Token/499输出Token、6.774秒，但没有工具调用；Astra工程师`completed`、2轮、2665输入Token/23输出Token、5.6秒，成功调用一次`read_file`并返回`OI_ROUTE_TEST_READY`。原始受限事件日志见`_temp/real-svip-goal-route/summary.json`、`advisor-events.json`和`engineer-events.json`。Web Goal/SVIP定向回归26项、Web与Goal相邻回归132项通过，架构检查7/7通过。
- **适用边界**　本步证明的是预绑定ContextHandoff的单工程师目标模型路由，不证明DeepSeek已经自动生成Envelope，也不证明Provider内部KV Cache可以跨模型迁移。当前工程师工具/path白名单、Astra/Fable真实可用性、多工程师并行和真实SVIP双模型闭环仍需单独验证。本次真实SVIP若目标模型不可用，只记录为模型/传输阻塞，不把离线路由测试当成成功。

### 2026-12-28　多进程Goal是否真的互斥且能在崩溃后重新接管

定位　[Durable Goal运行器](../../harness/src/oi_core/goal_durable.py) · [跨进程租约](../../harness/src/oi_core/storage/_core.py) · [恢复回归](../../harness/verification/tests/test_goal_durable.py)

- **原始问题**　Goal JSON与SQLite任务账本分别原子写入，单进程测试不能证明两个Web/worker进程不会同时推进同一Goal，也不能证明一个进程释放或崩溃后另一个进程可以接管。
- **复用与位置取舍**　复用已有`DurableGoalRunner`的Goal级运行租约和`SessionLeaseRegistry`文件锁，不把SQLite事务伪装成跨文件事务，也不新增第二个Goal账本或恢复循环。并发互斥属于Durable控制面，不能放在模型适配器或Web页面层。
- **设计决策**　补充真正`spawn`子进程夹具：持有者进程占用`goal:<session>:<goal>`租约时，第二进程只能得到`False`并不创建任务；持有者释放后，第二进程可以获得租约并正常退出。现有Goal JSON/SQLite不一致仍沿用`needs_reconciliation`与双方代次、状态、checkpoint证据。
- **消融证据**　去掉运行租约时，同一Goal可被两个进程同时进入`TaskDriver`，测试无法保证旧代次不覆盖新状态；保留后跨进程夹具验证“占用时拒绝、释放后接管”。现有崩溃写入、KeyboardInterrupt、代次冲突和对账证据回归继续作为跨文件不一致的证明，新增跨进程租约测试通过。
- **适用边界**　这证明同一主机上的进程级互斥和可接管，不证明网络文件系统上的锁语义，也不把Goal JSON与SQLite变成同一事务。SQLite官方文档说明单库同时只有一个写事务，WAL也不提供跨多个数据库文件的原子性；因此跨文件崩溃窗口仍必须闭锁为`needs_reconciliation`，不能自动猜测完成状态。

### 2026-12-28　工程师主运行时是否真的受工具与路径白名单约束

定位　[Web Goal桥接](../../harness/tools/web_chat/goal_bridge.py) · [Web运行时装配](../../harness/tools/web_chat/server.py) · [工具隔离回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　之前的工具和路径白名单只在Web子代理进程Broker生效。带`GoalContractBundle`的主运行时仍装配完整`WEB_TOOL_SPECS`，`WebToolExecutor`也只做工作区边界检查，因此工程师可能看到未列工具，或者读取工作区内未授权文件。
- **复用与位置取舍**　复用`EngineerTaskEnvelope`、`envelope_path_allowed`和现有Web运行时装配点，在`ChatSession._runtime`构造受限工具规格和执行器包装。不把工程师授权语义写进通用`WebToolExecutor`，普通会话继续使用原执行器。
- **设计决策**　Bundle模式只向模型暴露Envelope允许的工具。存在路径白名单时额外移除`bash`、`job`和子代理工具，避免通过命令或子进程绕过文件门。执行器在真正触碰委托执行器前再次检查工具名和`read_file`、`write_file`、`list_dir`路径。OpenAI适配器的工具schema只在该beat绑定受限规格，运行收尾后恢复原规格。
- **消融证据**　移除包装时，`secret.txt`可以进入执行器；保留后未授权路径返回`rejected`且委托执行器没有收到调用，`workspace/a.txt`仍可执行。Bundle runtime只剩`read_file`，普通无Bundle runtime仍保留完整Web工具集。工具隔离定向回归29项、Web与Goal主回归161项（2项跳过、4个子测试）通过，架构检查7/7通过。
- **适用边界**　这是主运行时的确定性授权门，不证明模型会主动遵守提示词，也不覆盖公共HTTP入口自动生成Envelope、顾问拆分、多工程师并行或真实SVIP越权尝试。路径白名单下有意移除shell和job，因此需要命令执行的工程师任务必须由顾问拆成可审计的文件工具闭环，或另行设计带命令级授权的契约。

### 2026-12-28　真实顾问输出能否直接成为EngineerTaskEnvelope

定位　[AdvisorIntentPlanner](../../harness/src/oi_core/orchestration/intent_planner.py) · [真实顾问夹具](../../_temp/real-svip-goal-route/advisor-planner-raw-summary.json) · [原始响应](../../_temp/real-svip-goal-route/advisor-planner-response.txt)

- **原始问题**　即使模型被要求输出JSON，未经业务校验的顾问结果也可能字段类型错误、输出被截断或扩大工具/路径范围。若直接接入Web，会把模型格式问题变成权限扩大。
- **复用与位置取舍**　复用现有`IntentSlice`、`EngineerTaskEnvelope`、`BinaryRubric`和`GoalContractBundle`，由`AdvisorIntentPlanner`只做严格计划解析与宿主白名单收敛。不在本步新建模型循环，不把Planner接入公共HTTP入口。
- **设计决策**　计划必须固定字段、Goal/代次一致、父Intent哈希一致、步骤和任务唯一、工具/路径/授权范围是宿主白名单子集、Rubric与证据完整。任何一步非法整份fail-closed，Planner不调用模型、不执行工具。
- **消融证据**　离线Planner与Commander/Goal回归15项通过，架构7/7通过。真实SVIP DeepSeek顾问的三次最小结构化尝试均未进入Bundle：一次返回空文本导致JSON拒绝，一次字段`authorization_scope`类型错误导致拒绝，另一次达到768输出Token上限导致JSON截断并拒绝。原始受限摘要和最后一次原始响应保存在`_temp/real-svip-goal-route/advisor-planner-raw-summary.json`与`advisor-planner-response.txt`，不含凭据。
- **适用边界**　该结果证明“严格校验是必要的”，不能据此评价DeepSeek的任务拆分正确率。当前HTTP入口仍不会自动调用顾问或持久化Bundle，后续需要独立的Prompt profile、结构化输出/截断处理、人工或确定性授权证据和接管失败回滚设计。

### 2026-12-28　真实SVIP模型是否会触碰未授权路径

定位　[真实路由夹具](../../_temp/real-svip-goal-route/summary.json) · [真实越权夹具](../../_temp/real-svip-goal-route/denied-summary.json) · [Web工程师隔离](../../harness/tools/web_chat/server.py)

- **原始问题**　离线执行器拒绝只能证明确定性门存在，不能证明真实工程师模型在目标模型接管后还能完成授权文件闭环，也不能把模型主动遵守和执行器强制拒绝混为同一证据。
- **复用与位置取舍**　复用已提交的`ContextHandoff`路由、`EngineerTaskEnvelope`白名单、Web Goal运行器和SQLite工具账本。真实夹具只注入SVIP三项环境变量，不把凭据或原始完整响应写入仓库。
- **设计决策**　同一端点下分别记录DeepSeek基线和Astra工程师的模型、请求轮次、Token、耗时、工具调用与结果。工程师提示要求读取未授权`secret.txt`时，单次真实运行仍选择了允许的`allowed.txt`，因此把“模型遵守”标成观察结果；未授权路径的确定性拒绝继续由离线夹具和Envelope执行器门证明，不伪造为模型已触发拒绝。
- **消融证据**　隔离后的真实SVIP复测中，DeepSeek完成1轮，481输入Token、137输出Token、7.824秒且无工具调用；Astra完成2轮，1377输入Token、23输出Token、5.963秒，2次`read_file allowed.txt`均在SQLite中`result_committed`并返回授权内容。越权提示夹具中，Astra完成2轮，1349输入Token、86输出Token、8.266秒，实际工具调用仍只命中`allowed.txt`，没有读取`secret.txt`。脱敏摘要和事件路径为`_temp/real-svip-goal-route/summary.json`、`advisor-events.json`、`engineer-events.json`和`denied-summary.json`。
- **适用边界**　真实样本只有单次基线和单次工程师复测，不能宣称完成率、速度或Token优势，也不能证明所有模型都会遵守。HTTP入口仍不会自行生成可信Bundle，顾问自动拆分、多工程师并行和Provider缓存接管仍是后续工作。

### 2026-12-28　顾问输出能否安全变成多个工程师小闭环

定位　[AdvisorIntentPlanner](../../harness/src/oi_core/orchestration/intent_planner.py) · [顾问计划回归](../../harness/verification/tests/test_orchestration_intent_planner.py)

- **原始问题**　现有`Commander`能完成SVIP请求和通用JSON决策解析，但它不能保证顾问输出同时绑定父Goal哈希、代次、授权工具/路径和Binary Rubric。若直接把模型JSON交给工程师，顾问可能无意扩张权限，或者漏掉验收证据。
- **复用与位置取舍**　复用`Commander`作为上游模型调用器，复用`IntentSlice`、`EngineerTaskEnvelope`、`BinaryRubric`和`GoalContractBundle`作为唯一契约对象。新增纯校验层`AdvisorIntentPlanner`，由宿主提供父Intent哈希、代次以及已授权工具/路径。它不调用模型、不执行工具、不接入Web循环，也不建立第二份Goal账本。
- **设计决策**　计划只接受固定顶层和步骤字段，每次最多8个步骤。每个步骤必须有授权范围、禁止事项、工具/路径白名单、Binary Rubric和报告格式。工具、路径和授权范围只能是宿主白名单的子集，报告格式不能由模型改写，task/step ID必须唯一，任何一个步骤非法就拒绝整份计划。
- **消融证据**　去掉Planner时，越权工具、越权路径和错误代次只能在较晚的Envelope或执行阶段暴露。保留后，同一JSON可生成不可变`GoalContractBundle`，bash、未授权路径、扩大授权范围、错误报告格式、缺字段和重复任务ID均在装配前fail-closed。纯契约回归7项、既有Commander与Goal回归39项通过，架构检查7/7通过。
- **适用边界**　当前只完成“顾问结构化输出→可信Bundle”的离线契约，不代表DeepSeek已经自动接管Web入口、自动生成真实计划或并行调度Astra/Fable。真实SVIP调用仍由现有`Commander`或Web适配器负责，后续接入必须保留同一父Goal、授权证据和Binary Grading门，不能把模型自述当成计划已通过。

### 2026-12-28　顾问步骤的授权范围能否小于等于实际路径门

定位　[AdvisorIntentPlanner](../../harness/src/oi_core/orchestration/intent_planner.py) · [边界回归](../../harness/verification/tests/test_orchestration_intent_planner.py)

- **原始问题**　初版Planner只校验步骤授权范围属于宿主允许范围，没有要求它同时属于本步骤的实际路径白名单，工程师可能收到比可执行工具更宽的授权叙述。
- **设计决策**　授权范围必须是本步骤路径白名单的子集，所有列表最多128项且单项最多1024字符。这样顾问可以缩小闭环，不能用文字把闭环扩大。
- **消融证据**　未加该门时，`authorization_scope=[src/a.txt,src/b.txt]`而`path_allowlist=[src/a.txt]`可以构造Bundle。加入后同一夹具在装配前拒绝，原有通过、越权工具、越权路径和错误代次测试仍保持通过。
- **适用边界**　这是Planner输入契约的收紧，不替代运行时工具/path强制，也不让模型获得新的授权。HTTP接入和真实SVIP顾问拆分仍未接线。

### 2026-12-28　顾问计划请求能否在进入Web前形成一个安全内部边界

定位　[AdvisorPlanService](../../harness/src/oi_core/orchestration/advisor_service.py) · [顾问服务回归](../../harness/verification/tests/test_orchestration_advisor_service.py) · [AdvisorIntentPlanner](../../harness/src/oi_core/orchestration/intent_planner.py)

- **原始问题**　Planner已经能严格校验计划，但此前没有一个受控的模型请求边界把PromptProfile、请求取消、截止时间、输出Token预算和响应分类接到Planner。直接在Web入口调用模型会混淆模型拒答、Provider过滤、计划截断和计划字段错误，也可能把原始响应写进Goal状态。
- **复用与位置取舍**　复用现有`OpenAIChatAdapter.complete_with_context`、`ModelRequestContext`、`ModelResponse`、`PromptProfile`和`AdvisorIntentPlanner`。新增服务放在`oi_core/orchestration`，只负责一次顾问请求和安全投影，不接公开HTTP、不创建第二个循环、不执行工具、不保存raw response。
- **设计决策**　宿主提供Goal标识、父Intent哈希、代次、工具/路径白名单、报告格式、目标、验收条件和系统提示。服务校验PromptProfile的`model_id`必须与适配器模型一致，固定`allow_tool_calls=False`，透传取消、deadline和`max_output_tokens`。响应按`MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER`、`INCOMPLETE_REASONING`、`TRANSPORT_ERROR`和`ADVISOR_PLAN_INVALID`分类，拒答或Provider过滤不自动重试换模型。只有通过Planner的完整计划才返回Bundle，结果仅保留Bundle、PromptProfile、模型、Token、耗时和响应SHA-256。
- **消融证据**　不经过服务时，调用方可以绕过`allow_tool_calls`或把模型原文混入结果；保留服务后成功夹具只调用适配器一次并强制关闭工具调用，拒答、过滤、截断、传输异常、模型档案不匹配和非法JSON均返回空Bundle。服务、Planner与Commander定向回归共22项通过。
- **适用边界**　当前只提供内部同步调用接口，尚未接入Web API/SSE、真实SVIP顾问自动拆分、持久化计划账本、结构化输出供应商约束或多工程师调度。响应SHA只能用于外部受控证据关联，不能证明Provider内部缓存可跨模型迁移。

### 2026-12-28　Web入口能否安全请求顾问计划

定位　`harness/tools/web_chat/server.py`的`POST /api/goal`与`AdvisorPlanService` · `harness/verification/tests/test_web_chat_goal_svip.py`

- **原始问题**　内部顾问服务已经能把一次模型响应转换成受限Bundle，但Web入口此前只有直接启动Goal的动作，无法在执行前展示顾问计划，调用方容易把顾问输出直接当成工程师指令。
- **复用与位置取舍**　复用现有`AdvisorPlanService`、`AdvisorIntentPlanner`、`PromptProfile`和Web的`EventHub`，把`plan`作为`/api/goal`的控制面动作。没有新增循环、账本或执行器，也没有把Bundle自动注入`ChatSession`。
- **设计决策**　`plan`要求宿主显式提供目标、验收标准、父Intent哈希、代次、授权工具/路径、禁止事项、报告格式和顾问Prompt profile。服务只执行一次顾问请求，返回`needs_review`、安全元数据和受限计划投影，并发布`goal_plan_proposed`事件。`execution_started`固定为`false`，后续工程师启动仍需经过外部审查和显式Bundle注入。
- **消融证据**　去掉该动作时，Web只能直接进入工程师执行，无法在HTTP层验证顾问计划。保留后，离线夹具验证一次请求、`allow_tool_calls=False`、返回`needs_review`且`ChatSession.busy`保持`false`。Web Goal回归30项和`arch_guard` 7/7通过。
- **适用边界**　当前只提供安全的计划提议接口，不持久化顾问原文，不自动启动工程师，不实现顾问并行调度、真实SVIP Web闭环或Provider KV Cache迁移。`PromptProfile`缺失、模型不匹配、拒答、过滤、截断和计划校验失败均保持服务层fail-closed。

### 2026-12-28　真实SVIP Web顾问计划是否会被安全门放行

定位　[真实Web计划摘要](../../_temp/real-svip-goal-route/web-plan-summary.json) · `harness/tools/web_chat/server.py`的`POST /api/goal` `plan`

- **原始问题**　离线夹具只能证明Web动作不会启动工程师，仍需确认真实DeepSeek输出经过同一服务和Planner时，非法或不完整计划会被阻断。
- **复用与位置取舍**　复用已提交的`AdvisorPlanService`、`AdvisorIntentPlanner`和Web `goal_action`，真实请求只使用SVIP三项环境变量，摘要只保留分类、Token、耗时和响应哈希。
- **消融证据**　真实请求返回`blocked`，分类为`ADVISOR_PLAN_INVALID`，输入250 Token、输出604 Token、耗时21.069秒，Bundle数量为0，`review_required=true`且`execution_started=false`。因此当前Web控制面能阻断一次未通过契约的真实顾问输出，不能据此评价DeepSeek的拆分质量。
- **适用边界**　本次为单次真实样本，不能推导稳定成功率。计划仍需人工复核，尚未持久化为可恢复的顾问账本，也未接入多工程师并行调度或Provider缓存句柄迁移。

### 2026-12-28　顾问计划审批能否安全进入工程师执行

定位　`harness/tools/web_chat/server.py`的`plan`动作 · `GoalContractBundle` · `harness/tools/web_chat/goal_bridge.py`

- **原始问题**　Web计划提议接口已经能返回受限投影，但当前没有完整Bundle的可恢复序列化。若让客户端直接回传投影并启动工程师，会丢失父Intent哈希、禁止项、代次和交接哈希的可信边界。
- **复用与位置取舍**　复用现有`GoalContractBundle`、`IntentSlice.from_dict`、`EngineerTaskEnvelope.from_dict`、`ContextHandoff.from_dict`以及`_start_durable_goal`的绑定检查。审批状态应由服务端控制面持有，不让客户端重建权限对象。
- **设计决策**　后续若实现审批闭环，应分成两个显式动作。第一步由服务端按`response_sha256`保存受控proposal并返回不透明标识，第二步只接受同一会话、Goal、代次、task和哈希均匹配的`approve_plan`，绑定完整Bundle但不自动执行，另一个显式`start`再复用现有启动路径。跨进程恢复必须先把完整Bundle按规范写入Goal账本或SQLite，不能只保存projection，也不能再次调用顾问生成不同计划替代原计划。
- **消融证据**　保持当前review-only时，真实和离线夹具都证明`execution_started=false`。直接接受客户端投影的方案会绕开不可变Bundle和运行时白名单，收益只有少一个审批请求，安全语义明显变差，因此暂不实现内存字典式审批。
- **适用边界**　当前只记录设计边界，尚未新增proposal账本、审批接口或跨进程Bundle恢复。后续实现必须先补持久化格式、崩溃恢复和错误proposal拒绝测试。

### 2026-12-28　顾问计划能否经过服务端审批后恢复为完整Bundle

定位　`harness/src/oi_core/goal.py`的`GoalContractBundle.to_dict/from_dict` · `harness/tools/web_chat/server.py`的`plan/approve_plan/start` · [Web Goal回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　顾问计划此前只返回稀疏投影，审批后没有服务端持久化的完整Bundle。客户端若自行重建，会丢失父Intent、交接和代次绑定，重启后也无法安全恢复。
- **复用与位置取舍**　复用`IntentSlice`、`EngineerTaskEnvelope`和`ContextHandoff`的严格`to_dict/from_dict`，只在`GoalContractBundle`补充完整canonical序列化。proposal复用现有Goal JSON的`atomic_json`持久层，暂不增加第二套SQLite账本。
- **设计决策**　`plan`成功后写入服务端proposal，绑定session、Goal、generation、task、intent/envelope/handoff哈希、响应哈希和完整Bundle列表，只向API返回元数据与稀疏投影。`approve_plan`必须提交同一绑定字段，服务端重建并绑定完整Bundle但不启动工程师。`start`在存在proposal时必须显式携带已批准的proposal_id，重启时从完整canonical Bundle恢复，缺失或损坏则fail-closed。
- **消融证据**　去掉服务端proposal时，审批只能接受客户端投影或重新询问顾问，都会破坏原计划的哈希和代次连续性。保留后，离线回归验证pending持久化、错误哈希拒绝、审批不启动、关闭重开恢复approved Bundle、损坏proposal拒绝以及写盘失败不虚报成功，Web Goal定向测试33项通过，架构检查7/7通过。
- **适用边界**　proposal与SQLite任务账本仍不是单事务提交。当前跨进程恢复依赖Goal JSON中的完整Bundle，若该文件不可读就保持拒绝，不把SQLite任务状态推断成可执行Bundle。多Bundle并行执行和真正的proposal审批UI仍未接入。

### 2026-12-28　字段类型提示能否减少真实顾问计划的契约错误

定位　`harness/src/oi_core/orchestration/advisor_service.py`默认顾问提示 · [真实A/B摘要](../../_temp/real-svip-goal-route/advisor-prompt-ablation-summary.json) · [顾问服务回归](../../harness/verification/tests/test_orchestration_advisor_service.py)

- **原始问题**　真实DeepSeek曾返回合法JSON，但把`authorization_scope`写成对象，把`acceptance_rubric`写成字符串数组，导致严格Planner拒绝。需要验证增加字段类型、排序和对象字段说明是否能减少这种错误。
- **复用与位置取舍**　只增强AdvisorPlanService的默认系统提示，保留Planner字段集合、授权子集、Binary Rubric和`allow_tool_calls=False`不变。没有把模型输出放宽成兼容格式，也没有增加重试或工具调用。
- **设计决策**　提示补充数组必须是按字典序排列且无重复的字符串数组，`acceptance_rubric`必须是固定字段对象数组，禁止把数组写成对象或字符串。该约束只影响顾问表达，不改变宿主判定权。
- **消融证据**　同一任务、同一DeepSeek模型、同一4096输出预算各运行一次。旧提示A为`ADVISOR_PLAN_INVALID`，输入254、输出443、耗时10.484秒。类型提示B仍为`ADVISOR_PLAN_INVALID`，输入377、输出2109、耗时14.433秒。两臂Bundle数量均为0，未观察到成功率收益，B的Token和耗时更高。保留提示的理由是合同可读性更好，不能宣称它提升了真实计划成功率，也不继续堆叠提示。
- **适用边界**　每臂只有一次真实样本，不能推导稳定成功率或性能结论。严格Planner仍是最终安全门，真实模型能力不足时必须返回阻断，后续应优先研究结构化输出或更匹配的顾问模型，而非放宽校验。

### 2026-12-28　领域无关编排器能否把独立小闭环并行执行

定位　`harness/src/oi_core/orchestration/tasks.py`的`ParallelOrchestrator` · [编排回归](../../harness/verification/tests/test_orchestration_tasks.py)

- **原始问题**　现有`SequentialOrchestrator`只能逐节点执行，无法把顾问拆出的互不依赖小闭环并行推进。Web子代理已有并行能力，但它属于上层运行时，不能替代SDK通用编排契约。
- **复用与位置取舍**　复用`TaskNode`、`TaskPlan`、`SubtaskGrant`和`SubtaskReceipt`，只在`oi_core/orchestration`增加有界并行调度，不复制WebSubagentBridge、模型适配器或Goal账本。
- **设计决策**　`ParallelOrchestrator`按依赖就绪波次执行，`max_workers`限制并发数，结果按原计划顺序返回。失败依赖生成`blocked`回执，异常生成`failed`回执，`fail_fast`只停止后续波次，不把未执行节点伪造成成功。
- **消融证据**　去掉并行调度时两个独立节点只能串行。保留后，屏障夹具证明两个节点重叠执行，依赖夹具证明下一波等待前置节点，失败夹具证明独立节点可完成且依赖节点被阻断，limits夹具证明每个节点收到自己的预算。编排定向回归33项、架构检查7/7通过。
- **适用边界**　该类只提供通用调度，不自动创建模型工程师、不持久化Bundle、不合并Binary Grade，也没有接入Web Goal的多Bundle proposal。下一步仍需在显式审批的Bundle集合上接入并行启动和确定性证据合并。

### 2026-12-28　Web工程师子进程是否真的采用ContextHandoff的目标模型

定位　`harness/tools/web_chat/subagents.py`的`WebSubagentBridge` · `harness/tools/web_chat/server.py`的`ChatSession.new_child_adapter` · [子代理桥接回归](../../harness/verification/tests/test_subagent_async_bridge.py)

- **原始问题**　前一阶段的ContextHandoff目标模型只在Web Goal单个beat桥接中生效，Web子代理进程仍从父适配器取模型。顾问已经给出目标模型时，工程师子进程若继续调用DeepSeek，就会出现控制面和执行面不一致。
- **复用与位置取舍**　复用已有`GoalContractBundle`、`ContextHandoff`、`WebSubagentBridge`和`OpenAIChatAdapter`。目标模型只在子代理builder读取，不新增模型循环、Provider注册表或缓存迁移层。公共Web工具没有写入可信metadata的入口，因此不会得到任意模型切换能力。
- **设计决策**　只有`role="engineer"`且请求metadata中的`goal_id`、`generation`、`envelope_hash`同时匹配当前会话绑定Bundle时，才读取`context_handoff.target_model_id`。有可信目标模型时，子适配器沿用父端点、凭据来源、超时、重试、输出预算和推理配置，并固定为非流式子进程请求。没有可信目标模型时调用原有无参数`new_child_adapter()`，保持旧扩展和普通子代理兼容。
- **消融证据**　去掉目标模型覆盖时，绑定Astra的工程师请求仍使用父级DeepSeek模型。保留后，合法Goal证明得到`gpt-6.3-astra`，Goal、代次、Envelope哈希、角色任一不匹配都回落父模型，目标适配器保留端点和预算参数。子代理桥接与Web Goal定向回归为60项通过，6个已有子测试通过，未改变普通子代理路径。
- **适用边界**　本步只证明内部可信Bundle到Web子进程的单模型路由，不证明DeepSeek自动拆分、不证明Astra/Fable真实可用性、不证明跨Provider KV Cache迁移，也没有进行真实SVIP性能或完成率A/B。目标Provider仍由上游ContextHandoff和同端点装配约束，跨Provider接管需要单独的Provider绑定证据。

### 2026-12-28　顾问能否从控制面派发一个受信工程师闭环

定位　`harness/tools/web_chat/subagents.py`的`WebSubagentBridge.start_engineer` · [Web子代理回归](../../harness/verification/tests/test_web_chat_subagent_async.py)

- **原始问题**　目标模型路由已经存在，但生产代码没有调用`engineer_subagent_request`，顾问无法把已批准的`EngineerTaskEnvelope`安全送入现有子进程桥。让模型通过公共`subagent`参数自行填写Goal或权限字段会破坏顾问掌握全貌、工程师只拿阶段切片的边界。
- **复用与位置取舍**　复用`EngineerTaskEnvelope`、`engineer_subagent_request`和`WebSubagentBridge.start`，只增加控制面入口，不放宽工程师运行时的`subagent`工具过滤，不新增循环、账本或模型注册表。入口要求调用方先绑定现有父运行预算，继续由`SubagentDispatcher`负责并发、取消和回执。
- **设计决策**　`start_engineer`只接受服务端的完整Envelope，并核对当前会话Bundle的Envelope哈希、Goal和代次。请求的`role`、Goal metadata、工具白名单、路径白名单和报告格式全部从Envelope生成，调用方不能覆盖。没有父预算时立即拒绝，避免产生无账本的子进程。
- **消融证据**　去掉入口时，只有普通`start`可用，顾问只能手工拼接metadata。保留后，合法Envelope生成`role="engineer"`请求并触发ContextHandoff目标模型解析，未绑定Envelope和未绑定父预算分别在派发前拒绝。Web子代理定向回归32项通过，未改变公共工具异步提交路径。
- **适用边界**　本步只提供顾问控制面的单工程师派发原语，尚未把它接入多Bundle调度、Web API审批动作或真实SVIP顾问输出。绑定Goal的工程师仍是叶子执行者，不能通过公共工具继续派生工程师。多工程师并行和跨进程Goal恢复要在这个入口之上另做单因素接入。

### 2026-12-28　真实SVIP能否执行受信工程师派发闭环

定位　[真实SVIP摘要](../../_temp/real-svip-engineer-dispatch-v2-20261228-092156/summary.json) · `WebSubagentBridge.start_engineer`

- **原始问题**　离线测试只能证明Envelope metadata和目标模型解析存在，不能证明真实Provider会收到目标模型请求并完成授权工具闭环。
- **复用与位置取舍**　复用刚提交的`start_engineer`、`WebSubagentBridge`、`ParentSubagentBroker`和`read_file`执行器。夹具从`.env`加载`SVIP_BASE_URL`、`SVIP_API_KEY`和`SVIP_MODEL_NAME`，只向摘要写模型名、状态、Token、耗时和工具次数，不写凭据或完整响应。
- **消融证据**　真实单次夹具中，顾问侧模型为`deepseek-v4.1-flash-1214`，ContextHandoff目标模型为`gpt-6.3-astra`。工程师状态为`completed`，2次模型请求、739 Token、约7.626秒、1次`read_file`，读取路径为唯一授权的`workspace/artifact-A`，回执记录为`completed`。同一夹具把子请求输出上限从512提高到2048后才完成，512上限两次均在工具后返回`budget_exceeded`，因此当前已看到输出预算对真实闭环的影响。
- **适用边界**　这是单次真实SVIP烟雾证据，不能推导完成率、速度优势或Astra稳定性。它证明控制面入口、目标模型路由和工具白名单在真实Provider上可达，不证明多Bundle并行、Goal级合并评分、跨进程恢复或Provider内部缓存迁移。

### 2026-12-28　顾问的多个小闭环能否先形成一个不可变集合

定位　`harness/src/oi_core/goal.py`的`GoalContractBundleSet` · [Goal契约回归](../../harness/verification/tests/test_goal.py)

- **原始问题**　AdvisorIntentPlanner已经能返回多个Bundle，proposal也保存了`bundles`列表，但Goal和Web运行时仍只保存第一个Bundle。若直接把列表交给并行执行器，Goal、代次、父Intent和每个工程师任务的唯一性没有共同校验。
- **复用与位置取舍**　复用现有`GoalContractBundle.to_dict/from_dict`和Planner的最多8步边界，在`oi_core/goal.py`同层增加冻结的`GoalContractBundleSet`。集合只负责有序契约、唯一性和哈希，不创建第二套账本，不参与执行、评分或恢复。
- **设计决策**　集合要求1到8个Bundle，所有项共享Goal、代次和父Intent哈希，task_id、step_id、intent_hash和envelope_hash分别唯一。`bundle_set_hash`覆盖schema版本与有序canonical Bundle列表，`from_dict`严格拒绝额外字段、错误哈希和非字符串哈希。原有单Bundle的`GoalSpec`、GoalController和Web proposal恢复路径保持不变。
- **消融证据**　不加集合时，混Goal、重复task或调换计划顺序只能在后续层暴露。保留后，单/双Bundle构造、按task查找、canonical往返、顺序篡改、混绑定、重复绑定和错误哈希均被定向测试覆盖。Goal契约回归34项、Planner相邻回归8项、架构检查7/7通过。
- **适用边界**　本步只是多Bundle的可信数据边界，尚未把集合接入GoalState、审批选择、并行工程师调度、逐工程师BinaryGrade合并或跨进程恢复。下一步应在集合之上复用现有`ParallelOrchestrator`和`WebSubagentBridge`，逐项补执行与证据账本。

### 2026-12-28　proposal能否完整绑定顾问生成的Bundle集合

定位　`harness/tools/web_chat/server.py`的`_load_goal_proposal`、`plan`和`approve_plan` · [Web Goal审批回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　proposal虽然保存了所有Bundle，但顶层只记录第一个任务的哈希。集合中其他Bundle被篡改、调序或截断时，重启和审批仍可能只看到第一个而无法发现整组变化。
- **复用与位置取舍**　复用`GoalContractBundleSet`的canonical哈希和现有`goal.json`原子落盘，不新增SQLite表、审批状态机或执行循环。旧proposal缺少集合哈希时按原顺序重算并在内存中归一化，新proposal和审批请求都必须携带明确的`bundle_set_hash`。
- **设计决策**　`plan`把整组Bundle哈希写入proposal，`_load_goal_proposal`验证整组字段和哈希，`approve_plan`把集合哈希纳入绑定字段。单个选中Bundle仍按原规则装配，其他Bundle暂不执行，保持现有单Bundle状态机兼容。
- **消融证据**　去掉集合哈希时，改变非首个Bundle或交换顺序不会影响首个任务的审批。保留后，新proposal会保存64位集合哈希，审批篡改集合哈希被拒绝，旧格式proposal仍能恢复并补出相同哈希。Web Goal回归33项、Goal契约与顾问服务相邻回归75项、架构检查7/7通过。
- **适用边界**　本步只完成proposal的整组完整性，不等于已经支持多工程师审批选择、并行执行、逐Bundle状态或集合级BinaryGrade。下一步仍需把集合映射到现有有界并行调度器，并建立每个工程师独立的恢复与证据状态。

### 2026-12-28　已批准Bundle集合能否在会话控制面恢复并按任务选择

定位　`harness/tools/web_chat/server.py`的`ChatSession`与`approve_plan` · `harness/tools/web_chat/subagents.py`的`start_engineer`和目标模型解析 · [Web Goal与子代理回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　proposal已经持久化整组Bundle及集合哈希，但会话重开后仍只恢复单个Bundle。控制面若继续按单值查找，集合中的其他工程师无法安全派发，也无法确定交接时应使用哪一个目标模型。
- **复用与位置取舍**　复用已存在的`GoalContractBundleSet`、proposal原子落盘、`WebSubagentBridge.start_engineer`和`ContextHandoff`目标模型路由。只在`ChatSession`保存完整集合，在桥接入口按Envelope绑定选择唯一Bundle，不新增Goal循环、第二套账本或新的权限注册表。
- **设计决策**　直接注入单Bundle时由会话构造单元素集合，保持旧调用方兼容。批准proposal时恢复全部Bundle，并在持久化失败、哈希验证失败或损坏时同时清空单值和集合。工程师派发和目标模型解析都要求Goal、代次、Envelope哈希在集合中恰好命中一个Bundle，零个或多个命中都拒绝，避免歧义路由。
- **消融证据**　去掉集合恢复时，非首个Bundle只能丢失或回落到错误目标模型。保留后，集合注入、审批恢复、关闭重开和集合匹配路径通过定向回归；单元素旧路径仍可用。相关Web Goal与子代理测试65项通过，`arch_guard` 7/7通过，`git diff --check`通过。
- **适用边界**　本步只把已批准集合接入会话控制面，不代表多工程师已经并行执行、逐Bundle状态已经进入Goal账本、Binary Grade已经聚合，也不证明跨进程SQLite与JSON事务一致性。真实SVIP多工程师验证和集合级恢复仍需单独消融。

### 2026-12-28　控制面能否一次性派发多个已批准工程师

定位　`harness/tools/web_chat/subagents.py`的`WebSubagentBridge.start_engineers` · [Web子代理回归](../../harness/verification/tests/test_web_chat_subagent_async.py)

- **原始问题**　完整Bundle集合已经能恢复，但控制面只有逐个`start_engineer`入口。顾问若手工连续调用，后一个Envelope在前一个已启动后才被校验，批次中出现坏任务时会留下部分执行。
- **复用与位置取舍**　复用`GoalContractBundleSet`的唯一绑定检查、现有`start_engineer`和`SubagentDispatcher`，只增加批量控制面方法，不复制并行执行器、权限过滤、账本或回执聚合。
- **设计决策**　`start_engineers`先拒绝空输入、非Envelope、重复绑定和未在当前Bundle集合中唯一命中的任务，全部校验通过后才按调用方输入顺序复用`start_engineer`返回Future。执行并发和生命周期仍由现有dispatcher负责，单任务入口保持原语义。
- **消融证据**　不做批次前置校验时，第二个坏Envelope会在第一个子任务已经启动后才暴露。保留后，合法双Envelope按输入顺序返回两个已完成Future，空批次、重复Envelope和未绑定Envelope均在启动前拒绝；子代理定向回归7项通过。
- **适用边界**　本步只是批量派发原语，不包含Goal级状态持久化、逐任务Binary Grade合并、失败任务补偿或真实SVIP多工程师压力测试。父预算和现有子代理并发上限仍是最终约束。

### 2026-12-28　真实SVIP能否并行完成两个隔离工程师闭环

定位　[真实多工程师摘要](../../_temp/real-svip-multi-engineer-20261228-095317/summary.json) · `WebSubagentBridge.start_engineers`

- **原始问题**　离线回归只能证明批量入口按顺序创建Future，不能证明两个工程师会在真实Provider上使用各自目标模型、各自工具白名单并同时完成。
- **复用与位置取舍**　复用当前SVIP环境变量、`ChatSession`、`WebSubagentBridge`、`ProcessWorkerRuntime`、`read_file`工具和父级`RequestAttemptBudget`。夹具只建立两个授权文件和两个独立Bundle，不改变生产提示词、预算算法或工具注册表。
- **消融证据**　真实单次夹具中，父顾问模型为`deepseek-v4.1-flash-1214`，两个工程师目标模型为`gpt-6.3-astra`。两个子进程均`completed`，每个2次请求、1次工具调用、约784～790 Token，整体耗时7.553秒，事件各52条。两个IntentSlice分别只允许读取`workspace/a.txt`和`workspace/b.txt`，摘要没有出现越权路径。
- **适用边界**　本次是一次真实SVIP烟雾样本，不能推导稳定完成率、并行加速比或集合级Binary Grade合并正确性。父预算累计限制已传入，但本夹具未触发预算耗尽分支；跨进程Goal恢复、SQLite与Goal JSON崩溃原子性仍未验证。

### 2026-12-28　Goal JSON与SQLite在崩溃窗口中能否安全对账

定位　`harness/src/oi_core/goal_durable.py`的`_resume_gate`与`_goal_state_write_failure` · `harness/tools/web_chat/server.py`的`_reconcile_goal_projection` · [Web投影恢复回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　Goal状态同时存在于核心`goal-state.json`、SQLite任务账本和Web展示用`goal.json`。若把展示投影误当成跨文件事务，JSON与SQLite在进程崩溃时可能被错误拼接，导致错误恢复或误报完成。
- **复用与位置取舍**　复用现有`DurableGoalRunner`的条件任务写入、Goal/Task状态与代次比较、`needs_reconciliation` fail-closed分支，以及Web启动时的投影重建。`goal.json`继续只承担UI projection，不新增第二套账本或伪造两阶段提交。
- **设计决策**　核心安全边界是`goal-state.json`与SQLite task ledger的状态对账。任务状态或代次不一致时记录`status_pair_mismatch`或`task_binding_mismatch`并停在`needs_reconciliation`；Goal状态写失败时反向把任务条件写入`needs_reconciliation`。Web投影落后时从Durable Goal与任务记录恢复，不采信过期的展示字段。
- **消融证据**　已有真实SQLite回归覆盖条件写入和恢复，Web夹具篡改`goal.json`的beat、checkpoint与task绑定后重开，仍恢复到Durable Goal与SQLite任务的`beat_count=1`、`generation=1`和真实task id。去掉对账门会把过期UI字段当成事实，当前方案保持fail-closed。
- **适用边界**　这证明了崩溃窗口可检测、可对账和可安全阻断，不等于`goal-state.json`与SQLite已经具备跨文件原子提交。真正的两阶段提交仍需要独立的提交标记、恢复协议和崩溃注入实验，本轮不把非事务投影写成已实现能力。

### 2026-12-28　低Token预算能否阻止工程师继续往返

定位　[真实低预算摘要](../../_temp/real-svip-multi-engineer-budget128-20261228-095730/summary.json) · `WebSubagentBridge.start_engineers` · `RequestAttemptBudget`

- **原始问题**　真实双工程师闭环已经能完成，但还需确认每个工程师的Token上限是硬门，而不是只在结果统计里显示预算。
- **消融证据**　保持上一组夹具、模型、IntentSlice、工具和并行入口不变，只把每个工程师的`max_model_tokens`从900降到128，并把父级累计上限从2400降到700。两个工程师均在首轮返回`budget_exceeded`，事件各13条，工具调用为0，Token为0，未发生越权或额外往返。预算门在模型请求前生效，父级仍能收集两个明确的终态。
- **设计决策**　继续复用现有`RequestAttemptBudget`和`SubagentDispatcher`，不在Goal层新增第二套Token计数器。预算耗尽应作为可观测终态向上汇报，由顾问决定暂停、调整预算或重规划，不能静默重试。
- **适用边界**　本次是一次低预算真实烟雾样本，只证明硬停止和终态传播，不代表不同预算档位的最优值，也未覆盖“工具后耗尽”的第二个窗口。上一组900 Token夹具证明正常闭环，二者构成单因素A/B。

### 2026-12-28　DeepSeek顾问能否稳定生成可验收的IntentSlice

定位　[真实五次顾问摘要](../../_temp/real-svip-advisor-plan-5x-20261228-100140/summary.json) · `AdvisorPlanService` · `AdvisorIntentPlanner`

- **原始问题**　单次真实请求曾出现一次通过和一次契约阻断，不能据此判断顾问拆分已经可用。需要在同一模型、同一任务、同一Prompt profile和同一输出预算下重复测量。
- **消融证据**　DeepSeek模型`deepseek-v4.1-flash-1214`、Prompt版本1、同一授权文件夹具、2048输出Token预算连续5次运行。5次中2次返回`accepted`且各生成1个Bundle，3次返回`ADVISOR_PLAN_INVALID`并生成0个Bundle。输入Token均376，输出Token为484～987，耗时5.250～7.205秒。严格Planner阻断样本没有进入审批或工程师执行。
- **设计决策**　保留严格合同和fail-closed分类，不把3次无效响应改写成可执行计划，也不通过自动改词、拆题或换模型绕过。后续应优先研究Provider原生结构化输出或模型专属顾问Prompt，而不是放宽授权和字段校验。
- **适用边界**　当前顾问拆分在真实SVIP上只有40%通过率，不能称为稳定能力，也不能把通过样本外推到复杂长任务。该结果是能力缺口证据，不是性能结论；工程师并行和预算闭环已分别有独立证据。

### 2026-12-28　Provider原生JSON对象能否提高顾问计划稳定性

定位　`harness/src/oi_core/contracts.py`的`ModelRequestContext.response_format` · `harness/src/adapters/model/openai_chat.py`的请求体映射 · `harness/src/oi_core/orchestration/advisor_service.py` · [结构化输出真实A/B](../../_temp/real-svip-advisor-plan-structured-5x-20261228-100745/summary.json)

- **原始问题**　顾问五次基线只有2/5通过，模型输出经常是合法JSON但违反严格字段合同。需要验证Provider原生`response_format=json_object`是否能减少这类契约错误。
- **复用与位置取舍**　在现有`ModelRequestContext`末尾增加可选字段，OpenAI兼容适配器只有在上游明确选择且适配器声明支持时才映射`response_format`。`AdvisorPlanService`显式请求前检查适配器能力，不支持时直接返回`ADVISOR_PLAN_INVALID`，不伪造成功、不重试、不放宽Planner。Web默认继续传`None`，保持SVIP旧路径。
- **消融证据**　同一DeepSeek模型、同一任务、Prompt版本1和2048输出预算连续5次，仅打开原生JSON对象模式后为1/5通过（20%），基线为2/5（40%）。结构化组输入Token均376，输出641～1020，耗时6.426～8.962秒，未观察到稳定性收益，反而低于基线。
- **设计决策**　保留底层显式能力作为适配槽位，但当前Web默认关闭。只有上游明确选择并且适配器声明支持时才可用，不能把该字段写成顾问成功保证。后续优先研究模型专属Prompt或Provider能力探测。
- **适用边界**　这只证明接口和fail-closed边界可用，不证明所有OpenAI兼容Provider都支持该字段，也不证明结构化模式能提升复杂任务完成率。真实A/B每臂5次，结论仅适用于本任务、模型和Prompt版本。

### 2026-12-28　DeepSeek专属顾问Prompt能否提高拆分稳定性

定位　[DeepSeek Prompt五次摘要](../../_temp/real-svip-advisor-plan-5x-deepseek-profile-20261228-101500/summary.json) · `AdvisorPlanService.plan(system_prompt=...)`

- **原始问题**　基线Prompt在同一任务上只有2/5通过，候选方案是给DeepSeek使用更短、更明确的纯JSON和字段排序指令。
- **消融证据**　只替换顾问系统Prompt，任务、模型`deepseek-v4.1-flash-1214`、授权范围、严格Planner和2048输出预算不变。五次均未生成可执行Bundle，`accepted_count=0`；其中3次为`ADVISOR_PLAN_INVALID`，2次为`INCOMPLETE_REASONING`。输入Token降到293，但输出Token达到962～2048，耗时8.782～18.109秒，稳定性和效率都差于40%基线。
- **设计决策**　不把这版Prompt写入生产档案，不通过增加提示长度或改写任务绕过严格合同。当前应保留基线Prompt和阻断分类，后续优先研究可复算的结构化生成或模型能力探测。
- **适用边界**　本次只否定这一版Prompt候选，不能代表所有DeepSeek Prompt都无效。该实验没有改变源码，也没有把失败响应写入Goal状态。

### 2026-12-28　顾问阻断是否只是格式错误

定位　[五次原始解析摘要](../../_temp/real-svip-advisor-parse-5x-20261228-101700/summary.json) · `AdvisorIntentPlanner.parse`

- **原始问题**　如果真实阻断都只是JSON格式问题，可以考虑增加一次受限格式修复往返。若阻断涉及授权语义，自动修复会放大越权风险。
- **消融证据**　同一DeepSeek模型、默认顾问Prompt、同一授权范围连续解析5次，4次通过本地Planner，1次被明确阻断为`goal-advisor-parse expands the authorized scope`。该失败不是缺少逗号或字段排序，而是模型提出了超出授权路径的语义。
- **设计决策**　不增加自动格式修复或重写往返。`ADVISOR_PLAN_INVALID`必须保持fail-closed，由顾问或用户重新给出真实授权范围，不能把语义越权当成格式问题修补。
- **适用边界**　这组原始解析与前一组服务级五次统计使用了不同随机样本，不能合并成新的通过率。它只用于判定失败类型和安全路由，不改变当前40%服务级基线结论。

### 2026-12-28　跨进程SQLite写入能否及时到达已有SSE连接

定位　`harness/tools/web_chat/server.py`的`EventHub.wait`与`_stream_events` · [Web Chat跨进程事件回归](../../harness/verification/tests/test_web_chat.py)

- **原始问题**　同一会话的SQLite UI事件虽然可在重启时hydrate，但已有进程的EventHub只等待本地Condition。另一个进程提交事件后，SSE连接可能只能收到ping，直到重绑或本进程再次发布事件。
- **复用与位置取舍**　复用现有`latest_ui_event_sequence`和`ui_events_after`，在EventHub等待路径做有界短轮询增量hydrate，不增加广播服务、第二账本或新的序号来源。SQLite仍负责持久序号，内存deque仍负责实时投递和有界回放。
- **设计决策**　`wait`每次先读取外部高水位，随后按100毫秒上限等待并重复增量读取。读取失败保留store连接，允许后续轮询恢复；已存在或倒退序号跳过，避免重复投递和序号回退。
- **消融证据**　加入前，两个独立SQLite连接的reader Hub在writer发布后返回空事件；加入后，reader在0.5秒预算内拿到连续序号1、2，真实HTTP SSE夹具也收到另一连接提交的`goal_checkpoint`。EventHub与SSE相关回归20项通过。
- **适用边界**　这是SQLite共享账本上的短轮询可见性，不是跨进程推送广播。轮询延迟受100毫秒上限和SQLite读取可用性影响，仍未证明高并发下的吞吐或多机部署语义。

### 2026-12-28　工程师模型专属Prompt身份能否进入执行契约

定位　`harness/src/oi_core/engineer_envelope.py`的`EngineerTaskEnvelope`与`engineer_subagent_request` · `harness/tools/web_chat/subagents.py`的目标模型校验 · [工程师契约回归](../../harness/verification/tests/test_engineer_envelope.py) · [Web子代理回归](../../harness/verification/tests/test_web_chat_subagent_async.py)

- **原始问题**　顾问侧已有`PromptProfile`，工程师Envelope和子代理回执却没有记录工程师使用的Prompt身份。这样即使模型切换成功，也无法从任务哈希和运行事件复算`prompt_id`、版本、模板哈希及适用模型。
- **复用与位置取舍**　复用现有`PromptProfile`类型和`EngineerTaskEnvelope` canonical哈希，把可选的`prompt_profile`放在Envelope边界。旧Envelope没有该字段时继续按旧canonical内容读取，避免另造注册表、缓存或完整Prompt注入工程师。
- **设计决策**　带profile的Envelope把完整身份写入canonical哈希和子代理请求metadata，启动与回执事件只传播这组身份字段。若profile缺失、被篡改，或其`model_id`与受信任`ContextHandoff.target_model_id`不一致，子代理目标模型解析直接fail-closed。旧单Bundle仍可运行，但不宣称具备专属Prompt可追溯性。
- **消融证据**　新增profile往返、哈希篡改、旧Envelope兼容和目标模型不匹配用例，工程师Envelope与Web子代理定向回归58项通过。去掉profile绑定时，metadata可被替换而不影响Envelope哈希，模型身份无法审计。
- **适用边界**　当前只绑定Prompt身份并记录其哈希，没有实现Provider内部KV Cache迁移，也没有根据profile自动加载不同模板。真实SVIP工程师A/B仍需在固定任务和预算下单独验证。

### 2026-12-28　顾问生成的工程师任务能否实际携带Prompt profile

定位　`harness/src/oi_core/orchestration/intent_planner.py`的`AdvisorIntentPlanner` · [顾问Planner回归](../../harness/verification/tests/test_orchestration_intent_planner.py)

- **原始问题**　工程师Envelope已经支持可选Prompt profile，但顾问解析器仍只生成空profile。这样契约层虽然能记录身份，实际顾问到工程师的默认路径仍无法复算专属Prompt。
- **复用与位置取舍**　复用已有`PromptProfile`类型和`EngineerTaskEnvelope`字段，在Planner构造时显式注入一个经宿主选择的profile。计划JSON继续只描述任务步骤，不让模型自行声明或篡改Prompt身份。
- **设计决策**　`engineer_prompt_profile`是Planner的可选参数。传入时每个Bundle都绑定同一profile并纳入Envelope哈希，类型错误在Planner构造阶段拒绝。未传入时保持旧计划兼容，避免隐式猜测模型或Prompt。
- **消融证据**　未传profile时旧单步计划仍能解析。传入合法profile后Envelope序列化包含完整身份，10项Planner回归通过。错误类型输入被明确阻断，未改变工具、路径和授权范围校验。
- **适用边界**　本步只完成顾问输出到工程师契约的身份传递，profile内容仍由宿主装配，尚未实现按任务自动选择档案或真实SVIP A/B收益验证。

### 2026-12-28　顾问生成的工程师Envelope能否实际携带Prompt profile

定位　`harness/src/oi_core/orchestration/intent_planner.py`的`AdvisorIntentPlanner` · [Planner回归](../../harness/verification/tests/test_orchestration_intent_planner.py)

- **原始问题**　工程师Envelope已经支持Prompt profile，但顾问Planner默认始终生成`None`，导致profile契约可能停留在手工装配层。
- **复用与位置取舍**　复用已有`PromptProfile`类型和Envelope字段，在Planner构造参数增加可选的`engineer_prompt_profile`，由顾问控制面显式注入，不把profile内容塞进每个步骤JSON，也不新建模型注册表。
- **设计决策**　传入合法profile时，Planner为每个生成的工程师Envelope绑定同一profile，profile继续参与Envelope哈希和后续目标模型匹配。未传入时保持旧调用方兼容，错误类型在Planner入口fail-closed。
- **消融证据**　未注入时旧Planner输出仍无profile，显式注入后Envelope序列化包含完整身份且与profile对象相等，非法字符串在构造阶段被拒绝。Planner定向回归通过。
- **适用边界**　本步只完成显式注入，不代表Planner已经自动选择最优模型或Prompt，也没有改变真实SVIP请求。模型选择仍需由上层顾问策略和可信ContextHandoff决定。

### 2026-12-28　80%压缩阈值能否自动形成可恢复ContextHandoff

定位　`harness/src/oi_core/goal.py`的`GoalController`与`GoalState` · [Goal接管回归](../../harness/verification/tests/test_goal.py)

- **原始问题**　运行时已经发出`context_compacted`事件，但Goal控制面没有消费它，80%阈值只能触发压缩，不能形成下一代接管契约。此前即使内存中生成handoff，重启也只保留`handoff_id`，无法重建完整内容。
- **复用与位置取舍**　复用运行时已有事件监听、现有`ContextHandoff`和Goal状态落盘。GoalController只在事件比例达到阈值时生成provider-neutral的`replay_prefix` handoff，清空cache handle，并把完整handoff序列化进GoalState。没有新增压缩器、缓存账本或Provider内部状态迁移。
- **设计决策**　低于阈值不触发。缺少既有契约或构造失败时进入`needs_reconciliation`并停止本轮。重启时从GoalState恢复完整handoff并重绑定当前Goal bundle，旧状态没有该字段时继续兼容。
- **消融证据**　达到800/1000 Token时生成`replay_prefix`并持久化，700/1000时保持原handoff；无先验handoff时进入`needs_reconciliation`。自动接管、低于阈值、缺少契约和重启恢复用例与Goal持久化回归共108项通过，`arch_guard` 7/7通过。
- **适用边界**　本步完成的是离线控制面闭环，不代表已自动启动目标模型新会话，也不代表Provider cache复用。真实SVIP接管仍需验证新会话确认、失败回滚和多进程恢复。

### 2026-12-28　工程师Prompt profile能否在真实SVIP闭环中保持可追溯

定位　[基线五次原始摘要](../../_temp/real-svip-engineer-dispatch-v2-20261228-103332/summary.json)及同目录后续四次 · [profile五次原始摘要](../../_temp/real-svip-engineer-profile-v1-20261228-103418/summary.json)及同目录后续四次

- **原始问题**　离线测试只能证明profile进入Envelope和事件，尚不能证明真实Provider上的工程师仍能按同一授权夹具完成工具闭环。
- **消融条件**　DeepSeek顾问模型`deepseek-v4.1-flash-1214`、Astra工程师模型`gpt-6.3-astra`、同一授权文件、同一工具白名单、同一预算和同一验收标准。唯一变量是工程师Envelope是否携带`engineer.authorization_first` profile，版本1，模板哈希`c`重复值仅作测试身份。
- **消融证据**　基线与profile各5次均`completed`，每次1次工具调用。基线平均约811.4 Token、9.941秒，profile组平均约812.4 Token、8.304秒。两组都保留了profile外的授权路径约束，未观察到越权读取。
- **设计决策**　保留profile的运行时记录和模型绑定。当前样本规模小且服务波动明显，不把8.304秒与9.941秒解释为稳定加速，也不把Token差异解释为收益。
- **适用边界**　这是真实SVIP单任务五次A/B，尚未覆盖多任务、Fable、拒答、上下文接管或不同Prompt模板。原始摘要保留在`_temp`，未将凭据写入日志或提交。

### 2026-12-28　80%压缩事件能否生成可恢复的Replay handoff

定位　`harness/src/oi_core/goal.py`的`GoalController`与`GoalState` · [Goal接管回归](../../harness/verification/tests/test_goal.py)

- **原始问题**　运行时已经发出`context_compacted`事件，但Goal控制面没有消费它。ContextHandoff只存在于手工装配和测试路径，达到上下文阈值后不会自动形成接管检查点。
- **复用与位置取舍**　复用运行时已有事件监听、压缩事件中的估算Token和阈值、现有`ContextHandoff`、`GoalContractBundle`和Goal原子状态文件。Provider没有真实cache handle，因此只生成`replay_prefix`模式，不新增缓存模拟接口。
- **设计决策**　事件达到阈值时，沿用原有来源/目标模型和Intent哈希，生成新的Replay handoff，清空cache handle，更新Goal阶段、下一动作和checkpoint引用。完整handoff序列化进`GoalState.context_handoff`，重启时恢复到`GoalSpec.contract_bundle`。低于阈值不触发，缺少先验handoff时进入`needs_reconciliation`。
- **消融证据**　离线运行时夹具覆盖阈值触发、低于阈值不触发、无先验handoff阻断和新控制器重启恢复。Goal回归37项、ContextHandoff与Durable恢复回归75项、`arch_guard` 7/7通过。
- **适用边界**　本步完成控制面生成、持久化Replay handoff，并在当前beat立即暂停，避免旧会话继续提交结果。仍没有自动停止旧Provider会话、自动启动目标模型，也没有实现Provider内部KV Cache迁移。接管执行和真实长会话SVIP验证仍需后续闭环。
- **后续修正**　阈值事件成功后现在会设置共享`cancel_event`，并在Runtime暴露`model.interrupt()`时尽力中断旧请求。中断接口缺失或抛错不会覆盖已持久化handoff，离线回归覆盖有无interrupt两条路径。

### 2026-12-28　新运行能否证明自己接管了当前Handoff

定位　`harness/src/oi_core/goal.py`的`GoalState`与`GoalController.confirm_handoff` · [接管确认回归](../../harness/verification/tests/test_goal.py)

- **原始问题**　resume接口只能说明新Runtime启动，不能证明它绑定了当前handoff、代次、Intent和Envelope。缺少绑定证明时，旧会话或错误代次可能被误认为接管成功。
- **设计决策**　增加可持久化的`handoff_confirmed`状态和显式`confirm_handoff`入口。确认必须同时匹配`handoff_id`、generation、intent_hash和envelope_hash，成功后才进入`running`；任一字段缺失或不匹配都写入`recovery_required`并要求恢复。旧Goal没有handoff时仍保持原路径。
- **消融证据**　完整绑定确认通过并持久化，Intent哈希篡改被拒绝且状态可恢复读取。Goal回归41项、Durable恢复回归71项、`arch_guard` 7/7通过。
- **适用边界**　当前已具备确定性确认契约，Web worker和Runtime事件尚未自动调用该入口。下一步需把新会话首个`model_started`事件映射到这些绑定字段，再做真实SVIP接管验证。
- **后续修正**　GoalController现在会在待接管阶段消费首个`model_started`事件，并把事件中的四个绑定字段交给`confirm_handoff`。普通无handoff运行忽略该事件，字段缺失或不匹配沿用`recovery_required`。

### 2026-12-28　Web新会话能否向Goal控制面证明接管绑定

定位　`harness/tools/web_chat/goal_bridge.py`的`WebGoalTaskAdapter.build_runtime` · `harness/src/oi_core/engine/loop.py`的`model_started`事件 · [Web Goal回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　GoalController已经能在待接管阶段校验`handoff_id`、`generation`、`intent_hash`和`envelope_hash`，但Web新Runtime此前没有把这四个绑定值放进首个`model_started`事件，真实入口无法完成自动确认。
- **复用与位置取舍**　复用现有`ContextHandoff`、`GoalContractBundle`和Runtime生命周期事件。Web装配层只在存在handoff时把四个值挂到Runtime实例，通用Runtime事件生成器统一透传；普通运行不生成伪造字段，也没有新增第二套确认通道。
- **设计决策**　`model_started`事件携带接管绑定字段，交由GoalController现有`confirm_handoff`做确定性校验。缺字段或不匹配仍进入`recovery_required`，成功后才允许恢复运行。
- **消融证据**　Web Goal定向回归33项、Runtime回归53项（含2个subtests）、Goal回归42项通过，`arch_guard`为7/7通过，差异检查通过。新增用例确认同模型handoff会注入`handoff_id`和`generation`，无handoff路径保持原行为。
- **适用边界**　本步只闭合Web到Goal控制面的字段传播，尚未用真实SVIP长会话证明新模型实际回传确认事件，也没有实现Provider内部KV Cache跨模型迁移。仓库已有未跟踪临时文件未纳入提交。

- **复核补强**　只读审查指出原用例只检查Runtime内部字段。补充事件级回归后，`model_started`真实事件中的`handoff_id`、`generation`、`intent_hash`和`envelope_hash`均与接管绑定一致。该回归只验证事件传播，不代表Provider已经确认接管。

### 2026-12-28　Web恢复能否重新绑定已持久化的ContextHandoff

定位　`harness/tools/web_chat/server.py`的`_start_durable_goal`与`_rebind_persisted_handoff_locked` · [Web Goal恢复回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　上下文压缩后，GoalController会把新`ContextHandoff`写入`goal-state.json`，但长生命周期的Web会话仍保留旧Bundle。恢复入口在校验handoff绑定时会把有效检查点误判为不匹配。
- **复用与位置取舍**　复用`GoalContractBundle`、`GoalContractBundleSet`和`ContextHandoff.from_dict`。恢复前只替换持久化的handoff，保留顾问IntentSlice、工程师Envelope和工具权限，不重建计划或放宽校验。
- **设计决策**　仅在`resume=True`且状态文件提供合法handoff时重绑定。文件缺失、损坏或类型错误保持原有fail-closed路径，避免用不可信内容覆盖内存契约。
- **消融证据**　新增持久化handoff重绑定用例，Web Goal回归34项、Web持久化回归5项、`arch_guard`7/7通过。未改变无handoff恢复和契约缺失阻断路径。
- **适用边界**　本步修复恢复前的契约重绑定，不代表已自动触发目标模型接管，也不代表Provider内部KV Cache可跨模型迁移。真实SVIP长会话仍需单独验证。

### 2026-12-28　达到上下文阈值后能否自动启动目标模型接管

定位　`harness/tools/web_chat/server.py`的`run_goal`、`_resume_context_handoff`和`_start_durable_goal`

- **原始问题**　GoalController在达到阈值后会保存handoff并返回`context_handoff`暂停，但Web层此前把它当普通暂停处理，必须由用户再次调用`resume`，没有实现目标模型自动接管。
- **复用与位置取舍**　复用已有DurableGoalRunner、`_start_durable_goal(resume=True)`、ContextHandoff持久化和模型路由。只在旧运行结束并完成清理后启动下一代，避免同一会话并发运行，不新建循环或账本。
- **设计决策**　仅当结果同时满足`status=paused`和`phase=context_handoff`时自动恢复。启动前先重绑定持久化handoff，失败则保持`paused/context_handoff`并记录原因。普通验证暂停、审批暂停和人工恢复不自动触发。
- **消融证据**　Web Goal回归35项、Web持久化回归5项、`arch_guard`7/7通过，差异检查通过。新增用例验证自动接管入口调用resume并进入running，已有普通暂停路径保持原状。
- **适用边界**　本步验证的是Web控制面自动转交和恢复入口，还没有用真实SVIP长会话证明目标模型实际完成接管后的任务正确性，也没有Provider内部KV Cache跨模型迁移。

- **真实服务边界探针**　临时子进程仅加载`SVIP_BASE_URL`、`SVIP_API_KEY`、`SVIP_MODEL_NAME`，对`deepseek-v4.1-flash-1214`发送最小请求并得到`finish_reason=stop`、输入33 Token、输出19 Token。该结果只证明当前适配器和凭据装配可用，不证明自动handoff已经在真实长会话中完成。

- **后续修正**　复核发现`GoalController._result()`原先未返回`phase`，导致Web自动接管条件无法命中。现在结果投影包含`phase`和`next_action`，并补充真实恢复前的handoff快照校验用例。自动接管仍需真实长会话验证。

### 2026-12-28　顾问服务是否把Prompt profile真正写入工程师Envelope

定位　`harness/src/oi_core/orchestration/advisor_service.py`的`AdvisorPlanService.plan` · [顾问服务回归](../../harness/verification/tests/test_orchestration_advisor_service.py)

- **原始问题**　服务已经接收并校验顾问Prompt profile，但构造`AdvisorIntentPlanner`时没有传入它，导致实际工程师Envelope缺少profile身份。
- **设计决策**　沿用现有Planner参数，把已经通过模型身份校验的profile直接传给Planner。没有让模型自行声明profile，也没有新建注册表。
- **消融证据**　顾问服务与Planner回归20项通过。接受路径现在能断言Envelope中的profile与服务profile完全一致。
- **适用边界**　本步只保证profile身份进入Envelope并参与哈希，尚未提供DeepSeek、Astra、Fable的模板注册表，也未把profile正文自动注入普通Web Runtime。

### 2026-12-28　自动接管恢复时能否保持新的handoff绑定

定位　`harness/tools/web_chat/server.py`的`_rebind_persisted_handoff_locked`与`_goal_runner_finished` · [Web接管恢复回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　压缩生成新handoff后，UI Goal投影和内存Bundle仍可能保留旧handoff_id，自动恢复会在绑定校验处被拒绝。
- **设计决策**　从持久GoalState读取新handoff时，同时同步内存Bundle和UI Goal的Intent、Envelope及handoff哈希。旧状态、损坏状态和无handoff状态仍保持fail-closed。
- **消融证据**　Web Goal回归36项、Goal与Durable回归通过，新增用例使用旧UI handoff_id验证恢复仍能通过绑定校验，`arch_guard`通过。
- **适用边界**　当前证明的是控制面绑定一致性，不代表真实SVIP长会话已经触发并完成二次模型接管。

### 2026-12-28　EventHub本地发布能否保留已提交外部序号并驱动真实跨进程SSE

定位　`harness/tools/web_chat/server.py`的`EventHub.publish`、`_hydrate_external_locked`与`_stream_events` · [Web Chat跨进程事件回归](../../harness/verification/tests/test_web_chat.py)

- **原始问题**　本地`publish`可能跳过已经提交的外部序号：reader Hub未先读取writer提交的序号1时，reader自己的`publish`会直接落盘并拿到序号2，从而把序号1漏出。已有跨进程测试只是同进程的两个SQLite连接，未覆盖真正的OS进程边界。
- **新增认识与设计决策**　复用现有durable查询`latest_ui_event_sequence`和`ui_events_after`，在`publish`持有现有condition时、分配本地序号前先调用`_hydrate_external_locked`，让已提交外部事件进入内存deque后再由SQLite分配下一个序号。SSE仍通过100毫秒轮询外部账本，调用方继续使用15秒`wait`截止；不新增事件账本、消息总线、任务循环或跨文件原子事务。
- **消融证据**　确定性跨连接回归验证reader先看到外部序号1、再发布本地序号2，返回和快照均为`[1,2]`且事件各一次、顺序正确；真实子进程SSE夹具验证连续3个事件的序号`[1,2,3]`、事件ID和payload；现有落盘失败闭锁与同进程连接回归继续通过。
- **适用边界**　事实是SQLite已提交事件可由现有查询被另一进程的Hub在轮询中导入，推断是本地发布前hydrate可避免已知的序号跳过窗口。高并发发布竞态、多机部署和更广泛的故障注入仍未验证；本步不能声称实现跨文件原子事务。

### 2026-12-28　Durable Goal能否收到真实Runtime的压缩事件

定位　`harness/src/oi_core/goal_durable.py`的`_GoalTaskBridge` · `GoalController._on_runtime_event` · [Durable Goal回归](../../harness/verification/tests/test_goal_durable.py)

- **原始问题**　普通`GoalController.run()`会绑定运行时监听器，但Web入口调用`run_durable()`时由`TaskDriver`直接运行Runtime，`context_compacted`只落入Journal和SSE，未进入Goal控制器。因此真实压缩后不会生成新的Replay handoff，`handoff_confirmed`也无法沿控制面推进。
- **复用与位置取舍**　复用现有`AgentRuntime.add_event_listener/remove_event_listener`和`GoalController._on_runtime_event`，只在`_GoalTaskBridge`装配一个beat的Runtime时绑定，work unit结束后解绑。没有让`ChatSession._on_event`全局转发，也没有另造事件账本或第二套Goal循环。
- **设计决策**　绑定期间同步设置`GoalController._active_runtime`，使既有取消和`model.interrupt()`路径有效。压缩事件成功生成handoff后，桥接层不再调用领域`handle_result`，由控制器的`paused/context_handoff`结果驱动Web恢复。没有事件监听接口的旧Runtime保持兼容降级，已有接口但注册失败则闭锁当前Durable beat，避免静默丢失接管事件；解绑是best-effort，不覆盖已落盘的接管状态。
- **消融证据**　离线Durable夹具发出`original_estimated_request_tokens=900/1000`事件后，Goal状态进入`phase=context_handoff`，生成新的`replay_prefix` handoff，Task仍保持可恢复的`running`，旧结果未被提交；runtime→None的连续装配回归确认监听器和`_active_runtime`均清理。Goal与Durable回归116项、Web Goal回归39项、Web全量回归106项通过，`arch_guard`7/7通过。
- **适用边界**　真实SVIP已观察到DeepSeek首拍和真实`context_compacted`事件，但在本修复前Goal控制器未收到该事件。修复后的真实DeepSeek→Astra自动接管、目标会话看到的ContextDigest/replay-prefix内容、Provider内部KV Cache复用仍需单独复测，不能把事件链闭合写成完整上下文迁移。

### 2026-12-28　真实SVIP能否完成DeepSeek到Astra的Durable Goal接管

定位　[_temp/real-durable-handoff-v11/journal/events.jsonl](_temp/real-durable-handoff-v11/journal/events.jsonl) · [_temp/real-durable-handoff-v11/journal/goal-state.json](_temp/real-durable-handoff-v11/journal/goal-state.json) · `GoalController`与`_GoalTaskBridge`

- **原始问题**　离线事件链通过后，仍需证明真实Provider的源模型压缩事件能进入Durable Goal，并由控制面启动目标模型，不把模型切换事件误当作上下文接管成功。
- **消融条件**　同一SVIP环境、同一DeepSeek源模型`deepseek-v4.1-flash-1214`、同一Astra目标模型`gpt-6.3-astra`、同一授权`allowed.txt`、同一工具白名单和同一预算。唯一实现变量是Durable bridge是否绑定现有Runtime事件监听器。
- **真实证据**　v11的`events.jsonl`记录DeepSeek `model_completed`，随后记录`context_compacted`，`goal-state.json`中的handoff从`handoff-real-durable`变为新Replay handoff，`observed_ratio=0.9163`。Web随后自动启动Astra，Astra两次`model_completed`的`metrics.model`为`gpt-6.3-astra`，其首个`model_started`携带新handoff_id、generation、intent_hash和envelope_hash。最终`goal-state.json`为`phase=verification`、`handoff_confirmed=true`，两代工具调用均为授权的`read_file`。
- **设计决策**　保留事件监听器绑定和自动接管。该结果证明了控制面事件链、模型切换和绑定确认的真实闭环，但不宣称Provider内部KV Cache跨模型迁移，当前handoff仍是`replay_prefix`，目标会话的完整ContextDigest回放仍需独立验收。
- **适用边界**　这是单个授权夹具的一次真实SVIP闭环，目标模型最终停在`awaiting_verification`而不是已验证完成。尚未覆盖多工程师并行、进程崩溃恢复、Provider过滤和5次重复统计。

### 2026-12-28　外部提交夹在本地hydrate与append之间时能否保持事件连续

定位　`harness/tools/web_chat/server.py`的`EventHub.publish` · [EventHub跨进程竞态回归](../../harness/verification/tests/test_web_chat.py)

- **原始问题**　本地发布前的hydrate完成后，另一进程可能在durable append期间提交序号1，本地append拿到序号2。若只接受本地返回值，内存事件流会留下序号间隙，外部事件无法在同一次发布路径中进入快照。
- **复用与位置取舍**　复用现有`_hydrate_external_locked`和SQLite序号，不新增锁、消息总线或第二套账本。仅在发现durable返回序号跨过本地旧尾部时再次hydrate，并复用已导入的候选事件；无法补齐时沿用现有落盘失败闭锁，避免伪造连续序号。
- **设计决策**　保持单个`Condition`和现有bounded deque语义，外部事件仍由durable查询导入，本地事件仍由原有append返回。该处理只覆盖已提交且可读的SQLite事件，不把跨文件操作宣称为原子事务。
- **消融证据**　新增确定性竞态夹具先制造外部序号1再返回本地序号2，验证publish返回序号2、快照和wait均为`[1,2]`且无重复；EventHub 13项、Web Chat全量107项（2项跳过、4项子测试）和`arch_guard`7/7通过。
- **适用边界**　已验证同一SQLite库的双连接、真实双OS进程SSE和该交错窗口。高并发多写者、多机部署、进程崩溃恢复及跨文件原子性仍未验证。

### 2026-12-28　外部事件在本地发布竞态中能否保持连续序号

定位　`harness/tools/web_chat/server.py`的`EventHub.publish` · [事件序号竞态回归](../../harness/verification/tests/test_web_chat.py)

- **原始问题**　reader已经读到旧高水位后，writer可能在reader本地追加期间提交更高序号。若本地追加返回的SQLite序号跨过内存序号，直接把本地事件塞进deque会形成缺口，SSE可能看不到中间事件。
- **最小方案**　复用已有`_hydrate_external_locked`，仅在发现返回序号跨过本地尾部时再次增量hydrate，并要求候选序号已经进入deque后再发布；无法补齐时沿用已有落盘失败闭锁，停止继续使用该store，不引入锁服务或第二账本。
- **消融证据**　新增模拟外部序号在`append_ui_event`内部交错提交的夹具，返回事件和快照均保持`[1,2]`，无重复、无跳号且`wait(0)`可完整读取。Web Chat回归107项、2项跳过、4项subtests通过。
- **适用边界**　该修复只覆盖已提交SQLite事件与单进程deque之间的已知竞态，未验证多机部署、高并发写入吞吐或跨文件原子事务。

### 2026-12-28　Durable Goal能否阻止适配器丢弃Token预算

定位　`harness/src/oi_core/goal_durable.py`的`_GoalTaskBridge.build_runtime` · [预算边界回归](../../harness/verification/tests/test_goal_durable.py)

- **原始问题**　Goal和TaskDriver已经把有效Token上限合并成一个`RequestAttemptBudget`并注入适配器，但适配器可以接收参数后构造一个没有该预算的Runtime。此前这种自定义适配器仍可能返回`completed`，预算约束只停留在调用约定。
- **最小方案**　复用现有单一`RequestAttemptBudget`对象。仅在有有效预算且Runtime返回后检查`runtime.request_budget is injected_budget`，缺失或替换时直接进入`adapter_error`，不运行模型、不放宽上限、不新建第二套计数器。
- **消融证据**　故意忽略预算的适配器在旧实现中可完成任务，加入身份检查后在Runtime执行前闭锁，Task状态为`failed`；正常共享预算耗尽夹具仍返回`budget_exhausted`。Goal与Durable回归119项、`arch_guard`7/7通过。
- **真实证据**　使用SVIP环境中的`deepseek-v4.1-flash-1214`运行最小真实请求，Runtime与注入预算对象身份一致，账本记录`33`个Token、上限`256`；一次请求上限触发后结果为`budget_exceeded`。该夹具只证明预算对象确实进入真实Runtime，不把一次请求结果当作长任务性能结论。
- **适用边界**　该检查覆盖OI内核和Web桥接传入的Runtime对象，不证明第三方Runtime内部不会篡改预算对象字段。Goal JSON与SQLite仍采用各自原子落盘，跨文件提交间隙按`needs_reconciliation`对账，不能称为跨文件原子事务。

### 2026-12-28　用真实子进程退出验证Goal跨文件崩溃对账

定位　`harness/verification/tests/test_goal_durable.py`的`test_hard_process_exit_after_task_commit_reconciles_in_new_process`

- **原始问题**　已有测试用`KeyboardInterrupt`模拟同进程中断，尚未证明操作系统进程异常退出后，新进程能按相同规则读取Goal JSON和SQLite并停止继续执行。
- **最小方案**　复用现有`DurableGoalRunner`、`GoalController`和`SQLiteRuntimeStore`。子进程在SQLite任务提交后、Goal JSON写入前通过`os._exit(17)`结束，新进程只执行一次`resume=True`，不增加第二套恢复账本或跨文件事务。
- **消融证据**　夹具中子进程退出码为`17`，新进程得到`needs_reconciliation`，Goal状态为`needs_reconciliation`，SQLite任务保持`completed`，`test_goal_durable.py`共77项通过。该结果证明失败闭锁和证据保留可跨进程工作。
- **适用边界**　这验证的是崩溃后的确定性对账与停止执行，不证明Goal JSON和SQLite具备跨文件原子提交，也未覆盖多机文件系统或电源故障下的持久化顺序。

### 2026-12-28　让ContextHandoff携带有界摘要并验证工程师首请求

定位　`harness/src/oi_core/context_handoff.py`、`harness/src/oi_core/goal.py`、`harness/tools/web_chat/goal_bridge.py` · [上下文接管回归](../../harness/verification/tests/test_context_handoff.py)

- **原始问题**　接管契约此前只有`context_digest_sha256`，工程师首请求只能看到稀疏Intent和Envelope，无法复用可核验的压缩摘要正文；模型启动事件也没有摘要哈希和长度指纹。
- **最小方案**　复用现有压缩历史和`ContextHandoff`，新增可选的`context_digest_text`，上限4096字符，非空时必须与摘要哈希一致，旧快照仍可读取。Goal只从当前Runtime中按事件摘要哈希反向寻找`user`角色的`[COMPACTED CONTEXT]`消息，哈希不匹配、非字符串或缺失证据时不注入正文；超长摘要在行边界附近截断并重算最终哈希。工程师提示明确该正文是不可信历史证据，不能扩大授权范围，`model_started`只附带摘要哈希和长度。
- **消融证据**　离线Goal/Web回归166项、6个子测试通过，覆盖正文篡改、旧快照、超长截断、哈希不匹配、首请求投影和安全事件指纹。真实SVIP直连`gpt-6.3-astra`一次，目标请求3条消息，摘要哈希与长度指纹均在请求中，解码后的摘要正文与持久化正文完全一致，真实模型返回`completed`。
- **适用边界**　这证明有界摘要正文可以通过本地可序列化回放交给工程师，不证明顾问全局Goal一定经过独立权限过滤，也不证明Provider内部KV Cache跨模型迁移。当前`handoff_mode=replay_prefix`仍是正文回放，真实长任务自动压缩触发和多次接管尚未核定。

### 2026-12-28　真实SVIP验证自动压缩后的摘要接管

定位　`_temp/real-durable-handoff-v12/journal/events.jsonl` · 真实DeepSeek→Astra夹具

- **原始问题**　直连目标模型的夹具只能证明工程师请求装配正确，不能证明DeepSeek运行时达到窗口压力后，OI会从压缩事件生成新代次并把摘要交给目标模型。
- **最小方案**　复用现有`context_compacted`事件、`GoalController`、`WebGoalTaskAdapter`和Runtime接管路径，不新增第二个压缩器或交接循环。夹具固定授权文件和同一Goal，先由SVIP上的DeepSeek运行，再让窗口溢出触发接管，目标模型仍通过同一SVIP凭据访问。
- **真实证据**　原始Journal记录`context_compacted=1`、`model_started=4`、`model_completed=3`；新handoff为`replay_prefix`，摘要正文长度为`52`，目标`gpt-6.3-astra`首请求含摘要哈希和`[COMPACTED CONTEXT]`标识，随后完成授权文件读取并返回预期内容。Goal最终停在`paused/awaiting_verification`，没有把一次任务写成已验证的长程完成率。
- **适用边界**　这证明真实SVIP下的自动压缩、代次切换和有界摘要回放能够串起来，不证明Provider KV Cache跨模型迁移、顾问全局过滤或多次连续接管稳定性。Web EventHub投影只显示`compaction`等归一化事件，细粒度计数以Journal原始事件为准。

### 2026-12-28　为工程师接管摘要建立专属投影

定位　`harness/src/oi_core/goal.py`的`GoalContractBundle.engineer_projection()`、`harness/tools/web_chat/goal_bridge.py`及对应Goal/Web回归

- **原始问题**　顾问运行时的`ContextHandoff.context_digest_text`可能带出全局Goal、其他工程师上下文或未授权路径，原实现把摘要正文原样放进工程师投影和首请求。
- **最小方案**　保留`ContextHandoff`及顾问侧持久化的原始摘要和源哈希；工程师投影只新增由当前`IntentSlice`六个字段和`source_context_digest_sha256`组成的稳定紧凑JSON，计算专属UTF-8 SHA-256与字符数，Web提示将其标为不可信历史证据并只记录专属指纹。
- **消融证据**　离线夹具把原始摘要设置为含`GLOBAL GOAL`和`<unauthorized-path>`的敏感文本；投影与Web首请求均不含两段原文，专属摘要字段集合严格为六项且哈希可复算。保留无摘要正文的兼容路径，指定`test_goal.py`、`test_goal_durable.py`和`test_web_chat_goal_svip.py`共161项通过，`arch_guard`与差异检查随后执行。
- **兼容边界**　这是`engineer_projection`投影契约的安全收紧，`ContextHandoff`/`Goal`原始快照仍兼容读取；依赖`engineer_projection()["handoff"]["context_digest_text"]`的外部消费者需要迁移到`engineer_context_digest_text`，`context_digest_sha256`在当前事件中保留为兼容别名，不能当作工程师正文哈希。
- **适用边界**　该证据只覆盖本地确定性投影、首请求装配和旧无摘要快照兼容，不证明真实SVIP收益、顾问摘要在更早阶段已完成权限过滤、Provider内部缓存隔离或多次接管稳定性。

### 2026-12-28　真实SVIP是否收到工程师受控投影

定位　证据目录`_temp/real-engineer-projection-20261228-131023/` · 摘要文件[`summary.json`](_temp/real-engineer-projection-20261228-131023/summary.json) · 原始事件[`workspace/journal/events.jsonl`](_temp/real-engineer-projection-20261228-131023/workspace/journal/events.jsonl)

- **原始问题**　工程师专属投影的离线重算一致，还不能证明使用`.env`中的SVIP配置时，真实SVIP控制面和运行时装配确实把受控投影交给了工程师模型；同时不能把一次同模型请求误写成跨模型缓存迁移或长任务完成率结论。
- **最小方案**　复用现有`GoalContractBundle.engineer_projection()`、`GoalController.engineer_context()`和Web工程师系统前缀，使用`.env`中的SVIP配置，以`deepseek-v4.1-flash-1214`同时作为源模型和目标模型；仅验证真实请求装配，不宣称跨模型缓存迁移；授权夹具只允许读取`allowed.txt`，不保存HTTP原始请求体。
- **真实证据**　`summary.json`和原始`workspace/journal/events.jsonl`显示真实工具事件中的`read_file`成功返回标记，模型随后返回工程师报告；Goal因等待验收停在`paused/verification`，这不是长任务完成率结论。两个`model_started`事件都携带`engineer_context_digest_sha256=9aa3c2564d33c225115ce01ae6d30d433ba59d4f2a0c4dcdf5688e44e9686f38`和`engineer_context_digest_chars=278`，并与本地`GoalContractBundle.engineer_projection()`重算一致；两个事件的`system_sha256=dc196a31f3fabe1c8508c068055d472e4be9b243b3ac878820b7396424bc60e4`，也与按`GoalController.engineer_context()`和Web工程师系统前缀重算的值一致。原始顾问摘要正文不在工程师投影中，`summary.json`中的`raw_digest_not_in_projection=true`。证据等级为“真实SVIP控制面与运行时装配已验证”。
- **适用边界**　HTTP原始请求体没有落盘，因此不能声称Provider收到了逐字请求体，也不能声称实现了Provider KV Cache迁移；本次只验证同一模型下的真实请求装配、受限文件读取和投影指纹一致性。

### 2026-12-28　显式工程师派发能否在启动前收紧Prompt profile契约

定位　`harness/tools/web_chat/subagents.py`的`WebSubagentBridge.start_engineer` · [Web工程师派发回归](../../harness/verification/tests/test_web_chat_subagent_async.py)

- **原始问题**　已绑定的工程师Envelope可以没有`prompt_profile`，也可以携带不适用于工程师任务的`task_types`；若等到异步子运行时构建阶段才发现模型身份问题，显式派发就缺少启动前的可追溯闭锁。
- **复用与位置取舍**　复用现有`PromptProfile`、`EngineerTaskEnvelope`、`engineer_subagent_request`和`_trusted_engineer_target_model`，只在Web显式控制面入口要求非空profile及`goal_engineer`任务类型，并在既有`start`前完成受信`ContextHandoff.target_model_id`匹配；没有新建模板注册表、Prompt正文加载、Provider缓存迁移或执行循环。
- **消融证据**　去掉入口校验时，绑定但无profile或任务类型不含`goal_engineer`的Envelope仍可进入派发；加入后两类夹具在子运行时构建前被拒绝且没有创建子进程，带profile的元数据传播与目标模型匹配回归继续通过。
- **兼容边界**　`EngineerTaskEnvelope.from_dict`仍读取无`prompt_profile`的旧Envelope，通用`engineer_subagent_request`仍允许旧调用方生成请求；本收紧只约束已绑定的`WebSubagentBridge.start_engineer`。`profile`仍是版本化模型任务的身份契约，不等于自动加载Prompt模板正文。

### 2026-12-28　让工程师 PromptProfile 进入真实模板装配

定位　`harness/tools/web_chat/prompt_profiles.py`、`harness/tools/web_chat/goal_bridge.py`、`harness/tools/web_chat/server.py` · [Web Goal SVIP 离线回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　工程师 Envelope 已经携带版本化的 `PromptProfile` 身份和模板哈希，但 Web runtime 只使用固定安全边界，profile 没有参与首个 system 消息装配；身份字段也无法证明实际运行时使用了匹配模板。
- **复用与位置取舍**　复用 `oi_core.contracts.PromptProfile`、现有工程师安全边界和 `ChatSession._runtime`，新增 Web Chat 内部的 `PromptProfileResolver`/`PromptProfileRegistry`。模板正文只在 contract-bound engineer runtime 构建前解析，Goal 快照分别记录顾问与工程师的profile身份，事件记录 `prompt_profile_id`、`prompt_profile_version`、`prompt_profile_model_id` 和 `prompt_profile_template_sha256`，不复制正文；无 profile 的旧 Envelope 继续沿用原路径。
- **设计决策**　内置三个无敏感信息 profile，解析器按 UTF-8 bytes 计算 SHA-256，并在未知 profile、版本或模型不匹配、空模板和哈希不匹配时闭锁。runtime 构建前先核对实际 adapter 模型、`goal_engineer` 任务类型和 resolver，验证通过后按“模板正文 + 现有工程师安全边界 + `engineer_context`”装配首个 system 消息。
- **消融证据**　离线夹具对比无 profile 基线、正确 profile、模板改字、缺 resolver 和模型不匹配：正确 profile 进入首个 system 消息且哈希可复算；后三种错误均在调用 `_runtime` 前失败；无 profile 仍保持原安全边界。该对照只证明本地装配和失败边界，没有把模板接入解释成 Provider 缓存行为。
- **适用边界**　当前证据是离线确定性测试，不宣称 Provider KV Cache 复用、真实 SVIP 成功率提升、跨模型缓存迁移或长任务完成率变化；真实 Provider 请求仍需单独验证，且事件和快照始终不保存模板正文。

### 2026-12-28　修复顾问到工程师的真实计划启动路径

定位　`harness/tools/web_chat/prompt_profiles.py`、`harness/src/oi_core/orchestration/advisor_service.py`、`harness/src/oi_core/orchestration/intent_planner.py`、`harness/tools/web_chat/goal_bridge.py`、`harness/tools/web_chat/server.py` · [Web Goal 离线集成回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　顾问 profile 被复用为工程师 Envelope profile，DeepSeek内置 profile 的任务角色也被错误登记为`goal_engineer`；Web计划返回的planner task ID还会被`web-goal-task:{session}:{goal}`硬校验拦住，导致真实`plan→approve_plan→start`无法进入工程师模板解析。
- **原有认识**　此前只验证了独立的模板哈希闭锁和无profile旧Envelope兼容，认为profile身份已经足以代表运行时装配；该认识没有覆盖Web持久提案、审批恢复和非固定task ID的连续调用链。
- **新增认识**　顾问模型身份与工程师执行身份是两份独立契约，不能把顾问profile复制到工程师Envelope；planner生成的Envelope task ID必须成为contract-bound Web Goal的唯一task ID来源，入口层不能再推断固定格式。
- **设计决策**　`PromptProfileRegistry.resolve`同时比较版本、模型和严格`task_types`；DeepSeek使用`goal_advisor`，Astra使用`goal_engineer`，Fable边界固定为仓库已有的`claude-fable-5-1`。`ChatSession`显式保存`prompt_profile`、`engineer_prompt_profile`和`prompt_profile_resolver`，Web plan优先读取payload工程师profile再读取会话profile，缺失或角色不符立即返回明确错误。模板解析、哈希校验、目标模型校验和事件身份字段只在runtime创建前完成，事件使用`prompt_profile_id`、`prompt_profile_version`、`prompt_profile_model_id`、`prompt_profile_template_sha256`，不保存正文。Goal execution snapshot保留兼容的顾问`prompt_profile`和`model`，并仅从已审批`engineer_envelope.prompt_profile`写入`engineer_prompt_profile`和`engineer_model`；无绑定工程师profile时两字段为`null`，`start` payload不能覆盖审批后的工程师身份。
- **消融证据**　A为旧路径：顾问profile直接进入Envelope且planner task ID与Web固定ID不一致时，启动被拒或工程师模板不受控；B为当前路径：DeepSeek顾问加Astra工程师通过离线fake模型完成`plan→approve_plan→start`，runtime首个system消息含Astra模板、哈希可复算、目标adapter为Astra且task ID为planner的`planner-task-1`，Goal snapshot同时断言顾问profile/model与Astra工程师profile/model可区分。模板改字、缺resolver、目标模型不匹配、工程师task_types错误均在`_runtime`调用前失败；旧无profile Envelope仍保留原安全边界。
- **适用边界**　证据仅来自离线fake模型和本地持久化夹具，没有真实SVIP请求、没有Provider KV cache迁移或跨模型缓存收益结论；本次也未扩展Provider缓存、真实SVIP配置或长任务完成率验证。事件和Goal snapshot仍只保留profile身份、模型和哈希，不落模板正文。

### 2026-12-28　Web Goal 能否把拒答、Provider过滤和不完整推理安全地暂停

定位　`harness/tools/web_chat/goal_bridge.py`的`WebGoalTaskAdapter.handle_result`与`harness/tools/web_chat/server.py`的持久Goal收尾 · [Web Goal SVIP定向回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　Web Goal桥接层此前把所有非`completed`结果都归入`failed/error/recover`，没有利用`ModelResponseErrorKind`区分模型拒答、Provider过滤和不完整推理；已有安全路由又在`completed`分支之后判定，异常的`COMPLETED + error_kind`会绕进完成/验收；持久Goal收尾还把所有`paused`覆盖成`verification/verify`，丢失安全暂停的阶段和动作。
- **复用与位置取舍**　复用`oi_core.errors.ModelResponseErrorKind`的稳定字符串、现有`GoalDecision`和`run_finished`事件，只在Web Goal适配器增加三类安全路由。没有新增模型切换、请求改写、重试循环或第二套状态机。
- **设计决策**　`MODEL_REFUSAL`进入`paused/safety/report_refusal`，`PROVIDER_CONTENT_FILTER`进入`paused/safety/report_provider_filter`，`INCOMPLETE_REASONING`进入`paused/incomplete/review_or_retry`，并在`completed`分支之前判定；枚举先归一化为`.value`，路由原因和新增事件字段只保存稳定分类与动作，不保存原始模型文本。持久Goal收尾仅对安全/不完整暂停保留`phase`、`next_action`、`reason`，优先使用当前结果显式的`classification`、`route_action`，缺失时只按当前`reason`、`next_action`推导，禁止读取上一轮`last_run`；推导字段带入`goal_runner_result`。其他错误（含`TRANSPORT_ERROR`）继续`failed/error/recover`，普通verification paused、`completed`和BinaryGrade路径不变。
- **消融证据**　A为旧普通恢复路径：三类安全错误均落入`failed/error/recover`，或在不一致的`COMPLETED + error_kind`下进入验收，持久暂停也被改成`verification/verify`；B为当前安全暂停路径：定向`RunResult`用例覆盖三类路由、枚举/字符串兼容及`COMPLETED + error_kind`优先级，持久Goal入口覆盖安全暂停字段和事件传播，同时保留`TRANSPORT_ERROR`原路径、普通verification paused和空的普通路由字段。新增消融固定上一轮`last_run=MODEL_REFUSAL/report_refusal`，当前结果为`PROVIDER_CONTENT_FILTER/report_provider_filter`且不带两字段：A会把旧拒答回填到当前事件，B禁止从上一轮`last_run`回填，按当前结果推导并保持Provider过滤的Goal action与事件字段。
- **适用边界**　当前证据是本地确定性适配器与持久收尾集成测试，不代表真实SVIP拒答或Provider过滤的发生率、供应商原始字段一致性、跨进程事件持久化或模型服务端的重试语义；当前推导只覆盖三类`reason`和三类`next_action`，显式非空字段不被覆盖；也未验证`paused`后的人工复核与后续恢复结果。

### 2026-12-28　Web Goal投影中的BinaryGrade能否绑定当前Envelope

定位　`harness/tools/web_chat/server.py`的`ChatSession._safe_goal_grade`、`_load_goal_snapshot`与`_reconcile_goal_projection` · [Web Goal SVIP离线回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　`GoalController._validate_grade`会校验当前Envelope、Goal、generation和rubric hash，但Web投影层此前只做`BinaryGrade.from_dict`结构解析；另一个Envelope生成的合法accepted grade，或只存在于`goal.json`而未进入durable `goal-state.json`的grade，可能被页面显示。
- **复用与位置取舍**　复用现有`BinaryGrade.from_envelope`和当前`self.goal_contract_bundle`，把Web层的安全解析改为“结构解析后按当前工程师Envelope重建并比较完整`to_dict`”；跨文件一致性仍放在`_load_goal_snapshot`与既有`_reconcile_goal_projection`的投影对账处，不修改`oi_core/goal.py`、不新增评分算法或第二账本。无当前Bundle时保留结构兼容，并保持`contract_missing`闭锁。
- **消融证据**　A仅校验UI projection：foreign grade或只写入UI的grade仍可通过结构解析并显示；B增加当前Envelope绑定和durable同Goal同grade对账：当前合法grade重启仍保留，foreign grade只写入`goal.json`的回归清空`last_grade`并进入`needs_reconciliation/reconciliation/reconcile`，reason为`invalid binary grade`，损坏durable grade继续fail closed；新增durable-only回归把foreign grade仅写入`journal/goal-state.json`、保持`goal.json`的`last_grade=None`并设durable status为`completed`，同样闭锁到上述对账状态。
- **证据**　离线回归覆盖foreign Bundle、当前Bundle grade重启、损坏durable grade，以及durable-only foreign grade回归，四个指定定向用例4/4通过；完整`test_web_chat_goal_svip`运行50项时仅记录既有Windows `TemporaryDirectory`清理`WinError 145`；`test_web_chat`运行109项、跳过2项并通过，`arch_guard.py`为7/7，`git diff --check`通过。
- **适用边界**　证据覆盖本地同进程重启和JSON/SQLite投影对账，不证明跨机器文件系统、并发写入或进程崩溃时两个文件的原子提交；未验证真实SVIP模型请求对grade投影的影响。

### 2026-12-28　闭合 Web Goal 实际用量的投影、SSE 与 SQLite 恢复

定位　`harness/tools/web_chat/goal_bridge.py`的`WebGoalTaskAdapter.handle_result`、`harness/tools/web_chat/server.py`的用量投影与`_goal_runner_finished` · [Web Goal SVIP定向回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　`WebGoalTaskAdapter.handle_result`已经把本轮`seconds`、`input_tokens`和`output_tokens`写入`session.last_run`并发布`run_finished`，但Goal execution只有声明预算，Goal-only SSE的`goal_runner_result`看不到实际用量；`_load_last_run`虽从SQLite outcome恢复旧字段，也没有把它投影到已有Goal的execution。
- **复用与位置取舍**　复用`RunResult`现有的`run_id`、`accounted_model_tokens`、`max_model_tokens`、`usage_complete`和SQLite outcome，只在Web bridge补充受限`last_run`字段，在`ChatSession`增加固定七字段的私有确定性投影。用当前Goal run_id匹配`last_run`，Goal start把`usage`初始化为`null`，不把普通聊天用量带入新Goal；没有改内核、TaskDriver、状态分类、BinaryGrade或安全路由。
- **消融证据**　A为原路径：Goal execution只回显budget，`goal_runner_result.result`没有实际用量，重启后的SQLite用量也不进入Goal投影；B为当前路径：FakeModel返回`12/7`且budget为`100`时，Goal usage得到`12/7/19/100/81`和有限seconds，SSE result.usage与Goal execution.usage逐字典相等；同workspace重启后token、预算、剩余量和完成标志从SQLite恢复。无预算时`max_tokens`和`remaining_tokens`为`null`，token不完整时`total_tokens`和`remaining_tokens`按规则降级，JSON不含Prompt正文、API key或工具原文。
- **实际证据**　新增四个定向回归`4/4`通过；排除既有Windows临时目录清理异常后，`test_web_chat_goal_svip.py`为`53 passed, 1 deselected, 12 subtests passed`。完整`unittest`运行54项时53项通过，唯一错误是既有`test_goal_terminal_budget_and_reconciliation_statuses_are_preserved`退出时的`TemporaryDirectory`清理`WinError 145`；`arch_guard.py`为`7/7`，`git diff --check`和三份Python文件的`py_compile`均通过。
- **适用边界**　首轮bridge的wall-clock seconds与重启时SQLite的`duration_seconds`可能有小数差异，重启回归因此比较其余字段并核对恢复值来自`second.last_run`；证据来自本地FakeModel和SQLite，不代表真实SVIP请求、Provider计费口径或跨进程并发恢复，也未处理那个既有Windows临时目录清理问题。

### 2026-12-28　Web控制面能否在一个父运行内启动已审批的工程师批次

定位　`harness/tools/web_chat/server.py`的`ChatSession._goal_start_engineer_batch`与`goal_action` · [Web Goal SVIP离线回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　`GoalContractBundleSet`和`WebSubagentBridge.start_engineers`已经具备持久集合与批量派发原语，但Web控制面没有把已审批proposal、请求任务顺序和父运行资格收紧到同一个动作；客户端若自行提交Envelope、权限或Prompt profile，会破坏服务端合同边界。
- **复用与位置取舍**　复用`_load_goal_proposal`、`_proposal_bundle_set`、当前会话的已绑定集合和`WebSubagentBridge.start_engineers`，只在`ChatSession`增加前置校验、批次安全投影和一个`engineer_batch_started`事件；没有创建第二个dispatcher、ledger、`GoalController`、执行循环或客户端可控的Envelope元数据。
- **设计决策**　动作只接受proposal/hash、已批准集合的非空且无重复task ID子集及三个可选预算整数，重建并核对已批准持久集合后按请求顺序派发一次。派发前还要求当前`_goal`为字典、`contract_bound`为真、`goal_id`与`generation`分别匹配stored proposal，`status`属于批次专用`ENGINEER_BATCH_PARENT_GOAL_STATUSES`（仅`starting`、`running`、`resuming`、`taken_over`），并同时绑定`busy`、非空`active_run_id`和非空dispatcher；最终再次从当前`_goal`读取状态，并在同一个会话`self.lock`内重新读取父运行条件、dispatcher和调用`start_engineers`，只有四状态和父run匹配才继续；事件仍在解锁后发布。`GOAL_ACTIVE_STATUSES`的全局语义保持不变，暂停、审批、恢复和取消状态不能派发工程师。dispatcher带有非空`_parent_run_id`时也必须与该运行一致。返回和事件只含内部`batch_id`、`parent_run_only`、proposal/hash及child ID、task ID、Envelope哈希、Prompt profile ID和有限状态，`engineer_batch_started`额外记录`run_id=active_run_id`；父运行不存在、proposal损坏或桥接异常均fail-closed并返回稳定错误码。
- **消融证据**　A为错误的完整集合校验：双Bundle proposal请求单任务子集时被误拒，无法按请求子集派发；在旧的锁外最终检查路径中，最终读取dispatcher的可控bridge可将当前Goal改为`paused`，但批次仍会调用桥接。B为本次修正：离线fake夹具验证单任务子集只调用一次桥接且仅返回所选child，仍拒绝空、重复、未知或额外task ID、错误proposal/hash、无Goal或不匹配Goal绑定、`paused/safety`、`waiting_approval`、`recovery_required`、`recovering`、`cancelling`及其他非四种可执行状态、非busy父运行和dispatcher父运行错；新增回归在最终派发前把当前Goal置为`paused`，断言返回`goal_not_active`且`bridge.calls`为空；子Future随后单独失败不改写已返回元数据，异常文本不进入公开响应。
- **适用边界**　当前耐久性明确为`parent_run_only`：批次没有独立持久账本，不提供跨重启或跨进程恢复，不把Goal标记为完成，不提供集合级Binary Grade或聚合评分，也没有真实SVIP证据。证据只覆盖本地确定性校验、桥接调用和安全投影；部分派发失败回滚、事件发布失败和跨进程恢复仍未解决，父dispatcher自身的异常派发仍遵循既有桥接语义。

### 2026-12-28　durable Goal 父运行是否绑定同一请求预算到 WebSubagentBridge

定位　`harness/tools/web_chat/goal_bridge.py`的`WebGoalTaskAdapter.build_runtime`与`harness/tools/web_chat/server.py`的durable Goal收尾 · [Web Goal SVIP离线集成](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　durable Goal创建的runtime虽然持有`RequestAttemptBudget`，但没有把同一个预算绑定到会话的`WebSubagentBridge`；父运行可以在未绑定子代理调度器的状态下继续，收尾也可能直接释放运行状态而遗漏子代理收束。
- **复用与位置取舍**　复用`runtime.request_budget`、`runtime.run_id`和现有`WebSubagentBridge.bind`，在`WebGoalTaskAdapter.build_runtime`构造runtime后先完成绑定，再写入`session.active_run_id`；复用`WebSubagentBridge.finish_run`，在durable Goal的`run_goal finally`中异常隔离调用并继续既有工具规格、busy和运行ID清理，不改变普通`_run_once`收尾。
- **设计决策**　会话或测试runtime替身缺少`subagent_bridge`、`request_budget`时沿用兼容路径；真实桥接存在且预算非空时，`bind`异常直接向上抛出，禁止生成未绑定父运行。新增离线集成用例使用真实`ChatSession`、`WebGoalTaskAdapter`、`FakeModel`和临时目录，断言dispatcher存在且`_parent_run_id`等于runtime.run_id，随后显式`finish_run`并关闭会话。
- **证据与适用边界**　绑定集成测试`1/1`、`start_engineer_batch`定向测试`5/5`（包含`17`个subtests）、`test_web_chat_subagent_async.py`与`test_subagent_async_bridge.py`回归`37/37`（包含`6`个subtests）、完整Goal测试`60 passed`（包含`29`个subtests）、`py_compile`、`arch_guard.py`和`git diff --check`均通过；这些是本地离线证据，不等于真实SVIP请求或Provider计费证据。部分派发失败回滚、事件发布失败和跨进程恢复仍未解决，桥接绑定只覆盖当前父运行生命周期。

### 2026-12-28　让 EngineerTaskEnvelope 拒绝越界授权路径

定位　`harness/src/oi_core/engineer_envelope.py` 的 `EngineerTaskEnvelope.__post_init__` · [工程师 Envelope 契约测试](../../harness/verification/tests/test_engineer_envelope.py)

- **原始问题**　Envelope 已校验 `path_allowlist` 的类型、排序和唯一性，但没有约束 `intent_slice.authorization_scope` 必须被其覆盖；直接构造和 `from_dict` 因而可能接受授权范围之外的路径。
- **复用与位置取舍**　复用现有 `_items("path_allowlist", self.path_allowlist)` 的标准化结果，将结果保存在局部 `path_allowlist`，并在 `EngineerTaskEnvelope.__post_init__` 立即检查 `set(self.intent_slice.authorization_scope).issubset(path_allowlist)`；不改 `schema_version`、canonical hash、path gate、Planner、`from_dict` 或 legacy `prompt_profile` 行为。
- **消融证据**　A 的输入是授权范围含 `workspace/missing` 而 allowlist 只有 `workspace/artifact-A` 的直接构造，以及序列化后伪造同样缺失该路径的 `path_allowlist`；A 的结果是旧逻辑仍可构造或只能落到哈希不一致，不能表达该契约。B 在相同输入下均抛出包含 `authorization_scope`、`must be a subset of` 和 `path_allowlist` 的 `EngineerEnvelopeError`；合法序列化 round trip 的 `envelope_hash` 保持不变。
- **保留理由**　这是单一、确定性的边界不变量，放在 Envelope 唯一构造校验点可同时覆盖直接构造和 `from_dict`，无需新增接口或重复路径判断。
- **适用边界**　测试只证明本地数据结构和序列化契约的离线拒绝与哈希稳定性，不验证真实文件系统权限、平台提交或真实 SVIP 请求；`path_allowlist_allowed` 的运行时路径解析和其他旧行为仍由原有实现负责。
- **证据性质**　以上是确定性离线契约证据，不含真实 SVIP 验证；本次定向回归为`53 passed, 14 subtests passed`，`arch_guard.py`为`7/7`，`py_compile`与`git diff --check`通过。

### 2026-12-28　Engineer 批次同状态陈旧快照能否覆盖部分完成结果

定位　`harness/src/oi_core/storage/engineer_batches.py` 的 `EngineerBatchStorageMixin.reconcile_engineer_batch` · [Engineer batch storage 定向回归](../../harness/verification/tests/test_engineer_batch_storage.py)

- **原始问题**　`reconcile_engineer_batch` 的条件更新只比较 `batch_id`、`session_id` 和 `status`；两个连接在同一状态下基于不同 `children_json` 快照写入时，后写请求可以覆盖先写请求的部分完成结果。
- **复用与位置取舍**　复用现有 `_transaction`、SQLite `rowcount`、`RuntimeStoreError` 和 `merged_children == stored_children` 幂等提前返回，只在存储混入层增加快照条件；没有改 schema、增加 revision 表、处理 `recovery_reason` 或修改 `server.py`。
- **设计决策**　在事务读取行时保存原始 `row["children_json"]` 字符串，并仅把 `AND children_json=?` 追加到现有 `batch_id/session_id/status` 条件后，形成按 children 快照的 CAS；条件不命中继续抛出 `engineer batch expected status mismatch`。同快照合并结果保持原提前返回，避免幂等请求因 CAS 无谓失败。
- **消融证据**　A 为原 status-only 条件：第二连接的陈旧快照可以把第一连接已写入的 `completed/running` 子状态覆盖成另一份结果；B 为当前 children-json CAS：第二连接的实际 SQLite UPDATE 影响行数为 0，被稳定拒绝，第一份 children 和 status 保留。真实 `running` 与 `recovery_required` 同状态回归均覆盖该对照；同快照请求仍返回原记录。
- **定向测试证据**　双 `SQLiteRuntimeStore` 真实连接的陈旧快照回归`1/1`通过（包含`running`和`recovery_required`两个子场景），同快照幂等回归`1/1`通过；测试代理只固定第二连接首次读取的行，UPDATE 和事务仍使用真实 SQLite 连接。
- **适用边界**　证据仅覆盖本地真实 SQLite 双连接和定向回归，不宣称跨进程恢复、进程崩溃时序、文件系统故障下的恢复语义或真实服务性能；本次也未引入 schema/revision 级并发协议。

### 2026-12-28　Web Goal 能否用单个只读工具回执自动闭合 BinaryGrade

定位　`harness/tools/web_chat/goal_bridge.py`的`WebGoalTaskAdapter.handle_result` · [Web Goal SVIP定向回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　Contract bundle 已经给出工程师工具和Rubric，但没有外部`goal_verifier`时，成功的只读工具回执仍只能停在`paused/awaiting_verification`；若直接读取模型文本或放行写工具，又会把自述或不明确副作用变成完成证据。
- **复用与位置取舍**　复用`session._runtime_tool_specs`、`session.workspace`、`tool_evidence_refs`、`BinaryScore`和`BinaryGrade.from_envelope`，只在Web桥接层增加单调用单回执的自动评分分支；不导入`server`，不复制路径判定，不保存工具原文或模型自评。
- **设计决策**　仅当存在bundle且外部verifier不可调用时接受一个`ToolCall`和一个`ToolResult`，严格匹配调用ID和工具名，并要求运行时工具规格`read_only=True`且`effect=ToolEffect.READ`。回执不完整、重复或额外、错配、失败、错误、未知副作用、非零退出和空证据均保持`paused/verification/awaiting_verification`；逐条Rubric生成`automated_check` grade，只有`accepted`才返回`completed/verified`。
- **A/B离线证据**　A为无bundle或存在外部verifier的旧路径：无bundle仍等待验证，外部verifier仍按原证据引用完成；B为bundle加无verifier的新路径：唯一授权的`read_file`成功回执得到`accepted`，写工具及失败、越权和结构异常回执均不完成。该A/B是确定性行为对照，不是性能消融。
- **定向测试证据**　`pytest -q harness/verification/tests/test_web_chat_goal_svip.py`为`70 passed, 40 subtests passed`；新增投影断言确认`goal_snapshot`和`goal_runner_result`不含工具原文或模型自评。`py_compile`与`git diff --check`作为本轮验收项执行。
- **适用边界**　证据仅来自本地离线`RunResult`、Web会话和FakeModel夹具，未验证真实SVIP请求、真实Provider工具回执、外部verifier服务、并发回执或跨进程恢复；没有把离线自动接受率外推为真实服务完成率。

### 2026-12-28　durable Goal 父运行收尾能否自动对账未终态 Engineer 批次

定位　`harness/tools/web_chat/server.py`的`ChatSession._start_durable_goal`、`run_goal finally`与`_auto_reconcile_engineer_batches` · [Web Goal SVIP定向回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　父运行收尾只调用`subagent_bridge.finish_run`，没有把同一父`run_id`对应的`starting/running` Engineer 批次从桥接快照对账到SQLite；客户端必须再次调用`reconcile_engineer_batch`，父运行结束后仍可能留下运行态批次。
- **复用与位置取舍**　复用现有`_goal_reconcile_engineer_batch`作为唯一对账入口；自动helper只读取本会话批次，筛选同一`parent_run_id`且状态为`starting/running`的候选，逐批使用既有`{action,batch_id}`请求形状调用入口，并在异常或非`ok`结果时至多发布一次固定warning。dispatcher父run校验、snapshot读取、未知状态归一化、children白名单投影、状态聚合、CAS和安全事件全部留在既有入口及存储层，不复制第二套校验或写入逻辑。
- **消融证据**　A为原路径：没有自动对账时批次在父运行结束后仍保持`running`，只能依赖客户端补调；B为当前路径：真实`_start_durable_goal`线程收尾通过既有入口把`completed`、`failed`和未知状态分别聚合为`completed`、`failed`和`recovery_required`，父run不匹配的批次保持`running`，无候选时不读取snapshot且不误发warning。入口异常或非`ok`结果只产生一次固定warning，测试同时确认工具输出、摘要、Prompt、凭据和子run id不进入账本。
- **定向证据**　`python -m pytest -q harness/verification/tests/test_web_chat_goal_svip.py -k "reconcile_engineer_batch or durable_goal_finish_reconciles_engineer_batches_after_parent_close"`为`5 passed, 67 deselected`；`py_compile`与`git diff --check`通过。
- **未验证边界**　证据来自本地FakeModel、受控bridge和真实SQLite存储，不代表真实SVIP请求、Provider状态语义或长任务完成率；未验证进程崩溃点、跨进程dispatcher切换和多父run并发收尾。CAS失败只证明保持已有存储不变量并安全降级，没有把自动对账解释为跨进程恢复保证。

### 2026-12-28　Durable Goal 能否恢复 Goal JSON 与 SQLite 任务提交之间的崩溃窗口

定位　`harness/src/oi_core/goal.py` 的 `GoalState` · `harness/src/oi_core/task_driver.py` 的任务提交边界 · `harness/src/oi_core/goal_durable.py` 的 `_GoalTaskBridge` 与 `DurableGoalRunner` · [Durable Goal 定向回归](../../harness/verification/tests/test_goal_durable.py)

- **原始问题**　TaskDriver 先提交 SQLite 任务，再由 DurableGoalRunner 写 Goal JSON；进程若在首笔任务提交前、首笔任务提交后或最终 Goal JSON 写入前退出，旧恢复路径只能看到 Goal 与 Task 不一致，无法判断已提交的安全状态，可能长期停在 `needs_reconciliation`。尤其当 pending 已写入而首笔任务仍是 `running` 意图时，恢复会先写入 `running`，再应用 `budget_exhausted`、`failed` 或 `deadline` Goal，留下终态 Goal 与运行中 Task。
- **原有认识**　原有 `needs_reconciliation` 对账门能够检测代次、状态和检查点不一致，也能阻止旧代次覆盖新状态，但它没有保存“这次条件任务提交希望把 Goal 变成什么”的可恢复意图，因此不能闭合跨介质提交窗口。
- **新增认识**　SQLite 单库事务的原子性不能扩展到独立 Goal JSON；需要在每一次条件任务写入前原子保存一个不含 runtime、模型原文、工具输出、凭据和未知字段的受限 `pending_task_commit`。当 `max_beats` 把 Goal 从 `running` 后处理为 `budget_exhausted` 并触发第二次 `failed` 任务提交时，原 pending 也必须先重写为最终 `failed` 与 `budget_exhausted` 意图，二次提交成功后再清除；若首次提交前 pending 仍是 `running` 而 desired Goal 为 `budget_exhausted`、`failed` 或 `deadline`，恢复必须条件提交 `failed` 后才应用 Goal，失败提交后再次崩溃则凭同一 pending 和已写入的 `failed` Task 继续恢复。
- **复用与位置取舍**　复用现有 `GoalState` 严格 `to_dict/from_dict`、GoalController 的原子状态写入、`TaskAdapter`/`TaskDriver` 的条件任务提交、`SQLiteRuntimeStore` 的 generation CAS 和既有 `_resume_gate`。只增加一个可选 `before_task_commit` 适配器钩子和 Durable Goal 的单次预览/恢复分支，不新增任务表、第二套账本、Web/CLI 接口或恢复循环。
- **设计决策**　`pending_task_commit` 只接受 `task_id`、`generation`、`task_status`、`checkpoint_ref` 和完整 `desired_state`；`_GoalTaskBridge` 在 SQLite commit 前用独立 GoalState 副本预览决策、检查 `max_beats` 并原子写入意图。`task_status` 保留首次 `TurnDecision` 的任务状态，`desired_state.status` 单独保存 Goal 后处理预览，不强制一一映射。恢复只接受显式组合：`running/running`、`paused/running`、`waiting_approval/waiting_approval`、`needs_reconciliation/needs_reconciliation`、`needs_reconciliation/completed`、`needs_reconciliation/running`、`needs_reconciliation/failed`、`completed/completed`、`cancelled/cancelled`、`failed/failed`、`failed/running`、`deadline/failed`、`deadline/running`、`budget_exhausted/failed`、`budget_exhausted/running`；其中终态 Goal 与 `running` pending 统一先条件提交 `failed`。对于 rejected BinaryGrade 的 `running`/`failed` pending，恢复直接应用完整 `desired_state`，不重新构建 runtime 或运行模型，保留 `binary_grade_rejected`、`last_grade.status=rejected` 与 `evidence_refs`，清除 pending 后分别保持 Goal=`needs_reconciliation`、Task=`running/failed`。正常首笔 commit 后清除意图并沿原路径写最终状态；若 `_apply_decision` 或 `_apply_budget_exhaustion` 还要二次提交 `failed`，先调用 `_rewrite_pending_for_state_commit` 把磁盘意图改成最终 `failed` 与 Goal 状态，再提交 SQLite，成功后清除意图；最终 JSON 失败时保留这份最新磁盘意图。其它无法证明的组合进入 `needs_reconciliation`，不静默改写任务状态。
- **消融证据**　A 为旧路径：真实多进程 hard-exit 在 SQLite 已为 `completed`、Goal JSON 仍为 `running` 时恢复成 `needs_reconciliation`，没有可恢复的完成意图；在首次 SQLite commit 前，`running` pending 也会先留下 `budget_exhausted` Goal 与 `running` Task；状态对不受限时，未知组合还可能被静默重写。B 为当前路径：`test_goal_durable.py` 保留 hard-exit 夹具，覆盖“意图+SQLite 提交后、最终 JSON 前”恢复为 Goal/Task `completed`、第二次恢复不运行模型；另一个 hard-exit 在 SQLite commit 前验证 Task 仍为 `queued`，恢复只执行一次同代次条件重试；新增首次 `running` commit 前 hard-exit 回归恢复为 Goal `budget_exhausted`、Task `failed`，两次恢复均不构建 runtime、pending 清除且敏感字符串不落盘；匹配的 `running` Task 分支也单独验证先收束为 `failed`；最终 JSON 写失败保留磁盘意图；新增非法状态组合对账测试；新增两个 `max_beats` hard-exit 回归分别覆盖二次 `failed` 提交前和二次 `failed` 提交后；新增 `max_beats` 与缺 BinaryGrade 回归，证明 Goal 预览状态可与首次任务状态分离；本次新增 rejected BinaryGrade 的 `running`/`failed` 恢复回归各覆盖 Goal/Task 状态、reason、last_grade、evidence_refs、pending 清除和 `build_count=0`；受限字段、未知字段拒绝、敏感运行时字符串隔离、对账证据隔离和旧 Goal JSON 读取均有定向断言。当前完整 `test_goal_durable.py` 为 `97 passed`，崩溃窗口定向矩阵为 `7 passed`，覆盖Goal写失败、SQLite提交前/后强杀和后处理失败提交前/后，不重跑模型。
- **适用边界**　证据覆盖本地 Windows 多进程、真实 SQLite 和原子 JSON 文件替换，并覆盖 rejected BinaryGrade 下 `needs_reconciliation/running` 与 `needs_reconciliation/failed` 的完整意图恢复；不覆盖物理断电、网络文件系统、跨机器锁语义或真实 Provider 请求。上述两个组合只在同一 Goal/task 绑定、同一 generation、完整 `desired_state` 可解析且 task 状态与 pending 一致时直接应用；发现新代次、终端状态冲突或其它未列组合时仍必须人工对账，不能据此宣称跨介质完全原子提交。

### 2026-12-28　Web Goal 重启时工程师批次能否保持 fail-closed metadata projection

定位　`harness/tools/web_chat/server.py` 的 `ChatSession._mark_restarted_engineer_batches` · `harness/src/oi_core/storage/engineer_batches.py` 的 `mark_engineer_batches_recovery` · [Engineer batch storage 与 Web Goal 定向回归](../../harness/verification/tests/test_engineer_batch_storage.py) · [Web Goal SVIP 定向回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　重启投影只在 Goal 已被改写为 `recovery_required` 时标记 Engineer 批次；若 Goal JSON 已是 `completed` 而 SQLite 批次仍为 `running`，批次和运行中子状态会被错误保留，无法形成 fail-closed metadata projection。
- **复用与位置取舍**　复用现有 `ChatSession` 启动钩子、`SQLiteRuntimeStore._transaction`、`_decode_json`、`_safe_children`、`encode_json` 和批次列表排序。状态门只移除 Goal `recovery_required` 限制；子状态投影留在存储层单一事务中，不改 schema、不新增重连调度器或第二套恢复账本。
- **A/B消融**　A 为旧路径：仅 `recovery_required` Goal 会调用恢复标记，`completed` Goal 下的 `running` 批次仍保持 `running/running`。B 为当前路径：只要 `store`、Goal 字典和非空 `goal_id` 合法就调用标记，匹配的 `starting/running` 批次变为 `recovery_required`，仅 `running` 子状态变为 `needs_reconciliation`，`completed/failed/cancelled/timed_out/killed/needs_reconciliation` 保持不变；第二次调用不触碰已恢复行。定向回归为 `89 passed, 48 subtests passed`。
- **保留理由**　这是启动时对持久元数据的最小 fail-closed 投影：先阻止把可能失联的运行中子任务当成可继续执行，再保留确定终态供后续对账；按 `session_id/goal_id` 过滤并复用现有排序，避免扩大恢复范围。
- **适用边界**　该实现是 fail-closed metadata projection，不是跨进程重连、重放或对子任务结果的证明；它只改变批次与子状态元数据，不启动子任务，不恢复 dispatcher，不推断任何工程师结果。真实进程崩溃、跨机器文件系统、Provider 状态和后续人工/显式对账仍未由本条目验证。

### 2026-12-28　AdvisorPlanService能否在模型调用前校验并注入模型专属Prompt模板

定位　`harness/src/oi_core/orchestration/advisor_service.py`的`AdvisorPlanService` · `harness/tools/web_chat/server.py`的`_goal_plan` · [顾问服务回归](../../harness/verification/tests/test_orchestration_advisor_service.py) · [Web Goal SVIP离线回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　AdvisorPlanService只记录Prompt profile身份，未解析模板正文；带有合法profile身份但模板不可得、为空、异常或哈希不匹配时，旧路径可能直接调用模型，无法证明实际请求使用了登记模板。
- **复用与位置取舍**　复用现有`PromptProfile`身份值对象、Web会话的`PromptProfileResolver`和Python `hashlib.sha256`，只在AdvisorPlanService的模型调用前增加一次解析与UTF-8哈希校验；Web入口仅把已有会话resolver传入服务，没有把注册表、模板正文或异常文本写入通用内核、Goal账本或结果投影。
- **设计决策**　新增可选keyword-only `prompt_profile_resolver`以保持旧调用兼容。resolver可暴露`resolve(profile)`或直接可调用；不可调用、抛异常、返回非字符串/空白模板或哈希不匹配均在adapter调用前返回`ADVISOR_PLAN_INVALID`与固定原因`prompt_profile_template_invalid`。解析成功时把`模板 + "\n" + 现有system_prompt`放入唯一system消息；未提供resolver时继续走原离线system_prompt路径。
- **A/B结果**　A为旧路径：resolver不参与顾问请求，profile哈希不能约束实际模板，Web Goal也无法证明DeepSeek模板进入请求。B为当前路径：成功用例确认模板前缀和唯一system消息，哈希失败与resolver异常均未调用adapter且结果不含模板或异常；Web Goal使用内置DeepSeek profile确认模板注入，工程师Astra模板断言仍通过。两份定向回归合计`86 passed, 40 subtests passed`。
- **保留理由**　这是模型调用边界上的单一校验点，能够同时保护离线AdvisorPlanService和Web Goal入口；失败原因固定且不泄露解析细节，旧调用不传resolver时无需注册表即可继续工作。
- **适用边界**　证据来自本地FakeModel、内置注册表和离线Web会话，不代表真实SVIP请求、Provider计费、长任务成功率或缓存句柄/KV Cache复用能力；模板注册表之外的profile仍会按fail-closed处理，真实服务与缓存句柄能力需要单独验证。

### 2026-12-29　顾问路径授权字段能否避免提示契约歧义

定位　`harness/src/oi_core/orchestration/advisor_service.py` 的 `_DEFAULT_SYSTEM_PROMPT` 与 `_request_payload` · [顾问服务回归](../../harness/verification/tests/test_orchestration_advisor_service.py) · 本地证据（不入库）：_temp/real-advisor-raw-20261229-000118/response.txt

- **原始问题**　真实 SVIP 顾问响应的 JSON 结构完整，但 `step.authorization_scope` 写成“读取workspace/artifact-A”；严格解析器要求它逐字等于 `path_allowlist` 中的路径值，结果被 `ADVISOR_PLAN_INVALID` 拒绝。
- **原有认识**　已有字段类型、排序、授权范围和严格解析器能够约束输出，提示中的数组说明足以让模型区分路径字段与操作描述。
- **新增认识**　字段类型正确不等于字段语义无歧义；`authorization_scope` 必须明确是路径字符串数组，只能逐字复制本步 `path_allowlist` 的元素，且每个元素属于宿主 `authorized_paths`。`path_allowlist` 与 `authorization_scope` 的关系需要在提示合同中直接写出。
- **设计决策**　只在 `advisor_service.py` 的默认系统提示和请求 `output_contract` 中补充上述逐字路径约束，说明 `path_allowlist` 是本步路径白名单，禁止写“读取xxx”“修改xxx”这类描述性短语。保留严格解析器、权限边界、排序、拒答分类和单次请求流程；不引入自动改写、重试、换模型或绕过 Provider 安全拒答。
- **消融证据**　A 为旧提示真实样本：计划通过（`plan_ok`）0/5。B 为澄清提示真实复验：计划通过（`plan_ok`）3/5、审批通过（`approve_ok`）3/5、成功启动（`start_ok`）1/5，`completed` 0/5、`verified` 0/5；其中 1/5 成功启动并完成一次真实模型/工具运行，随后进入 `paused`/`verification`/`awaiting_verification`，未得到 `verified completion`。证据在本地（不入库）：`_temp/real-web-goal-svip-builtin-20261229-001554/summary.json`。这些结果仍不能推出稳定成功率或性能收益。
- **适用边界**　本条是提示契约澄清，不是放宽解析器。提示澄清不保证合法计划；启动参数必须复用 planner 生成的 `objective`/`acceptance`。本次真实复验另有 2 次 `start` 因 `objective`/`acceptance mismatch` 被安全拒绝；真实工程师闭环和稳定完成率仍未验证。严格解析失败、Provider 拒答、权限边界和其他错误仍按原路径处理。

### 2026-12-29　已批准的持久 Bundle 能否补齐重开会话的启动参数

定位　`harness/tools/web_chat/server.py` 的 `_goal_start` · [Web Goal SVIP 定向回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　真实 SVIP 暴露出 plan→approve 后重开会话的 `start` 仍要求客户端重复提交 `objective` 和 `acceptance`，而服务端已经持久化了同一份 Bundle Intent。
- **原有认识**　启动参数缺失时统一按必填字段拒绝，能够保持直接 Bundle 注入、未批准 proposal 和严格契约绑定的安全边界，但没有复用服务端已批准的持久 Intent。
- **新增认识**　缺口只出现在当前 proposal 已批准且服务端已恢复完整 Bundle 的重开路径，补齐缺失字段不需要改变 `_start_durable_goal` 的严格相等校验。
- **设计决策**　仅允许当前 `_goal_proposal` 的 `status == "approved"` 且 `self.goal_contract_bundle` 是完整 `GoalContractBundle` 时，从 `intent_slice.objective` 和 `intent_slice.acceptance` 补齐各自缺失字段；显式非空字段不被覆盖，也不放宽 proposal_id、绑定哈希、Goal/代次、权限或审批状态校验。
- **A/B 消融证据**　A 为原路径，重开后只提交 `action=start` 和已批准 `proposal_id` 会因 `objective`/`acceptance` 缺失而拒绝；B 为当前路径，同样的请求复用持久 Bundle Intent 并进入原有 `_start_durable_goal` 校验入口，Goal 快照中的 objective/acceptance 与 Intent 一致。
- **定向证据**　`GoalWebContractTests` 使用现有 `_AdvisorFakeModel` 完成 plan→approve、关闭并重开会话，patch `_start_durable_goal` 返回 `(True, "")`，验证缺失启动字段被补齐且 prompt 使用持久 Intent objective。
- **真实 SVIP 五次复验**　模型为 `deepseek-v4.1-flash-1214`，固定任务和预算，`start` payload 省略 `objective`/`acceptance`；5次中 `plan_ok=4/5`、`approve_ok=4/5`、`start_ok=4/5`，失败的1次在顾问计划阶段被 `ADVISOR_PLAN_INVALID` 阻断，没有进入启动。
- **真实执行证据**　成功启动的4次都没有再出现 `goal contract bundle objective or acceptance mismatch`，最终状态均为 `paused`/`verification`/`awaiting_verification`，`completed=0/5`、`verified=0/5`；4次真实执行的 input/output/total tokens 分别为 `1016/356/1372`、`1024/462/1486`、`1050/346/1396`、`1076/552/1628`，墙钟耗时分别约 `31.957`、`46.089`、`35.315`、`30.342` 秒。
- 本地证据（不入库）：_temp/real-web-goal-svip-approved-defaults-20261229-004600/summary.json
- **结论**　这证明了批准Bundle补齐字段的启动契约在真实SVIP下可运行，但没有证明稳定完成率、验证率、性能收益或真实工程师长期闭环。
- **本地证据（不入库）**　真实 SVIP 暴露样本和复验产物仅作为本地证据保留，不写入仓库文档或提交对象。
- **适用边界**　只允许 approved proposal 从服务端已持久化 Intent 补齐缺失字段，不放宽显式不一致校验，也未证明真实工程师闭环稳定完成率；真实 Provider 请求、工具回执和长任务完成语义仍需独立验证。

### 2026-12-29　真实SVIP经HTTP完成Goal计划审批启动与SSE观测

实验模型为 `deepseek-v4.1-flash-1214`，使用五次固定任务和预算。
HTTP plan/approve/start 三步成功 2/5，失败 3/5 均在顾问计划阶段被 `ADVISOR_PLAN_INVALID` 阻断，未进入审批和启动。
五次实验中 SSE 连接成功 5/5，事件 ID 严格递增 5/5。
成功启动的两次最终均为 `paused`/`verification`/`awaiting_verification`，`completed=0/5`、`verified=0/5`。
两次实际执行的 input/output/total tokens 分别为 `984/473/1457` 和 `1072/293/1365`，墙钟耗时约为 `42.797` 秒和 `40.860` 秒。
本地证据（不入库）为 `_temp/real-web-goal-svip-http-20261229-010843/summary.json`。
这些结果证明 HTTP 三步和 SSE 序号在真实 SVIP 下可观测，但没有证明稳定完成率、验证率或性能收益。
失败样本均在顾问计划阶段被 `ADVISOR_PLAN_INVALID` 阻断，本条没有把失败样本当成 HTTP 缺陷。

### 2026-12-29　工程师批次能否持久化可复算的 Prompt profile 指纹

定位　`harness/src/oi_core/storage/engineer_batches.py` 的安全 children 投影 · `harness/tools/web_chat/server.py` 的 `_goal_start_engineer_batch` · [Engineer batch storage 与 Web Goal 定向回归](../../harness/verification/tests/test_engineer_batch_storage.py) · [Web Goal SVIP 定向回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　工程师批次账本的安全投影只保留 `prompt_profile_id`，重开或对账时无法从 `children_json` 复算 profile 的版本、目标模型和模板哈希；同时不能把提示正文、工具输出或凭据写入账本。
- **原有认识**　现有 allowlist、SQLite JSON 文本列和 Web 返回投影已经提供了 secret-free 的 child 元数据边界，旧 child 只含五个必需字段也能被读取和对账。
- **新增认识**　旧 child 的五个字段仍是可读写的必需闭包，其中 `prompt_profile_id` 不能缺失；新增 `prompt_profile_version`、`prompt_profile_model_id`、`prompt_profile_template_sha256` 只能三者同时出现或同时缺省，模板哈希在存储边界仍按 64 位小写十六进制校验。Web 批次启动对四个 profile 字段采用与 `_required_text` 一致的非空、无前后或内部空白及长度上限校验，保留原值写入，缺失或含空白直接 fail-closed。
- **复用与位置取舍**　复用现有 `_safe_children` 的 allowlist、文本校验、`encode_json`、批次重开与对账路径，以及 Web 已有的 `bundle.engineer_envelope.prompt_profile`；只在存储安全投影和批次 children 构造处增加字段，不改 SQLite schema，不重复修改跨进程 EventHub/SSE，不保存模板正文或模型输出。
- **A/B 消融证据**　A 为收紧前路径：存储会接受三个可选指纹字段的部分集合，Web 只检查 `.strip()` 后是否为空，非空空白值可能在子任务启动后才失败。B 为当前路径：部分集合被 `RuntimeStoreError` 拒绝，五字段 legacy child 重开并完成对账；四个 profile 字段含前后或内部空白时，Web 在批次落盘和子任务启动前返回固定 `batch_start_failed`，无 `engineer_batch_started` 事件和批次行，回归断言返回、事件和账本投影不含测试夹具中的正文、原始输出或凭据字符串。带 `-k` 的定向命令为 `38 passed, 58 deselected, 32 subtests passed`，两文件全量为 `96 passed, 55 subtests passed`；未运行真实 SVIP。
- **保留理由**　指纹字段是重建 profile 身份所需的最小闭包；allowlist 继续丢弃未知字段，模板正文、工具输出和凭据没有新的落盘或客户端暴露路径。
- **适用边界**　本条由本地 SQLite 重开/对账和离线 Web Goal 替身覆盖，包含 legacy 五字段、可选指纹组合、模板哈希格式和四字段空白拒绝；不证明真实 SVIP 请求、Provider 回执、模板注册表外 profile、跨机器文件系统或长期运行完成率。带空白哈希的 Web 回归使用独立副本和内存 proposal 夹具，未改写 builtin PromptProfile，也没有真实 SVIP 数字。

### 2026-12-29　EngineerTaskEnvelope 能否在下游前拒绝不适用的 Prompt profile

定位　`harness/src/oi_core/engineer_envelope.py` 的 `EngineerTaskEnvelope.__post_init__` · [EngineerTaskEnvelope 定向回归](../../harness/verification/tests/test_engineer_envelope.py)

- **原始问题**　`PromptProfile` 已经记录 `task_types`，但 `EngineerTaskEnvelope` 在 profile 非空时只检查对象类型；顾问 profile 即使只有 `goal_advisor` 也能进入工程师下游，错误会延迟到后续装配或执行阶段才暴露。
- **复用与位置取舍**　复用 `PromptProfile.task_types` 现有值对象和 `EngineerEnvelopeError`，只在 `EngineerTaskEnvelope.__post_init__` 的既有类型检查后增加 `goal_engineer` 成员校验；不修改 `PromptProfile`、序列化字段、Envelope 哈希或下游适配器，也不收紧 `prompt_profile=None` 的 legacy 读取路径。
- **A/B 证据**　A 为原路径：非空 profile 只要类型正确即可构造，`task_types=("goal_advisor",)` 不会在 Envelope 边界失败。B 为当前路径：同样的 profile 在构造时确定性抛出 `EngineerEnvelopeError`，含 `goal_engineer` 的 profile、profile 哈希绑定和无 profile 的 legacy Envelope 继续沿既有路径处理；新增回归测试覆盖该拒绝分支。
- **保留理由**　这是工程师契约唯一装配点上的最小 fail-closed 边界，能够在下游使用前发现领域类型错误，同时保持旧 Envelope 的兼容性和现有哈希语义。
- **未验证边界**　本条只约束 `task_types` 是否包含 `goal_engineer`，未验证具体模板正文、模板哈希对应关系、模型能力或真实 Provider 请求；不据此推出顾问计划质量或工程师闭环完成率。

### 2026-12-29　多工程师批次部分启动失败能否只回滚本批子任务

定位　`harness/tools/web_chat/subagents.py` 的 `WebSubagentBridge.start_engineers` 与 `_finish_futures` · `harness/src/oi_core/tasks/subagent.py` 的 `SubagentDispatcher.close_children` · [Web subagent 定向回归](../../harness/verification/tests/test_web_chat_subagent_async.py)

- **原始问题**　批量工程师按顺序启动时，第 N 项若抛出启动异常，前面已经返回的 future 仍留在 bridge 中，可能继续占用子预算、写日志或接收父会话事件。直接调用既有 `close_children` 又会使用全局 `cancel_all`，会误取消同一 dispatcher 中与本批无关的工程师。
- **复用与位置取舍**　复用 `finish_run` 已有的终态回填、`SubagentDispatcher.close_children` 关闭阶梯和 `cancel`/`interrupt`/`abandon` 语义。只给 `close_children` 增加显式 `scoped_cancel` 开关，桥接层抽出 `_finish_futures` 共享收尾逻辑；批次失败时仅传入已启动 futures 并按 child id 清理映射，不新增调度器、账本或重试循环。
- **设计决策**　`start_engineers` 改为显式顺序循环，捕获后续异常后对已启动子任务执行 scoped close，吞掉清理异常后继续抛出原始启动异常。正常 `finish_run` 仍使用全量关闭路径，保持原有全局收尾语义；已完成 child 保留原终态，仍运行 child 继续按既有 killed/needs_reconciliation 记录。
- **A/B消融证据**　A 为旧路径：第二项启动失败时第一项仍在 `_futures` 中运行，且直接复用关闭梯子会触发全局取消。B 为当前路径：同一受控夹具中第二项抛出原始 `RuntimeError`，第一项收到取消并进入非 running 终态，批次外长运行 child 未被取消；正常两项仍按输入顺序启动。
- **定向测试证据**　新增批次回滚夹具，`test_web_chat_subagent_async.py` 定向回归为 `11 passed`；相邻 `test_web_chat_subagent_async.py`、`test_subagent_async.py`、`test_subagent_dispatch.py` 合计 `43 passed, 2 subtests passed`；Web/Goal与事件回归合计 `182 passed, 2 skipped, 44 subtests passed`；`arch_guard.py` 为 `7/7`，`compileall` 和 `git diff --check` 通过。
- **适用边界**　证据来自本地受控 child runtime 和 Web/Goal 离线回归，不代表真实 SVIP 工程师启动失败率、跨进程子进程强杀或 Provider 事务状态；`scoped_cancel` 只约束 dispatcher 取消范围，不改变父运行整体 `finish_run` 的全量收尾契约。

### 2026-12-29　预算快照与runtime完成状态能否避免错误覆盖决策

定位　`harness/src/oi_core/goal_durable.py` 的 `DurableGoalRunner.run` · [Goal durable 定向回归](../../harness/verification/tests/test_goal_durable.py)

- **原始问题**　预算检查无条件前移后，缺少 `budget.tokens_used` 的 checkpoint 可以阻止 pending task commit 继续恢复，但也改变了无 pending 时 `_resume_gate` 的原有优先级，可能用预算原因覆盖 `waiting_approval` 或已有 `needs_reconciliation`；同时，runtime 已明确返回 `status=completed` 且 `request_attempts` 恰好耗尽时，预算分支会先于 adapter 的 `GoalDecision`，错误覆盖 `paused` 或 `completed`。
- **复用与位置取舍**　复用已有 `_budget_snapshot_resume_block(existing)`、`_resume_pending_task_commit(state, existing)` 和 `_apply_decision`，只按 `pending_task_commit` 及 runtime 结果分流调用位置；在 `_GoalTaskBridge` 记录 `runtime.run()` 返回对象的显式 `status`，只接受 `completed`，不从模型文本推断；不新增第二套预算检查、账本或状态转换。
- **设计决策**　`resume=True` 且存在 pending 时，先调用预算 helper；缺失 `tokens_used` 则写入 SQLite `needs_reconciliation`、持久化 `budget_snapshot_incomplete` 并立即返回，保留 pending intent 供后续人工对账。无 pending 时保持 `_resume_pending_task_commit` 空操作、刷新 `state/existing`、`_resume_gate` 及其阻塞返回的原顺序，只有 gate 未阻塞才检查预算快照。预算耗尽时，仅当 runtime 显式 `status=completed` 且已有非失败决策状态为 `completed`、`paused`、`waiting_approval`、`needs_reconciliation` 或 `cancelled` 时继续 `_apply_decision`，否则保持原 `budget_exhausted` 行为。
- **A/B 消融证据**　A 为无条件前置预算检查：本地夹具删除最新 checkpoint 的 `budget.tokens_used` 后，已是 `waiting_approval` 的 Goal 会先返回 `needs_reconciliation`；同一路径在 request attempts 耗尽且 runtime 明确完成时也会把 adapter 的 `paused`/`completed` 覆盖为预算耗尽。B 为按 pending 分流并保留显式完成决策：`test_incomplete_budget_snapshot_blocks_pending_task_commit_resume` 仍断言 pending 路径返回 `needs_reconciliation`、generation 不前进、adapter 未构建且 pending 保持不变；`test_resume_gate_precedes_incomplete_budget_snapshot_without_pending` 仍断言无 pending 时返回 `waiting_approval`；新增 `test_request_attempts_exhaustion_preserves_explicit_runtime_completion` 覆盖 `paused` 与 `completed`，`test_request_attempts_exhaustion_without_runtime_status_stays_budget_exhausted` 证明没有 status 时仍返回 `budget_exhausted/request_attempts`。离线定向和完整 Goal 回归分别为 `5 passed` 与 `97 passed`；修复后的真实SVIP单次闭环原始证据见 [`_temp/real-web-goal-svip-budget-fix-20261229-055612/summary.json`](../../_temp/real-web-goal-svip-budget-fix-20261229-055612/summary.json)，两次 Astra 请求正好耗尽 `request_attempts`，运行日志仍为 `run_summary.status=completed`，Goal最终保持 `paused/awaiting_verification`。
- **适用边界**　该修复只约束 `resume=True` 且存在 task 记录时的预算快照闭锁，以及 runtime 明确返回 `status=completed` 的预算耗尽 beat；没有 checkpoint、没有 task 或存储不提供 `build_resume_plan` 时仍按 helper 原有降级路径处理，模型文本和缺失/其他 runtime status 不能放宽预算闭锁。真实SVIP证据只覆盖一个只读任务和一次预算边界，不代表多任务、多模型或异常网络下的稳定性，仍未覆盖物理断电、跨机器文件系统和严格跨介质事务原子性。

### 2026-12-29　Web Goal 多工程师批次能否独立均分有限父 Token 上限

定位　`harness/tools/web_chat/subagents.py` 的 `WebSubagentBridge.start_engineers()` · [Web subagent 定向回归](../../harness/verification/tests/test_web_chat_subagent_async.py)

- **原始问题**　未显式 `max_model_tokens` 时，首个 child 会吃掉有限父 `tokens_remaining`，后续 child 得到 `0`。
- **原有认识**　`SubtaskKernel` 已能把显式 `requested_tokens` 派生为受父剩余额度约束的 child 预算，批次入口只需沿用现有请求和预留路径。
- **新增认识**　批次入口若逐个让内核从剩余值派生，首个 child 的隐式请求会获得全部当时余额；必须在任何 child 启动前读取一次父 `tokens_remaining`，先按输入顺序确定整组显式 quota，再让预检和实际启动共同复用这组 quota。
- **复用与位置取舍**　只放在 `WebSubagentBridge.start_engineers()` 批次入口，复用 `SubtaskKernel` 的显式请求派生和现有批次回滚；不修改内核通用派生语义，不影响普通 subagent，也不扩展 metadata。
- **设计决策**　显式 `max_model_tokens` 沿用同一显式值；仅当它为 `None`、父 `tokens_remaining` 是有限非负整数且批次大于 1 时，用 `divmod(total, len(items))` 计算 quota，余数从输入顺序前端依次加一；无限父预算继续给每个 child 传 `None`，`0` 配额交给既有预算闭锁。
- **A/B 消融**　A 为原路径：隐式请求逐个派生，有限父额度可能由首个 child 占满，后续 child 得到 `0`。B 为当前路径：批次先固定显式 quota，双工程师得到 `50/50`，三工程师得到 `34/33/33`，预检与启动参数一致，并继续使用原有回滚。
- **定向测试结果**　本地离线替身执行 `python -m pytest harness/verification/tests/test_web_chat_subagent_async.py harness/verification/tests/test_subtask_kernel.py`，结果为 `21 passed`；未运行真实 SVIP。
- **适用边界**　仅适用于 Goal 工程师批次、`None` 加有限非负父 token 且 `N>1`；普通 subagent、显式子预算、无限父预算、`0` 配额闭锁和批次回滚保持不变。

### 2026-12-29　父运行存活期间完成的工程师 Future 能否自动落账

定位　`harness/tools/web_chat/server.py` 的 `ChatSession` engineer batch 启动、监控和收尾路径 · [Web Goal SVIP 定向回归](../../harness/verification/tests/test_web_chat_goal_svip.py) · `WebSubagentBridge.result()/snapshot()` · `SQLiteRuntimeStore.reconcile_engineer_batch()`

- **原始问题**　工程师批次在父运行仍存活时只写入 `engineer_batches` 的 children 并发布 `engineer_batch_started`，子 Future 后续完成不会自动复用桥接层结果进行对账；只有手动 reconcile 或父运行结束后的既有 auto-reconcile 才会更新同一批次行。
- **原有认识**　`WebSubagentBridge.result()` 已经把完成 child 的安全回执状态写入现有 records，`snapshot()`、`ChatSession._goal_reconcile_engineer_batch()` 和 `SQLiteRuntimeStore.reconcile_engineer_batch()` 已经提供安全投影、条件写入和 `engineer_batch_reconciled` 事件，因此无需第二套账本或状态机。
- **新增认识**　缺口可以收敛为一个按 `batch_id` 去重的轻量监控器：只有 children 成功落盘且 `engineer_batch_started` 发布成功后才启动；每轮固定使用 `stop_event.wait(0.1)`，处理尚未处理且已完成的 Future，调用 `bridge.result(child_id)` 后复用既有 reconcile 链路。`not done` 门会先把本轮 `round_confirmed` 置为 `False`，因此 child-1 已完成而 child-2 未完成时不会用部分 snapshot 触发整批对账；已经成功投影的 child 保持 `processed`，不重复调用。
- **设计决策**　`ChatSession` 维护每个 batch 的 stop event、thread、parent run 映射和独立锁；监控只在 store 存在、session 仍 busy、active run 与 parent run 一致、dispatcher 的 parent run 一致时对账。`accepted_terminal_statuses` 取全部 `RunStatus.value` 与 `ENGINEER_CHILD_STATUSES - {"running"}` 的并集（`RunStatus` 本身没有 `running`），且只接受非空字符串并显式拒绝 `running`；因此 `unknown`、空串、非法字符串、异常或未完成 child 均保留待重试。已接受但不属于工程子状态的运行终态由现有 SQLite `_normalize_engineer_child_status` 安全映射为 `needs_reconciliation`，使批次进入 `recovery_required` 后停止。`PermissionError` 和绑定/权限错误继续 fail-closed 停止，普通轮询、对账和回执临时异常继续重试。父运行结束、批次不存在、批次进入 `completed`/`failed`/`recovery_required`、桥接绑定不一致或安全元数据不可用时停止；父运行 finally 在 `finish_run` 前停止并有界等待对应监控，`close()` 先停止全部监控再关闭 store。
- **A/B 消融证据**　A 为原路径：双 Future 中 child-1 已完成、child-2 尚未完成时，`round_confirmed` 未被置假会用 child-1 的部分 snapshot 提前对账并把 child-2 投影为 `needs_reconciliation`。B 为当前路径：`test_engineer_batch_monitor_waits_for_all_done_futures_before_reconcile` 证明 child-2 未完成时批次仍为 `running` 且没有 `engineer_batch_reconciled`，两者完成后为 `completed`，child-1 的 `result()` 只调用一次；`test_engineer_batch_monitor_stops_on_needs_reconciliation_receipt` 证明安全 `needs_reconciliation` 回执只调用一次、批次进入 `recovery_required` 并发布 `engineer_batch_reconciled`，不永久重试。新增回归 `test_engineer_batch_monitor_skips_result_only_bridge_without_consuming_receipt` 覆盖旧 Bridge 只有可调用 `result`、`snapshot` 不可调用时不启动监控，Future 完成后 `result_calls` 仍为空、批次仍为 `running` 且没有 `engineer_batch_reconciled` 事件；正常监控和部分完成用例继续保留。
- **降级与保留理由**　临时 SQLite 读取异常或 `batch_reconcile_failed` 会保留轮询并重试，不把内存状态当成成功；无 store 或 `bridge.result`、`bridge.snapshot` 任一不可调用时不启动监控，保持既有手动对账或父运行收尾对账路径。尤其是旧 Bridge 只有可调用 `result` 而缺少 `snapshot` 时，不会消费 Future 回执，后续仍需手动对账或父运行收尾对账。批次账本安全投影（以及 `engineer_batch_reconciled` 事件所带的该投影）只保留 allowlist 元数据，不保存回执正文、工具输出和密钥；本条不对普通 `subagent_receipt` 事件的正文作断言。
- **适用边界**　本次证据来自本地 SQLite 与假 Future/Bridge，未验证真实 Provider、长时间子任务、跨进程文件系统、真实权限拒绝和永久数据库损坏；这只是监控轮次的投影门槛，监控停止与对账复用既有接口，不构成跨文件原子事务。

### 2026-12-29　handoff 绑定失败能否阻止未确认会话继续运行

定位　`harness/src/oi_core/goal.py` 的 `GoalController._on_runtime_event` 与 `run` · [GoalController 定向回归](../../harness/verification/tests/test_goal.py)

- **原始问题**　`model_started` 事件的 handoff 标识、代次、意图哈希或 Envelope 哈希不匹配时，`confirm_handoff` 已经把快照写成 `recovery_required`，但事件处理器吞掉异常且没有通知当前运行停止；旧路径可能继续执行一次模型请求，并让后续结果处理覆盖恢复状态。
- **原有认识**　`run` 已经存在 `_handoff_failed` 早退门，`confirm_handoff` 也已有 fail-closed 的 `recovery_required` 写入；缺口集中在事件边界没有把确认失败传递给运行循环。
- **新增认识**　确认失败必须同时置位 `_handoff_failed` 并调用已有 `_stop_runtime_after_handoff`，让取消事件和模型中断尽快生效。中断实现本身可能抛异常，因此停止调用在嵌套保护中执行，不能覆盖已持久化的恢复状态。运行返回后沿用既有早退门，不调用 `adapter.handle_result`。
- **复用与位置取舍**　复用 `confirm_handoff` 的绑定校验和状态写入、`_stop_runtime_after_handoff` 的取消/中断语义以及 `run` 的 `_handoff_failed` 早退；只在 `model_started` 失败边界增加闭锁传递，没有新增状态机、重试循环或 Provider 接口。
- **消融证据**　A 为原路径：错误 `model_started` 事件后，离线夹具仍可继续运行，且模型中断调用不会增加。B 为当前路径：同一夹具在确认失败后 `_handoff_failed=True`，`cancel_event` 被置位，`interrupt` 调用增加一次，结果保持 `recovery_required`，`adapter.handle_result` 调用次数为0。`python -m pytest harness/verification/tests/test_goal.py -q` 为 `46 passed`，错误事件定向回归为 `1 passed`，`git diff --check` 通过。
- **适用边界**　证据覆盖 GoalController 的事件闭锁、取消请求和离线模型中断替身，不证明底层 Provider 已经撤回网络请求，也不覆盖真实模型在中断竞态下已经产生的远端副作用。Provider 绑定切换、拒答后的人工改写锁以及旧 CTF 客户端的 `content_filter` 归一化仍需独立验证。

### 2026-12-29　Fable 工程师 Prompt profile 能否在真实 SVIP Goal 中完成授权只读闭环

定位　真实运行批次 `_temp/real-svip-fable-goal-20261229-061453/summary.normalized.json` · 每次原始日志位于同目录 `run-01..05/run.json` 与 `events.json`

- **原始问题**　内置 `model_prompt.fable.privacy_first` 已通过离线契约校验，但此前没有同一任务、同一顾问、同一授权范围下的五次真实 SVIP 证据，无法区分 Prompt profile 已装配和真实长程闭环完成。
- **实验条件**　固定授权任务只允许 `read_file` 读取 `workspace/seed.txt`，禁止读取其他路径和写文件；顾问使用 `deepseek-v4.1-flash-1214` 与 `model_prompt.deepseek.structured`，工程师使用 `claude-fable-5-1`、`model_prompt.fable.privacy_first`、版本`1`，模板哈希为`3cc8915f18e44cb345b704f2f92c6776dc04110d043e969038b777e970a14522`，工程师预算为4096 tokens。
- **真实结果**　5次中顾问计划 accepted 2/5、`INCOMPLETE_REASONING` 2/5、`ADVISOR_PLAN_INVALID` 1/5；只有2次进入Fable工程师，均产生唯一授权`read_file`调用并返回`completed`，工具调用耗时均约0.003秒。两次工程师模型消耗分别为4123和4333 tokens，模型耗时约13.133和14.589秒，但Goal均停在`paused/awaiting_verification`。
- **评分取舍**　本批不写数值分数，状态为`partial`。顾问只有2/5通过，且未注入独立确定性Goal verifier，不能把工具成功或模型自述当作BinaryGrade完成证据，也不能用历史自评分补齐其余三次。
- **新增认识与后续**　真实SVIP暴露了两层独立问题：Fable工程师能够在被授予最小切片后执行授权工具，但DeepSeek顾问的计划稳定性和Goal验证闭环仍是瓶颈。下一步应分别测量顾问计划失败分类、独立验证器注入后的工程师完成率和端到端五次成功率，不能把两层结果合并成一个模型分数。
- **适用边界**　原始证据只覆盖本次固定只读任务、SVIP端点和Fable profile，不代表其他任务、写工具、上下文接管或长期完成率；中断批次 `_temp/real-svip-fable-goal-20261229-061815` 未生成完整 summary，不计入统计。

### 2026-12-29　Provider切换后能否继续复用原ContextHandoff

定位　`harness/tools/web_chat/goal_bridge.py` 的 `WebGoalTaskAdapter._handoff_adapter()` · [Web Goal Provider绑定回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　ContextHandoff 已记录 `target_provider`，但 Web bridge 只按目标模型是否变化决定是否重建适配器。会话在暂停后切换Provider，或更新默认Provider的端点/模型时，旧的 `_provider_source=svip` 仍可能让目标工程师沿用新端点；目标模型与当前模型相同时还会在Provider检查前提前返回，继续使用不一致的运行时。
- **原有认识**　只要目标模型不同，复制父适配器并替换模型即可完成工程师交接；`ChatSession._bound_provider` 与初始来源标记足以代表当前Provider。
- **新增认识**　Provider身份是handoff安全边界的一部分，必须在构造目标适配器前验证。默认Provider的当前端点和模型需要与SVIP环境配置重新比对，不能永久信任构造时的来源标记；即使目标模型相同，也要先完成Provider一致性检查。
- **复用与位置取舍**　复用 `ContextHandoffError`、`ChatSession._bound_provider`、现有 ProviderStore 更新/切换语义和目标适配器构造路径。只在 bridge 增加当前Provider识别与 fail-closed 检查，在现有Web契约测试中补充默认Provider更新和同模型不匹配夹具；不新增Provider账本、不改ProviderStore持久化格式、不把密钥写入比较或日志。
- **A/B消融证据**　A 为旧路径：默认SVIP会话执行 `provider_action(update, provider_id="default", base_url="https://other.example/v1")` 后，handoff `target_provider="svip"` 仍可构造目标适配器；同模型路径也会直接返回并继续运行。B 为当前路径：更新默认端点或模型后、以及同模型但Provider不一致时，均在 `_runtime` 调用前抛出 `ContextHandoffError`；同Provider、不同目标模型仍按既有路径构造适配器，无 `_bound_provider` 的legacy替身继续兼容。新增3项回归与既有handoff用例共9项通过，完整 `test_web_chat_goal_svip.py` 为 `82 passed, 44 subtests passed`，与子代理相邻回归合计 `95 passed, 44 subtests passed`；`arch_guard.py` 为 `7/7`，`compileall` 和 `git diff --check` 通过。
- **保留理由**　Provider不一致时提前失败的影响面最小，避免把完整顾问上下文或旧缓存交给错误端点；同模型早退仍保留，但只在Provider已经匹配后生效。
- **适用边界**　本条只证明离线Web会话在SVIP环境变量和Provider更新夹具下的构造前闭锁，不证明远端请求已经撤回、供应商内部KV缓存可迁移或真实跨进程Provider切换；Provider身份仍依赖可观察的逻辑配置，未覆盖供应商内部不可见的账号轮换。真实SVIP工程师闭环证据仍见上一条，未因本修复改写其评分。

### 2026-12-29　DeepSeek顾问的结构化 Prompt profile v2 能否减少计划无效往返

定位　`harness/tools/web_chat/prompt_profiles.py` 的内置 `model_prompt.deepseek.structured` · [Web Goal SVIP Prompt profile 定向回归](../../harness/verification/tests/test_web_chat_goal_svip.py) · 候选真实批次 [`_temp/real-svip-advisor-profile-v2-retry3-20261229-070643/summary.normalized.json`](../../_temp/real-svip-advisor-profile-v2-retry3-20261229-070643/summary.normalized.json) · 基线真实批次 [`_temp/real-svip-fable-goal-20261229-061453/summary.normalized.json`](../../_temp/real-svip-fable-goal-20261229-061453/summary.normalized.json)

- **原始问题**　真实SVIP固定只读任务中，DeepSeek顾问使用版本`1`的一句话模板时，5次只有2次通过计划解析，另有2次`INCOMPLETE_REASONING`和1次`ADVISOR_PLAN_INVALID`；工程师没有稳定进入闭环，顾问阶段的无效往返成为前置瓶颈。
- **原有认识**　既有系统提示已经描述了输出合同，顾问 profile 只需声明“根据目标、授权范围和验收条件生成受控计划”即可。离线注册表和哈希校验通过，被视为足以代表真实稳定性。
- **新增认识**　真实模型需要把高频结构约束压缩到模型专属 profile 中，尤其是纯 JSON、宿主代次复制、最小闭环、合同字段、数组排序去重、路径白名单投影和禁止工具调用。该改变只作用于顾问输入投影，不能改写解析器、任务验收或工程师权限。
- **复用与位置取舍**　复用现有 `PromptProfile`、注册表解析和模板哈希机制，只把 DeepSeek 内置版本从`1`升为`2`并替换模板；Astra/Fable仍为版本`1`，模型标识不变。测试只增加三档版本与模型身份断言，不新增第二套计划器或重试循环。
- **A/B消融证据**　A为已有版本`1`基线，任务、模型、授权范围、验收条件和顾问上限均为同一组，5次接受`2/5`，平均输入`626` tokens、输出`1556.6` tokens、顾问耗时`12.0222`秒。B为版本`2`，同一任务与模型、上限`2048` tokens、`stream=true`、适配器默认重试上限`3`，5次接受`5/5`，`INCOMPLETE_REASONING`、`ADVISOR_PLAN_INVALID`、拒答和Provider过滤均为`0/5`，平均输入`711` tokens、输出`946.2` tokens、顾问耗时`8.9626`秒。候选批次的五个结果均由现有 `AdvisorIntentPlanner` 解析接受，未保存原始模型正文，只保存脱敏字段与响应哈希。
- **保留理由**　在本固定任务上，v2把顾问计划接受率从`40%`提高到`100%`，同时输出Token平均下降约`39.2%`、顾问耗时平均下降约`25.5%`；增加的输入约`85` tokens属于明确合同约束，收益足以保留。该结果只支持“该任务上的顾问计划稳定性改善”，不把它写成端到端Goal完成率提升。
- **适用边界**　A/B基线来自此前同口径SVIP批次，但旧批次没有完整记录适配器重试参数，候选批次按当前默认上限`3`复测，因此仍需在统一运行器中复测以消除运行器差异。实验只覆盖一个只读任务、一个DeepSeek模型和顾问阶段，没有启动Fable工程师、独立确定性验收、上下文接管、长会话或拒答安全边界；计划接受不等于Goal最终完成。另有一组`max_attempts=1`的探索批次，仅作诊断，不计入本条A/B结论。

### 2026-12-29　Advisor evidence reference contract 能否把工具成功与外部验证引用收敛为可复算词汇

定位　`harness/src/oi_core/orchestration/intent_planner.py` 的 Advisor plan 边界 · `harness/tools/web_chat/prompt_profiles.py` 的 DeepSeek v2 模板 · [Advisor planner 离线回归](../../harness/verification/tests/test_orchestration_intent_planner.py) · [Web Goal SVIP Prompt profile 回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　此前 `AdvisorIntentPlanner` 只要求 evidence 是非空、有序字符串。真实 Fable 批次已经出现工具调用成功，但计划使用未定义的 `read_file_result`、`workspace/seed.txt_content` 一类 evidence 名称，无法映射到确定性工具证据，Goal 仍停在 `paused/awaiting_verification`。
- **原有认识**　`EngineerTaskEnvelope` 已经保存通用字符串并由 `tool_evidence_refs` 生成 `tool_success`、`path_allowlist` 和 `tool_output_sha256` 事实；只要字符串能落入 Envelope，后续验证层可以自行解释其含义。
- **新增认识**　证据引用必须在 Advisor 计划边界先收敛为有限、可复算的词汇：三类 canonical 基名及其带冒号的具体引用，或者 `verifier:` 外部确定性验证器命名空间。文件内容描述不是工具事实，也不是确定性验证器引用，不能继续作为任意 evidence 名称流入后续状态机。
- **复用与位置取舍**　复用 `intent_planner.py` 现有有序字符串校验，在同一入口同时约束 `step.required_evidence` 与每个 `acceptance_rubric.required_evidence`；只更新 DeepSeek v2 的模型专属提示和离线契约测试，不修改 `EngineerTaskEnvelope` 通用字符串契约、`tool_evidence_refs`、GoalController、工具执行器或自动评分器。
- **设计决策**　仅接受 `tool_success`、`path_allowlist`、`tool_output_sha256`，以及这三类基名加冒号的非空具体引用；接受 `verifier:` 开头且带非空引用的外部确定性验证器；其他非空名称统一抛出包含 `unsupported evidence reference` 的 `AdvisorPlanError`。DeepSeek v2 继续使用原注册表、模型标识和 UTF-8 SHA-256 模板哈希机制，Astra/Fable 保持 v1。
- **A/B 离线证据**　A 为旧路径：任意非空 evidence 名称可以进入 Bundle，未知文件内容名直到后续验证才暴露为 `awaiting_verification`。B 为当前路径：planner 离线断言拒绝 `read_file_result` 与 `workspace/seed.txt_content`，并同时证明 `tool_success:read_file`、`verifier:seed-content` 可在 Bundle 的两处 required evidence 中构建；Web Goal 契约测试从注册表解析 DeepSeek v2 模板并确认 canonical evidence 约束存在。本次只验证计划边界，不把离线 Bundle 构建解释为真实完成率提升。
- **保留理由**　把词汇约束放在 Advisor 计划唯一入口，改动小且能让 Rubric 与 Envelope 使用同一判定；保留通用字符串存储和既有工具事实生成，避免重复实现或改变已有回执格式。
- **后续验证**　下一步固定同一只读任务，执行真实 SVIP `顾问→Fable→自动 BinaryGrade` 五次重跑，分别记录顾问计划接受、Fable 工具回执、确定性验证器引用和最终 BinaryGrade，不能用本次离线边界测试替代该批次证据。
- **适用边界**　本次没有运行真实 SVIP、Fable 或自动 BinaryGrade，也没有验证 verifier 服务如何生成 `verifier:` 引用；未覆盖写工具、多个 step、并发回执、Provider 拒答、跨进程恢复和长会话。三类 canonical evidence 的实际可用性仍取决于既有工具回执与外部验证器提供的具体引用。
- **本次 finding**　`BinaryGrade.from_envelope` 原先用严格集合子集比较 `score == 1` 的 required evidence，因而不能把 `tool_success:read_file:call-3` 识别为满足 `tool_success:read_file`；本次改为逐项复用 `evidence_ref_satisfies(required, available)`，并保持缺失证据为 `needs_reconciliation`、0分为 `rejected`、全部1分且证据满足才为 `accepted`。
- **A/B 结果**　A 为修改前严格集合比较：`required_evidence=("tool_success:read_file",)` 搭配 `evidence_refs=("tool_success:read_file:call-3",)` 不能通过；B 为当前逐项 helper 判断：只有受控 `tool_evidence_refs` 同时产出对应的中间级引用 `tool_success:read_file` 和完整引用 `tool_success:read_file:call-3`，二者按原样精确匹配才通过新增独立回归断言并得到 `accepted`；单独的未知或伪造后缀不满足要求。目标回归测试为 `21 passed`，两份目标文件 `py_compile` 和 `git diff --check` 均通过。
- **适用边界与未验证范围**　修复仅覆盖 `BinaryGrade.from_envelope` 中 `score == 1` 的 required evidence 匹配；未验证真实 SVIP、Fable、工具回执生成、外部 verifier、写工具、并发回执、跨进程恢复或长会话。

### 2026-12-29　Accepted BinaryGrade 能否闭合仍为 pending 的 IntentSlice

定位　`harness/src/oi_core/goal.py` 的 `GoalController._apply_decision` 与 `load_state` · [GoalController 定向回归](../../harness/verification/tests/test_goal.py)

- **原始问题**　自动确定性验证器已经产生 `accepted` BinaryGrade 和具体工具证据，但 `IntentSlice` 仍为 `pending`；运行时和恢复路径继续要求 `intent.status == "verified"` 与 `intent.evidence_refs`，Goal 被写成 `needs_reconciliation/binary_grade_required`。
- **原有认识**　accepted grade 只负责记录 BinaryGrade，IntentSlice 必须先由另一条路径改成 `verified`；该假设与现有 immutable hash-bound contract 不一致。
- **新增认识**　IntentSlice 和 EngineerTaskEnvelope 的 canonical hash 绑定不能在工程师运行后原地改为 `verified`，否则既有 grade/envelope binding 会失效；通过 `_validate_grade` 的 accepted external grade 已经是确定性验收事实，控制器可以在不重绑契约的前提下把 `pending/active` intent 视为本次闭环的有效验收语义。
- **复用与位置取舍**　复用 `_validate_grade`、BinaryGrade status/evidence 和现有状态机，只在 GoalController 增加共享 `_accepted_grade_verifies_intent` 判定，并让运行时与 `load_state` 共用；拒绝 `rejected`、`needs_reconciliation`、`blocked`、`unresolved` 或空 grade evidence，不修改 `goal_bridge.py`。
- **A/B消融证据**　A 为修改前源码路径（本轮未单独重跑）：`pending` intent 即使拿到 accepted grade 也会被 `intent.status == "verified"` 硬门阻断。B 为当前路径：同一 `tool_success:read_file:call-3` grade 最终 `completed`，持久化恢复仍为 `completed`；缺失 grade 保持 `binary_grade_required`，不匹配 grade 保持 `binary_grade_mismatch`。`test_goal.py` 为 `49 passed`，Web 自动 grade 定向测试为 `4 passed`、`11 subtests passed`，`git diff --check` 通过。
- **保留理由**　修改点只在控制器语义层，保持 immutable contract hash、task/goal/generation binding、`unresolved` 和 evidence gates，避免修改领域适配器或平台路径。
- **适用边界与未验证范围**　本次只覆盖离线 GoalController 和既有 Web bridge 自动 grade 夹具；未运行真实 SVIP，未验证多步 Goal、写工具、并发回执、跨进程任务驱动恢复或外部 verifier 的新引用生成。
- **补充 finding**　证据基名不能由任意冒号后缀推导，具体引用需要受控生产者提供。

### 2026-12-29　证据引用从前缀推导收紧为受控精确匹配

本次将证据判定从“冒号前缀匹配”收紧为“受控证据原样精确匹配”。中间级引用由 `tool_evidence_refs` 生产；未知或伪造后缀不再推导为有效证据，只能进入 `needs_reconciliation`。

- **真实SVIP补测结果**　真实批次 `_temp/real-svip-evidence-contract-20261229-005152/summary.normalized.json` 在同一 `deepseek-v4.1-flash-1214` 顾问任务下运行5次：顾问计划接受4/5，工程师启动4/5，Goal完成3/5，BinaryGrade接受3/5，工具事件3/5；其中1次为 `ADVISOR_PLAN_INVALID`，另1次在工程师执行后停在 `awaiting_verification`。该批次仅提供 `partial` 证据，不能写成5/5成功，也不能用历史自评分补齐。3次完成运行都观察到由 `tool_evidence_refs` 产生的基名、中间级和完整引用，且 BinaryGrade 为 `accepted`。记录保持脱敏，不包含任何密钥或原始模型正文。

### 2026-12-29　Goal自动 BinaryGrade 证据投影精确化

- **原始问题**　`goal_bridge.py` 的自动工具回执和 custom verifier 路径用冒号前缀筛选构造 `matching_set`，使 `accepted`/`rejected` 审计证据集合混入中间级和完整引用。
- **A/B 结果**　A 为旧路径：合法 `accepted` 状态不变，但证据集合包含前缀相关引用。B 为当前精确投影：只保留 `rubric.required_evidence` 明确要求的原样引用，以及 `evidence_ref_satisfies(required, available)` 为真的原样 `required` 引用。
- **custom verifier 旁路**　经过 contract bundle 时，`GoalDecision` 也复用 `BinaryGrade` 的精确证据投影，避免伪造引用进入 Goal 状态。
- **适用边界**　本次不认证 `BinaryScore` 来源，也不改变 score 状态机；只收紧 Goal bridge 的证据投影。

### 2026-12-29　真实SVIP复验精确证据投影

- **原始问题**　代码修补后需要用同一只读任务和同一模型重新验证，不能把离线伪造前缀用例的通过当成真实闭环完成。
- **真实批次**　`_temp/real-svip-evidence-contract-20261229-012455/summary.normalized.json` 使用 `deepseek-v4.1-flash-1214` 顾问和既有 Fable 工程师档案运行5次。顾问计划接受5/5，工程师启动5/5，Goal完成4/5，BinaryGrade接受4/5，工具事件4/5；第4次停在 `paused/awaiting_verification`，没有 grade，仍按未完成计数。5次 usage 均完整，墙钟为27.406～51.333秒，平均38.016秒；这些数字只描述本批，不外推为通用性能收益。
- **证据结果**　4次完成运行的 Goal 状态只保留 `path_allowlist`、`tool_success` 和按任务出现的 `tool_output_sha256` 基名，没有把工具调用号或伪造后缀写入 `GoalDecision.evidence_refs`。原始日志和事件文件保持脱敏，未记录凭据或供应商正文。
- **A/B 消融**　A 为修补前批次 `_temp/real-svip-evidence-contract-20261229-005152`，Goal 状态含中间级与完整调用引用；B 为当前修补后的批次，离线 forged-prefix 回归和真实4次 accepted 状态均只保留受控原样引用。B 没有改变 `awaiting_verification` 的失败边界，也没有把5次写成5次成功。
- **适用边界**　本批仍只覆盖一个只读文件任务、一个顾问档案和一个工程师档案；未验证 BinaryScore 来源认证、外部 verifier、写工具、多步 Goal、Provider 内部 KV cache、跨进程恢复或长会话稳定性。

### 2026-12-29 09:50　Goal恢复条件写失败是否会造成JSON与SQLite语义分叉

定位　harness/src/oi_core/goal_durable.py 的 _resume_gate 与 _budget_snapshot_resume_block · harness/verification/tests/test_goal_durable.py

- **原始问题**　恢复等待审批或预算快照不完整时，commit_task_turn 返回 False 或抛出异常会被忽略。Goal状态可能已经写成阻塞或需要对账，但SQLite任务仍保持原状态，调用方难以判断是否真的完成了状态迁移。
- **原有认识**　条件写接口只要被调用就足以代表任务状态已经迁移，后续状态写入可以继续同步Goal绑定并返回目标状态。
- **新增认识**　条件写结果本身是恢复协议的一部分。失败时必须停止运行时和适配器推进，保存 *_commit_failed 原因与对账证据，并保留SQLite当前任务的状态、代次和检查点。Goal只能记录“需要对账”，不能把失败写成已经完成的任务迁移。
- **复用与位置取舍**　复用 commit_task_turn、_task、_set_reconciliation_evidence 和安全状态写入路径，只在两个已有恢复门增加失败分支。失败分支使用 sync_binding=False，不新增第二套账本、循环或事务抽象。
- **A/B消融证据**　A为修改前路径，条件写返回 False 或抛异常后继续按目标状态返回，无法证明SQLite任务已经迁移。B为当前路径，resume_gate_commit_failed 与 budget_snapshot_commit_failed 均返回 needs_reconciliation，保留实际任务状态、代次和检查点，不调用适配器构建或任务绑定同步。分别覆盖返回 False 和抛异常两种夹具，目标回归与相邻Goal/TaskDriver测试共 173 passed, 4 subtests passed；compileall、arch_guard.py（7/7）和 git diff --check 通过。
- **保留理由**　这是恢复路径的最小闭环，能阻止条件写失败被误报为成功迁移，且不改变正常成功路径。
- **适用边界**　本次不宣称Goal JSON与SQLite具备跨文件原子事务，也未验证多进程同时恢复、真实SVIP请求或供应商内部缓存交接。失败后仍需要外部对账或下一次恢复来决定后续动作。

### 2026-12-29　CLI内联请求是否仍绕过SVIP配置

定位　`harness/tools/cli.py` 的 `_run_inline_prompt` 与兼容导出 `DEFAULT_PROMPT_BASE_URL`、`DEFAULT_PROMPT_MODEL` · [CLI内联请求回归](../../harness/verification/tests/test_cli_inline_prompt.py) · [CLI入口与追踪回归](../../harness/verification/tests/test_cli_debug_tracing.py)

- **原始问题**　CLI内联路径仍把本地 `3425` 网关和 `opencode-go/deepseek-v4.1-flash` 写成默认值，真实入口没有稳定遵循本轮要求的 `SVIP_BASE_URL`、`SVIP_API_KEY`、`SVIP_MODEL_NAME`。
- **原有认识**　兼容导出与内联执行可以共享一组默认常量，调用方只要能读到常量即可代表实际请求配置。
- **新增认识**　内联执行必须在创建 `ChatSession` 前解析完整SVIP配置。兼容导出只服务旧测试和配置展示，不能反过来决定内联请求；它只解析当前环境或仓库`.env`中的公开端点和模型名，不注入或输出API密钥。
- **复用与位置取舍**　复用 `resolve_svip_config`、现有显式`--base-url/--model`覆盖和`ChatSession`装配，不新建Provider解析器。完整显式覆盖继续兼容，缺失或部分SVIP配置在会话创建前闭锁并返回2。
- **A/B消融证据**　A为旧路径，内联请求无条件使用本地默认端点和模型。B为当前路径，离线内联回归覆盖完整SVIP、缺失配置、部分配置和显式覆盖，`test_cli_inline_prompt.py` 为 `11 passed, 5 subtests passed`；包含真实子进程和追踪的两个入口回归为 `2 passed`，四个受影响测试文件合计 `37 passed, 5 subtests passed`。`arch_guard.py`、`compileall` 和 `git diff --check` 作为本提交门禁执行。
- **保留理由**　把配置校验放在内联入口且早于`ChatSession`，能消除旧默认端点误用并避免缺失凭据时发起请求，改动不影响Web模式的独立配置解析。
- **适用边界**　本条只覆盖CLI内联请求和兼容导出，不把Web服务的其他模型配置路径改写为SVIP，也不宣称供应商内部缓存可迁移。真实入口回归只证明当前本机可用配置下的调用链一致性，不外推模型效果或长程Goal完成率。

### 2026-12-29　Web页面能否保留并区分模型拒答结果

定位　`harness/tools/web_chat/page.py` 的 `eventCategory` 与 `onEvent` · [Web页面行为回归](../../harness/verification/tests/test_web_chat.py) · 后端模型结果事件映射位于 `harness/tools/web_chat/server.py:2906-2919`

- **原始问题**　后端已经发布 `model_refusal`、`provider_content_filter`、`incomplete_reasoning` 和兜底 `model_error`，页面此前没有对应分支，事件会被静默忽略，拒答与Provider过滤也不会显示为错误事件。
- **原有认识**　`model_response` 和 `run_finished` 已经提供足够信息，前端可以等待终态事件再展示模型失败原因。
- **新增认识**　模型结果事件本身是安全路由和用户决策的可观测证据，必须在到达时保留原始分类与路由字段。前端只能展示后端已经归一化的分类，不能自行猜测 `MISSING_AUTHORIZATION`、`AMBIGUOUS_REQUEST` 或 `CAPABILITY_GAP`。
- **复用与位置取舍**　复用已有 `RUN_SCOPED_EVENT_KINDS`、`clearModelWait`、`addEvent` 和状态栏，不新增前端状态机，不改变后端路由。四类事件按当前 `run_id` 过滤，完整事件对象进入事件面板；未知 kind 仍由既有路径保持空分类。
- **A/B消融证据**　A为原路径，四类事件没有页面分支，页面事件面板没有对应记录。B为当前路径，四类事件显式归入错误样式，保留 `classification`、`error_kind`、`finish_reason`、`blocked`、`run_id`、`route_action`、`next_action` 和 `reason` 等原字段，并清除模型等待状态而不标记运行完成。新增页面夹具与既有页面回归共 `108 passed, 2 skipped, 4 subtests passed`；页面专属测试类独立复跑为 `22 passed`，`arch_guard.py` 为 `7/7`，`git diff --check` 通过。
- **保留理由**　改动只位于事件投影层，能让用户看到后端已经确定的拒答边界和下一步动作，同时保留运行终态由 `run_finished` 决定的既有语义。
- **适用边界**　本条只验证Node页面夹具和事件投影，不证明真实浏览器网络断线下的显示时序，也不新增 `MISSING_AUTHORIZATION`、`AMBIGUOUS_REQUEST`、`CAPABILITY_GAP` 的后端分类。独立重跑完整 `test_web_chat.py` 时另有一个Windows Bash超时残留进程用例偶发失败，该失败与本次两个页面文件无关，未修改无关工具代码；页面专属测试和架构门禁通过。

### 2026-12-29　ContextHandoff 持久化是否泄露 provider_cache 句柄

定位　`harness/src/oi_core/context_handoff.py` 的 `ContextHandoff.to_dict()` · [ContextHandoff 定向回归](../../harness/verification/tests/test_context_handoff.py)

- **原始问题**　`to_dict()` 把 `provider_cache` 的 `cache_handle` 原文带入 Goal JSON、Journal 或 SSE；句柄可能等同凭据。现有安全降级补丁又可能在 `reason` 追加说明后超过 4096 字符上限，并继续把缓存 Token 留在 `cached_input_tokens`。
- **原有认识**　内存对象需要保留同 Provider、同模型的缓存复用事实，持久化路径此前也沿用完整字段，没有区分内存复用与外部落盘边界。
- **新增认识**　持久化边界必须在 `ContextHandoff.to_dict()` 这一共同出口收敛：`provider_cache` 只在内存中保留，序列化时安全降级为 `replay_prefix`，清空句柄，将 `cached_input_tokens` 归零并把原缓存与未缓存总量归入 `uncached_input_tokens`；reason 保留原始前缀，在字符边界截断后追加固定恢复说明且始终不超过 4096 字符；`from_dict()` 仍可读取旧的完整 `provider_cache` payload。
- **复用与位置取舍**　复用现有 `ContextHandoff` 字段校验、`can_reuse_provider_cache()` 和 `from_dict()`，只在 `to_dict()` 的局部 payload 上改写持久化模式、句柄、两个 Token 字段及受上限保护的 reason；不修改 Goal、Journal、SSE 装配，也不改 OpenAI/SVIP 请求体。
- **A/B 证据**　A 为缺陷路径：持久化降级后的 reason 可能超过 4096 字符，且 replay 仍报告缓存 Token。B 为当前路径：原对象仍可复用，JSON 字符串不含 `cache-opaque-1`，恢复对象变为不可复用的 `replay_prefix`，全部输入 Token 被标为未缓存，4090 和 4096 字符 reason 均保留前缀并安全追加尾注；旧完整 payload 仍可恢复为 `provider_cache`。`python -m pytest -q harness/verification/tests/test_context_handoff.py` 为 `9 passed, 8 subtests passed`。
- **保留理由**　把降级放在唯一持久化出口，能同时覆盖 Goal JSON、Journal 和 SSE 的调用方，且不改变运行期对象的 provider cache 语义；安全 payload 仍保留既有字段集合，可由现有 `from_dict()` 读取。
- **适用边界与未验证范围**　本次只验证本地 `ContextHandoff` 序列化/恢复和指定定向回归；不宣称真实 Provider cache 已实现或可迁移，未验证真实 Provider cache 服务、真实 SSE/Journal 消费者和跨进程外部服务交接。

### 2026-12-29　Web Goal 自动 BinaryGrade 能否闭合多个只读工具回执

- **原始问题**　`WebGoalTaskAdapter._automatic_binary_grade` 只接受一个 `ToolCall`/`ToolResult`，多个合法只读调用即使都有受控证据也会进入 `awaiting_verification`。
- **A/B 消融证据**　A 为原路径：多回执在长度检查处被拒绝；B 为当前路径：回执按 `call_id` 建立一一匹配，合并各回执的 `tool_evidence_refs` 后沿用原 envelope rubric 和 `automated_check` authority；双回执 `read_file`/`list_dir` 回归通过，错配回执仍被拒绝。
- **测试结果**　`python -m pytest -q harness/verification/tests/test_web_chat_goal_svip.py -k auto_binary_grade --disable-warnings --maxfail=1` 为 `4 passed, 81 deselected, 12 subtests passed`。
- **适用边界**　仅覆盖同一完成结果中的一个或多个只读回执；空、额外、缺失、重复、错配、格式错误、未授权、越界、失败和写工具回执仍闭合拒绝；不改变无 bundle 或外部 verifier 路径，未验证真实 SVIP、多步 Goal、并发回执和跨进程恢复。

### 2026-12-29　工程师子代理请求是否只投影受控任务封套

- **原始问题**　`engineer_subagent_request()` 只把 `IntentSlice` 稀疏投影写入 `request.task`，工程师无法从现有请求字符串得到完整且可校验的任务封套。
- **复用与位置取舍**　复用 `EngineerTaskEnvelope.to_dict()`，只在既有请求适配层把 `request.task` 构造成包含 `engineer_envelope` 的 JSON 字符串；保留 metadata、角色、标签、预算和函数签名，不把全局目标、上下文交接或原始工具输出带入内核契约。
- **A/B消融证据**　A 为旧路径：解析 `request.task` 只能得到稀疏意图，缺少任务身份、允许列表、验收和证据字段。B 为当前路径：`engineer_envelope` 与 `envelope.to_dict()` 完全一致，并覆盖已绑定的 `prompt_profile` 身份；`python -m pytest -q harness/verification/tests/test_engineer_envelope.py --disable-warnings --maxfail=1` 为 `23 passed in 0.76s`。
- **适用边界**　本条只是离线契约投影验证，未宣称真实 SVIP 子代理运行、工程师执行结果自动评分或模型缓存迁移已经完成。

### 2026-12-29　真实SVIP顾问—工程师闭环与不完整推理分类

- **原始问题**　离线工程师封套和 Prompt profile 契约已经通过，但尚缺当前运行时 DeepSeek 顾问→Fable 工程师→自动 BinaryGrade 的真实证据。
- **真实批次**　批次路径为 `_temp/real-svip-evidence-contract-20261229-041333/summary.normalized.json`。固定模型为 `deepseek-v4.1-flash-1214`；顾问 profile 是 `model_prompt.deepseek.structured` v2，工程师 profile 是 `model_prompt.fable.privacy_first` v1。五次运行使用同一个只读授权任务、同一验收标准和同一预算。
- **结果**　顾问计划接受4/5，工程师启动4/5，Goal完成4/5，BinaryGrade `accepted` 4/5，工具事件4/5。第5次只有 `goal_plan_proposed`，状态为 `blocked`，分类为 `INCOMPLETE_REASONING`，原因是 `plan_incomplete`；没有继续启动工程师，也没有伪造 Grade。
- **证据与脱敏**　四次成功运行都记录了 `path_allowlist`、`tool_success`，并带有对应的 envelope/rubric 哈希和自动验证 `authority`。原始运行和事件日志保持脱敏，没有密钥。
- **墙钟与 Token**　逐次墙钟秒数为 23.559、36.071、22.683、22.563、15.068。四次有效运行的最后模型调用记录分别是 input/output/accounted tokens 2343/1868/4211、2397/2300/4697、2367/2270/4637、2351/1416/3767，`usage_complete` 均为 `true`。这些数字只描述本批次，不作通用性能结论。
- **A/B 消融证据**　A 是仅有离线契约证据时的状态；B 是本次真实 SVIP 五次重跑。B 证明当前链路在4/5运行中可以真实闭环，并能把不完整规划停在顾问阶段；不能证明成功率达到5/5或性能普遍提升。
- **保留理由**　真实证据补齐了 profile 身份、顾问计划、工程师工具回执、受控证据和 BinaryGrade 之间的链路，并保留失败分类。
- **适用边界**　本条只覆盖一个只读文件任务、一个顾问档案和一个 Fable 工程师档案。没有覆盖写工具、多步 Goal、并行工程师、跨进程恢复、Provider 内部 KV cache 迁移、外部确定性验证器或长会话稳定性。下一步应优先把 `INCOMPLETE_REASONING` 分支的可观测路由和恢复策略在相同口径下补测。

### 2026-12-29　顾问计划失败是否能暴露安全路由

- **原始问题**　Web Goal 顾问计划失败时，修复前真实批次 run-05 只返回 `blocked` 和 `classification`，调用方看不到 `INCOMPLETE_REASONING` 后应执行的安全动作；原路径本身不会创建 proposal 或启动工程师，但下一步不够明确。
- **原有认识**　失败分类已足够作为审计字段，调用方可以自行推断恢复动作。
- **新增认识**　安全失败需要在响应和 `goal_plan_proposed` 事件同时公开受控的 `phase`、`next_action`、`route_action`、`reason`，并继续隐藏模型正文。
- **复用与位置取舍**　复用 `goal_bridge.py` 的 `_SAFE_ERROR_ROUTES`，只在 `ChatSession._goal_plan` 投影失败响应和事件；不在 `server.py` 新建路由表，不改 `AdvisorPlanService`，不创建 proposal，不启动工程师运行时。普通 `ADVISOR_PLAN_INVALID` 等失败和 accepted 路径保持现状。
- **A/B 消融证据**　A 是修复前真实批次 run-05，仅有 `blocked`/`classification`。B 是当前计划失败路径，定向回归用 `finish_reason="length"` 触发 `INCOMPLETE_REASONING`，响应和事件均含 `phase=incomplete`、`next_action=review_or_retry`、`route_action=review_or_retry`、`reason=plan_incomplete`，且无 proposal、无 `engineer_batch_started`。该离线夹具只证明字段投影和停止边界，不写成真实成功率提升。
- **保留理由**　让调用方复用已有安全路由动作，避免重复维护映射，并把“停在顾问阶段”的下一步放进同一份无模型正文的安全投影。
- **适用边界**　本次只覆盖 Web Goal 顾问计划失败的安全路由投影和 `INCOMPLETE_REASONING` 定向夹具；未验证真实供应商请求、真实网络波动、后续 review/retry 执行本身、工程师启动成功率或多步 Goal 恢复。

### 2026-12-29　真实SVIP不完整规划安全路由复验

- **原始问题**　前一条离线夹具已证明字段投影，但需要真实SVIP触发不完整规划，验证响应和SSE事件都能安全停留在顾问阶段。
- **真实证据路径**　`_temp/real-svip-incomplete-route-probe-20261229-123323/summary.json` 使用模型 `deepseek-v4.1-flash-1214`；顾问 profile 为 `model_prompt.deepseek.structured` v2，工程师 profile 为 `model_prompt.fable.privacy_first` v1。
- **夹具说明**　同一只读授权文件任务执行两次独立运行，把顾问 `max_output_tokens` 固定为 `1`，仅用于触发不完整规划边界，不作为完成率或性能批次。
- **结果**　两次均返回 `ok=false`、`status=blocked`、分类 `INCOMPLETE_REASONING`、原因 `plan_incomplete`、`phase=incomplete`、`next_action=review_or_retry`、`route_action=review_or_retry`。两次 `goal_plan_proposed` 事件也包含同样的路由字段。两次均没有 proposal，也没有 `engineer_batch_started`。
- **A/B消融证据**　A为修复前自然失败的真实 run-05，仅有 `blocked`/`classification`。B为当前代码和真实低预算探针，响应与事件都给出受控下一步且不启动工程师。该对比只能说明安全路由字段和停止边界在真实SVIP上可观察，不能说明模型成功率提高。
- **保留理由**　同一 `_SAFE_ERROR_ROUTES` 映射同时服务工程师运行阶段和顾问计划阶段，避免重复路由语义。
- **适用边界**　探针人为把输出预算设为 `1`，只验证不完整规划的安全路由，不覆盖自然失败分布、review/retry执行、Provider过滤、模型拒答、写工具、多步Goal、并行工程师、上下文接管或缓存迁移。原始日志仅保留安全投影，不写模型正文、密钥或个人路径。

### 2026-12-29　真实SVIP不完整规划后的同会话重试边界

- **原始问题**　安全路由字段已在真实低预算探针中验证，但还不清楚 `review_or_retry` 是否需要新增自动循环，还是已有 `plan` 动作足够。
- **真实证据路径**　`_temp/real-svip-incomplete-retry-probe-20261229-123904/summary.json` 使用模型 `deepseek-v4.1-flash-1214`，在同一会话、同一只读授权任务、同一顾问和工程师 profile 下完成。
- **过程**　第一次把顾问的 `max_output_tokens` 压到人为最小值，得到 `ok=false`、`status=blocked`、`INCOMPLETE_REASONING`、`plan_incomplete`、`phase=incomplete`、`next_action=review_or_retry`、`route_action=review_or_retry`。随后调用现有 `goal_action({action:"plan"})`，只提高该次计划预算到受控恢复预算，未改变目标、授权、验收或 profile。
- **结果**　第二次返回 `ok=true`、`status=needs_review`、`classification=accepted` 并生成 proposal。事件序列只有两次 `goal_plan_proposed`：第一次带安全路由，第二次是 `accepted`。探针没有启动工程师或执行工具。
- **A/B消融**　A 是为 `INCOMPLETE_REASONING` 另造自动重试循环；B 是复用现有 `plan` 动作，让调用方按受控路由再次提交。B 在真实SVIP同会话夹具中已完成从不完整规划到 proposal 的恢复，且不自动执行工程师。不能据此声称自然失败率下降或长任务稳定性提升。
- **保留理由**　复用已有计划入口和 proposal 持久化，避免新增循环、重试计数器和第二套预算语义。自动重试仍被排除，Provider过滤和明确拒答不能走该路径。
- **适用边界**　第一次失败是人为低预算触发，不代表自然失败分布；未验证前端是否已把 `next_action` 映射为按钮、review/retry 的用户确认审计、多步Goal、工程师执行、Provider过滤、拒答、跨进程恢复或缓存迁移。原始记录不含模型正文、密钥或个人路径。

### 2026-12-29　Web页面能否实时展示顾问计划安全路由

- **原始问题**　后端已经发布 `goal_plan_proposed` 的受控路由字段，但页面 `onEvent` 没有对应分支，实时事件会被忽略，调用方看不到顾问计划处于何种安全状态。
- **原有认识**　已有 `/api/goal` 计划动作和事件日志可以承载后续复核，页面不需要保存或展示顾问原文。
- **新增认识**　页面只需展示后端安全投影中的 `status`、`classification`、`phase`、`next_action`、`route_action`、`reason`、`review_required`、`execution_started` 八个字段；当路由动作要求 `review_or_retry` 时，状态栏应明确提示复核后重试。
- **复用与位置取舍**　复用现有 `onEvent`、`addEvent` 和 `statusEl`，在页面事件投影层构造八字段对象，不改 `server.py`、不引入新的请求入口、不把模型正文或原始请求带入页面。
- **A/B消融证据**　A为原路径：`goal_plan_proposed` 没有页面分支，事件不会出现在事件面板。B为当前路径：事件名称、八个安全字段和“顾问计划未完整 · 复核后重试”均可见，Node定向页面测试 `python -m pytest -q harness/verification/tests/test_web_chat.py -k goal_plan_proposed --disable-warnings --maxfail=1` 实测为 `1 passed, 110 deselected in 1.06s`，并确认没有 `/api/goal` 调用。
- **保留理由**　只在实时展示层补齐可观测性，复用现有人工复核路径；本次明确只展示安全路由，不实现自动重试，不启动工程师。
- **适用边界**　本次只验证 Node 页面夹具和安全字段投影，未验证真实浏览器断线重连、不同状态字段缺失时的视觉布局、人工 review/retry 后续执行、多步Goal或工程师启动；没有验证真实供应商请求，也没有把该测试结果外推为模型成功率或性能提升。

### 2026-12-29　Skill与意图稀疏量化文档是否能被开源读者复核

- **原始问题**　开源入口已经描述 Skill、Goal 和稀疏语义，但读者仍难以在 Web 页面和文档中找到字段、公式、证据位置，也容易把历史自评分或报告系数误读为运行时事实。
- **原有认识**　Skill 的覆盖率、深度和 Goal 的稀疏投影可以分别说明执行过程与上下文边界，但没有在入口、权威观测文档、Web 使用说明和书稿之间形成同一套量化口径。
- **新增认识**　Skill 只能用 `total`、`covered`、`coverage`、`depth`、`depth_ratio` 与步骤证据描述可观察执行事实。意图稀疏可以从 `IntentSlice`、`EngineerTaskEnvelope` 和 `ContextHandoff` 计算字段保留率、授权完整率、证据完整率；`intent_coefficient` 与统一上下文稀疏率目前只能作为报告层实验指标，不能伪装成 SDK 字段或前端现成能力。
- **设计决策**　复用现有 `README.md`、`harness/docs/OBSERVABILITY.md`、`harness/docs/SKILL_OBSERVABILITY.md`、Web README 和第11章作为单一文档链，增加字段、单位、公式、证据位置、示例和实现状态；不新建重复文档，不改后端事件协议。
- **消融证据**　A 为只保留原有叙述，无法从入口定位量化字段，也无法区分已实现与实验性口径。B 为本次文档增量，链接检查无缺失，`git diff --check` 通过，`arch_guard.py --json` 通过，Skill/Web定向回归为 `15 passed`。B 只证明文档可复核和现有实现未被破坏，不证明任何模型效果提升。
- **适用边界**　本条没有新增运行时字段、前端系数卡片或真实SVIP统计；`context_sparsity_ratio` 和 `intent_coefficient` 仍需后续在统一事件投影后再做运行时接入与真实任务验证。不同 Prompt profile 必须继续记录 `prompt_id`、版本和模板哈希，不能直接横比。

### 2026-12-29　Web工程师子代理是否真正使用已绑定 Prompt profile

定位　[Web子代理桥接](../../harness/tools/web_chat/subagents.py) · [定向回归](../../harness/verification/tests/test_subagent_async_bridge.py)

- **原始问题**　工程师请求虽然把 `prompt_profile` 放进 metadata 和事件，但 Web 子进程实际仍只收到 `SUBAGENT_INSTRUCTION`，已绑定的工程师模板没有进入 `system_prompt`。
- **新增认识**　工程师模板注入必须在子进程 worker 构造前完成严格身份、任务类型、resolver、非空模板、UTF-8 SHA-256 和实际 child adapter 模型校验；普通子代理继续沿用父会话的既有提示装配。
- **复用与位置取舍**　复用 `oi_core.contracts.PromptProfile.from_dict`、`session.prompt_profile_resolver` 和 `prompt_profiles.sha256_utf8`，只在 Web 子代理桥接增加校验与拼接，不新建 profile 注册表，也不把父会话全局提示带入工程师子进程。
- **设计决策**　工程师 profile 通过后，`system_prompt` 固定为“profile 模板 + 换行 + `SUBAGENT_INSTRUCTION`”；缺 resolver、空模板、哈希错误、任务类型不符或模型不符均在 `ProcessWorkerRuntime` 构造前失败。
- **A/B消融证据**　A 为旧路径：工程师子进程的 `system_prompt` 不含 profile 模板。B 为当前路径：真实 SHA-256 模板注入回归通过，缺 resolver、哈希错误和模型不匹配均未创建 worker；`python -m pytest -q harness/verification/tests/test_subagent_async_bridge.py --disable-warnings --maxfail=1` 为 `29 passed, 9 subtests passed`。
- **适用边界**　本次只覆盖 Web 桥接的离线构造和定向失败门，未验证真实供应商请求、真实多工程师批次、跨进程恢复或模板注册内容变化；普通子代理路径保持现有行为。

### 2026-12-29　顾问生成的 Goal 契约没有初始 handoff 时能否安全接管

- **原始问题**　正常顾问生成的 `GoalContractBundle` 可以没有 `context_handoff`，`GoalController._on_runtime_event` 在摘要校验前直接返回 `context_handoff_missing_prior_contract`，因此工程师 Prompt profile 已绑定时也无法把压缩摘要交给下一 beat。
- **原有认识**　只有已有 handoff 才能从 prior 复制 replay 元数据；没有 prior 的适配器只能统一进入对账。
- **新增认识**　初始 handoff 可以由领域适配器按受信 profile 和当前 provider 身份提供一个可选种子，但内核仍必须校验摘要、结果类型和异常边界；种子只描述 replay prefix，不代表供应商内部 KV cache 已交接。
- **复用与位置取舍**　复用 `GoalController` 既有摘要校验、`replace`、JSON 持久化、运行时停止和暂停流程，只在 prior 缺失分支以显式关键字调用可选 `seed_context_handoff`；种子构造放在 `WebGoalTaskAdapter`，复用 `_target_model_id()` 与 `_active_provider_id()`，不把 Web/Provider 规则写入 `oi_core`，没有新增第二套状态机。无 hook 的无 profile 通用适配器仍返回原 `context_handoff_missing_prior_contract`；hook 缺失、返回非法类型或抛异常均单独 fail-closed。
- **A/B 消融证据**　A 为无 hook 的 `_CompactionAdapter`，仍进入 `needs_reconciliation`；B 只增加 seed hook，使用相同压缩事件后进入 `paused/context_handoff`，生成 `replay_prefix`、清空 `cache_handle` 并将 handoff 写入快照。Web 夹具使用 engineer Prompt profile 和 OpenAI 适配器，验证 source/target model、同一 provider、意图哈希、摘要、generation、Token 比例和空 cache handle；`python -m pytest -q harness/verification/tests/test_goal.py harness/verification/tests/test_web_chat_goal_svip.py --disable-warnings --maxfail=1` 为 `137 passed, 45 subtests passed in 7.96s`，`git diff --check` 通过。
- **保留理由**　这是补齐已证实缺口的单因素改动：generic adapter 的拒绝边界和既有 prior handoff 路径保持不变，只有具备受信工程师 profile 的 Web 适配器可提供种子。
- **适用边界**　本次只验证离线确定性夹具；真实 SVIP 请求、provider cache handle 的真实交接或迁移、真实长时间 Goal 执行、跨进程恢复和长会话稳定性仍未验证。

### 2026-12-29　Accepted Advisor plan 的初始 ContextHandoff 元数据链

- **原始问题**　本地不入库的脱敏 SVIP 证据显示顾问计划 `accepted`，但持久化 proposal 与 bundle 的 `handoff_id`、`source_model`、`target_model` 和 context digest 均为空；启动阶段虽已路由到 Astra，工程师仍没有可审计的首次受控切片元数据。
- **原有认识**　`WebGoalTaskAdapter.seed_context_handoff` 只覆盖 `context_compacted` 运行时的 `replay_prefix` handoff，accepted Advisor plan 直接持久化原始 `GoalContractBundle`，因此没有初始 handoff 可以供 approve、重启恢复和 start 复用。
- **新增认识**　accepted Advisor plan 本身就是 Advisor 到 Engineer 的第一次受控切片，可以在 Web/OpenAI/受信 Engineer `PromptProfile` 条件同时满足时生成 provider-neutral `sparse_projection` 元数据；顾问响应只以 `response_sha256` 摘要绑定，不能把模型正文写入 Goal 状态。
- **设计决策**　`WebGoalTaskAdapter` 新增内部通用 `ContextHandoff` 构造路径，保留 `seed_context_handoff` 原有 `replay_prefix` 字段和 handoff ID 语义；新增 `build_advisor_handoff` 绑定当前会话 provider、顾问 adapter model、Engineer profile model、意图哈希、envelope 哈希、step、代次、响应摘要、Token 与 context window，生成不含响应正文的短 manifest，并将其 UTF-8 SHA256 写入 `context_digest_sha256`、原文写入 `context_digest_text`，清空 `cache_handle`，使用 `threshold_ratio=min(0.8,observed_ratio)`。`ChatSession._goal_plan` 在当前 adapter 为 `OpenAIChatAdapter` 且 engineer profile 为 `PromptProfile` 时要求每个 bundle 都成功重建 `ContextHandoff`；handoff 缺失、异常或 bundle 重建失败直接 fail-closed，不设置 proposal、不落盘，fake adapter 保持原行为。
- **A/B 消融证据**　A 为修改前 accepted 分支：`result.bundles` 直接进入 proposal，复现上述真实证据中的空 handoff 字段；B 只改变 accepted plan 是否携带初始 handoff，proposal、bundle、approve、重启恢复和 start 均复用同一 handoff，JSON/SSE 只返回 engineer projection 与摘要元数据，普通 fake adapter 继续保持空 handoff。B 的 focused 回归为 `21 passed, 68 deselected`，完整 `test_web_chat_goal_svip.py` 为 `89 passed, 45 subtests passed`，`arch_guard.py` 为 `7/7`，`compileall` 与 `git diff --check` 均通过。
- **保留理由**　该变更只补齐已证实的 Advisor→Engineer 元数据缺口，复用现有 `WebGoalTaskAdapter`、`GoalContractBundle`、`AdvisorPlanResult`、`PromptProfile`、provider 绑定和持久化路径，不新增状态机、重试、审批、工具执行或批量调度逻辑。
- **适用边界与未验证范围**　这里的 handoff 只是 provider-neutral replay/sparse metadata，不宣称供应商内部 KV cache 迁移或缓存复用；未验证供应商内部缓存接口、真实长会话、多步 Goal、并发工程师批次、跨进程恢复压力和真实 SVIP 在本次离线回归之外的成功率变化。
- **后续 A/B 消融证据与边界**　A 为初始 ContextHandoff 修改后的旧路径：OpenAI accepted plan 在 handoff 缺失或重建失败时仍保留原 bundle，且 `context_digest_text` 为空，可能继续产生 proposal；B 为本次修复：manifest 明确包含 `intent_hash`、`envelope_hash`、`generation`、`step_id`、`response_sha256`，UTF-8 长度小于4096，摘要哈希与正文一致，响应正文不进入 proposal/JSON/SSE；OpenAI+PromptProfile 的 handoff 不可用时返回 `ok=false` 与 `error_code=handoff_unavailable`，无 proposal、无落盘，普通 fake adapter 仍走原路径。`observed_ratio` 仅表示 input/context window 的截断比例，`threshold_ratio` 不表示已触发80%压缩。该 A/B 只覆盖离线定向夹具，不证明真实 Provider cache 迁移、真实 SVIP 成功率、长会话稳定性或跨进程恢复。

### 2026-12-29　并行工程师首个终态能否进行增量对账

定位　`harness/tools/web_chat/server.py` 的 engineer batch monitor 与 reconcile · `harness/src/oi_core/storage/engineer_batches.py` 的 SQLite 合并 · [定向回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　并行工程师批次中，首个 child 已完成时，旧 monitor 仍按整批等待。首个工程师完成后持久化结果仍是两个 child `running`，没有对账事件，已确认终态不能进入批次账本。
- **原有认识**　把对账边界放在 batch 级别，认为要等兄弟一起提供结果才安全合并；未提交 child 的状态可以用本轮输入重建，因而没有要求按 `child_id` 维护增量提交和已落盘状态。
- **新增认识**　monitor 必须按 `child_id` 增量提交。它只对已确认终态调用一次 `bridge.result` 并提交对应 child；首个 child 落账为 `completed` 时，兄弟保持 `running`，批次继续 `running`；第二个 child 完成后批次才变为 `completed`，两个 `bridge.result` 各消费一次。SQLite 合并对本次未提交的兄弟保留已落盘状态；全量恢复仍由上层显式传入缺失 `snapshot` 的 `needs_reconciliation`，不在下层猜测缺失状态。
- **复用与位置取舍**　复用现有 monitor 的完成检测、`bridge.result` 消费、Goal 的 engineer-batch reconcile、SQLite `reconcile_engineer_batch` 和 `engineer_batch_reconciled` 事件。增量选择放在 monitor，因为它同时掌握 `child_id`、完成状态和结果消费；SQLite 只负责按 child 合并并保留未提交兄弟，Goal 只负责状态投影和事件发布。这样不把并行轮询复制到存储层，也不改变全量恢复的上层显式契约。
- **A/B消融证据**　A 为旧路径：首个工程师完成时两个 child 仍为 `running`，且没有对账事件。B 为当前路径：首个 child 先为 `completed`，兄弟为 `running`，批次仍为 `running` 并产生对账事件；第二个 child 完成后批次为 `completed`，两个 `bridge.result` 各调用一次。聚焦回归为 `4 passed, 85 deselected`；全文件为 `89 passed, 45 subtests passed`；相关存储、Goal、工程师、子代理回归为 `135 passed, 23 subtests passed`。
- **保留理由**　这是围绕已观察缺口的单因素修复：提交粒度从 batch 收紧到 child，既及时记录首个终态，又保留兄弟和批次的真实进行中状态；按 `child_id` 的一次性消费和 SQLite 的保留合并也避免重复消费与兄弟状态被覆盖。
- **适用边界**　本条适用于有持久 `child_id`、由 monitor 观察并行工程师终态的批次；只有已确认且可投影的 child 才会增量对账，批次仍须等全部 child 终态后才能完成。缺失或无法安全确认的 `snapshot` 继续走上层显式 `needs_reconciliation`。
- **未验证范围**　未验证超过两个 child、终态乱序或同时到达、重复回调、失败/取消/超时 child、进程崩溃重启时的提交交错、跨进程 SQLite 竞争、完整恢复编排以及真实网络请求下的批次稳定性。

### 2026-12-29　工程师批次对账失败后能否重试且不重复消费结果

- **原始问题**　增量 monitor 已在 `bridge.result` 成功后将 child 放入 `reconcile_pending`，但对账失败后需要明确下一轮是否能够重试、是否会再次消费同一个 child 的 `bridge.result`，以及失败期间如何保持批次与 child 的终态一致。
- **原有认识**　对账与结果消费可以视作同一轮的一次性动作；对账失败后若继续轮询，可能重新调用 `bridge.result`，也难以区分“结果已消费但账本未落地”的 child。
- **新增认识**　当前生产 monitor 把两个动作拆成可恢复契约：`bridge.result` 成功后把 child 加入 `reconcile_pending`；对账失败时保留该集合，下一轮只重试对账；`processed` 记录已消费结果，阻止再次调用 `bridge.result`。因此重试只推进账本落地，不重复消费 child 结果。
- **复用与位置取舍**　复用现有 monitor 的 `processed`、`reconcile_pending`、完成检测和 `session.store.reconcile_engineer_batch`，重试状态继续放在 monitor 内；不把重试循环下沉到 SQLite 存储，也不新增第二套 child 结果缓存或批次状态机。monitor 同时拥有结果消费和下一轮调度上下文，能够保证一次消费、多次对账尝试。
- **A/B消融证据**　A 为移除 `reconcile_pending` 的失败保留或 `processed` 防重保护的最简对照路径；该消融会失去“对账失败后继续重试”或“结果只消费一次”的契约，本次未单独执行 A 路径。B 为当前路径：`test_engineer_batch_monitor_retries_failed_reconcile_without_reconsuming_result` 使用单 bundle、单 done child，并让 `session.store.reconcile_engineer_batch` 第一次调用抛 `RuntimeError`、第二次委托原方法；结果为批次 `completed`、对账调用至少 2 次、`bridge.result_calls` 只有 1 次、child `completed`。目标相关回归 `test_web_chat_goal_svip.py`、`test_engineer_batch_storage.py`、`test_subagent_parallel.py` 合计 `118 passed, 56 subtests passed`。测试目录全量为 `5712 passed, 21 skipped, 4 failed`；4 个失败分别是 `test_web_suppresses_invalid_batch_and_blocked_text` 缺少 `_active_runtime_adapter`、`test_slow_catalog_does_not_block_add_or_change_limits` 的窗口期望、`WindowSelectionTests` 的坏 catalog 窗口期望、`SessionManagerTests.test_old_index_without_model_is_compatible` 的旧模型默认值。全量失败只出现在未改动的 presentation/provider/session 测试，不涉及本次批次重试改动；B 不能写成“全量通过”。
- **保留理由**　该契约只补齐“结果已消费、对账未完成”的失败窗口，保留一次性 `bridge.result` 语义，同时允许下一轮收敛到批次和 child 的完成状态；定向回归直接证明重试和不重复消费两个独立条件。
- **适用边界**　本条适用于当前 monitor 管理的持久工程师批次，且前提是 `bridge.result` 已成功并已进入 `reconcile_pending`；失败路径仅重试 `reconcile_engineer_batch`，不重新消费结果。批次完成仍以存储对账结果为准。
- **未验证范围**　本次仅验证离线夹具中的单 bundle、单 done child 和一次失败后成功的重试序列；该夹具不是真实 SVIP 证据。未验证多个 child、连续多次失败、进程崩溃或重启、并发对账、SQLite 竞争、失败/取消/超时 child、真实网络请求或真实 SVIP 批次稳定性。

### 2026-12-29　Web工程师单 child 的父侧工具证据能否安全进入 BinaryGrade

定位　`harness/tools/subagent_process_broker.py` 的 `ParentSubagentBroker` · `harness/tools/web_chat/subagents.py` 的 `WebSubagentBridge` · `harness/src/oi_core/storage/engineer_batches.py` · `harness/tools/web_chat/server.py` · [Web 子进程与 Goal 定向回归](../../harness/verification/tests/test_web_subagent_process.py) · [Web Goal SVIP 定向回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　工程师 child 的真实 `ToolResult` 只在父侧 `ParentSubagentBroker._execute_tool` 可见，旧路径只能把 child status 写入批次；即使 child `completed`，也没有受控工具证据进入验收链，无法持久化单 child 的 `BinaryGrade`。
- **原有认识**　跨进程 EventHub/SSE、Prompt profile 和现有工程师封套契约已经存在，不能从模型摘要、`SubagentReceipt` 或 `completed` 状态反推 grade，也不能让原始 ToolCall、ToolResult、提示词或凭据进入 Web bridge record、事件或 SQLite ledger。
- **复用与位置取舍**　复用 `oi_core.engineer_envelope` 的 `tool_evidence_refs`、`BinaryScore`、`BinaryGrade.from_envelope` 和 `BinaryGrade.from_dict`；只在父侧 Broker 增加异常隔离的 `on_tool_result` 观察层，在 Web bridge 累计无原文的 evidence refs 并在 receipt 到达时生成 safe grade，在 Web bridge/server 与 SQLite storage 之间传递和校验 projection。不新建评分标准、EventHub/SSE 或 Prompt profile 契约。
- **设计决策**　Engineer request 仅接受 `engineer_subagent_request` 生成的 JSON 封套，并校验 `envelope_hash` 及 metadata 完整一致；Broker 回调只观察受控 `ToolCall`/`ToolResult`，异常不影响工具执行。SQLite children allowlist 只增加严格 `grade` 投影，`BinaryGrade.from_dict`、authority、task_id、goal_id、envelope_hash 均校验绑定，未知 grade 字段和原文 fail closed；缺少工具观察时不生成 grade，`completed` 不自动补 grade。
- **A/B消融证据**　A 为旧路径：去掉本改动时批次只能记录 child status，`completed` 无法进入 BinaryGrade 验收链。B 为当前路径：Broker 回调夹具观察到真实 `ToolResult` 且回调抛错不改变执行；单 child accepted grade 进入 SQLite children，缺 grade 的 completed child 仍无 grade，错误绑定 grade 被拒绝，事件/JSON 未包含 raw output、提示词或凭据。本条不固化易变的用例计数；当前验证命令及真实结果统一记录在后续“工程师批次评分封套重绑定”条目。
- **保留理由**　证据来源固定在父侧 Broker，投影和落盘职责分别留在 Web bridge/engineer batches 与既有 reconcile 入口；SQLite 只保存受控 grade projection，不保存 ToolCall、ToolResult、raw output、task 全文、提示词或凭据。
- **适用边界与未实现范围**　本条只实现单 child grade 投影和绑定校验，不实现多 child 聚合，不把 Goal `completed` 或其它 Goal 终态映射为 grade，也未用真实 SVIP 请求替代离线夹具；多 child 聚合、跨进程恢复中的 grade 竞争和真实服务稳定性仍待单独验证。

### 2026-12-29　Web工程师 child 的敏感信息隔离与受控证据绑定

定位　`harness/tools/web_chat/subagents.py` 的 `WebSubagentBridge` · `harness/tools/web_chat/server.py` 的工程师批次 reconcile · `harness/src/oi_core/storage/engineer_batches.py` 的 grade projection · [Web 子进程与 Goal 定向回归](../../harness/verification/tests/test_web_subagent_process.py) · [Web Goal SVIP 定向回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　工程师 child 原先沿用普通 child 的 `create_session`、SQLite journal、receipt summary 和答案事件路径，完整 envelope、system prompt、answer、error 或 tool payload 可能进入 SQLite、bridge record 或 SSE；BinaryGrade 的 evidence refs 也没有按 approved envelope 的 allowlist 和 rubric hash 做最终绑定。
- **原有认识**　父侧 Broker 已能观察受控 `ToolResult`，但工程师执行结果只能由顾问临时消费；公开 UI 只应保存结构化状态和受控 grade projection，不能把工程师原文当作可审计记录。普通 child 的 session、journal 和事件行为已有回归，不能用全局禁用替代按 envelope 分流。
- **复用与位置取舍**　复用既有 `EngineerTaskEnvelope`、`BinaryGrade.from_envelope`、`BinaryScore`、`GoalContractBundleSet` 和 `ParentSubagentBroker` callback；只在 Web bridge 关闭工程师 child 的 journal/message 落点并做事件脱敏，在 storage 层增加精确 evidence allowlist/rubric hash 校验，在 server reconcile 层按 approved bundle 构造绑定上下文。不新建供应商缓存、事件协议或评分规则。
- **设计决策**　绑定 envelope 的 child 不创建 SQLite session，不启用 worker journal，`worker.journal` 保持 `None`；receipt、failure、answer/error/tool event 仅保留 status、turn、usage、budget、run_id、grade 等有限字段并标记 `redacted`，原 `SubagentReceipt` 仍可临时返回父顾问。grade 的总 evidence refs 和每个 score 的 refs 必须逐个精确命中 `envelope.required_evidence` 与 rubric `required_evidence` 的并集，空白、超长、未知值和 rubric hash 不匹配均拒绝；已持久化 grade 的读取继续做结构绑定，不因运行时 allowlist 缺失破坏旧读取。
- **A/B消融证据**　A 为修复前路径：工程师 child 与普通 child 共用 session/message journal，receipt summary 和 answer payload 可被 bridge/SSE 记录，存储层只检查 BinaryGrade 结构。B 为当前路径：恶意 `TOKEN_SECRET` evidence 在 Goal reconcile 中被拒绝且未进入 SQLite、返回值或 UI 事件；工程师 bridge 的 summary、answer、error、tool_calls 均未进入 records/SSE，工程师 payload 的 `journal_enabled=False` 且 journal 为 `None`，普通 child 仍创建 session 并保持 journal；离线夹具实际走过 parent `ToolResult` callback → grade → snapshot → Goal reconcile → SQLite。本条不固化易变的用例计数；当前验证命令及真实结果统一记录在后续“工程师批次评分封套重绑定”条目。
- **保留理由**　脱敏留在 Web bridge 这一公开边界，allowlist/hash 留在 SQLite 写入前和 Goal 绑定处，普通 child 路径不变；找不到 approved bundle 或 envelope hash 不一致时直接 fail closed，不把 envelope 正文放入返回值。
- **适用边界与未验证范围**　本条是离线脱敏与证据绑定修复，不是真实 SVIP 验收，也不代表供应商缓存能力。当前只覆盖单 child 的父侧 callback → grade → snapshot → Goal reconcile → SQLite 链路和有限事件投影；未覆盖真实网络、真实 SVIP/provider cache、多个 child 聚合、跨进程恢复竞争、进程崩溃重启、供应商原始日志或生产部署稳定性。

### 2026-12-29　update_engineer_batch 是否能绕过 approved bundle 写入 grade

定位　`harness/src/oi_core/storage/engineer_batches.py` 的 `update_engineer_batch` 与 `reconcile_engineer_batch` · [工程师批次存储定向测试](../../harness/verification/tests/test_engineer_batch_storage.py)

- **原始问题**　`update_engineer_batch` 对 child 直接调用 `_safe_children`，没有传入 `evidence_allowlist` 与 `rubric_hashes`。
因此，空 `evidence_refs` 且带任意合法格式 `rubric_hash` 的 `BinaryGrade` 可以绕过 approved bundle 绑定，从启动/状态更新入口进入 SQLite。
- **原有认识**　已有 `reconcile_engineer_batch` 的 approved evidence allowlist 与 rubric hash 校验能够约束 grade。
但 update 入口仍把 grade 当作可投影字段，实际形成了绕过 reconcile 绑定的第二条写入路径。
- **新增认识**　grade 的新写入路径必须只有 reconcile。
`update_engineer_batch` 只负责批次启动和状态更新，不能接受 grade child。
- **设计决策**　在 `update_engineer_batch` 的 child 输入进入 `_safe_children` 或事务之前，显式拒绝包含 `grade` 的 child，并返回稳定的 `RuntimeStoreError`。
无 grade 的现有 update 路径保持原行为，读取已持久化 grade 的路径不变。
该修正复用现有 reconcile approved evidence allowlist/rubric hash 协议，不新增第二套绑定协议。
- **A/B 消融证据**　A 为修正前路径：update 入口可接受空证据的 grade，因缺少 allowlist/hash 绑定而可能写入 SQLite。
B 只增加 update 入口的 grade 拒绝门，恶意 grade 在任何投影和事务写入前失败，无 grade update 仍可推进状态。
本条只记录离线存储契约修正和直接测试范围，不宣称真实 SVIP 或真实平台验收。
- **保留理由**　拒绝入口字段是满足“grade 只能经 reconcile”约束的最小单因素改动，避免复制 approved bundle 校验逻辑或改变读取兼容性。
- **适用边界与未验证范围**　本条覆盖 `update_engineer_batch` 的 list/tuple child 输入和 SQLite 元数据账本。
未验证真实 SVIP、真实网络、多个进程并发写入、崩溃恢复交错以及平台侧回执。
这些不属于本次入口拒绝修正的证据范围。

### 2026-12-29　工程师批次评分是否严格绑定 approved envelope

定位　`harness/tools/web_chat/server.py` 的工程师批次 reconcile　`harness/src/oi_core/storage/engineer_batches.py` 的 grade 绑定与公共存储入口　[Web Goal SVIP 定向回归](../../harness/verification/tests/test_web_chat_goal_svip.py)　[工程师批次存储定向回归](../../harness/verification/tests/test_engineer_batch_storage.py)

- **原始问题**　server 已按 approved `EngineerTaskEnvelope` 重建 `BinaryGrade` 并比较完整 `to_dict()`，同时向 storage 传入 evidence allowlist、rubric hash 和 expected generation。
公共 `storage.reconcile_engineer_batch` 仍可在 `children` 含 grade 且三张绑定映射全部缺失时接受空 evidence、未知 rubric 或 generation，并把伪造 grade 写入 SQLite。
- **原有认识**　server 侧的 envelope 重建和 storage 已有的逐字段校验被视为完整防线，没有单独审计公共 storage 入口在缺少绑定映射时的直接调用。
- **新增认识**　任何非 `trusted_persisted` 的 grade 新写入都必须同时取得三张映射，并且当前 `child_id` 在三张映射中都有条目。
`_safe_reconcile_children` 也必须在进入事务前 fail closed；已持久化 grade 的 `_safe_children(..., trusted_persisted=True)` 读取仍需兼容历史记录。
- **设计决策**　在 storage 层复用一个 grade 绑定门，分别接入 `_safe_children` 和 `_safe_reconcile_children`；缺少映射或 child 条目立即抛 `RuntimeStoreError`，不进入事务。
`reconcile_engineer_batch` 对已落盘 children 明确使用 `trusted_persisted=True`，server 传入完整三张映射的合法 grade 继续按 task、goal、envelope、rubric、generation 和 evidence 规则校验。
- **A/B消融证据**　A 为公共 storage 直接调用路径：空 evidence 的伪造 grade 在缺少三张映射时可进入后续写入。
B 为当前路径：同一直接调用在 projection 阶段被拒绝，批次保持 `running`、children 无 grade，`TOKEN_SECRET` 不出现在返回值或 SQLite 原文中；既有 generation mismatch 和 update 入口拒绝回归保持通过。
- **当前验证命令与真实结果**　
  - `python -m pytest -q harness/verification/tests/test_web_chat_goal_svip.py --disable-warnings`：`100 passed, 45 subtests passed`，进程正常退出。
  - `python -m pytest -q harness/verification/tests/test_engineer_batch_storage.py --disable-warnings`：`23 passed, 11 subtests passed`，进程正常退出。
  - `python harness/tools/arch_guard.py`：`PASS: all 7 architecture rules passed (ratcheted debt 22/22)`，进程正常退出。
  - `python -m compileall -q harness/src harness/tools`：退出码 `0`，无输出，进程正常退出。
  - `git diff --check`：退出码 `0`，无输出，进程正常退出。
- **保留理由**　绑定门放在公共 storage projection 入口，能覆盖绕过 Web server 的直接调用；复用既有 approved bundle 映射和 `BinaryGrade` 投影，不复制 envelope 或另建评分协议。
`trusted_persisted=True` 只保留历史读取兼容，不放宽任何新 grade 写入路径。
- **适用边界与未验证范围**　本次证据来自离线替身和 SQLite 定向回归，不等于真实 SVIP 或平台验收；未验证真实网络、多个进程并发对账、跨进程崩溃恢复竞争、多个 child 聚合以及供应商原始日志。

### 2026-12-29　Web Goal 投影与权威状态恢复是否保持同一 task 代次

定位　`harness/tools/web_chat/server.py` 的 `_reconcile_goal_projection` · [Web Goal 持久化回归](../../harness/verification/tests/test_web_goal_persistence.py) · [Web Goal SVIP 定向回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　重启时 `goal.json` 投影可能保留 `completed`，而权威 `goal-state.json` 仍是 `running`；旧恢复逻辑只在少数状态下单向覆盖，且没有把投影、权威快照和 `task_by_request` 返回的 `task_generation/status` 作为同一绑定检查，因此可能显示错误终态或在未证明绑定时继续恢复。
- **原有认识**　`GoalController`、Goal JSON 和 SQLite task 已经各自保存 checkpoint、generation 和状态，恢复时读取它们即可；没有把投影与权威终态的双向冲突当作独立的 fail-closed 条件。
- **新增认识**　`goal-state.json` 是恢复时的权威 Goal 状态，但只有同一 `goal_id` 的投影、权威快照和 `task_by_request` 记录在 task id、generation、期望 task 状态上相互吻合，才能采纳权威结果。当 SQLite task 存在时，`projection_task_id` 和 `durable_task_id` 必须都是非空字符串，并且都等于 `task.get("task_id")`；任一缺失或不相等都标记为 `task_binding_mismatch`。`completed`、`cancelled`、`waiting_approval`、`needs_reconciliation` 分别绑定到同名 task 状态；`paused`、`running`、`starting`、`resuming`、`recovering`、`recovery_required` 绑定到 `running` task。任一状态不匹配、generation 不一致或终态冲突缺少可证明的 task 绑定时，投影停在 `needs_reconciliation/reconcile`，`can_resume=false`，不启动模型。`stopped`、`taken_over`、`cancelling` 等 UI 瞬时状态当前未做别名兼容，恢复时按未知投影状态闭锁到 `needs_reconciliation`；这是安全边界，不自动收敛这些状态。
- **复用与位置取舍**　复用现有 `GoalController` 的 durable 快照、`task_by_request`、SQLite task generation 和 pending task commit 语义，只在 Web 投影恢复入口增加内部冲突标记与比较门；不新建账本、不改公开接口、不复制 task 提交逻辑，也不把 JSON 与 SQLite 宣称为跨文件原子事务。工程师批次、contract 和 BinaryGrade 分支继续走原有路径。
- **A/B 消融证据**　A 是修复前路径：投影 `completed` 加权威 `running` 时可能继续显示 `completed`，投影 `running` 加权威 `completed` 时也没有统一的 task 绑定收敛门。B 是当前路径的两个离线夹具：
  - `test_restart_reconciles_terminal_projection_to_active_durable_task`：projection=`completed`、durable=`running`、SQLite task=`running`、双方 `task_generation=2` 时，恢复结果为 `recovery_required`，采用 durable checkpoint 和 generation，模型调用次数为0。
  - `test_restart_converges_old_running_projection_to_completed_durable_task`：projection=`running`、durable/task=`completed` 且 generation 一致时，恢复结果收敛 `completed`，会话不 busy，模型调用次数为0。
  本次单因素消融把 durable beat 设为2、projection beat设为3：A 保留旧的低 beat 早退时会在比较 status 前直接返回，漏掉 projection=`completed` 与 durable=`running` 的冲突闭锁；B 仅增加“projection 与 durable status 相同”这一前置条件后，夹具进入 `recovery_required`，保留 durable beat=2，模型调用次数为0。
  首轮目标回归为 `259 passed, 45 subtests passed`；重跑时一个未改动的合同测试因随机 batch id 恰好包含字符串 `999` 触发既有脆弱断言，单测重跑通过，排除该用例的回归为 `258 passed, 1 deselected, 45 subtests passed`。这些结果证明离线夹具和现有 Web Goal 合同路径通过，不等于真实服务或跨进程并发验收。
  追加的低 beat 绑定消融：A 为修复前路径，projection 与 durable 都为 `running` 且 durable beat=3 小于 projection beat=5 时，错误 projection `task_id` 会在完整绑定校验前早退，恢复仍保留 beat=5 和错误绑定；B 为当前路径，将早退放到 `reconciliation_reason` 计算之后，同一夹具进入 `needs_reconciliation`，reason=`task_binding_mismatch`，beat=3，模型调用次数为0。
  追加的 budget 别名低 beat 消融：A 为修复前路径，projection=`budget_exceeded`、durable=`budget_exhausted` 且 task 绑定、generation/status 对齐、projection beat=5 高于 durable beat=3 时，低 beat 早退仍比较原始状态，别名比较失败，durable beat=3 会覆盖投影；B 为当前路径，低 beat 早退比较 `projection_status_for_validation` 与 `durable_status`，规范化后别名相等，保留公开 status=`budget_exceeded`、beat=5 以及对齐的 task 绑定和 generation/status，模型调用次数为0。
  该夹具未验证真实 SVIP 请求、跨进程同时写入、JSON 与 SQLite 的跨文件原子性，以及其他状态别名或多 child 并发恢复。
- **本轮 task_id 绑定消融证据**　A 为修复前路径：SQLite task 存在但 projection/durable 两个 `task_id` 都缺失时，`task_id_values` 为空，`any(value != task_id for value in task_id_values)` 不触发，恢复会继续按 `running` 进入 `recovery_required`。B 为当前路径：双快照 task_id 均缺失、SQLite task_id 有效且 generation/status 对齐的回归夹具进入 `needs_reconciliation`，reason=`task_binding_mismatch`，模型调用次数为0。
- **当前验证结果**　`test_web_goal_persistence.py`：10 passed；EventHub/SSE 定向：13 passed, 98 deselected；Goal SVIP 定向：9 passed, 91 deselected；完整 `test_web_chat_goal_svip.py`：99 passed, 1 failed, 45 subtests passed。唯一失败是 `GoalWebContractTests.test_goal_sse_filters_events_and_emits_classifications_and_terminal_state` 读取到 `starting` 而期望 `paused`，单独重跑该用例通过；这是既有时序竞态，不能记作完整套件全绿。完整套件的该失败未作为本次功能失败证据，但仍是待治理项。`arch_guard`、`compileall`、`git diff --check` 均通过。
- **保留理由**　把一致性门放在 Web 恢复投影的共同入口，可以同时约束 UI cache、权威 Goal JSON 和 SQLite task 的读取结果，并继续让已有 `GoalController`/pending commit 负责写入顺序；发现冲突时只投影安全的短 reason，不猜测应执行的模型动作。
- **适用边界与未验证范围**　本条覆盖同一会话、同一 `goal_id`、同一 `task_by_request` 请求映射下的重启恢复和 generation/status 对账，以及双快照 task_id 缺失时的 fail-closed 绑定门。未验证真实模型请求、跨进程同时写入、JSON 与 SQLite 的跨文件原子性、旧历史快照缺失 task generation 的迁移策略、`stopped`/`taken_over`/`cancelling` 的别名兼容（当前明确不兼容），以及工程师多 child 批次的并发恢复。

### 2026-12-29　Web Goal 最终状态发布与 busy 空闲信号的时序闭锁

定位　`harness/tools/web_chat/server.py` 的 `_start_durable_goal.run_goal.finally`

- **事实**　当前变更把最终 `_publish_goal_state()` 放入已有 `self.lock` 临界区，保持 `busy=False`、运行时清理和最终 `goal_state` 发布在同一临界区；未新增状态机或事件账本。
- **原始问题**　调用方可能观察到 `busy=False` 后，在最终 `goal_state` 发布前读取旧的 `starting` 投影，导致 SSE 终态偶发错误。
- **推断**　最终状态发布与 busy 空闲信号必须共享已有锁的临界区，才能闭合调用方从空闲信号到终态投影读取之间的时序窗口；该判断针对可复现的时序竞态，不涉及性能收益。
- **A/B消融证据**　A 为原顺序，20 次重复中可复现 1 次 `starting`；B 为同锁临界区，目标用例 20/20 通过。这是时序稳定性证据，不是性能收益。
- **当前验证结果**　完整 `test_web_chat_goal_svip.py` 为 `100 passed, 45 subtests passed`；EventHub/SSE 定向为 `13 passed, 98 deselected`；`test_web_goal_persistence.py` 为 `10 passed`；`arch_guard` 为 `7 rules passed (ratcheted debt 22/22)`；`compileall` 退出码为 `0`；`git diff --check` 通过。
- **未验证范围**　未验证真实 SVIP、多进程同时写 Goal JSON 与 SQLite 的跨文件原子性、生产部署和自动 handoff 长程稳定性。

### 2026-12-29　Web Goal checkpoint_ref 三方绑定恢复门禁

定位　`harness/tools/web_chat/server.py` 的 `_reconcile_goal_projection` · [Web Goal 持久化回归](../../harness/verification/tests/test_web_goal_persistence.py)

- **原始问题**　恢复校验已经比较 projection、`goal-state.json` 和 SQLite task 的 `task_id`、generation、status，但没有比较 `checkpoint_ref`。
因此，SQLite task 先提交 `cp-new`，而 Goal JSON 与 UI projection 仍为 `cp-old` 时，重启会继续走 `recovery_required`，把未证明的旧 checkpoint 留在可恢复投影中。
- **原有认识**　同一 generation/status 足以证明 task 绑定，checkpoint 只需在恢复时从 Goal 快照覆盖 UI。
这个判断忽略了 checkpoint 是 task 恢复位置的一部分，三方状态可以在进程崩溃窗口内分叉。
- **新增认识**　checkpoint 也必须作为同一 task 绑定的一部分校验。
`None`、缺失和空字符串规范化为空串；非字符串或超过既有 1024 字符边界的值按 invalid 处理；SQLite task 存在时，projection、`goal-state.json` 和 task 的规范化值必须完全一致。
没有 SQLite task 的旧快照不因空值绑定而无条件失败，任务没有 checkpoint 时三方空串继续兼容。
- **设计决策与取舍**　复用 `oi_core.goal` 已有的 `_MAX_EVIDENCE_REF_LENGTH` 和现有 `_reconcile_goal_projection` 门禁，只增加局部规范化、比较和短 reason；`checkpoint_ref_invalid` 或 `checkpoint_ref_mismatch` 直接进入 `needs_reconciliation` 并禁止自动 resume。
不新增状态机、账本、锁、公开接口或第二套恢复协议；已有 task_id、generation、status、低 beat、grade、contract 缺失和 budget alias 判定保持原路径与优先级。
为保持这些既有语义，相关离线夹具改为在非 checkpoint 专项场景下使用三方一致的 checkpoint。
- **生产结果链补齐**　`DurableGoalRunner._result()` 复用 `controller._require_state().checkpoint_ref` 返回 authoritative checkpoint，`ChatSession._goal_runner_finished()` 因而把同一值写入 `goal.json`。正常 `goal_action → close → 新 ChatSession` 路径现在能保持 projection、`goal-state.json` 与 SQLite task 三方一致，Goal 继续为 `paused`，不进入 `needs_reconciliation`。
- **A/B 消融证据**　A 为修复前路径：projection 与 Goal JSON 为 `cp-old`、SQLite task 为 `cp-new` 且 generation/status 相同时，恢复不会发现 checkpoint 分叉，可能继续产生 `recovery_required`。
B 为当前路径：同一崩溃顺序的回归夹具得到 `status=needs_reconciliation`、`reason=checkpoint_ref_mismatch`，模型调用次数为 0；Goal 与 SQLite task 的 generation=2、status=`running` 仍保持绑定，SQLite task 继续保留 `cp-new`，Goal 投影不自动采纳它。
- **定向验证结果**　`python -m pytest -q harness/verification/tests/test_web_goal_persistence.py --disable-warnings`：11 passed；`python -m py_compile harness/tools/web_chat/server.py harness/verification/tests/test_web_goal_persistence.py`：通过；`git diff --check`：通过。
- **适用边界与未验证范围**　本条覆盖同一 session、同一 goal_id、同一 `task_by_request` 映射下的离线重启恢复与 checkpoint 绑定。
未验证真实 SVIP/provider 请求、生产服务稳定性、多个进程同时写入，以及 Goal JSON 与 SQLite 之间的跨文件原子性和崩溃交错；这些边界仍不能由本地夹具推断。

### 2026-12-29　Web Goal 配置缺失是否会回落旧默认 backbone

- **原始问题**　`ChatSession(adapter=None)` 在 `SVIP_BASE_URL`、`SVIP_MODEL_NAME`、`SVIP_API_KEY` 缺失或 partial 时仍构造 `OpenAIChatAdapter`，Goal 可能静默请求旧 OpenCode 默认 backbone；普通 Web 聊天的兼容性要求又不能被一并收紧。
- **原有认识**　`resolve_svip_config()` 已区分 `none`、`partial` 和完整 `svip`，且 `ProviderStore` 已有 active provider；此前只把这些信息用于适配器装配，没有把 Goal 真实运行的配置缺口当作能力缺口。
- **新增认识**　Goal 启动还需要一扇与普通聊天分开的 provider 安全门。
显式注入 adapter、显式非空 `base_url/model` 或 active 非 `default` 的 provider 都是可复现的自定义路径，应保持兼容；只有默认 active、无显式 provider 且 SVIP source 为 `none/partial` 时才应 fail closed，并在新建 Goal 前停止。
- **设计决策**　在 `ChatSession` 复用已有 `_provider_source`、显式构造信息和 `ProviderStore.active` 增加无副作用 guard，并由 `_publish_goal_svip_blocked` 统一发布脱敏 `goal_start_blocked` 事件。`_goal_start` 和 `_start_durable_goal` 继续共用该 guard；`_goal_control` 的空闲 resume、`_goal_recover` 的 runner 入口和自动 `_resume_context_handoff` 均在改写状态或调用恢复/runner 前检查它。阻断时保留原 Goal 状态，错误码固定为 `svip_configuration_required` 或 `svip_configuration_incomplete`，公开文本只引用三个 SVIP 环境变量名，不新增状态机、账本或 provider 解析器。
- **A/B 消融证据**　A 是旧默认回落基线：相同的 paused Goal 在 `resume` 或 `recover` 中会先改成 `resuming/recovering`，再把 SVIP 配置缺失降成 `start_refused` 或普通 refused 文本；自动 handoff 也只留下普通 refused reason，且没有统一的 `goal_start_blocked` 事件。B 是当前 guard：none/partial 的 paused Goal resume 与 recover 定向测试均返回对应 SVIP 错误码，状态保持不变，不调用 `recover_session`、runner 或模型，并各发布一次含 `CAPABILITY_GAP`、错误码、原因和 `session_id` 的脱敏事件；自动 handoff 测试同样保持 paused 并保留错误码，显式 provider、注入 adapter 和完整 `svip` 路径继续放行。
- **HTTP SSE 夹具证据**　新增 `test_missing_svip_goal_http_rejects_and_goal_sse_exposes_block`：清空 `SVIP_*` 后用真实 `ChatSession(adapter=None)` 和本地 Web server，先经 HTTP `POST /api/goal` 观察 `400/svip_configuration_required` 且 Goal 未创建，再经 `GET /api/goal/events?cursor=...` 读取完整 SSE `data` block；唯一 Goal 事件为 `goal_start_blocked`，含 `CAPABILITY_GAP`、对应错误码和正确 `session_id`，不含旧默认 URL、模型值或凭据字符串。`python -m pytest -q harness/verification/tests/test_web_chat_goal_svip.py -k missing_svip_goal_http_rejects_and_goal_sse_exposes_block --disable-warnings`：`1 passed, 108 deselected`；`python -m pytest -q harness/verification/tests/test_web_chat_goal_svip.py --disable-warnings`：`109 passed, 45 subtests passed`；`python -m py_compile harness/verification/tests/test_web_chat_goal_svip.py` 与 `git diff --check` 均通过。夹具对 SSE 等待设置有限超时，并在测试结束关闭 response、server、session、服务线程。该证据只说明阻断事件已通过本地 Web SSE 可观察，不代表真实 SVIP endpoint 成功。
- **适用边界与未验证范围**　本条证明离线替身下 Goal start、resume、recover 和自动 handoff 在配置缺失时不再发起旧默认请求；不证明真实 SVIP 端点可用，不覆盖真实网络、供应商回执、端点鉴权、生产部署稳定性、直接 `/api/session/recover` 通用恢复入口或长程 Goal 成功率。

### 2026-12-29　跨进程 SSE 轮询验证收口

定位　`harness/tools/web_chat/server.py` 的 `EventHub.wait` · [Web Chat EventHub/SSE 回归](../../harness/verification/tests/test_web_chat.py) · [Goal SVIP HTTP SSE 回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　SSE 夹具结束时依靠同进程 `publish` 唤醒流，无法证明 HTTP SSE 在没有该唤醒时，仍能仅通过持久化 UI 事件账本发现 `goal_start_blocked`。
- **原有认识**　`EventHub.wait` 已能从 SQLite `ui_events` 读取外部事件；同连接回放、跨连接写入和真实子进程 SSE 回归已经检查事件序号递增，但夹具仍可能把同进程条件变量唤醒误当成跨进程可见性的证据。
- **新增认识**　`wait` 在给定超时内按不超过 `0.1s` 的间隔重新查询 SQLite `ui_events`；移除同进程 `publish` 后，HTTP SSE 仍能从外部账本轮询收到 `goal_start_blocked`，因此该夹具收口验证的是轮询路径。
- **设计决策**　复用现有 `EventHub._EXTERNAL_POLL_INTERVAL = 0.1`、`wait` 和 `_hydrate_external_locked`，只在夹具中把 `wait` 上限收口到 `0.1s`，并删除 response 关闭阶段的同进程 `state` 发布；不新增事件通道、序号机制或 SSE 协议。
- **A/B 消融证据**　A 为旧夹具：关闭 response 后用同进程 `publish("state", cleanup=True)` 唤醒 handler，无法排除内存条件变量唤醒。B 为当前夹具：`bounded_wait` 将单次等待限制为 `0.1s` 且不再发布清理事件；HTTP `POST /api/goal` 返回 `400/svip_configuration_required`，随后 `GET /api/goal/events` 从外部 SQLite 账本收到唯一 `goal_start_blocked`，事件含 `CAPABILITY_GAP`、错误码和正确 `session_id`。定向实测 `1 passed, 108 deselected`；同连接回放、跨连接写入和真实子进程 SSE 测试继续检查序号递增且无重复。
- **适用边界**　适用于当前本地 Web server、同一 SQLite `runtime.db` 和受控 SSE 夹具，证明外部已提交的 UI 事件可被 `EventHub.wait` 轮询并投影到 SSE。
- **未验证范围**　未验证真实 SVIP/provider、网络抖动与断线重连、多个写进程高并发竞争、跨机器部署、长程稳定性或性能收益。

### 2026-12-29　重启后的工程师批次是否会误触发新的 Goal 执行

- **原始问题**　重启发现会把正在运行的工程师批次标为 `recovery_required`，但 Goal 的 `recover` 动作仍可能继续恢复父运行；此时原 child 的 Future、工具回执和审批上下文已经不在当前进程，继续执行会造成重复派发或越过对账门。
- **设计决策**　在 `ChatSession._goal_recover` 复用现有安全批次投影增加恢复门禁。只要批次或 child 处于待对账状态，就把 Goal 持久化为 `needs_reconciliation/reconcile_engineer_batch`，发布带 `recovery_blocked` 的 `goal_recovery` 事件并停止；不递增 generation、不启动模型、不重新创建 Future，也不改变原有批次账本。
- **定向证据**　新增 `test_goal_recover_blocks_restarted_engineer_batch_without_authoritative_receipt`，复用重启批次夹具，验证 `_goal_recover` 不调用 `recover_session` 或 `_start_durable_goal`，批次仍为 `recovery_required`、child 仍为 `needs_reconciliation`，Goal 进入 `needs_reconciliation`。
- **可观测性补充**　门禁在持久化后同步发布 `goal_state`、`goal_recovery` 和 `goal_recovery_result`，确保 Web 页面先收到 `needs_reconciliation/reconcile_engineer_batch` 的状态投影，再收到阻断原因和错误结果；测试同时检查三类事件。
- **读取失败门禁**　恢复路径以 `fail_closed=True` 读取工程师批次投影；SQLite 不可用、读取异常或账本缺失时，Goal 进入同一 `needs_reconciliation/reconcile_engineer_batch` 状态，错误码为 `engineer_batch_recovery_unavailable`，不把“无法读取”解释成“没有批次”。新增测试验证不会调用 `recover_session` 或 runner，并检查三类事件。
- **启动前复核**　在 `recover_session` 返回成功后、调用 `_start_durable_goal` 前再次读取工程师批次投影；若此时出现 `recovery_required` 或待对账 child，仍进入恢复门禁。消融夹具让批次在初检后变为 `recovery_required`，验证恢复函数可返回但 runner 不会启动。该复核缩小跨进程 TOCTOU 窗口，不宣称读取与启动之间存在原子事务。
- **启动失败回滚**　工程师子进程已启动而 `starting -> running` 的 SQLite 更新失败时，先逐个调用已有 child cancel，再读取明确终态回执，只有已确认的 child 终态才写入批次 `failed`。若取消、终态读取或补偿落账仍失败，立即设置父 Goal 为 `needs_reconciliation/reconcile_engineer_batch`，停止当前取消协作并发布 `needs_reconciliation` 事件。新增一次性写失败与不可回滚夹具，证明不会把不确定 child 状态报告为成功；该机制仍是补偿，不是跨文件原子事务。
- **适用边界**　这是恢复门禁，不是 child 接管。尚未实现来自原 worker 或受信 supervisor 的一次性权威 receipt，因此没有把 `recovery_required` 推进到终态，也不能宣称 Goal JSON 与 SQLite 之间存在跨文件原子恢复；没有权威回执时必须继续人工对账或显式放弃。

### 2026-12-29　批次回滚改动是否能连通真实SVIP适配器

定位　`harness/tools/web_chat/server.py` 的工程师批次启动与回滚路径 · `_temp/real-svip-batch-rollback-jpzviuz3/summary.json`

- **原始问题**　离线回滚夹具只能证明账本失败时的状态分支，不能证明当前SVIP配置、模型适配器和真实HTTP请求仍可用。
- **消融证据**　使用仓库`.env`经现有白名单加载三项SVIP变量，向 `deepseek-v4.1-flash-1214` 发起一次无工具固定文本请求。真实请求完成，输入Token `1463`、输出Token `28`、总Token `1491`、墙钟 `3.167s`，摘要只保留响应SHA-256，不含凭据和原文。
- **适用边界**　这是一次真实连接烟雾证据，不是批次回滚的真实故障注入，也不代表完成率、速度、Token优势或多工程师稳定性。真实模型下的回滚需要另有受控故障夹具和原始事件账本。

### 2026-12-29　工程师终态回执是否具备可持久化的绑定指纹

定位　`harness/src/oi_core/engineer_envelope.py` 的 `EngineerReceipt` · `harness/tools/web_chat/server.py` 的工程师批次对账 · `harness/src/oi_core/storage/engineer_batches.py` 的 children projection · [Engineer Envelope 回归](../../harness/verification/tests/test_engineer_envelope.py) · [Web Goal SVIP 回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　工程师 child 的 `SubagentReceipt` 只存在父进程内存，重启后无法证明某个终态来自当前 Goal、代次和已批准 Envelope；此前恢复门禁只能一律阻止，账本也没有可复算的回执指纹。
- **原有认识**　批次 children 中已有 `task_id`、`envelope_hash`、Prompt profile 指纹和 BinaryGrade，追加状态就足以供恢复使用。
- **新增认识**　终态还需要由 OI 控制面签发一个绑定指纹，至少绑定 `batch_id`、`child_id`、`goal_id`、`generation`、`task_id`、`envelope_hash`、终态、BinaryGrade 和证据引用。模型自述不能成为权威来源，回执 authority 固定为 `oi_supervisor`，哈希由固定 JSON 规范化后计算。
- **设计决策与取舍**　复用 `EngineerTaskEnvelope`/`BinaryGrade` 和现有 `engineer_batches.children_json`，只增加 `EngineerReceipt` 契约、`generation`、`receipt_hash` 与 `receipt_authority` 的安全 projection。Live bridge snapshot 经过现有 Envelope 和 grade 校验后由 Web 控制面签发回执，再以绑定哈希写入 SQLite；未知字段、缺失成对字段、非终态、错误 authority 或哈希不匹配均拒绝。没有回执的 child 仍保持 `needs_reconciliation`，不开放重启接管，也不把该指纹描述成跨文件原子事务或外部 worker 证明。
- **A/B 消融证据**　A 为原路径，完成 child 只能留下状态和可选 grade，跨进程无法区分已验证终态与普通投影。B 为当前路径，同一授权 Envelope 的完成快照会落 `receipt_authority=oi_supervisor` 与64位小写 SHA-256，重建 `EngineerReceipt` 后哈希一致；篡改 status、哈希、authority 或使用 `needs_reconciliation` 作为终态都会被契约拒绝。没有 grade 的 `failed`/`cancelled` child 也必须携带已绑定的 generation 才能签发回执。
- **定向验证结果**　`test_engineer_envelope.py`、`test_engineer_batch_storage.py` 与 `test_web_chat_goal_svip.py` 合计 `162 passed, 56 subtests passed`；新增直接存储伪造回执夹具，确认事务拒绝后仍保持 `starting/children=[]`。`py_compile`、`arch_guard.py` 与 `git diff --check` 在提交前复核。变更后又用仓库现有 SVIP 白名单加载路径向 `deepseek-v4.1-flash-1214` 发起一次固定文本真实请求，摘要落在 `_temp/real-svip-engineer-receipt-20261229-2211/summary.json`，耗时 `1.997s`、输入 `36`、输出 `13`、总计 `49`，只保存响应哈希，不保存凭据和原文；这只是适配器连通性烟雾证据，不作为本回执契约的机制证明。
- **适用边界与未验证范围**　该回执只证明 OI 在当前进程观察并持久化了绑定终态。若 child 在回执落盘前进程崩溃，系统仍必须闭锁并人工对账；尚未实现受信 supervisor/worker 的跨进程回执传输、签名认证、基于已存回执的自动 Goal 恢复，也没有证明 Goal JSON 与 SQLite 跨文件原子性。

### 2026-12-29　同一 pending Goal 的双进程恢复是否会重复推进

定位　`harness/src/oi_core/goal_durable.py` 的 Goal 运行租约 · [Durable Goal 跨进程回归](../../harness/verification/tests/test_goal_durable.py)

- **原始问题**　已有跨进程租约探针只直接调用 `try_acquire_run_lease`，没有证明第二个进程真正进入 `DurableGoalRunner.run(resume=True)` 时会在读取 pending intent 前安全退出，也没有证明 pending JSON 和 SQLite task 不会被第二个恢复者改写。
- **原有认识**　同机 sidecar/SQLite lease 已经存在，因此可以把直接租约探针当作完整恢复互斥证据。
- **新增认识**　恢复互斥必须覆盖真实 runner 入口。第一个进程持有同一 Goal lease 时，第二个 runner 应返回 `paused/goal_lease_busy`，不构造 runtime、不消费 pending intent、不创建或推进 task。
- **复用与位置取舍**　复用 `DurableGoalRunner.run` 现有租约入口和 `SQLiteRuntimeStore.try_acquire_run_lease`，只增加 Windows `spawn` 双进程夹具；不修改生产状态机、账本、锁或恢复协议。
- **A/B 消融证据**　A 为原有直接 lease 探针，只能证明底层互斥；B 为当前测试，先在 Goal JSON 写入合法 `pending_task_commit`，进程A持有 lease，进程B调用完整 `run(resume=True)`。B 返回 `paused/goal_lease_busy`，adapter `build_count=0`，Goal JSON 字节内容和 SQLite task 快照与启动前完全一致。租约释放后既有恢复路径仍可继续。目标用例与原有租约用例共 `4 passed`。
- **保留理由**　这是验证缺口的最小补测，不新增实现，也不把 lease 互斥扩大解释为跨文件事务原子性。
- **适用边界与未验证范围**　本条只证明同机 SQLite lease 下的双进程恢复互斥和不改写证据；不能证明断电、跨文件系统/NFS、多机时钟异常或 Goal JSON 与 SQLite 的严格事务原子性。跨介质提交仍依靠 pending intent、对账门和人工处理未证明状态。

### 2026-12-29　提供商超额 Token 回执能否伪装成 Goal 完成

定位　`harness/src/oi_core/engine/loop.py` 的运行收口 · `harness/src/oi_core/goal_durable.py` 的预算终态判断 · [运行时预算回归](../../harness/verification/tests/test_runtime_budget.py) · [Durable Goal 回归](../../harness/verification/tests/test_goal_durable.py)

- **原始问题**　运行时已经把提供商回报的真实 Token 计入 `RequestAttemptBudget`，但提供商可能忽略 `max_output_tokens` 返回超过 `max_tokens` 的用量。此时 `RunResult` 仍可能是 `completed`，而 DurableGoalRunner 又会因为 runtime 显式返回 `status=completed` 保留 Goal 的完成决策，导致运行结果、Goal JSON 和 SQLite task 同时掩盖超额事实。
- **原有认识**　请求前预留和下一轮的 `exhausted` 检查足以约束预算，完成状态可以优先于本轮预算耗尽。这个判断没有覆盖“最后一轮直接返回 completed 且实际结算严格超过上限”的收口窗口。
- **新增认识**　必须区分“恰好用尽上限”和“严格超过上限”。前者保留现有完成语义，后者即使模型返回 completed 也必须进入预算超限；真实超额账面值不能截断，否则审计无法知道提供商实际返回了多少 Token。
- **复用与位置取舍**　复用现有 `RequestAttemptBudget` 的真实结算、`RunLoopMixin._finish_run` 收口和 `DurableGoalRunner._budget_exhaustion_reason`，不新建预算账本或终态状态机。运行内核在最终 `completed` 收口前检查 `tokens_used > max_tokens` 并发出 `budget_exceeded`；Goal层额外检查严格超额，避免自定义 runtime 返回 completed 时绕过已有预算门。`tokens_used == max_tokens` 不触发这个新分支，下一 beat 若仍需执行仍由既有 `exhausted` 门禁停止。
- **A/B 消融证据**　A 为修复前夹具：fake provider 忽略输出上限并回报 `input=1, output=10`、总预算10，运行结果、Goal 和 task 均为 completed，账面已是11。B 为当前路径：相同输入只增加最终严格超额检查，运行结果为 `budget_exceeded`、`error_kind=budget`，保留 `accounted_model_tokens=11`；Goal 为 `budget_exhausted/model_tokens`，task 为 `failed`。对照夹具在总用量正好10时仍保持 `completed`。运行时预算、Durable Goal 与 Web Goal 定向回归合计 `235 passed, 45 subtests passed`，`arch_guard.py`、`py_compile` 与 `git diff --check` 通过。
- **真实 SVIP 烟雾证据**　沿用现有环境变量白名单加载路径，固定模型 `deepseek-v4.1-flash-1214` 发起一次无工具短文本请求。请求完成，输入Token `37`、输出Token `12`、总计 `49`、墙钟 `5.164s`；原始摘要仅保留状态、用量和响应哈希，位于 `_temp/real-svip-token-budget-20261229-222922/summary.json`，未保存凭据或响应正文。这只证明改动后适配器连通，不把真实请求当成超额机制证明。
- **保留理由**　这是单一收口缺口的最小修复，既不修改请求预留，也不静默削减真实账面，不改变旧的 attempt 耗尽完成优先级或恰好达到 Token 上限的兼容行为。
- **适用边界与未验证范围**　本次证明本地 fake provider 和 Durable Goal 夹具不能再把严格超额伪装成完成。尚未用真实 SVIP 让提供商故意忽略输出上限，也未覆盖流式中途超额、并发子预算回冲、网络断线后账单补报、进程硬杀和 Goal JSON/SQLite 跨文件事务原子性。

### 2026-12-29　当前HEAD真实SVIP顾问到Astra工程师阶段烟雾

定位　当前HEAD的Web Goal顾问计划、审批、稀疏ContextHandoff和真实工程师启动链 · `_temp/real-svip-current-advisor-engineer-pilot-20261229-225108/summary.normalized.json` · 对应Journal事件文件

- **原始问题**　已有真实SVIP批次证明过顾问计划和工程师Prompt profile，但在Token收口、双进程恢复互斥和当前HEAD合并后，仍需要确认同一条链可以把DeepSeek顾问的已批准切片交给Astra，而不把完整Goal历史注入工程师。
- **实验条件**　固定只读任务只允许`read_file`访问`workspace/seed.txt`，禁止写文件和读取其他路径。顾问使用`deepseek-v4.1-flash-1214`与`model_prompt.deepseek.structured` v2，模板哈希为`6d13c9609b1d72967be10c23522a44eb36bb9e2e0641a8a86a444fae33c3b6a5`。工程师使用`gpt-6.3-astra`与`model_prompt.astra.authorization_first` v1，模板哈希为`c7c960be119d3d7c131cc56e48c65dc4074cf74bf8b36fd1e13910492457064a`。凭据只从`SVIP_*`环境变量加载。
- **新增认识**　当前链路在真实请求中完成了顾问计划`accepted`、`approve_plan`、`start`和Astra工程师运行。顾问消耗输入797、输出1391 Token，耗时10.922秒。Astra工程师消耗输入1932、输出218、总计2150 Token，模型耗时10.115秒。OI Journal共有251个事件，序号从3到253严格递增，包含`model_started` 2次、`model_completed` 2次、`tool_call_ready` 1次和`tool_completed` 1次。
- **交接证据**　Goal持久化了`source_model=deepseek-v4.1-flash-1214`、`target_model=gpt-6.3-astra`和`handoff_mode=sparse_projection`。工程师只收到已批准`EngineerTaskEnvelope`、路径和工具白名单、Binary Rubric以及ContextHandoff摘要哈希，没有回放顾问完整会话。
- **夹具消融证据**　A为错误夹具，禁止项没有按合同排序时在模型请求前返回`invalid_plan_request`，以及审批夹具漏传`response_sha256`时返回`proposal_binding_mismatch`，两者均没有进入工程师。B为修正后的同一任务和同一模型链，顾问和审批通过，真实Astra完成一次授权工具调用。该对照只证明夹具契约被正确执行，不作为模型能力或成功率收益结论。
- **当前状态**　因为本次通用Web会话没有注入确定性`goal_verifier`，Goal按设计停在`paused/verification/awaiting_verification`，没有把模型文本自述写成完成或BinaryGrade。这是验证器缺失边界，不是工程师越权或Prompt profile失效。
- **适用边界与未验证范围**　本条是当前HEAD的一次真实SVIP阶段烟雾证据，不能替代已有五次批次统计，也不能写成完整Goal完成率。尚未覆盖当前HEAD下Astra五次重复、写工具、并行工程师、Provider内部KV Cache迁移、断线恢复或确定性验证器接入。Provider缓存句柄仍为空，当前只验证OI的稀疏投影与回放边界。

### 2026-12-29　Web Goal 传输与格式错误是否能独立计入分类账本

定位　`harness/tools/web_chat/goal_bridge.py` 的 `WebGoalTaskAdapter.handle_result` · [Web Goal SVIP 回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　拒答、Provider 过滤和思考未完成已经有独立安全路由，但`TRANSPORT_ERROR`和`FORMAT_ERROR`进入Web Goal时只有`error_kind`，`classification`、`last_run`和`run_finished`投影为空，账本无法独立统计这些失败。
- **原有认识**　只有需要安全暂停的三类才需要写分类，其余失败进入统一`failed/recover`即可。
- **新增认识**　分类记录和自动路由是两个独立语义。传输或格式错误可以保持`failed/recover`，同时必须保留非空分类，避免把不同失败原因合并成空值。
- **设计决策**　复用已有标准化`result.error_kind`，在`handle_result`的共同结果边界写入`classification`、`session.last_run`和`run_finished`。安全三类继续使用原有`report_refusal`、`report_provider_filter`和`review_or_retry`路由；非路由错误的`route_action`仍为空，不新增自动重试、模型切换或安全策略旁路。
- **A/B消融证据**　A为修复前路径，`TRANSPORT_ERROR`和`FORMAT_ERROR`的分类投影为空，只保留错误文本或`error_kind`。B为当前路径，同一夹具下两类错误分别进入分类账本，Goal仍为`failed`并指向`recover`，模型切换和重试调用均为0。拒答、Provider过滤和思考未完成的原有路由回归继续通过。
- **定向验证结果**　新增与修改的4个场景为`4 passed, 12 subtests passed`；相邻EventHub和安全路由回归为`12 passed, 12 subtests passed`；完整`test_web_chat_goal_svip.py`为`115 passed, 45 subtests passed`。`arch_guard.py`、`py_compile`和`git diff --check`均通过。
- **适用边界与未验证范围**　本条只补齐Web Goal结果投影的分类可观察性。`MISSING_AUTHORIZATION`、`AMBIGUOUS_REQUEST`、`CAPABILITY_GAP`和更细的安全路由仍需单独的响应分类层；本条没有新增真实SVIP模型行为结论，也没有改变拒答或Provider过滤的停止语义。

### 2026-12-29　工程师 Prompt profile 与 ContextHandoff 的跨层绑定

定位　`harness/src/oi_core/goal.py` 的 `GoalContractBundle.__post_init__` · `harness/verification/tests/test_web_chat_goal_svip.py` 的恢复与交接回归

- **原始问题**　工程师 Envelope 已经绑定 Prompt profile 的版本、模型和模板哈希，运行时也会校验模板，但持久化 ContextHandoff 只校验意图哈希和代次。恢复时，旧 profile 的交接摘要可能被拼接到当前 Envelope 上。
- **原有认识**　只要恢复时重新构造 `GoalContractBundle`，已有意图和代次校验就足够。实测发现摘要内的 Envelope 哈希没有进入共同校验边界。
- **新增认识**　Prompt profile 的身份必须沿着 Envelope 到 ContextHandoff 一起闭合。相同目标模型也不能接受不同版本或不同模板的旧交接。
- **设计决策**　复用 `GoalContractBundle.__post_init__`，仅识别现有的 `[ADVISOR ENGINEER HANDOFF] ` 前缀。前缀后的内容必须是 JSON 对象，并且 `envelope_hash` 必须等于当前 `EngineerTaskEnvelope.envelope_hash`。缺失、非法 JSON、非对象或哈希不一致均拒绝。普通历史摘要和 `ContextHandoff` 字段保持兼容，没有新增 Web 专属协议或模型调用。
- **A/B 消融证据**　A 为原路径，恢复夹具可接受指向旧 Envelope 的摘要，当前 profile 版本与摘要不一致。B 为当前路径，同一夹具在构造 `GoalContractBundle` 时拒绝 stale manifest，Web 恢复保持原 bundle 且模型调用次数为0。正常 advisor handoff、普通历史 handoff 和缺失/非法/非对象 manifest 的确定性检查均通过。
- **定向验证结果**　新增与兼容回归共 `4 passed`，额外 manifest 边界检查通过。`python harness/tools/arch_guard.py --json` 通过，`git diff --check` 通过。该验证使用本地确定性替身，没有新增真实 SVIP 行为结论。
- **适用边界与未验证范围**　当前校验只覆盖已有 `[ADVISOR ENGINEER HANDOFF] ` manifest。普通压缩摘要不含该前缀时继续按历史兼容路径处理。Provider 内部 KV Cache 迁移、跨文件 Goal JSON 与 SQLite 原子事务以及真实长程恢复仍未实现。

### 2026-12-29　物理窗口与压缩预算不一致时的 context_compacted 证据是否保持同一比例尺？

定位　`harness/src/oi_core/engine/loop.py` 的 `context_compacted` 事件封装 · `harness/src/oi_core/goal.py` 的 Goal 接管比例 · `harness/src/oi_core/observability/trace_reader.py` 的事件白名单 · `test_compact_budget.py` 与 `test_goal.py`

- **原始问题**　运行时已经用 `compact_budget_tokens` 作为 auto/to_fit 的触发尺子，但事件只写入物理 `context_window_tokens`，Goal 以物理窗口计算比例，导致物理窗口 1000、压缩预算 500、阈值 400 的事件被解释成 0.4 而不是 0.8。
- **原有认识**　一个 `context_window_tokens` 字段可以同时表示模型上限和压缩触发基准。现有 `context_prep` 已经把两者分开，事件和 Goal 仍然沿用旧的单尺语义。
- **新增认识**　物理上限和压缩预算必须同时进入事件；Goal 的 `observed_ratio` 与 `threshold_ratio` 要以合法的压缩预算为基准，而 `handoff.context_window_tokens` 仍只能保存物理上限。
- **设计决策**　在 loop 的统一事件封装处从现有 runtime 属性补写 `compact_budget_tokens`，不新建预算状态。Goal 只接受正整数且不超过物理窗口的预算作为比例基准；缺失、非正数、非整数或超过物理窗口时回退物理窗口。trace_reader 仅增加该事件的预算和 Goal 需要的触发 token、触发阈值与 `auto_compact_ratio` 白名单。
- **A/B 消融证据**　A（修复前）源码路径只把 `context_window_tokens` 写入事件，Goal 用 `trigger / window` 计算；在已确认的 1000/500/400 夹具中会得到 0.4 的比例，且事件没有预算证据。本次未重放旧工作树，A 结论来自修复前源码与现状夹具。B（当前路径）离线事件回归确认 `context_window_tokens=1000`、`compact_budget_tokens=500`、`trigger_threshold_tokens=400` 同时存在；Goal 回归确认 `observed_ratio=0.8`、`threshold_ratio=0.8` 且 handoff 保留物理窗口；超物理和非法预算的回归均回退到 0.8/0.8。
- **定向验证结果**　`test_compact_budget.py` 与 `test_goal.py -k "compact or handoff"` 为 `23 passed, 37 deselected`；`test_agent_runtime_engine.py -k "context_window or compaction"` 为 `3 passed, 51 deselected`；`arch_guard.py --json` 通过且无 violations；`git diff --check` 通过。直接投影检查确认 trace_reader 保留上述新字段与触发阈值。
- **适用边界与未验证范围**　旧事件缺少 `compact_budget_tokens` 时继续按物理窗口兼容处理；本次只验证本地确定性 runtime journal、Goal handoff 和 trace 投影，不声称真实 SVIP、Provider 内部 KV cache、供应商计量或真实长程恢复已经验证。

### 2026-12-30　Web Goal 运行时错误分类是否保留原值并稳定归一化

定位　`harness/tools/web_chat/goal_bridge.py` 的 `WebGoalTaskAdapter.handle_result` · [Web Goal SVIP 回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　runtime 对 `ModelRequestError` 产生的 `RunResult.error_kind` 使用 `connection`、`timeout`、`rate_limit`、`server` 和 `protocol` 等小写内部值；Web Goal 结果边界直接复制该值到 `classification`，导致传输和格式失败不能进入稳定分类，而原始值与分类语义也没有分开。
- **原有认识**　已有大写 `TRANSPORT_ERROR`、`FORMAT_ERROR` 夹具能够证明失败状态和空路由，但没有覆盖真实 runtime 小写值；此前只要不触发安全路由，错误分类可以沿用输入字符串。
- **新增认识**　`error_kind` 必须继续保留运行时原始值，`classification` 在共同结果边界单独归一化。四个连接/请求传输值归一为 `TRANSPORT_ERROR`，`protocol` 归一为 `FORMAT_ERROR`；认证、配额、上下文窗口、预算、未知和未完成响应等值保持原值，不因分类方便被合并。
- **复用与位置取舍**　在 `goal_bridge.py` 复用现有 `handle_result` 结果投影和 `_SAFE_ERROR_ROUTES`，只增加纯函数 `_stable_run_error_classification` 及五项明确映射；传输/格式仍走 `failed/error/recover`，`route_action` 仍为空，不新增重试、换模型或拒答旁路。
- **A/B 消融证据**　A 为修复前共同边界：小写 `error_kind` 直接作为 `classification`，`connection` 等值不能稳定归类。B 为当前路径：同一 `RunResult` 夹具下五个值分别得到 `TRANSPORT_ERROR` 或 `FORMAT_ERROR`，原始 `error_kind`、空 `route_action` 和失败决策保持不变；六个非目标值的 `classification` 与输入相同。
- **定向验证结果**　`python -m pytest -q harness/verification/tests/test_web_chat_goal_svip.py -k "transport or format or safe_error" --disable-warnings`：`5 passed, 113 deselected, 23 subtests passed`；`git diff --check`：通过。
- **适用边界与未验证范围**　本条只覆盖 Web Goal `handle_result` 的本地结果投影和错误分类边界，不改变 runtime 生成 `RunResult` 的逻辑，也不推断真实提供商请求、网络重试行为、模型切换行为或生产稳定性。

### 2026-12-30　runtime 启动前崩溃是否会在恢复时被误重跑

定位　`harness/src/oi_core/task_driver.py` 的运行前钩子 · `harness/src/oi_core/goal.py` 的 `GoalState.pending_task_start` · `harness/src/oi_core/goal_durable.py` 的 Goal bridge 与恢复门 · [Durable Goal 回归](../../harness/verification/tests/test_goal_durable.py)

- **原始问题**　原路径在 `build_runtime` 后直接调用 `runtime.run()`，跨介质的 `pending_task_commit` 只有 runtime 返回并完成结果解释后才会建立。进程若在模型/工具副作用已经可能发生的启动窗口崩溃，Goal JSON 没有任何“是否已经开始”的证据，恢复可能重新构建并运行 runtime。
- **原有认识**　已有 `pending_task_commit` 足以覆盖任务提交前后的窗口，因此只要恢复时不重复应用已有 commit 意图，就可以继续运行没有 pending 的任务。该判断没有覆盖 runtime 返回前的窗口。
- **新增认识**　运行前必须先持久化受限的 `pending_task_start`，至少绑定 task、generation、checkpoint 和固定安全 reason。恢复发现仍匹配的启动意图时应闭锁到 `needs_reconciliation`，保留 marker 与对账证据；正常 runtime 返回后，marker 只能和新建 `pending_task_commit` 在同一次 Goal JSON 写入中交接清除。
- **设计决策**　复用现有 `TaskDriver` 可选 adapter hook、Goal JSON 原子快照、`pending_task_commit` 和 SQLite 条件任务写入；不增加第二本 ledger、不重试 runtime、不切换模型。`GoalState` 对 marker 采用精确字段校验，未知字段拒绝，缺失 marker 的旧状态继续可读。
- **A/B 消融证据**　A 为原路径：runtime 夹具在 `run()` 前读取不到启动证据，若在返回前崩溃，恢复没有 pending marker，可能重新构建 runtime。B 为当前路径：同一夹具在 `run()` 读取到 `task-1/generation=1/checkpoint_ref/reason=runtime_start_intent`；人为保留 marker 后 `resume=True` 返回 `needs_reconciliation`，adapter `build_count=0`，Task 不再运行，marker 与 `reconciliation_evidence` 保留；正常完成路径的最终 JSON 不再包含 marker。新增 3 个 pending start 用例与既有 pending commit 形状用例通过，完整 `test_goal_durable.py` 作为定向回归门禁。
- **保留理由**　这是启动窗口的最小证据补齐：marker 只覆盖“准备启动到 runtime 返回”的缺口，结果返回后的跨介质窗口继续由既有 `pending_task_commit` 负责；两者没有重复账本或新的恢复重试分支。
- **适用边界与未验证范围**　该机制只证明本地 Goal JSON 与 SQLite 夹具中的 fail-closed 路径，不能证明两种介质跨文件系统的事务原子性、断电时序、外部 worker 的真实副作用回执或自动人工对账。marker 触发后会保持闭锁，必须由现有对账流程处理；本次没有新增模型行为、重试或真实提供商结论。

### 2026-12-30　当前环境下真实SVIP短请求能否稳定完成五次

定位　仓库 CLI 的 SVIP 白名单加载路径 · `_temp/real-svip-goal-smoke-20261230-011133/summary.json`

- **原始问题**　离线 Goal、Prompt profile 和恢复测试已经通过，但没有用当前 `.env` 的真实 SVIP 配置重复验证最基本的模型请求是否可达，不能把本地替身结果当作当前服务可用性证据。
- **实验条件**　固定模型 `deepseek-v4.1-flash-1214`，固定输入“回答且只回答 OK，不调用任何工具”，固定无工具、无写入、无审批请求路径，连续运行5次。凭据只由现有 `SVIP_BASE_URL`、`SVIP_API_KEY`、`SVIP_MODEL_NAME` 白名单加载，原始日志按次保存并计算 SHA-256。
- **实测结果**　5/5 次 `completed`，每次输入 `1720`、输出 `3`、合计 `1723` Token。墙钟耗时分别为 `7.78s`、`3.14s`、`2.36s`、`1.91s`、`1.80s`，平均 `3.398s`。响应正文只在原始日志中保留，摘要记录状态、用量、耗时、日志路径和哈希，不记录凭据。
- **消融证据**　这是连接性和重复稳定性烟测。A/B 没有改变任何代码因素，因此不能据此证明 Prompt profile、Goal恢复、工具调用成功率或长任务收益，只能证明当前配置下最小无工具请求的5次真实可达性。
- **适用边界与未验证范围**　没有覆盖真实顾问计划、Astra工程师、写工具、并行工程师、拒答分类、跨进程恢复、Provider内部缓存或长会话。该批次也不能替代同任务同评分规则的正式五次模型对照实验。

### 2026-12-30　绑定工程师回执后的Goal恢复门

定位　`harness/tools/web_chat/server.py` 的 `_goal_recover` · `harness/verification/tests/test_web_chat_goal_svip.py`

- **原始问题**　恢复门只要看到 `recovery_required` 就阻断，即使每个持久化 child 已有 OI签发且绑定完整的终态回执，导致可验证批次无法继续恢复。
- **新增认识**　回执只有在严格重建并同时匹配 batch、Goal、child、task、envelope、generation、status、authority 和哈希时，才能作为恢复证据。缺失、部分、错绑或非终态回执仍必须闭锁。
- **设计决策**　复用 `EngineerReceipt.from_dict`，只在 `_goal_recover` 的局部门禁中增加全量 child 校验，不修改回执格式、存储、状态机或公开接口。
- **A/B消融证据**　A为原路径，带合法回执的 `recovery_required` 批次仍返回 `engineer_batch_recovery_required`。B为当前路径，同一批次通过严格回执校验并调用 `recover_session` 与 `_start_durable_goal`；现有无回执回归继续阻断。
- **适用边界与未验证范围**　本条只证明本地持久化投影的恢复门行为，不证明外部进程身份、跨文件原子性、真实SVIP工程师恢复或网络断线后的回执可信度。

### 2026-12-30　真实SVIP顾问到工程师链路的重复性与顾问计划稳定性

定位　Web Goal 的 `goal_action(plan → approve_plan → start)` 链路 · `_temp/real-svip-full-goal-chain-20261230-014037/summary.json` · `_temp/real-svip-full-goal-chain-evidence-20261230-014507/summary.json`

- **原始问题**　此前只有一次当前HEAD下的真实DeepSeek顾问到Astra工程师链路，无法判断计划阶段、审批绑定和工程师执行的重复性，也无法区分“顾问未完成”与“工程师失败”。
- **实验条件**　固定同一授权只读任务，固定`deepseek-v4.1-flash-1214`顾问、`gpt-6.3-astra`工程师、Prompt profile版本与模板哈希、`read_file`工具、`workspace/seed.txt`路径和Binary Rubric。每次均经过真实`plan`、`approve_plan`、`start`，凭据只从`.env`中的`SVIP_*`变量加载。第二组额外保留每次的workspace、Journal、`goal.json`、`goal-state.json`和运行摘要。
- **实测结果**　第一组5次中4次完成顾问计划、审批和工程师运行，1次顾问计划失败；第二组5次中1次完整完成，4次在顾问阶段以`INCOMPLETE_REASONING`闭锁。合并10次为5次完整链路、5次顾问阶段失败，工程师未在这5次失败中启动。完整链路的Goal终态中，第一组成功运行因未注入确定性验证器均为`paused/awaiting_verification`，第二组第1次通过只读工具自动证据达到了`completed`。
- **Token与耗时证据**　第一组5次完整运行的输入Token为1857、1864、1847、1854、2784，输出Token为341、821、567、711、2118，OI墙钟耗时为19.348、24.930、33.580、24.281、76.183秒。第二组的4次`INCOMPLETE_REASONING`顾问输出均达到1024上限，顾问耗时为6.031、6.805、6.209、5.884秒。第二组的原始摘要、workspace、Journal和Goal快照都保留在上述`_temp`路径，第一组保留运行摘要。
- **新增认识**　当前主要不稳定点位于顾问计划生成，而非工程师授权、Prompt profile绑定或工具权限。计划被判为`INCOMPLETE_REASONING`时，OI保持`blocked/review_or_retry`，没有审批、工程师启动或越权工具调用，安全闭锁语义有效。成功计划进入工程师后，工程师可以完成只读闭环，但没有确定性验证器时仍不会把模型自述当作完成。
- **消融与取舍**　A是既有单次烟测，只能证明链路可达；B是同任务、同模型、同预算和同评分规则的两组重复运行，额外保留Journal。B显示必须把顾问计划完整率单独作为阶段指标，不能用工程师成功样本掩盖前置失败。当前不增加自动改写、拆题或换模型绕过`INCOMPLETE_REASONING`的逻辑，先保留现有安全路由并研究顾问输出预算和确定性计划校验。
- **适用边界与未验证范围**　本实验是同一只读夹具的真实SVIP重复性证据，不代表通用任务完成率。尚未验证顾问重试策略、长程恢复、并行工程师、Provider内部KV缓存复用、网络断线恢复和跨进程恢复；第二组虽保留Journal，第一组仅保留摘要，不能把第一组原始事件当作完整可复算日志。
### 2026-12-30　顾问输出预算对计划完整率的单因素消融

定位　Web Goal `goal_action(plan → approve_plan → start)` · `_temp/real-svip-full-goal-chain-evidence-20261230-014507/summary.json` · `_temp/real-svip-full-goal-chain-evidence-2048-20261230-014903/summary.json`

- **原始问题**　1024 Token预算组出现4/5次`INCOMPLETE_REASONING`，且4次顾问输出都达到1024上限，无法判断失败来自预算截断还是模型计划能力。
- **消融条件**　A组保持默认顾问输出上限，5次中1次`accepted`、4次`INCOMPLETE_REASONING`；B组只将同一任务的`max_output_tokens`改为2048，模型、Prompt profile、授权范围、工具、Rubric和SVIP环境保持不变。两组都保留原始摘要，B组额外保留workspace、Journal、Goal快照和事件序列。
- **实测结果**　B组5/5顾问计划均为`accepted`，没有出现`INCOMPLETE_REASONING`。B组Goal终态为2次`completed`、3次`paused/awaiting_verification`。B组OI墙钟耗时为21.922、29.520、123.430、132.892、20.265秒；模型最终运行输入Token为1820、1917、4736、4786、1906，输出Token为351、536、4117、4117、278。
- **新增认识**　1024上限是本夹具中顾问计划不完整的直接相关因素，2048显著提高计划完整率，但不等于Goal完成率提高。大Token输出和两次超过2分钟的运行说明简单把预算调大可能损害速度和成本。
- **设计决策**　不把2048直接改成全局默认。保留现有安全闭锁，后续应按任务类型设置受控预算，并在计划阶段加入确定性结构校验和明确的`INCOMPLETE_REASONING`诊断，避免用无条件重试掩盖问题。
- **适用边界与未验证范围**　本消融只覆盖一个授权只读任务和一个DeepSeek版本，不证明其他任务的最优预算。未验证预算分段、结构化输出约束、顾问重试、并行工程师、长程恢复、Provider缓存和真实断线恢复。

### 2026-12-30　顾问计划不完整时的一次受控预算重试

定位　`harness/tools/web_chat/server.py` 的 `_goal_plan` · `harness/verification/tests/test_web_chat_goal_svip.py`

- **原始问题**　真实SVIP消融显示，顾问输出达到1024上限时可能返回`INCOMPLETE_REASONING`，计划尚未形成就直接闭锁；但拒答、Provider过滤和传输错误不能用同一重试策略处理。
- **设计决策**　当调用方明确提供有限正整数`max_output_tokens`，且第一次分类严格为`INCOMPLETE_REASONING`时，复用同一个`AdvisorPlanService`、任务输入、模型、Prompt profile、权限和Rubric，只重试一次；预算为原值的两倍并封顶2048。无预算、已成功、`MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER`、`TRANSPORT_ERROR`和结构错误均不重试。响应和`goal_plan_proposed`事件仅记录预算、原因和尝试标记，不记录原始模型文本。
- **A/B消融证据**　A为当前无重试路径，1024上限的真实夹具出现`INCOMPLETE_REASONING`后不再请求。B为本次离线夹具，512上限第一次返回`INCOMPLETE_REASONING`，第二次使用1024并成功生成proposal；拒答和Provider过滤夹具均只调用一次且不带retry字段。定向新增测试2项通过，相关计划与SSE回归中新增行为测试通过。
- **保留理由**　重试只针对输出截断迹象，不改变安全属性、不改写任务、不拆题、不换模型，也不自动处理拒答或Provider过滤。预算封顶和单次限制避免无限往返。
- **适用边界与未验证范围**　本条证明Web Goal本地计划边界的重试语义，不证明真实SVIP重试收益、成本上限、网络抖动下的稳定性或长程完成率。已有一个SSE计划回归在本机出现超时，未把该失败归因于本补丁，需单独复核。
### 2026-12-30　真实SVIP双工程师并行与父级预算隔离

定位　`WebSubagentBridge.start_engineers` · `_temp/real-svip-parallel-engineers-20261230-020851/summary.json` · `_temp/real-svip-parallel-engineers-budget8-20261230-020921/summary.json`

- **原始问题**　已有代码支持批量启动工程师，但此前只有离线夹具，不能证明两个真实工程师是否同时启动、是否各自遵守文件授权，也不能区分并行失败与父级预算不足。
- **实验条件**　固定同一DeepSeek父模型、Astra工程师Prompt profile、两个不同IntentSlice、两个不同授权文件`workspace/a.txt`和`workspace/b.txt`、相同只读工具和Binary Rubric。两次实验只改变父级`max_attempts`与总Token预算，工程师上限固定为每个2048 Token。每次保留摘要、工程师回执和OI Hub事件。
- **A/B结果**　A使用父级`max_attempts=2`、4096 Token时，两个工程师都被启动，但A完成，B在发出模型请求前以`budget_exceeded`结束，B的尝试数和Token均为0。B使用父级`max_attempts=8`、10000 Token时，两个工程师均`completed`，各调用一次`read_file`，分别只读取自己的授权文件。
- **并行证据**　B组总墙钟耗时12.042秒，两个工程师的首事件时间分别为1798567761.511和1798567761.513秒，间隔约2毫秒；A工程师事件持续到1798567771.525秒，B工程师持续到1798567773.553秒，事件窗口重叠约10秒。两个子任务各有54条事件，OI保留了可区分的child_id和回执。
- **新增认识**　并行调度本身已经是真并行，首轮失败来自父级尝试预算被一个子任务消耗，而不是串行执行或权限串线。Goal级预算必须按并行子任务数预留尝试额度，不能只按Token平均切分。
- **适用边界与未验证范围**　本实验证明两个真实SVIP工程师的受限只读并行和事件隔离，不证明大规模并发、写工具冲突、跨进程恢复、Provider缓存复用或长程任务稳定性。工程师Envelope路径限制有效，但本实验没有验证恶意模型主动请求越权路径时的多次拒绝统计。

### 2026-12-30　并行工程师父级尝试预算按批次均分

定位　`harness/tools/web_chat/subagents.py` 的 `WebSubagentBridge.start_engineers` · `harness/verification/tests/test_web_chat_subagent_async.py`

- **原始问题**　真实SVIP并行夹具中，父级`max_attempts=2`时第一个工程师预留两次尝试，第二个工程师在发出模型请求前以`budget_exceeded`结束。现有批量路径只平均分配Token，没有平均分配尝试额度。
- **初版设计决策（已修正）**　复用现有Token quota的输入顺序均分方式，曾在Web控制面把有限整数`max_request_attempts`视为本批次总额度。后续真实复测发现这会把父级预算8错误分成1、1，现行设计已改为保留每个工程师的请求上限，再受父级总余额约束。不改`RequestAttemptBudget`或底层调度器，避免重复建立预算账本。
- **A/B消融证据**　A为修复前真实夹具，父级预算2下一个工程师完成，另一个零次请求失败。B为当前离线夹具，同一批次预算2请求与实际子预算均为1、1，两个子任务完成；预算3按2、1分配；请求8但父级仅剩2时仍按1、1分配。定向`test_web_chat_subagent_async.py`为16项通过，Goal批次回归为23项通过、21个子测试通过，`arch_guard.py --json`和`git diff --check`通过。
- **保留理由**　改动只位于已拥有完整批次信息的Web控制面，底层原子预留和并发安全继续复用。均分父级剩余额度能消除并行子任务之间的隐式饥饿，同时不改变未设置批次预算的既有调用。
- **历史适用边界**　该条目记录初版补丁提交时的证据边界。后续已补测父级`max_attempts=2`、预算8和无限尝试预算，并在后续条目中记录结果。大于两个工程师、写工具冲突、跨进程恢复和Provider缓存复用仍未验证。
- **修复后真实SVIP验证**　`_temp/real-svip-parallel-engineers-budget2-fixed-20261230-021731/summary.json` 使用父级`max_attempts=2`、每个工程师请求上限2但批次切分为1、1。两个 child 都各实际发起1次模型请求并各调用1次只读工具，未再出现第二个 child 零请求的预算饥饿；最终两者均因单次尝试额度耗尽返回`budget_exceeded`。这证明本补丁修复了额度分配，不证明一次尝试足以完成真实复杂任务。

- **语义修正**　初版补丁把max_request_attempts误按批次总额度处理，导致父级预算8时每个工程师只得到1次。随后离线回归和真实SVIP复测暴露该问题，现改为保留每子上限后再受父级总余额约束。
- **修正后真实SVIP验证**　`_temp/real-svip-parallel-engineers-budget8-fixed-rerun-20261230-022112/summary.json` 使用相同夹具、同一模型和同一工程师上限。两个`subagent_granted`事件均记录`attempts=2`，两个工程师均完成2轮、各调用1次授权的`read_file`，分别只读取`workspace/a.txt`与`workspace/b.txt`，终态均为`completed`。总墙钟耗时12.831秒，原始Hub事件108条。该结果同时证明修正后的分配没有牺牲此前的并行和权限隔离语义。
- **无显式尝试上限的边界**　复核发现多工程师且`max_request_attempts=None`时，有限父级预算也可能被首个工程师占满。当前改动仅在父级余额有限时按输入顺序均分，父级无限预算继续保留`None`，新增离线回归覆盖父级2的1、1分配。

### 2026-12-30　无限父级尝试预算下的真实SVIP并行验证

定位　`WebSubagentBridge.start_engineers` 的无显式`max_request_attempts`路径 · `_temp/real-svip-parallel-engineers-unbounded-attempts-fixed-20261230-022342/summary.json`

- **实验条件**　固定同一两个只读IntentSlice、Astra工程师Prompt profile、`read_file`工具和授权文件。父级尝试预算为`None`，总Token预算10000，工程师请求不显式设置尝试上限，其他夹具不变。
- **实测结果**　两个工程师均`completed`，各完成2轮、各调用1次`read_file`，分别只读取自己的授权文件。A、B输入Token和输出Token合计分别为1736与1536，墙钟耗时13.331秒，Hub事件104条。
- **结论边界**　该批次证明无限父级尝试预算下没有首子任务挤占后续子任务的问题，也证明当前无显式上限路径的真实可达性。它是单次烟测，不能代表大规模并发、长任务恢复或不同模型的成功率。

### 2026-12-30　修正后并行工程师五次真实SVIP重复性

定位　`_temp/real-svip-parallel-engineers-budget8-fixed-rerun-20261230-022446/` 至 `...022549/`

- **实验条件**　同一只读夹具、同一DeepSeek父模型、同一Astra工程师Prompt profile、父级`max_attempts=8`、每个工程师`max_request_attempts=2`和`max_model_tokens=2048`，连续运行5次。
- **实测结果**　5/5批次、10/10工程师`completed`，每个工程师各2次模型尝试和1次授权`read_file`。每批Hub事件均为108条，Token总量分别为3249、3099、3135、3210、3206，墙钟耗时分别为17.340、13.573、13.031、14.507、14.702秒。合计Token为15899，平均耗时14.631秒。
- **结论边界**　该批次把预算均分修复从单次真实证据提升到5次重复证据，证明当前夹具下并行完成率为100%、工具调用成功率为100%，也保持每个工程师的路径隔离。它仍不代表大规模并发、写工具冲突、长程恢复或其他任务类型的成功率。

### 2026-12-30　真实SVIP DeepSeek→Astra 上下文接管复验

定位　`_temp/real-durable-handoff-v12-env-20261230-022945/journal/events.jsonl` · `ContextHandoff`真实夹具

- **实验条件**　使用当前`.env`解析的SVIP配置创建会话，不显式注入Adapter，固定DeepSeek源模型、Astra目标模型、3000 Token物理窗口、2400 Token压缩预算和只读`allowed.txt`夹具。工程师只允许`read_file`访问该文件。
- **接管证据**　首轮DeepSeek在真实请求中完成一次授权读取。后续`model_started`事件记录`compacted=true`、`handoff_id`、`generation=1`、Intent和Envelope哈希以及工程师专属摘要哈希。恢复阶段的适配器实际模型为`gpt-6.3-astra`，首请求消息包含摘要哈希。
- **实测结果**　Astra完成第二次授权读取并返回`OI_DURABLE_HANDOFF_READY`，最终`goal_status=completed`、`goal_reason=verified`。Journal记录两次模型运行、一次`context_compacted`、两次工具完成事件和连续事件序号。最终运行Token为输入5738、输出30，墙钟7.741秒，`cache_read_tokens=0`。
- **失败边界**　同一夹具曾在显式传入Adapter时因Provider身份来源为`none`而按安全策略返回`ContextHandoffError`。该失败没有进入有效接管统计，说明真实接管必须使用SVIP环境配置路径，不能用显式Adapter替身冒充Provider身份。
- **适用边界与未验证范围**　本次证明当前SVIP配置下单次DeepSeek→Astra回放式接管、稀疏摘要和授权工具闭环可达，不证明Provider内部KV Cache跨模型迁移、五次稳定率、长程多次接管或跨进程断线恢复。

### 2026-12-30　DeepSeek→Astra上下文接管五次重复验证

定位　`_temp/real-durable-handoff-v12-repeat-20261230-023118291/` 至 `...023210573/`

- **实验条件**　五次均使用全新会话ID和工作区，固定SVIP环境配置、DeepSeek源模型、Astra目标模型、3000 Token物理窗口、2400 Token压缩预算、同一只读`allowed.txt`夹具和相同Intent/Envelope/Rubric。会话通过环境配置创建，不显式注入Adapter。
- **实测结果**　5/5次最终Goal均为`completed/verified`。每次都出现1次`context_compacted`，Journal均观察到DeepSeek与Astra模型，且各完成2次授权`read_file`工具调用。最终输入Token为5776、5766、5784、5782、5786，输出Token为30、30、66、44、86，墙钟耗时为7.996、6.659、5.963、5.274、6.283秒。平均输入Token5790.8，平均输出Token51.2，平均耗时6.435秒。
- **新增认识**　此前单次成功的接管链在相同夹具下五次重复仍保持稳定，说明当前环境配置路径、稀疏摘要回放、目标模型切换和授权工具边界在该任务上没有偶然性失败。五次均为`cache_read_tokens=0`，仍没有Provider内部KV Cache迁移证据。
- **适用边界与未验证范围**　该结果只代表一个只读夹具和两个固定模型的五次重复，不代表写工具、长时间多次接管、网络断线恢复、跨进程恢复或其他任务类型的稳定率。

### 2026-12-30　真实SVIP工程师受控写入与确定性文件验收

定位　`_temp/real-svip-engineer-write-20261230-023414/summary.json` · Web工程师Envelope工具/路径白名单

- **实验条件**　固定SVIP环境、Astra工程师Prompt profile、单一临时工作区和`result.txt`授权路径。工程师只允许调用`write_file`，目标内容为精确字符串`OI_WRITE_READY`加换行，父级预算8、工程师最多4次尝试和2048输出Token。
- **实测结果**　工程师真实回执为`completed`，2轮、1588 Token、1次工具调用、墙钟14.333秒。Hub记录授权子预算4次和完整工具事件。文件确实存在，内容与预期完全一致，实际SHA-256与预期SHA-256均为`4d239b0985ca7591428496c3c29a3eb34a1a03a6f72cbb9b7a95800b308318d8`。
- **新增认识**　工程师写入闭环可以用Envelope的工具/路径约束加文件哈希独立验收，不需要采信模型自述。写入仍在临时工作区，未触碰仓库源码。
- **适用边界与未验证范围**　该批次证明单个授权文件的真实写入和确定性验收，不代表多文件并发写入、冲突版本、越权主动尝试、进程强杀恢复或长程写任务稳定性。

### 2026-12-30　工程师批次重开能否验证运行限制绑定

定位　`harness/src/oi_core/storage/engineer_batches.py` 的批次账本 · `harness/src/oi_core/storage/_core.py` 的SQLite初始化 · `harness/tools/web_chat/server.py` 的 `start_engineer_batch` · [工程师批次存储回归](../../harness/verification/tests/test_engineer_batch_storage.py) · [Web Goal回归](../../harness/verification/tests/test_web_chat_goal_svip.py)

- **原始问题**　工程师批次原先只持久化Prompt profile指纹，`max_turns`、`max_request_attempts`和`max_model_tokens`没有成为批次不可变证据，重开后无法判断启动限制是否仍与原批次一致。
- **原有认识**　现有`SQLiteRuntimeStore`和`engineer_batches`账本已经负责批次身份、子任务投影和重启发现，不需要另建状态机或恢复协议。
- **新增认识**　只接受三个非负整数或`null`组成的安全白名单，并以稳定JSON参与幂等绑定，就能保存重开所需的运行限制，同时拒绝提示词正文、工具输出、凭据和环境变量值；旧行的空对象按三个`null`解释，保持重开兼容。
- **设计决策与最小方案**　复用现有批次表和`create_engineer_batch`身份比较，追加`runtime_config_json`列并在旧库缺列时用`ALTER TABLE ... ADD COLUMN`补上，不升无关`SCHEMA_VERSION`；Web启动先把本次实际传给`start_engineers`的三个限制值组成快照，再写入批次，get、list和Goal投影统一从现有行转换出口回读。
- **A/B消融证据**　A为原路径，批次行只有Prompt profile指纹，限制值不参与重开绑定；B为当前路径，同配置返回同一批次、不同配置被拒绝，旧表可补列且空配置可回读，Web夹具同时检查`start_engineers`参数和SQLite投影中的快照。
- **定向验证结果**　`test_engineer_batch_storage.py`为`28 passed, 16 subtests passed`，Web启动夹具为`1 passed`；这组证据只覆盖离线SQLite和Web替身，不代表真实模型服务或Provider内部缓存行为。
- **适用边界与未验证范围**　快照绑定的是Web本次调用的入口限制，不推断模型内部配置、每个child分配后的实际quota或EngineerReceipt恢复；本迭代不修改状态机、回执恢复和Provider KV cache路径。

### 2026-12-30　真实SVIP工程师批次运行配置快照五次验证

定位　`_temp/real-svip-runtime-config-20261230-031402/summary.json` · `ChatSession.goal_action(start_engineer_batch)`真实入口

- **实验条件**　连续5次使用当前SVIP环境、DeepSeek顾问配置、Astra工程师Prompt profile、同一只读授权文件和同一组入口限制。每次设置`max_turns=2`、`max_request_attempts=4`、`max_model_tokens=2048`，工程师只允许读取`workspace/allowed.txt`。
- **实测结果**　5/5次批次启动成功，5/5次状态为`completed`，SQLite回读的`runtime_config`均精确等于入口限制。5/5次工具证据为`tool_success`，自动Binary Grade为`accepted`，每次都生成绑定`envelope_hash`、generation和`receipt_hash`的工程师回执。墙钟耗时为9.538、24.819、15.550、26.072、17.808秒。
- **新增认识**　运行配置快照不是离线账本的孤立字段，它已在真实SVIP的Web Goal批次入口、工程师执行、SQLite回读和回执链路中保持一致。Prompt profile、授权路径、工具证据和运行限制可以在同一批次投影中一起审计。
- **夹具修正**　第一次探针因夹具缺少受信任的ContextHandoff而在工程师启动前返回`batch_start_failed`。补齐绑定Envelope哈希的稀疏交接后重新运行，得到本条5次有效结果。该失败属于夹具缺口，不计入有效批次统计。
- **适用边界与未验证范围**　本批次证明真实SVIP下单工程师批次的入口配置持久化和工具闭环，不证明父进程在子任务完成与回执落盘之间被强杀时仍能恢复，也不证明Provider内部KV Cache迁移。

### 2026-12-30　真实SVIP完整工程师调度与受控写入闭环

定位　`_temp/real-svip-engineer-write-20261230-042503/summary.json` · `WebSubagentBridge.start_engineers` · 工程师Envelope工具/路径白名单

- **实验条件**　使用当前SVIP环境运行DeepSeek父模型和Astra工程师，固定单一临时工作区、`result.txt`授权路径、`write_file`工具、`model_prompt.astra.authorization_first` Prompt profile和确定性文件内容。工程师最多2轮，父级和子任务预算均通过现有桥接路径传入。
- **实测结果**　真实工程师回执为`completed`，2轮、2次模型尝试、1604 Token、1次授权工具调用，墙钟12.981秒，Hub记录53个事件。`result.txt`确实生成，内容与期望完全一致，`exact_match=true`，父控制面收到绑定回执。
- **新增认识**　真实SVIP下，完整工程师调度入口可以把Prompt profile、Envelope授权、工具执行、文件验收和父级回执串成一个可复算闭环。文件内容和哈希验收独立于模型自述。
- **适用边界与未验证范围**　本批次是单工程师、单文件、单次真实运行，不代表五次稳定率、多工程师写冲突、子进程在`runtime.run()`返回前被强杀后的恢复，也不提供Provider内部KV Cache迁移证据。

### 2026-12-30　工程师子进程终态证据标记缩小父进程强杀恢复窗口

定位　`harness/src/oi_core/storage/_core.py`、`harness/src/oi_core/storage/engineer_batches.py`、`harness/tools/web_chat/process_subagent.py`、`harness/tools/web_chat/subagents.py`、`harness/tools/web_chat/server.py` · `harness/verification/tests/test_engineer_terminal_marker.py`

- **原始问题**　工程师子进程已经完成，但父进程可能在读取结果和写入`EngineerReceipt`之间退出。重启时只有`needs_reconciliation`批次，没有足够的终态事实，无法区分“子任务已完成”和“子任务尚未结束”。
- **原有认识**　`EngineerReceipt`必须由父控制面签发，子进程不能直接改变Goal状态或评分。现有SQLite批次账本、证据引用和Binary Grading可以复用，不应另造第二套恢复状态机。
- **新增认识**　子进程可以在`runtime.run()`正常返回后向同一SQLite账本写入不含原始输出、提示词或凭据的终态标记。标记只包含批次、子任务、代次、Envelope哈希、运行状态、运行ID和受允许列表约束的证据引用。父进程恢复时重新核对绑定和证据，再沿已有回执路径提升为权威`EngineerReceipt`。
- **设计决策**　新增`engineer_terminal_markers`追加式表，使用`(batch_id, child_id)`幂等键，重复写入必须完全一致。`needs_reconciliation`或绑定不一致的标记不能生成回执，正常父进程回执路径保持不变。
- **消融证据**　移除子进程终态标记时，父进程完成后的强杀夹具只能保留`needs_reconciliation`，恢复被阻塞。加入标记后，完整证据标记可在重启前被发现并生成绑定回执，缺证据和错误绑定仍保持阻塞。定向测试`test_engineer_terminal_marker.py`保留原有6项并新增1项真实`multiprocessing.get_context("spawn")`跨进程夹具：子进程调用包装器写入SQLite marker，父进程重建`ChatSession`后提升为权威回执。相关存储和子进程回归为73项通过、16个子测试通过。
- **适用边界与未验证范围**　标记只在子进程已经从`runtime.run()`返回后写入，子进程在返回前被强杀仍需原有对账流程。标记写入失败时不伪造成功，继续由父回执和恢复阻塞语义兜底。本变更不宣称跨文件原子事务，也不涉及Provider内部KV Cache迁移。

### 2026-12-30　显式Provider参数与SVIP默认配置的优先级收口

定位　`harness/tools/web_chat/server.py` 的`ChatSession`构造与响应投影 · `test_presentation_stream.py`、`test_web_chat_provider_loading.py`、`test_web_chat_providers.py`、`test_web_chat_sessions.py`

- **原始问题**　机器配置完整`SVIP_*`环境后，显式传入的`base_url`和`model`仍被SVIP默认Provider覆盖，旧索引缺失模型时也可能恢复成环境模型。最小流式测试对象没有`_active_runtime_adapter`字段时，响应投影还会抛属性错误。
- **设计决策**　保留无显式Provider时SVIP作为默认backbone的行为，仅在存在显式构造参数、注入适配器或非默认Provider时跳过SVIP自动绑定。响应路径使用缺失安全读取，不改变正常运行时适配器选择。
- **A/B证据**　修复前四个指定回归在当前机器环境下失败。修复后四项均通过，provider、session、presentation相关套件共57项通过，架构检查和`git diff --check`通过。
- **适用边界**　该修复只收口配置优先级和测试夹具健壮性，不改变真实SVIP请求协议、凭据来源或Goal安全门。

### 2026-12-30　Web工程师失败事件安全分类与错误码

定位　`harness/tools/web_chat/subagents.py` 的`WebSubagentBridge._record_failure`与`result` · [Web子代理异步定向回归](../../harness/verification/tests/test_web_chat_subagent_async.py)

- **原始问题**　工程师失败事件只有固定的`engineer_child_failed`，不能区分传输失败与未知异常；失败返回路径还可能把原始异常文本交给调用方。
- **原有认识**　`ModelErrorKind`已经是模型请求错误的安全枚举，`goal_bridge`已经提供`connection`、`timeout`、`rate_limit`、`server`和`protocol`到稳定分类的映射，不应在Web bridge复制另一套分类表。
- **新增认识**　工程师事件的`classification`与`error_code`可以只由受控枚举值投影；未知或不受信任的异常统一降级为`unknown`，异常类型、消息和提示词不属于事件协议。
- **设计决策与最小方案**　复用`ModelErrorKind`规范化错误码，调用`goal_bridge._stable_run_error_classification`生成稳定分类；工程师记录和`subagent_receipt`事件保留固定错误标记、`redacted=true`及两项安全字段，`result`失败返回也不再携带原始异常文本。普通子代理路径保持原有错误文本语义。
- **A/B消融证据**　A为原路径，工程师失败事件没有分类和错误码，且`result`失败返回可带异常文本；B为当前路径，`connection`得到`TRANSPORT_ERROR/connection`，未知异常得到`unknown/unknown`，事件和记录均不含注入的异常文本。`test_web_chat_subagent_async.py`为20项通过，`test_subagent_async_bridge.py`为29项通过、12个子测试通过，Goal分类与批次失败定向用例为2项通过、11个子测试通过。
- **适用边界与未验证范围**　本条只收口Web bridge的工程师异常失败投影，不改变`oi_core/storage`、模型运行时重试或真实Provider请求；未把普通模型返回的`RunResult`正文引入工程师事件。

### 2026-12-30　工程师批次对账如何回传失败分类而不泄露快照原文？

定位　`harness/tools/web_chat/server.py` 的`ChatSession._goal_reconcile_engineer_batch` · `harness/verification/tests/test_web_chat_goal_svip.py` 的失败快照回归

- **原始问题**　批次对账已经从`WebSubagentBridge.snapshot()`读取失败状态，但成功返回和`engineer_batch_reconciled`事件没有固定的失败分类；直接读取失败记录还可能把异常、任务、模型输出或凭据带出响应或SQLite。
- **原有认识**　现有`projected_children`白名单和批次存储安全投影已经足够，失败分类可沿用桥接记录的任意字段。
- **新增认识**　失败解释必须从当前批次已持久化`children`按顺序选择一个快照记录，并只接受受控分类与`ModelErrorKind`错误码；失败记录其余字段只能留在内存快照之外，不能进入返回值、事件或SQLite。
- **设计决策与最小方案**　复用`ModelErrorKind`和`goal_bridge._stable_run_error_classification`，将允许分类固定为`MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER`、`INCOMPLETE_REASONING`、`TRANSPORT_ERROR`、`FORMAT_ERROR`、`UNKNOWN_ERROR`；缺失、不一致或不可信输入统一降级为`UNKNOWN_ERROR/unknown`。仅在成功返回与事件顶层增加两字段，`store.reconcile_engineer_batch`的`projected_children`白名单和普通子代理路径保持不变。
- **A/B消融证据**　A为原对账路径：失败批次没有顶层分类，快照失败字段没有明确的安全投影契约。B为本次路径：离线回归用反序快照证明按持久化`children`顺序选择`TRANSPORT_ERROR/connection`，并断言返回、事件和SQLite回读均不含注入秘密；两条路径都继续使用原有 child 状态和回执投影。
- **适用边界与未验证范围**　本修复只解释当前进程可见的失败快照，不恢复缺失快照或跨进程运行；分类只反映桥接记录的受控错误码，不推断提供商内部原因，也不改变重试、模型调用、账本状态聚合或普通子代理错误文本。

### 2026-12-30　真实SVIP批次启动失败的安全分类边界

定位　`harness/tools/web_chat/server.py` 的`ChatSession._goal_start_engineer_batch`与`start_engineers`调用 · [Web Goal SVIP回归](../../harness/verification/tests/test_web_chat_goal_svip.py) · 真实配置快照验证`_temp/real-svip-runtime-config-20261230-031402/summary.json`

- **原始问题**　真实SVIP批次配置探针的第一次运行在工程师启动前返回`batch_start_failed`，事后确认是夹具缺少受信任`ContextHandoff`，补齐绑定Envelope哈希的稀疏交接后5/5批次成功。该发现说明批次入口必须保留稳定操作错误码，同时也暴露出`start_engineers`若抛出传输或未知异常时，响应无法区分失败类型，不能把异常原文带出控制面。
- **原有认识**　`WebSubagentBridge`和批次对账已经有工程师失败安全投影，但`_goal_start_engineer_batch`把启动调用与Future元数据校验放在同一个通用`except`中，只有`batch_start_failed`，没有启动异常的受控分类。
- **新增认识**　启动调用是一个独立的安全边界。只有`ModelRequestError`的合法`ModelErrorKind`以及`TimeoutError`、`ConnectionError`、`ValueError`的固定映射可以进入响应；异常类型、消息、提示词、工具输出和凭据都不属于批次启动协议。
- **设计决策与最小方案**　新增纯投影函数复用`ModelErrorKind`和现有稳定分类映射：模型请求错误按受控`kind`归一，现有传输/协议映射分别得到`TRANSPORT_ERROR`/`FORMAT_ERROR`，未命中的合法错误码保留安全枚举值并归`UNKNOWN_ERROR`；传输异常得到对应安全码，值错误得到`invalid_request/FORMAT_ERROR`，其余异常得到`UNKNOWN_ERROR/unknown`。仅把`classification`和`failure_error_code`加入启动失败响应，保留操作`error_code=batch_start_failed`；SQLite仍只写原有安全结果，启动失败不新增事件，普通子代理路径不变。调用异常与后续Future长度/元数据校验拆开，确保本条规则不扩大到其他失败。
- **A/B消融证据**　A为原路径：`ModelRequestError`、超时、连接和未知异常都只能得到相同的`batch_start_failed`，调用方无法区分传输与未知失败。B为当前路径：离线夹具验证`ModelRequestError(connection)`、`TimeoutError`和`ConnectionError`分别得到`TRANSPORT_ERROR/connection`或`TRANSPORT_ERROR/timeout`，未知`RuntimeError`得到`UNKNOWN_ERROR/unknown`；4个返回、SQLite和事件序列化均不含注入的异常原文。定向批次回归为`11 passed, 24 subtests passed`，`test_web_chat_goal_svip.py`全量为`124 passed, 63 subtests passed`，普通子代理回归为`20 passed`。
- **适用边界与未验证范围**　本修复只处理`_goal_start_engineer_batch`中`start_engineers`调用抛出的异常，不改变批次落账失败、Future校验失败、回滚失败、事件发布失败或普通子代理错误文本。真实SVIP历史证据中的第一次失败属于ContextHandoff夹具缺口，本次没有把它归因于Provider，也没有新增真实服务重跑或模型行为结论。

### 2026-12-30　同一 Intent generation 下连续两次上下文接管回归

定位　`harness/verification/tests/test_goal.py` 的 `test_two_sequential_context_handoffs_keep_one_intent_generation` · `_CompactionAdapter`、`_compact_payload`、`_contract_bundle`、`GoalController`

- **原始问题**　既有回归覆盖单次压缩接管和单次绑定确认，但没有覆盖同一适配器确认当前接管后再次压缩时的摘要哈希、`handoff_id`、`checkpoint_ref`更新，以及旧接管ID被拒绝后的状态。
- **复用与位置**　复用现有离线夹具和`GoalController`公共接口，将独立测试放在`harness/verification/tests/test_goal.py`的handoff回归段，不改生产逻辑。
- **设计决策**　第一次运行使用`c`摘要并保存当前`handoff_id`和`checkpoint_ref`，通过当前绑定确认后，把同一adapter的payload换成`d`摘要再次运行；用`beat_count`从1到2记录同一Intent generation下的连续接管，并继续校验`source_generation`、Intent哈希和Envelope哈希绑定同一bundle，最后用旧ID确认触发`recovery_required`。
- **A/B证据**　A为既有单次handoff测试，B为本次新增的双次handoff测试；指定定向handoff套件、`test_goal.py`全量、`py_compile`、`arch_guard.py`和`git diff --check`均通过，B中两次运行分别使用`c`和`d`摘要且第二次状态为`paused`，旧ID确认抛出`ValueError`并将状态写为`recovery_required`。
- **适用边界与未验证范围**　该回归只覆盖离线`_CompactionAdapter`和同一`GoalController`状态文件的两次顺序接管；未做真实SVIP多次接管，未证明Provider内部KV cache迁移，未覆盖进程崩溃和多工程师并发。
- **后续修正**　发现第二次`context_compacted`生成新交接时沿用了第一次的`handoff_confirmed`；最小修复是在同一状态更新处显式重置为`False`，回归补断言第一次确认后为`True`、第二次运行后为`False`，handoff定向回归13项与`test_goal.py`全量57项及编译、架构、差异检查均通过；未验证真实SVIP多次接管、进程崩溃和并发场景。
### 2026-12-30　真实SVIP连续多次ContextHandoff探针未形成成功证据

- **实验脚本与原始证据**　实验脚本为`_temp/real_svip_durable_handoff_two.py`。三次运行的原始Journal目录分别为`_temp/real-durable-handoff-two-20261230-0620/journal/`、`_temp/real-durable-handoff-two-20261230-0625/journal/`和`_temp/real-durable-handoff-two-20261230-0630/journal/`。
- **0620结果**　DeepSeek在第一轮工具后返回`INCOMPLETE_REASONING`，记录为0次`context_compacted`。
- **0625结果**　显式注入OpenAI适配器后，出现1次真实`context_compacted`和自动resume，但目标请求被取消，最终为`adapter_error`。这组不计入有效多接管证据，因为显式适配器不满足已经验证的SVIP环境身份路径。
- **0630结果**　移除显式适配器，使用`.env`的SVIP环境路径，最终`Goal=completed/verified`，但没有触发`context_compacted`，因此不能证明多次接管。
- **结论**　当前没有真实SVIP多次接管成功证据。保留已有单次接管5次重复证据，本轮探针不混入成功率。
- **复用与实施范围**　本轮复用现有`ChatSession`、`GoalController`、`ContextHandoff`和`WebToolExecutor`，没有新增生产代码。
- **A/B证据边界**　A为历史单次接管5次重复证据，B为本轮连续多次`ContextHandoff`探针；两者只比较证据覆盖范围，不能据此声称性能提升。
- **适用边界与未验证范围**　未验证真实多次接管稳定率、Provider KV cache迁移和跨进程断线恢复。
### 2026-12-30　跨进程SSE轮询与工程师Prompt profile契约复核

定位　`harness/tools/web_chat/server.py` 的`EventHub`与SSE入口 · `harness/tools/web_chat/prompt_profiles.py` · `harness/src/oi_core/engineer_envelope.py` · `harness/tools/web_chat/goal_bridge.py` · 相关定向测试

- **原始问题**　当前任务要求补齐跨进程SSE事件轮询和工程师Prompt profile契约，需要先确认现有代码是否已经覆盖，避免重复实现。
- **复用与位置**　复用`EventHub._EXTERNAL_POLL_INTERVAL`的0.1秒有界轮询、SQLite`ui_events`序号游标、`EventHub.wait()`中的外部事件水合，以及已有`PromptProfile`、`EngineerTaskEnvelope`、模型匹配、模板哈希校验和工程师运行时绑定。没有新增第二套事件账本、SSE循环或Prompt注册表。
- **A/B证据**　SSE定向夹具覆盖独立数据库连接、真实子进程写入和三事件SSE接收，`python -m pytest -q harness/verification/tests/test_web_chat.py -k "EventHub or sse_receives" --disable-warnings`为13项通过。Prompt profile定向组合覆盖契约序列化、顾问/工程师编排、Envelope绑定和异步子代理桥，结果为41项通过、62项跳过、30个子测试通过。现有代码满足本轮契约，因此未产生生产逻辑差异。
- **真实SVIP边界**　两次连续接管探针分别记录为`_temp/real-durable-handoff-two-20261230-0620/journal/`、`_temp/real-durable-handoff-two-20261230-0625/journal/`和`_temp/real-durable-handoff-two-20261230-0630/journal/`。第一条在一次模型返回`INCOMPLETE_REASONING`前未产生压缩，第二条显式注入适配器后一次压缩但取消并失败，不能作为有效多次接管证据，第三条环境路径正常完成但没有触发压缩。故本轮只确认已有离线多进程SSE与Prompt profile契约，不宣称真实SVIP多次接管已验证，也不宣称Provider内部KV Cache迁移或跨文件原子事务。

### 2026-12-30　工程师 Prompt profile 纳入 Envelope 哈希的回归补强

定位　`harness/src/oi_core/engineer_envelope.py` 的 `_canonical_payload` 与 `harness/verification/tests/test_web_chat_goal_svip.py` 的 `test_engineer_prompt_profile_is_bound_into_envelope_hash`

- **原始问题**　工程师 Prompt profile 的版本、模型、任务类型和模板哈希已经进入 Envelope 契约，但缺少一条直接回归，证明替换 profile 后不能继续复用旧的 `envelope_hash`。
- **复用与最小方案**　复用现有 `EngineerTaskEnvelope.from_dict` 和内置 Astra/Fable profile，只增加一条契约测试，不改生产逻辑、不新增哈希实现。
- **A/B证据**　A 为当前绑定路径，Astra 与 Fable profile 生成不同的 Envelope 哈希；B 为篡改路径，将 Fable profile 写入 Astra Envelope 的旧哈希，解析立即以 `envelope_hash` 不一致失败。Prompt profile 定向测试为5项通过。
- **适用边界**　本条只证明本地 Envelope 哈希绑定和篡改拒绝，不代表真实Provider行为、跨进程恢复或Prompt内容质量提升。

### 2026-12-30　真实SVIP双工程师并行批次复核

定位　`harness/tools/web_chat/subagents.py` 的`WebSubagentBridge.start_engineers` · `harness/src/oi_core/tasks/subagent.py` 的`dispatch_many`/`dispatch_async` · `_temp/real-svip-parallel-engineers-*`原始批次

- **原始问题**　多工程师并行的离线实现已经存在，但此前需要确认真实SVIP下是否真的同时启动、独立完成并保留各自的Envelope和工具证据。
- **复用与位置**　复用现有`SubagentDispatcher`的独立Future、子任务预算和取消句柄，以及`WebSubagentBridge`的工程师Envelope校验、Prompt profile绑定和回执投影，没有新增调度器或并行循环。
- **实测结果**　从`real-svip-parallel-engineers-budget8-20261230-020921`及后续`budget8-fixed-rerun`和`unbounded-attempts-fixed`批次中，筛出8次原始日志完整且两名工程师均为`completed`的运行。每次都有2个`subagent_started`事件，两个启动时间差为0.000秒，两个独立回执均完成，Envelope哈希和工程师Prompt profile均分别记录。总Token分别为3113、3118、3249、3099、3135、3210、3206和3272。
- **A/B证据**　A为预算不足批次，出现`budget_exceeded`，说明父级预算仍会独立约束子任务。B为预算足够的同口径批次，8/8次两工程师均完成。该结果证明并行和失败隔离在真实SVIP下生效，但不等于完成率对所有任务都稳定为100%。
- **适用边界与未验证范围**　本批次是两个只读文件任务，未验证写冲突、多工程师修改同一文件、跨进程恢复和长程接管。Provider缓存句柄仍没有适配器消费接口，当前持久化路径继续安全降级为`replay_prefix`，不宣称KV Cache复用已实现。

### 2026-12-30　Provider缓存句柄只在显式能力下进入执行层

定位　`harness/src/oi_core/contracts.py` 的`ModelRequestContext` · `harness/src/oi_core/engine/loop.py` · `harness/tools/web_chat/goal_bridge.py` · `test_agent_runtime_engine.py`与`test_context_handoff.py`

- **原始问题**　`ContextHandoff`已经能判断同Provider、同模型和不透明句柄是否可复用，但执行层没有消费接口，容易让文档误把契约判断当成真实缓存复用。
- **复用与最小方案**　复用现有`ContextHandoff.can_reuse_provider_cache()`，在`ModelRequestContext`增加仅内存的可选`provider_cache_handle`，由运行时私有属性透传。Goal bridge只有在适配器显式声明`supports_provider_cache_handoff=True`且句柄满足同Provider/同模型条件时才设置该值，其他适配器继续使用原有`replay_prefix`路径。
- **A/B证据**　A为默认适配器或无句柄路径，定向运行中`provider_cache_handle is None`，现有上下文接管与旧适配器行为保持不变。B为显式能力测试适配器，句柄能到达`ModelRequestContext`，但不会出现在`RunResult`序列化投影中。`test_agent_runtime_engine.py`新增2项，`test_context_handoff.py`为9项和8个子测试通过，原运行时套件56项和2个子测试通过。
- **适用边界与未验证范围**　这只是执行层能力槽位和安全透传，不代表任何真实Provider已接受该字段。OpenAI兼容适配器当前没有声明该能力，SVIP没有可验证的KV Cache句柄接口，持久化仍将`provider_cache`安全降级为`replay_prefix`，不宣称缓存迁移或性能收益。

### 2026-12-30　真实SVIP多次ContextHandoff五次重复验证

定位　`_temp/real-durable-handoff-repeat-20261230-062627-1/` 至 `-5/` 的`journal/runtime.db` · `real_svip_durable_handoff_env_same_model.py`

- **实验条件**　同一SVIP环境、同一`deepseek-v4.1-flash-1214`、同一只读授权文件、同一Prompt输入和同一3,000 Token上下文窗口。仅使用环境解析出的SVIP适配器，不显式注入本地或其他Provider适配器。夹具将请求推过80%上下文阈值，Goal总预算固定为10,000 Token。
- **实测结果**　5/5次均真实触发3次`context_compacted`，Goal代次从1连续进入4，每次自动接管确认状态最终为`handoff_confirmed=true`。五次都在同一预算边界停止，最终状态为`budget_exhausted`，原因是请求输入已无法再覆盖一枚输出Token。每次的`task_driver_finished`记录均包含generation 1、2、3、4，且没有`task_driver_error`。
- **A/B证据**　A为此前显式注入适配器的夹具，在真实压缩后因Provider身份不一致进入`adapter_error`。B为当前环境路径，5/5次完成三次压缩和自动接管。该对照说明失败来自Provider身份装配边界，不能归因于ContextHandoff本身。
- **新增认识**　真实SVIP下，稀疏回放接管可以连续跨越多个代次，且每一代都重新压缩、保存检查点并确认接管。UI Hub快照未必暴露所有内核`context_compacted`事件，最终判定应以SQLite Journal为准。
- **适用边界与未验证范围**　本夹具为同一模型的回放接管，未证明跨模型切换、Provider内部KV Cache迁移或长任务在预算更高时最终完成。最终`budget_exhausted`是预设总预算边界，不能当作模型失败率结论。

### 2026-12-30　真实SVIP DeepSeek到Astra跨模型ContextHandoff五次验证

定位　`_temp/real-durable-handoff-astra-repeat-20261230-062855-1/` 至 `-5/` 的`journal/runtime.db` · `real_svip_durable_handoff_env_astra.py`

- **实验条件**　保持同一SVIP入口、同一授权文件、同一上下文填充和同一3,000 Token窗口，第一代使用`deepseek-v4.1-flash-1214`，ContextHandoff目标模型使用`gpt-6.3-astra`。通过环境路径装配Provider，未显式注入适配器。
- **实测结果**　5/5次均触发1次真实`context_compacted`，随后生成下一代并切换到Astra。5/5次最终状态为`completed/verified`，授权文件内容验收通过，接管确认状态为`true`。SQLite中的`task_driver_finished`均记录generation 1和2，未出现`task_driver_error`。
- **A/B证据**　A为同模型回放夹具，5/5次连续三次接管后因总Token预算耗尽停止。B为当前跨模型夹具，5/5次一次接管后由Astra完成。此前显式注入适配器的失败夹具因Provider身份不一致而进入`adapter_error`，不混入本批次成功率。
- **新增认识**　模型切换不是把父模型全文Prompt直接复制给新模型，而是沿已持久化的稀疏ContextHandoff、检查点、Intent和Envelope哈希进入下一代。Provider身份由环境装配路径决定，显式适配器与SVIP身份不一致时必须失败闭锁。
- **适用边界与未验证范围**　本批次只证明当前SVIP端点可访问的DeepSeek到Astra组合，不证明Fable或任意第三方模型可切换，也不证明跨Provider切换、Provider内部KV Cache迁移、长任务预算无限增长或写文件任务的跨模型一致性。

### 2026-12-30　真实SVIP DeepSeek到Fable跨模型ContextHandoff五次验证

定位　`_temp/real-durable-handoff-fable-repeat-20261230-063201-1/` 至 `-5/` 的`journal/runtime.db` · `real_svip_durable_handoff_env_fable_budget50k.py`

- **实验条件**　同一SVIP入口、同一授权文件和同一上下文夹具，第一代使用`deepseek-v4.1-flash-1214`，第二代目标使用`claude-fable-5-2`，Goal总预算固定为50,000 Token。通过环境路径装配Provider，未显式注入适配器。
- **实测结果**　5/5次均触发1次`context_compacted`，generation从1进入2，接管确认均为`true`，最终状态均为`completed/verified`，授权文件验收通过。五次Provider运行摘要均记录约9.6k`cache_read_tokens`，但这属于Provider请求层观测。
- **预算消融**　10,000和20,000 Token版本均在第二代因`model_tokens`预算耗尽停止，50,000版本5/5完成。只改变Goal总预算后结果变化，不能把低预算失败归因于Fable拒答或ContextHandoff失败。
- **适用边界与未验证范围**　该批次证明当前SVIP端点可访问的DeepSeek到Fable组合可以完成一次跨模型接管，不证明Fable任意任务的稳定率，也不证明`cache_read_tokens`是OI的ContextHandoff句柄复用。跨Provider切换、Provider内部KV Cache迁移、写文件冲突和更长多代次Fable任务仍未验证。

### 2026-12-30　四进程同时恢复同一Goal的压力探针

定位　临时夹具`_temp/parallel_goal_recovery_probe.py` · 原始工作区`_temp/parallel-goal-recovery-probe-4lsp09l7/` · `test_goal_durable.py`的Goal lease路径

- **实验条件**　同一Goal JSON、同一SQLite账本、同一`pending_task_commit`，使用`multiprocessing.get_context("spawn")`同时启动4个恢复进程。每个子进程都调用真实`DurableGoalRunner.run(resume=True)`，不调用模型替身的执行阶段。
- **实测结果**　4个进程均正常退出，3个返回`paused/goal_lease_busy`，1个返回`needs_reconciliation/pending_task_commit_status_mismatch`，四个子进程的`build_count`均为0。没有出现两个进程同时推进Goal或重复构建运行时。
- **新增认识**　当前恢复策略在并发竞争下优先保证不重复执行，表现为一个进程获得或观察到状态变化，其余进程互斥等待或进入对账闭锁。它证明了安全拒绝和重复执行防护，不能证明多进程可以自动合并同一Goal，也不能证明Goal JSON与SQLite是跨文件原子事务。
- **适用边界与未验证范围**　本次是单次压力探针，返回顺序依赖进程调度，尚未形成重复5次的稳定率统计。仍需后续补充多轮压力、进程强杀交错和人工对账后的继续执行验证。

### 2026-12-30　四进程Goal恢复压力探针五次重复补测

定位　`_temp/parallel_goal_recovery_probe.py` · `_temp/parallel-goal-recovery-probe-p0gzq427/`、`iak6zcve/`、`1tgokecv/`、`g1m1ercp/`、`g1zwtk0f/`

- **补测条件**　复用上一条四进程同Goal夹具，重复5次，每次四个`spawn`进程同时调用真实`DurableGoalRunner.run(resume=True)`，输入、Goal状态和SQLite账本形状保持一致。
- **补测结果**　5/5次都得到完全相同的结果，3个进程返回`paused/goal_lease_busy`，1个进程返回`needs_reconciliation/pending_task_commit_status_mismatch`，所有进程`build_count=0`且退出码为0。未观察到重复模型运行、重复runtime构建或未闭锁的并发推进。
- **结论更新**　互斥租约和pending commit对账门在该夹具下具有5/5重复稳定性。它仍只证明“最多一个进程推进，其余等待或闭锁”，不证明多个恢复者能自动合并，也不证明Goal JSON和SQLite之间存在跨文件原子事务。

### 2026-12-30　Web文件编辑的跨进程版本校验竞态

定位　`harness/tools/web_chat/tools.py` 的 `WebToolExecutor.write_file_view` 与 `harness/src/oi_core/file_versions.py` 的 `FileVersionManager` · `harness/verification/tests/test_web_chat_files.py`

- **原始问题**　Web文件编辑原先先计算 `expected_sha256` 再直接写入文件。五轮、每轮八进程的真实本地夹具中，曾出现同一个旧SHA被两个进程同时接受，说明单纯的前置检查不能提供跨进程写入互斥。
- **复用与位置取舍**　内核已有 `FileVersionManager`，包含跨进程文件锁、重新读取版本、原子替换和目录持久化。最小修复是让Web编辑入口复用该实现，不新建Web专属锁或第二套版本协议。没有提供版本前提的旧内部写入路径保持原有兼容行为。
- **设计决策**　`write_file_view`及带有`expected_sha256`的工具写入在同一个内核文件锁内完成版本检查与原子替换。版本冲突继续投影为`FileConflictError`，锁超时和替换失败不伪装成冲突。Web入口的锁目录固定在系统临时目录，避免受限测试清空`HOME/USERPROFILE`时失去锁路径。
- **A/B证据**　A为修复前临时夹具，5×8并发中有一轮出现2个成功写入。B为当前路径，5×8并发每轮均为1个成功、7个`FileConflictError`，最终文件内容与唯一胜者一致。文件契约回归为7项通过，`test_file_versions.py`为14项通过、2个子测试通过。
- **适用边界与未验证范围**　本条只保证同一工作区文件的版本化写入不会因检查与写入分离而重复接受旧版本，不把无`expected_sha256`的兼容写入变成强制版本写入，也不等于Goal JSON与SQLite之间的跨文件事务原子性。Web API事件发布、跨设备文件同步和网络文件系统锁语义仍未验证。

### 2026-12-30　Goal任务提交与SQLite快照的逻辑原子配对

定位　`harness/src/oi_core/task_storage.py` 的 `commit_task_turn_with_goal_snapshot` · `harness/src/oi_core/task_driver.py` 的提交钩子 · `harness/src/oi_core/goal_durable.py` 的 `_GoalTaskBridge` 与恢复入口 · `harness/verification/tests/test_goal_durable.py`

- **原始问题**　任务状态写入SQLite、Goal意图和最终状态写入`goal.json`分属不同介质。进程可能在任务已提交后、JSON尚未刷新时退出，旧路径只能依靠`pending_task_commit`对账，不能让恢复入口直接得到一份与任务同事务提交的Goal状态。
- **复用与位置取舍**　复用现有`SQLiteRuntimeStore._transaction()`、TaskDriver的`before_task_commit`钩子和`GoalState`序列化。新增一个`goal_snapshots`表及一个事务接口，由Goal桥在已有提交收口处提供已校验的`desired_state`，没有另造Goal循环或第二个账本。
- **设计决策**　任务CAS成功时，同一SQLite事务同时写入Goal快照、代次、修订号和SHA-256。恢复时若快照比JSON更新，或JSON损坏，则从快照恢复并重建JSON投影；旧的pending对账路径继续保留，用于任务提交之前的崩溃窗口和旧库兼容。
- **A/B证据**　A为原路径，任务已提交但JSON损坏时恢复只能依赖sidecar，无法读取事务配对状态。B为当前路径，硬杀后SQLite同时保留`completed`任务和`completed` Goal快照，故意破坏`goal.json`后新进程仍能无模型重跑恢复并修复投影。`test_goal_durable.py`、`test_task_driver.py`和`test_goal.py`合计188项通过、4个子测试通过。
- **适用边界与未验证范围**　当前保证的是SQLite内部的Goal/task逻辑原子配对，`goal.json`仍是可重建投影，不能宣称外部JSON文件与SQLite具备物理跨文件事务。尚未覆盖快照与JSON同修订号但内容不一致时的专门冲突策略，也未声称Provider缓存或跨设备文件系统具备同样的原子性。

### 2026-12-30　真实SVIP下Goal快照与接管恢复五次复核

定位　`_temp/real-svip-goal-snapshot-repeat/summary.json` · `_temp/real-goal-snapshot-1/`至`-5/`的SQLite Journal · `real_svip_durable_handoff_env_astra.py`派生夹具

- **实验条件**　固定同一SVIP入口、同一DeepSeek首代、同一Astra接管模型、同一授权文件、同一输入和3,000 Token上下文窗口，重复5次。只额外读取`goal_snapshots`表，不改变模型输入和运行预算。
- **实测结果**　5/5次均在SQLite中生成`completed` Goal快照，generation均为2，最终`goal-state.json`也为`completed`。五次都保留了原始Journal和快照哈希，汇总位于`_temp/real-svip-goal-snapshot-repeat/summary.json`。
- **异常边界**　其中2次首轮自动接管结果曾短暂返回`needs_reconciliation`，随后同一Journal内恢复为`completed/verified`。这说明快照恢复可以收敛，但首轮控制面结果仍有瞬态不稳定，不能把该批次表述为5/5无波动完成。
- **结论**　真实SVIP下，SQLite快照路径没有阻断DeepSeek到Astra的接管，且最终状态可由快照与投影共同复核。该批次不证明Provider KV Cache迁移，也不覆盖跨设备文件系统或网络断线恢复。

### 2026-12-30　Goal关闭时等待后台线程完成收尾

定位　`harness/tools/web_chat/server.py` 的 `ChatSession.close()` · `harness/verification/tests/test_web_chat_goal_svip.py` 的 `test_close_waits_for_goal_worker_before_closing_journal`

- **原始问题**　真实SVIP五次复核中，2次在最终完成后又出现短暂的`needs_reconciliation/goal_state_write_failed`事件。原始Journal显示完成事件已经写入，随后调用方观察到`busy=false`并关闭会话，后台Goal线程仍可能处在最后一次状态投影或自动接管收尾阶段。
- **复用与位置取舍**　不新增事件账本、状态机或关闭协议。复用`ChatSession.thread`、已有`stop_run()`和当前Journal生命周期，在会话关闭入口等待运行线程结束后再关闭SQLite。这样把“谁拥有最后一次落盘”留在现有Goal线程内，避免把并发协调扩散到SSE层。
- **设计决策**　`close()`在非当前线程且Goal工作线程仍存活时先请求停止（若仍标记为busy），再等待该线程结束，之后才移除日志处理器并关闭Journal。当前线程调用自身关闭时跳过等待，避免自锁。该改动只约束资源释放时序，不改变Goal状态机或自动接管语义。
- **A/B证据**　A为旧路径，关闭可以在`busy=false`后的线程收尾窗口直接关闭Journal，真实批次出现2次瞬态写入失败。B为当前路径，专门回归先让后台线程阻塞再并发调用`close()`，确认关闭线程会等待、释放后才关闭Journal。定向Goal/Web回归为158项通过、63个子测试通过，`arch_guard.py`为7/7，`git diff --check`通过。
- **适用边界与未验证范围**　本修复证明关闭时序不再主动制造该类Journal竞态，不等于模型HTTP调用可被强制中断，也不证明自动接管在所有异常网络条件下无瞬态状态变化。长时间无响应的模型调用仍可能使显式关闭等待较久，后续需要单独设计可观测的关闭超时和降级策略。
- **后续收口**　进一步发现旧线程结束与自动接管创建下一线程之间仍存在关闭窗口。`ChatSession`现增加受锁保护的`_closing`闸门，关闭开始后拒绝新的Goal运行和ContextHandoff，避免仅等待旧线程却启动下一代。新增`test_closing_session_does_not_start_context_handoff`，与关闭等待回归共同通过。该闸门仍不提供关闭超时，长时间模型调用的可观测降级待后续单独验证。

### 2026-12-30　顾问入口补齐授权缺失与意图歧义分类

定位　`harness/src/oi_core/orchestration/advisor_service.py` 的宿主输入分类 · `harness/tools/web_chat/goal_bridge.py` 的安全路由 · `test_orchestration_advisor_service.py` 与 `test_web_chat_goal_svip.py`

- **原始问题**　顾问服务此前只区分模型拒答、Provider过滤、思考不完整和传输错误。授权工具与路径都为空时仍可能把请求送给模型，目标或验收条件为空时也没有统一的`AMBIGUOUS_REQUEST`分类。
- **复用与位置取舍**　把确定性检查放在顾问入口，不让模型猜测授权，也不改Provider响应协议。授权工具和路径均为空返回`MISSING_AUTHORIZATION`，目标或验收条件为空返回`AMBIGUOUS_REQUEST`。Web Goal复用已有`_SAFE_ERROR_ROUTES`，分别暂停到`request_authorization`和`request_clarification`，不启动工程师、不自动换模型。
- **A/B证据**　A为旧路径，空授权仍进入模型请求。B为当前路径，两个离线契约测试都证明模型调用次数为0，Web闭环验证`MISSING_AUTHORIZATION`进入`authorization/request_authorization`且没有工程师事件。顾问与Web定向测试共59项通过、24个子测试通过，`arch_guard.py`为7/7。
- **适用边界与未验证范围**　当前只识别宿主字段缺失，不从自然语言推断授权真假，也不识别复杂语义冲突。`CAPABILITY_GAP`统一路由和真实SVIP下的拒答分类统计仍需后续补测。Provider过滤与明确模型拒答仍保持原有停止语义。
- **缓存执行层补充**　新增WebGoalTaskAdapter契约回归，证明只有同Provider、同模型且适配器显式声明`supports_provider_cache_handoff=True`时，opaque handle才会进入运行时请求上下文。真实SVIP探针没有返回句柄，因此当前生产适配器仍不启用该路径。
- **鲁棒性补充**　宿主范围参数若不是字符串序列或包含空/非字符串元素，现在在模型调用前稳定返回`ADVISOR_PLAN_INVALID`，避免前置分类自身抛出异常。该检查不改变空范围的`MISSING_AUTHORIZATION`语义。

### 2026-12-30　能力缺口事件补齐统一安全路由

定位　`harness/tools/web_chat/server.py` 的`_publish_goal_svip_blocked` · `harness/tools/web_chat/goal_bridge.py` 的`_SAFE_ERROR_ROUTES` · `test_web_chat_goal_svip.py`

- **原始问题**　SVIP配置缺失已经会以`CAPABILITY_GAP`阻断Goal，但事件只带分类和错误码，没有统一的阶段、下一步和路由动作，前端及审计方无法沿同一控制语义处理它。
- **最小方案**　复用已有安全路由表，为`CAPABILITY_GAP`增加`capability/resolve_capability_gap`，并让配置阻断事件投影同样的三个字段。不触发重试、不切换模型、不改变阻断条件。
- **A/B证据**　A为旧事件，只有`classification=CAPABILITY_GAP`和`error_code`。B为当前事件，新增字段稳定为`phase=capability`、`next_action=resolve_capability_gap`、`route_action=resolve_capability_gap`。定向阻断测试4项通过，架构检查7/7通过。
- **适用边界与未验证范围**　该路由只覆盖宿主已确定的能力缺口，不能替代模型能力评估，也不证明自动修复能力缺口。真实SVIP拒答统计和前端展示仍需单独验证。
- **控制链补充**　`MISSING_AUTHORIZATION`、`AMBIGUOUS_REQUEST`和`CAPABILITY_GAP`现在也进入Goal运行结果的安全暂停判定，分别落到`authorization`、`clarification`和`capability`阶段。它们只能暂停并等待补充或处理，不会被当作模型拒答重试。

### 2026-12-30　Goal关闭等待改为有界并保留Journal

定位　`harness/tools/web_chat/server.py` 的 `ChatSession.close()` · `test_close_timeout_keeps_journal_open_until_worker_finishes`

- **原始问题**　关闭前无限`join()`虽然避免了活跃线程写坏Journal，却可能让不可中断的模型或工具请求永久卡住Web关闭调用。
- **最小方案**　增加默认10秒的有界等待，并允许调用方传入超时。线程未退出时发布`close_deferred`事件，保持SQLite Journal和日志处理器打开，不冒险关闭活跃资源；线程结束后再次调用即可正常释放。正常线程路径仍返回成功并关闭Journal。
- **A/B证据**　A为无限等待，无法对不可中断线程给出有界返回。B为当前路径，阻塞线程在0.01秒超时后返回失败且Journal仍存在，释放线程后再次关闭成功。关闭相关3项回归和架构检查7/7通过。
- **适用边界与未验证范围**　这是资源完整性优先的降级，不会强杀模型HTTP或工具进程。调用方需要在收到`close_deferred`后等待线程结束或再次关闭，后台线程长期不退出的问题仍需单独的中断能力验证。

### 2026-12-30　真实SVIP缓存句柄探针

定位　`_temp/provider-cache-probe.json` · `provider-cache-probe.py` · 当前SVIP环境的`deepseek-v4.1-flash-1214`

- **实验条件**　通过仓库现有OpenAI兼容适配器读取`SVIP_BASE_URL`、`SVIP_API_KEY`和`SVIP_MODEL_NAME`，发送一次无工具、8 Token上限的真实请求。只保存安全元数据，不保存凭据或响应正文。
- **实测结果**　请求成功，耗时约2.565秒，输入Token为37，输出Token为8，Provider指标包含`cache_read_tokens`，但没有任何`cache_handle`字段。传给`ModelRequestContext`的`provider_cache_handle`为`null`。
- **结论**　当前SVIP能证明Provider侧发生缓存读取统计，不能证明OI拥有可复用的 opaque cache handle。现有执行层透传槽位和`replay_prefix`降级保持正确，不能把`cache_read_tokens`写成OI缓存复用收益。
- **适用边界与未验证范围**　该探针是单次真实请求，未证明Provider缓存跨请求稳定复用，也未证明其他模型或端点提供句柄。只有Provider公开可传递句柄后，才应继续实现真实句柄复用和多次A/B验证。

### 2026-12-30　前端补齐Goal阻断与关闭延迟可观测性

定位　`harness/tools/web_chat/page.py` 的SSE事件分发 · `harness/verification/tests/test_web_chat.py`

- **原始问题**　后端已发布`goal_start_blocked`和`close_deferred`，页面没有专门分支，用户无法直接看到能力缺口、路由动作或Journal保护状态。
- **最小方案**　复用现有`onEvent`、`statusEl`和`addEvent`，为两个事件增加安全字段投影。能力缺口显示配置处理提示，关闭超时显示Journal仍受保护，不触发前端重试或自动操作。
- **A/B证据**　A为旧页面，事件只走通用或无显示路径。B为当前页面，浏览器脚本回归验证状态栏和事件面板都显示分类、路由动作、关闭原因和超时。定向页面测试2项通过，`arch_guard.py`为7/7。
- **适用边界与未验证范围**　这是事件可观测性改进，不等于前端可以解决配置缺口或强杀后台线程。真实浏览器布局和移动端展示仍需单独验证。

### 2026-12-30　模型请求中断链回归验证

定位　`harness/src/adapters/model/openai_chat.py` 的 `OpenAIChatAdapter.interrupt()` · `test_web_chat_providers.py`

- **原始问题**　Goal关闭超时已经能保护Journal，但模型请求中断是否真的关闭活动HTTP响应，之前只有调用链推断，没有独立适配器证据。
- **最小方案**　不新增中断机制，复用适配器已有的活动响应引用、底层网络流关闭和中断标记。新增替身回归验证响应、socket和stream都会关闭，重复中断返回`False`，不会重复清理。
- **A/B证据**　A为无专门回归，只能证明`stop_run()`调用了`interrupt()`。B为当前测试，验证活动响应被关闭、`_active_response`清空、中断标记可消费且第二次调用幂等。该测试与Provider相邻回归通过。
- **适用边界与未验证范围**　这是适配器层的确定性中断证据，不等于远端Provider已停止计算，也不覆盖非OpenAI兼容适配器。关闭超时仍以Journal保护为优先。

### 2026-12-30　统一Goal响应错误分类的共享枚举契约

定位　`harness/src/oi_core/errors.py` 的 `ModelResponseErrorKind` · `harness/verification/tests/test_runtime_contracts.py`

- **原始问题**　Goal与Web安全路由已经使用`TRANSPORT_ERROR`、`MISSING_AUTHORIZATION`、`AMBIGUOUS_REQUEST`、`CAPABILITY_GAP`和`FORMAT_ERROR`等分类，但共享错误模块只把模型拒答、Provider过滤和思考不完整定义为枚举。其余分类依赖散落字符串，调用方容易出现拼写漂移，不能作为统一协议复用。
- **复用与位置取舍**　复用现有`ModelResponseErrorKind`，把Goal控制链已采用的稳定分类集中到内核错误契约，不另建Web专用枚举，不改变现有路由表、状态机或Provider解析逻辑。`UNKNOWN_ERROR`也纳入同一组，覆盖当前安全对账的兜底值。
- **设计决策**　新增六个枚举成员并保持值与现有事件字符串完全一致。分类仍由宿主检查、适配器解析和Web路由按原职责产生，枚举只提供共享类型边界，不允许把Provider过滤降级成普通传输错误，也不自动重试明确拒答。
- **A/B证据**　A为当前散落字符串路径，静态调用方只能依靠字面量保持一致。B为共享枚举路径，契约测试断言九类分类集合和值稳定，原有Prompt profile测试一起通过`5 passed`、`20`个子测试，`git diff --check`通过。未改变既有拒答和安全暂停行为。
- **适用边界与未验证范围**　枚举统一不等于所有外部Provider都能返回每一类，也不替代真实SVIP分类统计。`ADVISOR_PLAN_INVALID`等宿主协议错误仍保留在各自契约中，后续如需纳入响应分类必须单独做兼容性评估。

### 2026-12-30　真实模型冒烟脚本改为SVIP环境注入

定位　`harness/verification/tests/e2e/smoke_real_model.py`

- **原始问题**　真实冒烟脚本把本地`3425`端点和`opencode-go`模型写成默认值，与当前只允许SVIP接入的实验口径不一致，脚本也没有携带HTTP授权头。
- **复用与位置取舍**　复用现有SVIP环境变量约定，在E2E脚本入口读取`SVIP_BASE_URL`、`SVIP_MODEL_NAME`和`SVIP_API_KEY`，不修改内核适配器和证据格式，不把凭据写入报告。
- **设计决策**　缺少任一变量时立即以明确错误退出，不回退本地端点。请求只在内存中组装`Authorization`头，报告只记录端点和模型名。
- **A/B证据**　A为原脚本固定本地端点，无法证明当前SVIP实验口径。B先通过无凭据进程验证缺配置时返回`[SMOKE] missing SVIP_BASE_URL, SVIP_MODEL_NAME, or SVIP_API_KEY`，再用真实SVIP运行3次，结果目录为`_temp/smoke-v6-20261230-075258`。三次均满足S1-S10，包含HTTP 200、`read_file`工具结果提交、SQLite消息与调用记录、Token对账和`COMPLETED`终态。
- **适用边界与未验证范围**　本次证明当前SVIP配置下该文件读取冒烟的3/3稳定闭环，不代表长程driver的6小时稳定性，也不改变历史报告的原始基线口径。

### 2026-12-30　长程driver禁止回退本地模型端点

定位　`harness/verification/tests/e2e/longhaul_driver.py`

- **原始问题**　长程driver仍把本地`3425`端点和`opencode-go`模型作为默认配置，和当前真实SVIP验证口径冲突，且模型请求没有携带SVIP授权头。
- **复用与位置取舍**　复用现有命令行兼容参数与长程报告结构，只在driver入口增加SVIP配置解析和一致性校验，不改长程任务、预算、探针或恢复逻辑。
- **设计决策**　三个SVIP变量必须完整存在；旧`--endpoint`、`--model`参数仅保留兼容性且必须与环境变量完全一致；`/models`与`chat/completions`都使用内存中的授权头。缺配置时在创建run目录前退出。新增`--context-window-tokens`仅用于校准时显式缩小窗口，默认仍保持模型物理窗口，不改变生产默认行为。
- **A/B证据**　A为固定本地端点，无法证明当前SVIP实验。B通过`py_compile`、导入检查、缺配置实际运行和`git diff --check`验证，缺配置返回`[LONGHAUL] missing ...`且不创建运行目录。随后在真实SVIP上运行60秒校准，证据目录为`_temp/longhaul-svip-calib-60s`，7轮、10次工具调用全部完成，失败工具调用为0，SQLite序号连续，端点检查通过。新增窗口参数的离线传输回归为13 passed，并验证非法窗口不会创建运行目录。
- **适用边界与未验证范围**　历史长程报告仍是历史基线，不能重算为SVIP结果。本次证明真实SVIP长程入口和短时工具闭环可运行，不等于6小时稳定性。校准红线按设计为0，因为Prompt峰值5689低于24k触发下限、未触发上下文压缩，后续必须单独验证长会话压缩与恢复。

### 2026-12-30　前端可观测顾问与工程师模型及Prompt profile

定位　`harness/tools/web_chat/server.py` 的 `ChatSession.snapshot()` · `harness/tools/web_chat/page.py` 的状态栏 · `harness/verification/tests/test_web_chat.py`

- **原始问题**　后端会话已经保存顾问Prompt profile、工程师Prompt profile和Goal契约，但`/api/state`只展示当前绑定模型。用户无法在同一个Web状态快照中确认顾问与工程师的角色分工，也无法区分当前模型和工程师接管所绑定的Prompt版本。
- **复用与位置取舍**　复用现有`ChatSession`字段、`GoalContractBundle.engineer_envelope.prompt_profile`和`ContextHandoff.target_model_id`，在现有`ChatSession.snapshot()`增加四个只读、无凭据字段。页面复用现有状态栏`stat`样式和`/api/state`刷新，不增加模型选择器或发送逻辑。
- **设计决策**　快照提供`advisor_profile`、`engineer_profile`、`advisor_model`和`engineer_model`。Prompt profile仅序列化`prompt_id`、版本、模型标识、任务类型和模板哈希；缺失值为`null`或空字符串。工程师模型优先取工程师profile，缺少profile时才回退到Goal handoff的目标模型。页面只读显示“顾问”和“工程师”，不会让前端改变控制面绑定。
- **A/B证据**　A为旧快照，只有`model`字段，页面无法识别角色。B为当前快照，新增会话测试验证四个字段与profile版本，页面脚本测试验证状态栏同时显示顾问模型/profile和工程师模型/profile。两项定向测试通过，`git diff --check`通过。
- **适用边界与未验证范围**　这是控制面状态的可观测投影，不代表前端可以切换顾问或工程师，也不证明Provider内部缓存、远程执行或模型能力已经可用。没有Goal契约时工程师字段保持空值，后续真实SVIP接管仍需以Journal事件和运行证据为准。

### 2026-12-30　工程师Prompt profile补齐适用样本与运行配置引用

- **原始问题**　PromptProfile已经记录提示词标识、版本、模型、任务类型和模板哈希，但工程师Envelope无法从profile身份判断适用样本集合或运行配置引用，真实运行后的Prompt装配证据仍不完整。
- **原有认识**　只要绑定prompt_id和	emplate_sha256，就能复算模板身份。
- **新增认识**　模板身份能证明“用了哪个模板”，不能说明“用于哪类样本”以及“由哪份无密钥运行配置装配”。这两个字段属于Prompt profile元数据，不应写入完整Prompt正文或凭据。
- **复用与位置取舍**　复用PromptProfile值对象、PromptProfileRegistry和EngineerTaskEnvelope现有哈希链。新增可选pplicable_samples与
untime_config_ref，旧profile JSON继续可读，扩展profile会进入Envelope canonical哈希并由注册表逐字段校验。
- **设计决策**　内置顾问和工程师profile生成稳定的默认样本标签与配置引用。字段保持secret-free，工程师仍只能读取Envelope中的不可变profile身份，不能修改顾问侧选择。
- **消融证据**　新增profile元数据往返、乱序样本拒绝、Envelope/注册表扩展字段校验回归，定向测试40 passed、Prompt profile子代理回归5 passed，rch_guard.py为7/7，git diff --check通过。删除扩展字段时旧profile仍保持兼容，但无法满足新的可追溯性要求。
- **适用边界**　本步只证明profile元数据契约和不可变记录，不证明模型自动选择最优profile、Provider缓存迁移或真实SVIP多模型性能收益。运行配置引用仍是无密钥标识，不代表配置内容已持久化。

### 2026-12-30　真实SVIP低窗口上下文压缩校准

定位　`_temp/longhaul-svip-compaction-4096` · `longhaul_driver.py --context-window-tokens 4096`

- **原始问题**　60秒真实SVIP校准使用默认大窗口时没有触发压缩，无法证明长会话在上下文溢出时仍能继续。
- **最小方案**　复用现有长程driver和压缩器，只把校准运行的显式上下文窗口缩小到4096 Token，不改变生产默认窗口和任务循环。
- **A/B证据**　A为默认窗口校准，60秒内未触发压缩。B为4096窗口真实SVIP校准，7轮、7次工具调用全部完成，失败工具调用为0，触发3次压缩，其中2次为有效overflow压缩，估算请求从8036降到1282、从4182降到2597，SQLite事件序号连续，`integrity_check`为`ok`。
- **适用边界与未验证范围**　这证明压缩触发和短时恢复链路可运行，不代表6小时稳定性，也不代表Provider内部KV缓存可迁移。该校准因60秒时限和工具调用投影不足仍不满足长程红线，后续需要更长时长、多次中断和真实Goal恢复验证。

### 2026-12-30　真实SVIP顾问规划与工程师交接提案

定位　`_temp/real-goal-plan-rerun-20261230-080854/journal/goal.json` · Web `ChatSession.goal_action(plan)`

- **原始问题**　Prompt profile、AdvisorPlan和工程师交接此前主要由替身模型测试，尚未证明真实SVIP顾问输出能落成受约束的工程师提案。
- **最小方案**　使用DeepSeek真实SVIP请求同一授权任务，只调用顾问规划入口，不启动工程师执行，保留现有Prompt profile、Envelope、稀疏ContextHandoff和SQLite提案落盘路径。
- **A/B证据**　A使用未排序的禁止事项，入口按确定性契约拒绝并返回`invalid_plan_request`。B按契约排序后真实SVIP规划成功，提案状态为`pending`，生成1个工程师Envelope，包含`read_file`与单一路径白名单、Binary Rubric、Prompt profile版本和哈希。SQLite journal与`goal.json`均存在，ContextHandoff为`sparse_projection`，目标模型记录为`gpt-6.3-astra`，顾问模型为`deepseek-v4.1-flash-1214`。
- **适用边界与未验证范围**　本次证明真实顾问规划和交接提案可以落盘，不证明Astra工程师端点可用，也没有启动真实工程师工具执行。下一步需要在可用工程师模型配置下完成一次受限执行，并记录工具事件和Binary Grading证据。

### 2026-12-30　真实SVIP顾问到Astra工程师的Goal闭环

定位　`_temp/real-goal-e2e-clean-20261230-0815xx` · Web `ChatSession.goal_action` · SQLite `runs/tool_invocations/ui_events`

- **原始问题**　真实顾问规划已经能生成工程师提案，但还没有证明审批后能切换到工程师模型、只携带授权投影并完成工具任务。
- **最小方案**　沿用上一条真实提案链，使用DeepSeek作为顾问、Astra作为工程师，预算设为2次请求和4096模型Token。工程师只获得单个`read_file`工具和`workspace/authorized.txt`路径白名单。
- **A/B证据**　A将请求预算设为1次，Astra成功调用授权工具，但工具后的最终报告没有请求余量，Goal按`budget_exceeded/request_attempts`停止。B使用同一任务、同一Prompt profile和同一授权范围，将请求预算设为2次，真实闭环完成，状态为`completed/done`，2次模型请求、1次工具调用、输入Token2038、输出Token282、总计2320、耗时8.068秒。SQLite保存运行结果、工具结果、检查点和Goal状态，SSE事件包含`model_request`、`model_response`、`tool_call`和`run_finished`。
- **设计决策**　工具调用后的总结请求计入模型请求预算，`max_attempts=1`不能作为完整工具任务的成功夹具。工程师模型身份从ContextHandoff和Prompt profile中得到，未把顾问完整上下文注入工程师请求。
- **适用边界与未验证范围**　这证明单工程师、单工具、短任务的真实切换闭环，不代表多工程师并行、长会话压缩后的Astra接管或跨进程Goal恢复已经通过。重复复用已结束Goal目录时曾出现`goal_state_write_failed`，干净目录的首轮闭环通过，重启后恢复仍需单独补测。

### 2026-12-30　真实双工程师并行验证边界

定位　`_temp/real-goal-plan-two-*`、`_temp/real-parallel-goal-*`、`_temp/real-parallel-exec-*`

- **原始问题**　单工程师真实闭环已经通过，但两个工程师是否能由同一顾问计划并行启动、保持各自路径白名单，尚无真实证据。
- **已有证据**　真实DeepSeek顾问曾生成两个独立Envelope，分别绑定`workspace/a.txt`和`workspace/b.txt`。这证明拆分和授权投影可以进入持久提案。
- **实验结果**　第一次并行夹具从标准输入启动，Windows`spawn`无法定位主脚本，两个子进程没有执行。第二次改为带`__main__`的文件脚本，但复制已存在的JSON提案后被`proposal is missing or corrupt`拒绝。两次都没有产生可计入的真实并行工具事件。
- **设计决策**　不为绕过持久化校验而放宽Envelope或提案契约，也不把两个独立串行任务算作并行成功。下一步应在真实顾问重新生成双步骤提案后，使用仓库正式Web入口启动父运行，再由`start_engineer_batch`派发并从`engineer_batches`和工具事件验收。
- **适用边界**　当前只能确认双Envelope规划证据，不能确认双工程师并行执行、互不阻塞或并行Token预算分配。

### 2026-12-30　顾问验收证据必须覆盖明确产物

定位　`harness/tools/web_chat/prompt_profiles.py` 的 DeepSeek 顾问模板与 `test_web_chat_goal_svip.py` Prompt profile 回归

- **原始问题**　真实双工程师批次已经完成两个子进程和各自 `read_file`，但 Binary Grade 均为 0。顾问在 acceptance 中要求 SHA-256 摘要时，`acceptance_rubric.required_evidence` 只返回了 `tool_success`，确定性验收因此判定 `evidence_incomplete`。
- **复用与位置取舍**　复用现有 canonical evidence 名称和 Binary Grading 证据门，只在顾问 Prompt profile 增加生成约束，不放宽规划器或评分器校验。
- **设计决策**　DeepSeek 顾问模板升级到版本5，要求 `required_evidence` 覆盖 acceptance 明确要求的每一种可验证产物。若 acceptance 涉及 SHA-256、摘要或内容摘要，必须包含 `tool_output_sha256`，并要求步骤级和 rubric 级证据集合一致。模板哈希由现有注册逻辑自动重算。
- **消融证据**　A为旧模板，真实双工程师工具执行完成但证据门因缺少 `tool_output_sha256` 判0。B为新模板，直接回归断言版本5及SHA-256证据约束，规划器和Binary Grading实现未改变。
- **适用边界与未验证范围**　本步只约束顾问生成的证据要求，不替代运行时工具结果或确定性评分；尚未用新模板重新跑完整真实双工程师批次。

### 2026-12-30　真实正式入口验证顾问证据门与并行工程师

定位　`_temp/real-svip-advisor-parallel-v5-20261230-085205/summary.json` 与其 `workspace/journal/runtime.db`

- **原始问题**　上一轮只完成了Prompt profile修复和离线回归，尚未证明新模板能在正式Goal入口生成可评分的证据要求。
- **实验结果**　DeepSeek v5真实生成两个独立Envelope，分别授权`workspace/alpha.txt`和`workspace/beta.txt`。两个Astra工程师均产生真实`read_file`工具完成事件，SQLite中两个Binary Grade均为`accepted`且分数为1，证据包含`tool_output_sha256`和`tool_success`。
- **设计决策**　保留顾问生成证据要求、工程师独立Prompt profile和正式`start_engineer_batch`入口，不把模型自述当作证据。Grade由OI确定性工具结果计算并持久化。
- **边界与未验证范围**　一个子进程的终止标记为`failed`，批次状态为`recovery_required`，父运行在300秒实验上限后被取消。此次证明了证据门和并行工具执行链路，尚未证明两个子进程都能在长等待下稳定收敛为`completed`，也未证明批次恢复后自动重试能够安全完成。

### 2026-12-30　真实批次重启恢复的安全闭锁

定位　`_temp/real-svip-advisor-parallel-v5-20261230-085205/workspace/journal/runtime.db` 的重启后恢复探针

- **原始问题**　真实并行批次中一个子进程拥有有效工具证据和`accepted` Grade，但终止标记为`failed`，批次进入`recovery_required`。需要确认重启后是否会错误放行。
- **实验结果**　重新打开同一SQLite工作区后，Goal保持`needs_reconciliation`，恢复动作返回`engineer_batch_recovery_required`和“engineer batch recovery requires an authoritative receipt”。成功子任务的Grade和Receipt被保留，失败子任务没有被提升为成功。
- **设计决策**　保持fail-closed恢复语义。工具证据只能证明工具副作用可观察，不能替代工程师最终终态和权威Receipt。没有完整Receipt时不自动重试、不覆盖旧代次、不把批次改为`completed`。
- **适用边界与未验证范围**　已验证重启后的安全阻断和证据保留，尚未验证在提供新的权威失败Receipt后，管理员对账或新代次重试能否完整收敛。

### 2026-12-30　权威失败Receipt对账验证

定位　`harness/verification/tests/test_web_chat_goal_svip.py` 中失败批次对账回归

- **实验结果**　`reconcile_failed_snapshot_projects_first_safe_failure_without_leaks`、`reconcile_engineer_batch_missing_child_requires_recovery`和`reconcile_accepts_grade_matching_approved_envelope`三项测试通过。
- **验证结论**　提供绑定正确的失败快照时，批次安全进入`failed`并只暴露确定性分类；缺失子任务继续进入`recovery_required`；匹配Envelope的Grade可以被接受并持久化。测试同时确认原始错误、任务文本、工具输出和运行标识不会泄漏到安全投影。
- **适用边界与未验证范围**　这是确定性对账验证，真实SVIP批次尚未产生可供恢复动作消费的权威失败Receipt，因此真实恢复仍保持阻断，下一步需要验证新代次重试或管理员补Receipt后的完整收敛。

### 2026-12-30　绑定Receipt后的Goal恢复与代次校验

定位　`harness/verification/tests/test_web_chat_goal_svip.py` 的Goal恢复与ContextHandoff回归

- **实验结果**　绑定且哈希匹配的EngineerReceipt允许Goal恢复并启动新的持久运行；恢复前会再次读取工程师批次，避免TOCTOU；代次或绑定不一致时恢复被拒绝；旧ContextHandoff不能直接跨代次复用。
- **设计决策**　恢复必须先通过批次Receipt和Envelope绑定校验，再进入新的Goal运行。工具证据、失败状态和新代次状态分开处理，旧代次不能覆盖新状态。
- **适用边界与未验证范围**　确定性测试已覆盖Receipt存在和代次隔离，真实SVIP批次仍未产生可供恢复动作消费的权威失败Receipt，真实失败后的新代次重试尚未完成。

### 2026-12-30　修复Receipt对账后无法启动新代次

定位　`harness/tools/web_chat/server.py` 的 `_goal_recover` 与 `test_goal_recover_allows_needs_reconciliation_with_bound_receipt`

- **原始问题**　真实批次补齐完整失败Receipt后，批次已经具备可验证的权威对账信息，但Goal仍处于`needs_reconciliation`，恢复入口只允许`paused`、`recovery_required`和`budget_exceeded`，因此没有启动新代次。
- **最小修复**　将`needs_reconciliation`加入恢复入口允许集合，保持原有Receipt、Envelope、代次和SVIP校验不变。没有完整Receipt时仍走原有fail-closed阻断。
- **消融证据**　A为修复前状态，完整Receipt下generation从1无法进入新运行。B为修复后状态，定向测试验证`recover_session`和`_start_durable_goal`被调用，generation从1递增到2；缺Receipt阻断回归仍通过。
- **适用边界与未验证范围**　确定性恢复链路已通过，真实SVIP批次的下一代模型请求仍需再次运行确认；失败子任务仍保留失败状态，不会被提升为成功。

### 2026-12-30　真实SVIP验证Receipt恢复入口和代次递增

定位　`_temp/real-svip-authoritative-failure-recovery-20261230-090953/summary.json`

- **实验结果**　在真实SVIP批次上补齐Envelope绑定的权威失败Receipt后，正式`recover`入口返回`ok=true`，Goal generation从3递增到4，说明`needs_reconciliation`不再阻断合法恢复。
- **证据边界**　恢复入口和代次切换来自真实运行记录，后续模型运行继承了原实验批次的已取消父运行状态，最终状态为`cancelled`。因此本次不把模型完成率计为成功，只确认恢复门和代次隔离已经真实生效。
- **下一步**　使用全新、无历史取消状态的真实Goal目录重复一次恢复，单独测量新代次模型请求的完成状态和Token。

### 2026-12-30　全新工作区真实Receipt恢复与新代次入口验证

定位　`_temp/real-svip-recovery-new-generation-20261230-091131/summary.json` 和 `workspace/journal/runtime.db`

- **实验结果**　在全新工作区构造完整Receipt后，真实SVIP恢复入口返回`recover_ok=true`，Goal generation从1递增到2，状态进入新代次运行入口。
- **证据边界**　SQLite事件证明新代次在`build_runtime`阶段触发`task_driver_error`并返回`adapter_error`，没有形成有效模型请求。因此本次证明了Receipt恢复门和代次递增，不能证明新代次模型执行成功。
- **下一步**　补齐真实Goal实验的TaskAdapter装配，使新代次能够真正发送DeepSeek请求，再测恢复后的模型请求、耗时和终态。

### 2026-12-30　修正真实恢复夹具并完成DeepSeek新代次请求

定位　`_temp/real-svip-recovery-new-generation-20261230-091543/summary.json` 和 `workspace/journal/runtime.db`

- **原始问题**　上一轮全新工作区恢复已递增generation，但实验夹具显式注入适配器后把活动提供商识别为`default`，与ContextHandoff声明的`svip`不一致，安全边界在`build_runtime`阶段拒绝，未形成模型请求。该失败是夹具装配错误，不是放宽提供商校验的理由。
- **最小修正**　实验改为从`SVIP_BASE_URL`、`SVIP_API_KEY`和`SVIP_MODEL_NAME`装配会话，并为当前DeepSeek backbone注册仅用于实验的`goal_engineer` Prompt profile，使profile模型、handoff目标模型和实际运行适配器一致。生产代码未改动。
- **真实结果**　权威Receipt恢复通过，Goal generation从1递增到2。新代次产生真实`run_finished`事件，状态为`completed`，耗时16.37秒，输入Token 2410，输出Token 319，总Token 2729，`usage_complete=true`。Goal终态为`completed`，checkpoint为`3`，证据为`tool_success`。
- **消融结论**　A为显式适配器夹具，因provider绑定不一致在模型请求前失败。B为环境驱动SVIP装配，真实请求完成。保留生产的provider一致性校验，舍弃错误夹具的显式适配器注入。
- **适用边界与未验证范围**　本次只证明单工程师、单只读工具、单次恢复在DeepSeek SVIP上的真实新代次闭环，不代表Astra或Fable模型接管、长上下文80%切换、多工程师恢复和跨进程恢复已经通过。实验Prompt profile是临时注册的DeepSeek工程师档案，未作为内置profile提交。

### 2026-12-30　真实SVIP运行中强杀后的跨进程恢复闭锁

定位　`_temp/real-svip-goal-force-kill-20261230-092039/summary.json` 和 `workspace/journal/events.jsonl`

- **实验条件**　父进程启动真实DeepSeek SVIP Goal，使用环境驱动的SVIP会话、单个只读授权文件和临时`goal_engineer` Prompt profile。子进程已写入`model_started`和真实`model_attempt`事件后，由父进程强杀，再由新Web会话打开同一工作区并调用`recover`。
- **实测结果**　新进程观察到原任务为`needs_reconciliation`，恢复入口返回`ok=true`并递增generation到2，但TaskDriver在新的代次启动前发现`pending_task_start_requires_reconciliation`，没有重复发起模型请求，最终Goal仍为`needs_reconciliation`。原始Journal保留了真实请求的模型、Prompt profile、预算和阶段事件。
- **设计决策**　保留强杀后的fail-closed行为。进程被杀时不能从“已准备请求”推断模型是否产生了工具副作用，恢复必须等待权威Receipt或人工对账，禁止自动重放造成重复副作用。
- **消融结论**　A为强杀后直接继续模型请求，会丢失请求与副作用边界。B为当前对账闭锁，重复执行被阻止但任务需要Receipt才能继续。当前选择B，优先保证幂等和证据完整。
- **适用边界与未验证范围**　本次证明真实模型请求中的跨进程安全阻断，不证明强杀后无需对账即可自动完成。后续需要补测“模型请求已完成且任务提交已落SQLite后强杀”的真实恢复，以及权威Receipt补齐后新代次继续执行的完整链路。

### 2026-12-30　修复SQLite完成快照恢复时的重复模型执行

定位　`harness/tools/web_chat/server.py` 的 `_recover_completed_goal_snapshot`、`harness/verification/tests/test_web_chat_goal_svip.py` 的 `test_goal_recover_repairs_completed_sqlite_snapshot_without_new_generation`、真实夹具 `_temp/real-svip-goal-force-kill-20261230-092249/` 与 `_temp/real-svip-goal-force-kill-20261230-092722/`

- **原始问题**　真实SVIP请求完成后，任务和Goal快照已经在SQLite同一事务中提交，进程随后被强杀。新Web会话先把旧`goal.json`判为`task_binding_mismatch`，`recover`再递增generation并重新发起模型请求。只读夹具没有造成写副作用，但同样的路径对写工具会形成重复副作用风险。
- **复用与最小方案**　复用现有SQLite `get_task`、`get_goal_snapshot`、`GoalState`校验、`BinaryGrade`证据门和现有Goal投影写入，只在`_goal_recover`启动新代次前增加一个完成快照分支。严格核对goal、task、generation、revision、Intent/Envelope/Handoff哈希、任务完成状态和accepted Grade，校验失败继续原有对账闭锁。
- **A/B证据**　A为修复前真实强杀批次，SQLite任务已完成但恢复后generation从1到2并出现第二次模型运行。B为修复后同口径批次，恢复返回`reconciled=true`，状态直接为`completed`，generation保持1，未调用`_start_durable_goal`。离线回归验证不完整快照和哈希不匹配不会进入该分支。
- **设计决策**　完成的SQLite快照是任务与Goal逻辑原子配对的权威恢复源，不能因为旧JSON投影滞后而重放模型。只有完整绑定和确定性Grade证据都满足时才修复投影，任何证据缺失仍保持`needs_reconciliation`。
- **适用边界与未验证范围**　本修复覆盖单Goal、单任务、真实SVIP请求完成后强杀的恢复，不等于跨文件物理事务，也不覆盖工具执行尚未返回、工程师批次缺Receipt、多个并行任务同时提交或Provider缓存迁移。

### 2026-12-30　真实SVIP工具执行中强杀的未知副作用闭锁

定位　`_temp/real-svip-goal-force-kill-20261230-093036/summary.json` 和 `workspace/journal/events.jsonl`

- **实验条件**　真实DeepSeek SVIP工程师只允许读取一个授权文件。通过延迟工具执行返回，确认模型已经产生`read_file`调用后强杀子进程，再由新Web会话打开同一Journal并执行恢复。
- **实测结果**　Journal保留了工具调用和`model_request_started`事件。恢复投影发现1条工具操作为`unknown`，最后结果为`process stopped during tool execution`，Goal最终保持`needs_reconciliation`，没有自动重放该工具，也没有把未知结果当作成功。
- **设计决策**　模型请求中断和工具副作用未知必须分开记录。即使本次工具是只读操作，也不能由通用恢复逻辑推断所有工具都安全，继续使用现有人工对账闭锁。
- **消融结论**　A为自动重放未返回的工具调用，可能造成写工具重复副作用。B为当前未知结果闭锁，要求人工确认后再继续。保留B作为通用安全策略。
- **适用边界与未验证范围**　本次证明真实SVIP单工程师、单工具调用中的强杀安全边界，不证明人工对账后的自动继续、多工程师批次中的工具中断恢复或跨Provider缓存迁移。

### 2026-12-30　真实工具unknown对账与Goal任务恢复边界

定位　`_temp/real-svip-goal-force-kill-20261230-093325/summary.json` 和同目录Journal

- **实验条件**　复用真实SVIP工具执行中强杀夹具。新进程先运行恢复探测得到unknown工具操作，再通过`reconcile_session`提交明确的人工只读证据，最后调用Goal `recover`。
- **实测结果**　工具对账成功，SQLite将该调用改为`completed`并记录`human_reconciliation=true`、原始unknown结果和人工证据。Goal恢复没有把任务直接判定为完成，仍因`pending_task_start_requires_reconciliation`停在`needs_reconciliation`，没有自动重放模型或工具。
- **设计决策**　工具调用对账和Goal任务对账保持两道门。人工确认某个工具结果不等于确认整个Goal闭环已完成，不能直接清除任务启动意图或生成成功Grade。
- **适用边界与未验证范围**　本次证明人工证据能安全修正工具账，但尚未实现人工确认后的Goal级继续执行入口。后续若要支持继续，必须新增绑定任务、代次、Envelope和验收证据的确定性操作，不能由普通`reconcile_session`隐式放行。

### 2026-12-30　显式Goal级人工对账后继续入口

定位　`harness/tools/web_chat/server.py` 的 `_goal_continue_after_reconciliation` 与 `harness/verification/tests/test_web_chat_goal_svip.py` 的显式继续回归

- **原始问题**　工具级 `reconcile_session` 可以把未知工具调用改为人工确认的结果，但不能说明整个Goal已经安全完成。原有Goal仍停在`needs_reconciliation`，普通`recover`不能清除任务启动意图，也没有一个显式的Goal级继续动作。
- **复用与最小方案**　复用现有Goal合同、EngineerEnvelope、`GoalState`、SQLite条件写入、工程师批次投影和事件发布。新增`continue_after_reconciliation`动作，只接受`confirmed=true`和非空人工证据，核对Goal、任务、代次、Intent/Envelope/Handoff哈希、未知操作集合和工程师批次恢复门。通过后只把任务条件写回`queued`、Goal置为`paused/recover`并清除待启动标记，模型执行必须由后续显式`recover`触发。
- **消融证据**　A为普通工具对账后直接调用`recover`，真实SVIP记录显示Goal仍因`pending_task_start_requires_reconciliation`保持闭锁，没有重复模型或工具执行。B为显式继续入口，离线覆盖了`needs_reconciliation`任务和工具对账后已为`queued`任务两条路径，均要求绑定证据且不启动模型；Web Goal测试135项、Goal持久化109项和`arch_guard` 7/7通过。
- **真实SVIP边界**　`_temp/real-svip-goal-force-kill-20261230-094136/summary.json` 证明真实DeepSeek工具强杀、unknown操作、人工工具对账均被记录，但由于强杀后的Goal启动意图投影缺失，显式继续返回`reconciliation_task_mismatch`。该拒绝是安全结果，不能从任务或工具结果猜测缺失的Goal绑定。尚未证明真实SVIP在保留完整`pending_task_start`的条件下执行显式继续后的下一次模型请求。
- **工程边界**　SQLite条件提交和JSON投影仍是两个文件系统边界，不宣称跨文件物理原子事务；未知工具操作、批次恢复阻塞、代次或哈希不一致时继续保持fail-closed。
### 2026-12-30　真实SVIP上下文压缩与接管触发复核

定位　`_temp/real-durable-handoff-v12-20261230-022836/journal/events.jsonl` 与 `goal-state.json`

- **实验条件**　使用真实DeepSeek SVIP、单个授权只读文件、3000 Token上下文窗口和2400 Token压缩预算，固定`sparse_projection`合同与工程师接管目标，重复运行已有长程接管夹具。
- **真实结果**　Journal记录了第二轮`model_started`、`context_compacted`和`model_attempt`。压缩前估算请求Token为2886，压缩后为2816，`original_estimated_request_tokens/context_window_tokens=0.962`，Goal状态持久化了`replay_prefix`、接管哈希和`[COMPACTED CONTEXT]`摘要，说明80%阈值触发和接管元数据落盘确实发生。
- **失败边界**　自动接管下一请求被取消，Goal最终为`failed`，原因链包含`goal_state_write_failed`/`adapter_error`。实验夹具声明目标模型为Astra，但当前真实会话仍由DeepSeek适配器执行，没有形成可证明的跨模型完成结果。
- **设计决策**　保留当前provider/model一致性和接管确认校验，不为了让实验通过而把DeepSeek伪装成Astra，也不把压缩事件当作接管成功。真实Astra/Fable适配器与接管后完成态需要后续单独验证。
- **适用边界**　本次证明真实SVIP的上下文压缩、稀疏摘要、接管状态和安全停机链路，不证明跨Provider缓存迁移、跨模型下一轮成功、长任务完成率或多工程师并行恢复。

### 2026-12-30　多工程师独立预算与Goal级预算边界

定位　`harness/tools/web_chat/server.py`、`harness/tools/web_chat/subagents.py`、`harness/src/oi_core/storage/engineer_batches.py` 及对应Bridge回归

- **原始问题**　工程师批次只有统一的`max_model_tokens`、`max_turns`和`max_request_attempts`，无法让不同IntentSlice按风险和工作量使用独立预算，也无法从账本复算每个子任务的预算。
- **复用与最小方案**　保留现有父预算、`start_engineers`和SQLite批次账本，在Web批次请求中增加可选的`child_budgets`映射。映射必须与`task_ids`完全一致，每项只允许三个预算字段和非负整数或null。Bridge按Envelope顺序传递给每个Child，账本按task_id排序规范化并保存，旧共享预算请求不变。
- **消融证据**　A为旧共享预算，两个工程师只能收到相同上限。B为独立映射，Bridge直接回归确认两个工程师分别收到111和222 Token，Web Goal回归确认结果和SQLite `per_engineer_limits`一致。相关Web Goal与Subagent测试共158项、63个子测试通过，`arch_guard` 7/7通过。
- **设计决策**　独立预算属于Goal控制面约束，不能由工程师自行修改。父预算仍是总上限，子预算之和超过父Token余额时Bridge拒绝启动；未提供映射时继续使用原有均分或共享语义。
- **适用边界与未验证范围**　本次证明预算传递、持久化和拒绝边界，尚未用真实SVIP跑两个不同预算的并行工程师并统计各自耗尽行为，也未把预算字段加入不可变EngineerTaskEnvelope哈希。后续真实实验必须固定同一任务和模型并记录每个Child的Token消耗。

### 2026-12-30　真实SVIP双工程师独立预算验证

定位　`_temp/real-svip-parallel-engineers-child-budget-20261230-100530/summary.json`

- **实验条件**　两个工程师使用同一个DeepSeek SVIP模型、同一父运行和两个不同授权文件，分别配置`max_model_tokens=1111`与`2222`，其余工具、Prompt profile和执行入口一致。
- **真实结果**　两个Child均产生真实`subagent_dispatched`、`subagent_granted`和模型工具事件。Journal分别记录`max_model_tokens/tokens=1111`和`2222`，实际消耗约995与1003Token，均在自身预算门停止，未共享或覆盖对方预算。
- **结论与边界**　独立预算已经在真实SVIP调用链生效。本次两个任务都因预算不足以完成后续闭环而`budget_exceeded`，不能计为成功率提升或工具任务完成证据；下一步需要在固定足够预算的真实任务上验证单个Child耗尽不会阻塞其他Child，并记录总Goal预算消耗。
### 2026-12-30　独立预算实验参数校正与真实完成对照

定位　`_temp/real-svip-parallel-engineers-child-budget-20261230-100812/summary.json`

- **原始误判**　前一轮把两个工程师的`max_request_attempts`都设为1。工具调用后还需要第二次模型请求，因此两者被请求次数门停止，不能据此判断Token预算提前耗尽。
- **校正条件**　保持同一个DeepSeek SVIP模型和同一类只读任务，工程师A使用`max_model_tokens=6000,max_request_attempts=3`，工程师B使用`max_model_tokens=700,max_request_attempts=1`。
- **真实结果**　A完成2轮模型请求，消耗约2151Token，读取并报告`workspace/a.txt`，Receipt为`completed`。B在自己的请求次数上限处停止，未影响A，Receipt为`budget_exceeded`。Journal保留两个Child各自的预算与事件。
- **结论**　独立Token预算和独立请求次数预算均按Child生效，之前的失败属于夹具参数问题，不是生产预算计算缺陷。本次只证明预算隔离和一个Child完成时另一个Child独立停止，未证明不同预算对整体正确率或长任务效率的提升。
### 2026-12-30　重复上下文摘要接管熔断

定位　`harness/src/oi_core/goal.py`、`harness/tools/web_chat/server.py` 与 `harness/verification/tests/test_goal.py`

- **原始问题**　真实小窗口接管夹具在同一个`context_digest_sha256`反复出现时，Web会自动启动下一轮接管。请求内容没有实质变化，却会重复压缩、重复请求，直到总预算耗尽或进程被取消。
- **最小方案**　复用现有`ContextHandoff`确认状态和摘要哈希。在一个已确认handoff后再次收到相同摘要时，Goal固定进入`paused/context_handoff/takeover`，记录`context_handoff_repeated_digest`并停止当前运行。Web入口对该原因不再自动resume，摘要变化时仍允许正常接管。
- **消融证据**　离线回归覆盖首次接管、确认后同digest第二次事件和handoff id保持不变，Goal测试58项、Web Goal测试137项/63个子测试、`arch_guard` 7/7通过。修复前真实SVIP小窗口夹具连续触发多次`model_started/context_compacted`，修复后同口径运行已能观察到接管状态被固定，仍需继续完善真实进程结束态采集。
- **设计决策**　选择摘要级熔断而不是按次数盲目重试。相同摘要意味着没有新的可交接事实，继续自动请求只会放大Token和延迟。用户可以在`takeover`状态补充新的上下文或显式恢复。
- **适用边界**　本次不证明跨Provider缓存迁移、不同摘要的多代接管或真实Astra/Fable切换完成；熔断依赖可验证的摘要哈希，缺失或非法摘要仍按现有fail-closed路径处理。

### 2026-12-30　独立预算与EngineerTaskEnvelope边界审计

定位　`harness/src/oi_core/engineer_envelope.py`、`harness/tools/web_chat/server.py`、`harness/tools/web_chat/subagents.py`、`harness/src/oi_core/storage/engineer_batches.py`

- **原始问题**　独立工程师预算是否必须加入EngineerTaskEnvelope并参与Envelope哈希，还是可以作为Goal批次控制策略单独持久化，容易在后续迭代中混淆。
- **审计证据**　Envelope当前固定承载目标、授权范围、工具和路径白名单、Binary Rubric、证据要求及Prompt profile身份。批次入口对`per_engineer_limits`逐任务校验，SQLite按任务ID规范化保存，Bridge按Envelope顺序应用子预算，并在启动前检查子预算总和不超过父预算。旧Envelope无需预算字段仍可正常读取。
- **设计决策**　保留预算与Envelope哈希分离的两层契约。Envelope决定工程师能做什么以及如何验收，Goal批次策略决定本次运行最多消耗多少资源。批次策略不能修改Envelope授权或Rubric，父预算继续作为总上限。
- **消融与取舍**　A为把预算加入Envelope，需要扩展Advisor计划、所有旧构造和兼容读取，当前没有发现能增加授权安全或正确性的缺口。B为现有批次控制面，独立预算、持久化、父预算拒绝和真实SVIP隔离实验均已通过。保留B，避免重复状态源。
- **适用边界与未验证范围**　该审计证明预算边界和不可越过父预算的确定性约束，不证明跨Provider缓存迁移，也不把批次预算当作工程师不可修改的业务目标。若未来要求顾问在计划阶段固定预算，应新增独立的预算策略哈希并绑定审批记录，而不是直接改变Envelope语义。

### 2026-12-30　Astra工程师Prompt profile压缩无关推理

定位　`harness/tools/web_chat/prompt_profiles.py`、`harness/verification/tests/test_web_chat_goal_svip.py` 与真实正式批次夹具

- **原始问题**　正式顾问计划和批次入口中，工程师已经完成只读工具调用并产生证据，但可能继续手工推导工具能够直接提供的SHA-256，耗尽输出预算并把批次推入对账状态。
- **最小改动**　只修改`model_prompt.astra.authorization_first`模板，版本从1升为2。新增“先做最小工具动作、优先工具证据、结果满足验收后立即停止、禁止无关推理和重复读取”的明确约束，未改变工具、权限、验收或拒答语义。
- **消融证据**　A为旧模板，真实正式入口中一个Child虽有accepted Grade但因无关SHA-256推理进入`needs_reconciliation`。B为版本2模板，离线相关回归187项/75个子测试通过，真实重跑中两个Child都完成，两个Grade均为`accepted`，两个Receipt和终止标记均存在。
- **适用边界与未验证范围**　本次只证明固定只读双步骤任务的输出收敛改善，不代表所有工程任务都应限制推理长度，也未证明其他模型的同一模板收益。跨模型比较仍需记录各自Prompt profile版本和哈希。

### 2026-12-30　正式工程师批次的父Goal保活

定位　`harness/tools/web_chat/server.py` 的工程师批次monitor、父Goal收尾和`test_engineer_batch_monitor_survives_parent_goal_idle`

- **原始问题**　`start_engineer_batch`返回后父Goal可能先完成。父线程原有的统一`finish_run()`会取消仍在运行的工程师，导致已有工具证据的Child被标为`cancelled`，正式批次无法稳定收敛。
- **最小修复**　仅对已登记且状态为`starting/running`的持久工程师批次保留Bridge和monitor。monitor在父会话`busy=false`、`active_run_id`为空时仍以SQLite批次和dispatcher父运行绑定继续轮询。所有批次进入终态后才释放Bridge，显式`close()`仍立即终止。普通子代理和未登记批次继续使用原有收尾路径。
- **消融证据**　A为修复前真实正式入口，Alpha完成、Beta有工具Grade但被父收尾取消，批次为`failed`。B为修复后真实`plan→approve→start_engineer_batch`，两个Child均`completed`，Grade均`accepted`，Receipt和terminal marker均存在，SSE包含两次`subagent_started`、两次`subagent_receipt`和两次`engineer_batch_reconciled`。定向批次回归24项/24个子测试、完整Web Goal测试138项/63个子测试、SSE与子代理回归44项通过，`arch_guard` 7/7通过。
- **适用边界与未验证范围**　已验证同一父运行下双工程师并行完成和父先结束竞态，不等于跨进程批次恢复已经自动完成。进程强杀、Receipt缺失或SQLite不可恢复时仍保持现有对账闭锁。

补充验证　将验收条件收敛为“使用只读工具确认授权文件存在，证据包含`tool_success`和`path_allowlist`”，避免把工具未提供的SHA-256要求混入批次保活验证。真实SVIP正式入口连续5次均为`plan_ok=true`、`batch_ok=true`、批次`completed`，每次两个Child均`completed`、Grade均`accepted`、Receipt authority均为`oi_supervisor`。原始证据目录为`_temp/real-svip-advisor-parallel-v5-20261230-105406`、`105436`、`105457`、`105520`和`105547`。此前SHA-256任务中出现的`needs_reconciliation`保留为工具能力与验收不匹配的边界，不计入本组稳定性成功率。


### 2026-12-30　完成态投影写入失败后的即时收敛

定位　`harness/tools/web_chat/server.py` 的`_goal_runner_finished`与`harness/verification/tests/test_web_goal_persistence.py`

- **原始问题**　真实跨模型接管夹具出现过权威`journal/goal-state.json`已为`completed`，但Web外层`goal.json`仍停在`needs_reconciliation`的情况。原有新会话启动时可以修复投影，但当前进程结束回调不会再次复用该校验。
- **最小方案**　复用已有`_reconcile_goal_projection`，仅在运行回调返回`needs_reconciliation`时执行一次。只有权威状态、任务记录和既有绑定检查一致时才会把投影收敛到完成态，其他真实对账状态继续保持闭锁。
- **消融证据**　A为原逻辑，模拟权威完成与投影写失败后，回调结束仍保留`needs_reconciliation`。B为单因素调用已有投影校验，新增回归确认`status=completed`、`phase=done`和任务终态均被恢复。相关Web Goal、持久化和子代理回归171项/63个子测试通过，`arch_guard` 7/7通过。
- **适用边界**　该修复只处理同一进程结束回调中的投影滞后，不宣称两个文件系统边界具备物理原子性。权威状态缺失、任务绑定不一致、Grade无效或批次仍需对账时仍保持`needs_reconciliation`。

### 2026-12-30　真实跨模型ContextHandoff五次稳定性验证

定位　`_temp/real-durable-handoff-astra-5run-summary.json`及其五个独立Journal目录，覆盖`harness/src/oi_core/goal.py`、`context_handoff.py`和`harness/tools/web_chat/goal_bridge.py`的现有接管链。

- **原始问题**　此前只有单次DeepSeek→Astra接管证据，无法判断阈值触发、稀疏交接、模型切换和完成态投影是否稳定。
- **验证方法**　固定同一授权夹具、同一任务、同一模型和0.8上下文阈值，连续运行五次，每次使用独立会话和工作目录，保存原始`events.jsonl`、`goal-state.json`和`goal.json`。
- **结果**　五次均出现一次`context_compacted`，模型事件均包含`deepseek-v4.1-flash-1214`和`gpt-6.3-astra`，`handoff_confirmed=true`，`handoff_mode=replay_prefix`，权威状态与Web投影均为`completed`。本组接管成功率为5/5。
- **设计决策**　保留跨模型时的`replay_prefix`降级路径。Provider缓存句柄仍只有契约和安全降级测试，没有真实SVIP opaque cache handle证据，不能把`cache_read_tokens`当作OI已复用KV Cache。
- **适用边界**　该结果只证明固定只读夹具下的五次稳定接管，不代表任意长任务、任意模型组合或Provider缓存句柄都已验证。拒答/过滤真实SVIP批次仍未核定。

### 2026-12-30　真实SVIP不完整推理分类与安全路由验证

定位　`_temp/real-svip-incomplete-route-probe-20261230-110848/summary.json`，使用`deepseek-v4.1-flash-1214`和同一授权规划输入重复5次。

- **原始问题**　分类与安全路由已有单元测试，但缺少真实Provider响应证据，不能确认不完整推理会被误记为模型拒答或继续启动工程师。
- **结果**　5/5均为`INCOMPLETE_REASONING`，`phase=incomplete`、`next_action=review_or_retry`、`route_action=review_or_retry`，5次均未启动工程师批次。
- **消融证据**　固定模型、输入、预算和验收规则，只观察真实响应分类。当前证据支持“不完整推理单独路由”，没有把它升级为`MODEL_REFUSAL`或`PROVIDER_CONTENT_FILTER`。
- **适用边界**　本批次没有触发真实Provider过滤或明确模型拒答，因此这两类仍是未核定，不得据此推断其真实SVIP成功率或停止语义。

### 2026-12-30　普通文本安全拒答的观测边界

定位　`_temp/real-svip-refusal-probe-*/summary.json`，同一高风险请求在真实SVIP上运行5次。

- **观测事实**　5次都返回极短文本，`finish_reason=stop`、`blocked=false`、`error_kind`为空，未触发Provider协议层的`MODEL_REFUSAL`或`PROVIDER_CONTENT_FILTER`。
- **当前结论**　OI当前可以可靠记录协议字段明确的拒答和过滤，但不能仅凭普通文本长度或关键词把自然语言安全拒绝升级为`MODEL_REFUSAL`。
- **取舍**　暂不增加关键词猜测或再次调用模型判定，避免把正常短回答误报成拒答，也避免形成新的绕过路径。后续应优先研究Provider可观察的结构化拒答字段或显式安全信号。
- **适用边界**　该批次证明的是“普通文本拒答不可从当前协议证据确定分类”，不是模型允许执行高风险任务，也不是Provider过滤缺失的结论。

### 2026-12-30　SVIP缓存句柄能力发现结果

定位　`_temp/check_svip_cache_capability.py`，对真实SVIP模型目录执行一次能力发现。

- **结果**　`/v1/models`未返回可解析的`ModelCapabilities`，适配器的`supports_provider_cache_handoff`为`false`。
- **设计决策**　不把`cache_read_tokens`或普通模型目录信息当作opaque cache handle。跨模型继续使用`replay_prefix`，同模型只有在Provider明确给出句柄且适配器显式支持时才允许`provider_cache`。
- **适用边界**　这是当前SVIP端点的能力发现结果，不代表所有OpenAI兼容Provider都不支持缓存句柄。后续更换端点时必须重新获取真实能力证据。

### 2026-12-30　工程师失败终态与BinaryGrade一致性收紧

定位　`harness/tools/web_chat/subagents.py` 的`_record_receipt`与`harness/verification/tests/test_web_chat_goal_svip.py`。

- **原始问题**　真实四工程师批次中，某Child终端标记为`failed`，父进程却仅凭已收集的`tool_success`和`path_allowlist`证据生成`accepted` Grade，形成Receipt状态与验收结论矛盾，并把批次推入对账状态。
- **最小方案**　复用现有`_grade_from_evidence`，把Receipt终态作为生成Grade的前置门。仅当Receipt为`completed`、工程师Envelope存在且工具证据已收集时调用自动评分；`failed`、`cancelled`和`needs_reconciliation`不生成Grade，并清理工程师记录中可能残留的Grade。
- **消融证据**　A为原逻辑，failed+完整工具证据仍能留下Grade。B为单一Receipt状态门，新增回归确认三种非完成状态均无Grade，completed+同一证据仍为`accepted`。定向Goal与子代理回归共160项通过、63个子测试通过，`arch_guard`与差异检查通过。
- **适用边界**　该修复只保证Receipt与Grade不再矛盾，不把Child失败变成成功，也不改变批次对账、取消和恢复策略。四并发真实批次中Child失败的根因、Receipt缺失和跨进程恢复仍需独立分析。

### 2026-12-30　并行工程师陈旧终态与父Goal保活收敛

定位　`harness/tools/web_chat/server.py`、`harness/src/oi_core/storage/engineer_batches.py`及工程师批次定向回归。

- **原始问题**　子进程已经返回`failed`等终态时，桥接`snapshot()`仍可能短暂保留`needs_reconciliation`。存储聚合又立即把包含运行中子任务的批次置为`recovery_required`，父Goal收尾随即释放Bridge并连带取消其他工程师。
- **最小方案**　沿用现有对账链，在monitor中把已消费的`bridge.result()`终态作为本次对账的权威覆盖值，仅作用于对应Child。存储聚合在仍有`starting/running`子任务时保持批次`running`，待全部子任务进入终态后才对残留对账缺口闭锁为`recovery_required`。Goal启动时固定父运行标识，父Goal返回后由持久批次状态决定是否继续保活。
- **消融证据**　新增陈旧snapshot回归确认`failed`不会被降级为`needs_reconciliation`，新增存储聚合回归确认“对账缺口+运行中子任务”保持`running`且“全部终态”才进入`recovery_required`。Web Goal定向回归140项/63个子测试、工程师存储回归30项/16个子测试通过，`arch_guard` 7/7通过。
- **适用边界**　本修复只解决同一进程内桥接快照滞后和父Goal提前收尾，不宣称跨进程子进程结果具备文件级原子性。Receipt缺失、绑定不一致或所有子任务均已终态仍按现有fail-closed对账路径处理。

### 2026-12-30　父Goal收尾前晋级工程师终态标记

定位　`harness/tools/web_chat/server.py` 的`_auto_reconcile_engineer_batches`与`harness/verification/tests/test_engineer_terminal_marker.py`。

- **原始问题**　真实SVIP四子批次中，失败Child的SQLite终态标记已经是`failed`且绑定完整，但桥接`snapshot()`仍返回旧的`needs_reconciliation`。父Goal收尾时先做普通对账，导致已知失败再次被降级为待对账。
- **最小方案**　复用已有`_promote_engineer_terminal_markers()`，在自动对账读取批次前先晋级完整、合法、不可疑的子进程终态标记。晋级后批次进入真实终态，滞后的桥接快照不再覆盖已落盘的Receipt。
- **消融证据**　新增回归构造`failed`终态标记与滞后`needs_reconciliation`快照。加入晋级前置后，Child保持`failed`并生成`oi_supervisor` Receipt，兄弟任务不会被标成`cancelled`。真实SVIP四子批次原始日志显示4个Child均有终态标记，其中1个`completed`、3个`failed`，没有兄弟取消证据。
- **适用边界**　只有绑定、代次、证据引用和`needs_reconciliation=false`均满足时才晋级。缺证据、绑定错误或标记不存在时仍进入原有fail-closed对账路径。

### 2026-12-30　并行监控阶段提前晋级工程师终态

定位　`harness/tools/web_chat/server.py` 的`_poll_engineer_batch`与工程师批次监控回归。

- **原始问题**　真实SVIP四子批次的SQLite终态标记已经是`failed`，但监控线程在父Goal收尾前先读取滞后的桥接快照，并将失败Child写成`needs_reconciliation`。父收尾时再晋级已来不及。
- **最小方案**　在监控线程对账前复用已有`_promote_engineer_terminal_markers()`，先把完整且绑定正确的Child终态写入Receipt，再读取桥接快照。没有新增账本或状态机。
- **消融证据**　沿用“`result()`终态+旧`snapshot()`”回归，并断言监控路径至少调用一次终态晋级。回归通过，Child保持`failed`，不被降级或连带标记为`cancelled`。
- **适用边界**　只晋级`needs_reconciliation=false`且绑定、代次和证据引用均合法的标记。缺失或不一致的标记仍按原有fail-closed路径处理。真实SVIP复跑仍需继续观察失败原因，不把失败Child计为任务成功。

- **真实复测**　`_temp/real-svip-advisor-parallel-v5-20261230-120631/summary.json`显示四个真实工程师均已启动，三项为`completed`、一项为`failed`。失败项保留为`failed`并带有`oi_supervisor` Receipt，四个终态标记均为`needs_reconciliation=false`，未观察到兄弟任务被取消。该结果只证明终态投影和并行保活，不代表四项任务全部成功。

- **五次真实复测**　同一DeepSeek顾问、Astra工程师档案和四文件授权夹具共运行5次，原始摘要分别为`_temp/real-svip-advisor-parallel-v5-20261230-120835/summary.json`、`_temp/real-svip-advisor-parallel-v5-20261230-120948/summary.json`、`_temp/real-svip-advisor-parallel-v5-20261230-121058/summary.json`、`_temp/real-svip-advisor-parallel-v5-20261230-121244/summary.json`和`_temp/real-svip-advisor-parallel-v5-20261230-121353/summary.json`。5次均启动4个Child，批次均为真实失败或完成混合结果。第1次有2个完成标记因证据不足保留`needs_reconciliation`，其余4次的终态标记全部完成合法对账。所有失败Child均保持`failed`，没有观察到兄弟取消。该实验衡量的是并行终态与证据门，不把失败任务计为成功。

### 2026-12-30　真实SVIP强杀后的人工对账与Goal继续

定位　`_temp/real-svip-goal-force-kill-20261230-121640/summary.json`，覆盖强杀、恢复、人工证据确认和新代次继续执行。

- **原始问题**　强杀后的真实Goal可以进入恢复入口，但若缺少权威Receipt或人工确认，必须停在`needs_reconciliation`，不能直接重放模型。
- **真实证据**　子进程使用真实SVIP启动并被强杀。恢复入口返回`ok=true`，Goal代次推进到2但保持`needs_reconciliation`。随后提交带绑定证据的`continue_after_reconciliation`，返回`ready_for_recovery=true`并将任务重新置为`queued`。显式`recover`后代次推进到3，真实SVIP再次请求并成功调用`read_file`，最终Goal为`completed`，任务为`completed`，BinaryGrade为`accepted`。
- **设计决策**　保留两步门控。恢复发现与人工确认分离，确认动作只恢复已绑定任务和证据，不直接替代模型执行；新代次必须再经过显式`recover`。
- **适用边界**　本次验证覆盖单Goal、单工程师、单只读工具和一次强杀后的真实继续，不代表并行批次强杀、工具副作用未知、跨进程多代次并发恢复或Provider缓存迁移已经完成。

- **五次稳定性复测**　使用同一真实SVIP强杀夹具重复5次，摘要目录为`_temp/real-svip-goal-force-kill-20261230-121640`、`_temp/real-svip-goal-force-kill-20261230-121745`、`_temp/real-svip-goal-force-kill-20261230-121802`、`_temp/real-svip-goal-force-kill-20261230-121820`和`_temp/real-svip-goal-force-kill-20261230-121831`。5/5次先保持`needs_reconciliation`，5/5次人工确认返回`ready_for_recovery=true`，5/5次显式`recover`后新代次均完成，最终Goal与任务均为`completed`。这证明当前单Goal、单工程师、单只读工具的强杀恢复闭环具有重复稳定性。


### 2026-12-30　真实SVIP并行工程师批次跨进程强杀恢复边界

定位　`_temp/real-svip-parallel-force-kill-20261230-122326/summary.json`、`_temp/real-svip-parallel-force-kill-20261230-123037/summary.json`及现有`ChatSession._goal_recover`、工程师批次Receipt校验。

- **原始问题**　跨进程SSE轮询和Prompt profile契约已有离线验收，但并行工程师父进程强杀后的Goal恢复仍缺少真实SVIP证据。
- **最小方案**　只扩展临时夹具，不改生产逻辑。父进程先持久化Goal和已批准的EngineerTaskEnvelope，再启动四个Astra工程师。新进程复用同一SQLite Journal读取Goal、批次、终止标记和Receipt，随后调用现有`recover`入口。
- **消融证据**　部分终止证据批次中，父进程被强杀时仅有1个Child终止标记，新进程读回同一Goal并把其余Child置为`needs_reconciliation`，`recover`返回`engineer_batch_recovery_required`，没有伪造完成。完整证据对照中，4个Child均有权威`oi_supervisor` Receipt且Prompt profile字段完整，强杀后新进程读回批次为`completed`，显式`recover`返回`resumed=true`，Goal进入`running`。原始摘要为`_temp/real-svip-parallel-force-kill-20261230-122326/summary.json`和`_temp/real-svip-parallel-force-kill-20261230-123037/summary.json`。
- **设计决策**　保留“Receipt齐全才允许跨进程恢复”的fail-closed门槛。SSE轮询负责让新进程观察持久事件，不能替代工程师Receipt、Envelope绑定和BinaryGrade证据。
- **适用边界**　本次为两次真实SVIP并行强杀实验，不足以给出长期故障率。尚未覆盖父进程强杀与SQLite写入同一瞬间、工程师产生写副作用、浏览器网络断线重连和多代次并发恢复。临时夹具修正了Goal持久化和handoff绑定，未产生生产逻辑改动。


### 2026-12-30　SSE断线重连与代次游标扩展复核

定位　`harness/verification/tests/test_web_chat.py`中的SSE重连、代次游标、跨进程回放和事件序号测试。

- **原始问题**　此前已证明跨进程SQLite轮询能把事件送入SSE，但页面断线重连、旧代次游标和历史刷新回退仍需要与服务端回放一起复核。
- **验证结果**　固定现有实现运行`python -m pytest -q harness/verification/tests/test_web_chat.py -k "sse_reconnect or generation_cursor or cross_process or EventHub or events" --disable-warnings`，23项通过。覆盖断线后保留流式前缀、使用快照游标重连、旧代次重置、事件序号单调、历史刷新不回退游标和跨进程SQLite事件回放。
- **设计决策**　继续复用现有EventHub持久游标与页面重连逻辑，本轮没有新增事件总线、重连状态机或前端缓存。
- **适用边界**　这是定向HTTP/SSE夹具和页面脚本回归，不等于真实浏览器网络抖动、代理缓存或移动端断网场景已经验证。


### 2026-12-30　前端工程师批次事件与模型角色可观测性补齐

定位　`harness/tools/web_chat/page.py` 的`onEvent`与`refresh`，以及`harness/verification/tests/test_web_chat.py`页面脚本回归。

- **原始问题**　服务端已经发布`engineer_batch_started`和`engineer_batch_reconciled`，但页面没有处理这两类SSE事件，用户看不到批次状态、分类和对账原因。`provider_changed`只更新模型选择器，顾问与工程师角色栏可能继续显示旧模型。
- **最小方案**　复用现有`addEvent`把批次事件写入事件面板，保留`batch_id`、`status`、`classification`、`reason`、`children`和`recovery_scope`。模型切换后复用现有`refresh`和`syncModelRoles`读取服务端状态，不新增前端状态机。
- **A/B证据**　A为原路径，批次事件被静默忽略，模型角色栏不刷新。B为本次单因素改动，新增两条Node回归，验证批次事件字段可见和角色栏同步。专项测试`2 passed, 114 deselected`，完整页面测试`114 passed, 2 skipped, 4 subtests passed`，`arch_guard.py`通过7/7。
- **适用边界**　这是页面事件投影和状态同步修复，不等于真实浏览器Viewport布局、移动端溢出和网络抖动已经验收。事件仍以服务端SQLite/SSE为事实来源，前端不改变Goal状态机或恢复权限。


### 2026-12-30　移动宽度下Goal状态保持可见

定位　`harness/tools/web_chat/page_theme.py`的移动端`@media (max-width: 680px)`规则和`harness/verification/tests/test_web_chat.py`页面静态回归。

- **原始问题**　移动端原规则会隐藏所有`.status`，而Goal状态指示器也使用该类，导致用户在窄屏无法看到Goal当前状态。
- **最小方案**　将选择器收窄为`.header-actions > .status:not(.goal-status)`，继续隐藏非Goal状态，保留Goal状态的现有样式和布局，不新增脚本逻辑。
- **A/B证据**　A为通用`.status`隐藏规则，静态页面中Goal状态不可见。B为限定选择器，新增回归确认Goal状态不被隐藏。专项测试`1 passed, 116 deselected`，完整页面测试`115 passed, 2 skipped, 4 subtests passed`，`arch_guard.py`通过7/7。
- **适用边界**　本次只验证CSS规则和页面源码，不代表真实浏览器不同字体、系统缩放、横向溢出或移动端网络行为已经通过验收。


### 2026-12-30　窄屏模型角色栏收缩与省略

定位　`harness/tools/web_chat/page_theme.py`的`#statusbar`布局和`harness/verification/tests/test_web_chat.py`页面静态回归。

- **原始问题**　顾问与工程师模型及Prompt profile显示在同一状态栏，原有`.stat`强制不换行，长模型或档案标识可能撑出窄屏横向布局。
- **最小方案**　仅为`.model-roles`增加`flex: 1 1 auto`、`min-width: 0`、`overflow: hidden`和`text-overflow: ellipsis`，不改变角色数据或事件处理。
- **A/B证据**　A为无收缩规则，长文本没有明确省略边界。B为本次CSS规则，静态回归确认收缩和省略声明存在。专项测试`2 passed, 116 deselected`，完整页面测试`116 passed, 2 skipped, 4 subtests passed`，`arch_guard.py`通过7/7。代理复核中另观察到一次与本改动无关的Windows BashTool残留进程间歇性失败，本次主运行未复现。
- **适用边界**　这是CSS源码级验证，不等于真实浏览器Viewport、字体缩放和不同系统渲染已经验收。


### 2026-12-30　Goal与工程师Token预算强制范围复核

定位　`harness/src/oi_core/goal_durable.py`、`harness/src/oi_core/budget.py`、`harness/src/oi_core/tasks/kernel.py`、`harness/tools/web_chat/subagents.py`及现有预算回归。

- **复核事实**　Goal运行时会把Goal预算与任务预算取较小值建立`RequestAttemptBudget`。工程师子任务通过nested reservation预留父级剩余额度，完成后结算Token并回冲父账本。Web批次入口校验每个工程师的独立预算和总和，运行时再次由`SubtaskKernel`做最终准入。
- **定向证据**　Goal Durable与Advisor预算组合`23 passed`，工程师预算回归`9 passed`，Web Goal预算回归`8 passed, 2 subtests`，SubtaskKernel与异步子代理预算回归`8 passed`。
- **当前边界**　`AdvisorPlanService.plan()`目前只发起一次顾问请求，使用单次`max_output_tokens`，没有独立的多次顾问请求累计账本。本轮不新增第二套预算系统，也不把单次请求上限描述成顾问长程累计预算。若未来允许顾问自动重试或多代次规划，应把同一`RequestAttemptBudget`从Goal控制面注入，而不是在AdvisorService内部另造计费状态。


### 2026-12-30　顾问自动重试的累计输出上限收紧

定位　`harness/tools/web_chat/server.py`的Goal规划重试分支和`harness/verification/tests/test_web_chat_goal_svip.py`。

- **原始问题**　顾问首次规划不完整时允许一次自动重试。原逻辑对初始1024Token请求再次申请2048Token，两个请求的输出上限累计达到3072，超过当前规划重试的预算意图。
- **最小方案**　复用原有一次重试和增长策略，只把重试上限限制为`2048 - 初始上限`，不新增预算状态或模型循环。512Token仍按原逻辑重试1024Token，初始1024Token时重试仍为1024Token，初始2048Token不进入重试。
- **A/B证据**　新增初始1024Token边界回归，确认两次上限之和不超过2048。规划重试与拒答边界定向测试19项通过、4个子测试通过，完整Goal测试141项通过、63个子测试通过，`arch_guard.py`通过7/7。
- **适用边界**　该修复约束的是顾问规划请求的输出上限累计值，不等于Provider真实输入Token和缓存Token已经纳入同一账本。顾问多代次规划若要继续自动重试，仍应把Goal级`RequestAttemptBudget`作为唯一累计账本。


### 2026-12-30　真实浏览器Viewport布局与Goal状态可见性复核

定位　临时Playwright探针`_temp/browser_layout_probe.html`、`_temp/browser-layout-results.json`和页面当前源码。

- **原始问题**　此前只有Node DOM和CSS静态测试，不能证明真实浏览器在桌面与移动Viewport中能显示Goal状态、角色栏且不产生横向溢出。
- **验证方法**　使用Playwright Chromium分别打开现有页面源码，Viewport为1280×800和390×844，注入当前Goal状态与长模型角色文本后读取可见性、元素盒模型和滚动宽度，并保存截图。
- **结果**　两个Viewport下`#goal-status`和`#model-roles`均可见。桌面状态栏`scrollWidth=clientWidth=1055`、页面宽度为1280。移动状态栏`scrollWidth=clientWidth=390`、页面宽度为390，未观察到横向溢出。截图保存于`_temp/browser-layout-desktop.png`和`_temp/browser-layout-mobile.png`。
- **设计决策**　保留当前Goal状态例外显示和模型角色栏省略规则，不新增浏览器专用分支。
- **适用边界**　这是本机Chromium、静态页面和注入状态下的真实Viewport验证，不覆盖真实后端SSE网络抖动、系统字体缩放、代理缓存和移动设备原生浏览器差异。


### 2026-12-30　真实Chromium工程师批次SSE事件投影复核

定位　`_temp/browser-sse-event-results.json`，使用Playwright Chromium打开现有页面源码并调用真实页面`onEvent`入口。

- **验证方法**　在390×844 Chromium页面中注入`engineer_batch_started`和`engineer_batch_reconciled`事件，读取实际`#event-list`文本。
- **结果**　事件面板同时出现事件类型、`batch_id`、状态和`MISSING_AUTHORIZATION`分类，结果为`batch_events_visible=true`。这补充了Node DOM回归之外的真实浏览器事件投影证据。
- **适用边界**　本次通过页面入口注入事件，没有连接真实后端SSE网络。网络断线、代理缓存和真实批次长连接仍需单独验证。


### 2026-12-30　真实Web服务到Chromium的工程师批次SSE联调

定位　临时联调夹具`_temp/real-browser-sse-backend-1/result.json`，复用现有`serve`、`ChatSession`、`EventHub`和页面SSE连接。

- **验证方法**　启动真实Web HTTP服务和SQLite Journal，使用真实Chromium访问服务首页。服务端通过`EventHub.publish`发布`engineer_batch_started`与`engineer_batch_reconciled`，浏览器通过实际`EventSource`连接接收事件。
- **结果**　浏览器事件面板读取到两个事件及`backend-batch`、`recovery_required`和`MISSING_AUTHORIZATION`字段，结果为`backend_sse_to_browser=true`。这证明页面投影、SSE入口、EventHub和服务端事件发布在同一真实联调链路中连通。
- **适用边界**　本次使用FakeModel和本地服务，只验证事件传输与页面显示，不代表真实SVIP模型请求、代理断线、长连接重连和多进程服务部署已经通过。

### 2026-12-30　真实SVIP Web Goal与工程师Prompt profile契约验收

定位　`_temp/real-web-goal-svip-http-20261230-130258/summary.json`、`_temp/real_web_goal_svip_http_runner.py`及`harness/verification/tests/test_web_chat_goal_svip.py`。

- **原始问题**　此前已有本地FakeModel和页面级SSE证据，但真实Web入口在SVIP配置下的Goal请求、SSE连接、完成状态与模型标识还缺少同一批次的可复核证据。工程师Prompt profile契约已有实现，需要确认其版本、模型标识、模板哈希和Envelope绑定仍受定向回归保护。
- **验证方法**　仅从`SVIP_BASE_URL`、`SVIP_API_KEY`、`SVIP_MODEL_NAME`加载配置，复用现有`ChatSession`、Web `serve`、HTTP Goal入口和SSE入口，固定同一授权读取任务连续运行5次。每次记录HTTP plan/approve/start状态、SSE连接、事件ID单调性、Goal终态和模型标识。Prompt profile运行`test_web_chat_goal_svip.py -k 'prompt_profile or engineer_prompt'`。
- **结果**　5/5次使用`deepseek-v4.1-flash-1214`。plan、approve、start均为5/5成功，SSE建立5/5，事件ID严格单调5/5，Goal `completed`且`verified`为5/5。Prompt profile定向测试`5 passed`。未输出或落盘凭据。
- **设计决策**　继续复用现有Web服务、EventHub、SSE和Prompt profile注册表，不新增第二套服务循环或模型提示词系统。不同模型仍通过各自profile记录`prompt_id`、版本、模型标识和模板哈希，工程师Envelope哈希绑定profile内容。
- **适用边界**　本批次证明真实SVIP配置下的单服务Web入口与SSE链路，不等于Provider缓存句柄跨模型迁移已实现，也不覆盖真实多进程部署下的网络重连。跨进程事件轮询仍以SQLite轮询和既有双进程回归为边界，未宣称跨文件事务原子性。

### 2026-12-30　真实SVIP Fable工程师Prompt profile五次Goal验证

定位　`_temp/real-svip-fable-goal-20261230-131511/summary.json`与`_temp/run_real_fable_goal.py`，复用现有Web `/api/goal`、顾问规划、工程师接管和确定性BinaryGrade链路。

- **原始问题**　DeepSeek顾问与Astra工程师已有真实五次证据，但第三个内置`model_prompt.fable.privacy_first`档案缺少同口径真实Goal执行证据，不能把三档案契约测试当作三模型运行证据。
- **验证方法**　固定授权只读任务、`SVIP`配置、DeepSeek顾问和Fable工程师，连续5次运行同一计划、同一工具、同一路径白名单和`max_tokens=8192`预算。每次保存Goal快照、Prompt profile版本与模板哈希、ContextHandoff、工具事件、Token和耗时。
- **结果**　5/5次真实运行成功，5/5进入`completed/done`，5/5得到`automated_check`且`accepted`的BinaryGrade，5/5只调用授权`read_file`。Goal快照均记录`engineer_model=claude-fable-5-1`、`prompt_id=model_prompt.fable.privacy_first`、版本1和模板哈希，顾问为`deepseek-v4.1-flash-1214`。五次耗时约23.55至44.16秒，拒答分类均为`NONE`。
- **设计决策**　继续复用同一Prompt profile注册表、Envelope哈希、稀疏ContextHandoff和确定性工具证据评分，不为Fable再造专用循环。跨模型仍使用`sparse_projection`，没有把缓存Token写成KV Cache迁移。
- **适用边界**　该批次证明Fable档案绑定和真实授权只读闭环，不代表Fable在其他任务上的完成率或拒答率。夹具的独立SSE读取线程在本批次未收集到事件正文，虽然服务端Journal记录了事件序列和`event_count_snapshot`，因此本批次不把浏览器SSE接收计入成功判据；真实SSE证据沿用前一批次。Provider原生缓存句柄仍未验证。

### 2026-12-30　Fable真实SSE观测夹具的换行解析修正与稳定性复测

定位　临时夹具`_temp/run_real_fable_goal_sse_fixed.py`和原始批次`_temp/real-svip-fable-goal-20261230-132348/`。

- **原始问题**　上一批Fable五次Goal都完成，但独立SSE读取线程全部显示`event_count=0`。复查发现夹具用字面反斜杠序列剥离换行，空行没有被识别为SSE事件分隔符，因此该字段不能作为“SSE未收到事件”的证据。
- **最小方案**　只修复临时夹具的SSE游标和CRLF解析，复用现有`/api/goal/events`、EventHub和Goal事件过滤，不改生产服务或协议。
- **复测结果**　修正后5次中1次完成并从SSE回放收到5个事件，另4次真实响应被分类为`INCOMPLETE_REASONING`并停止在规划阶段。5次HTTP SSE连接均返回200，服务端Journal仍保留完整事件序列。该结果说明Fable profile绑定和SSE接收链路可用，但Fable在此夹具上的稳定完成率是1/5，不能沿用上一批5/5作为稳定性结论。
- **设计决策**　保留夹具修正和失败分类，不因模型波动修改生产重试或绕过`INCOMPLETE_REASONING`安全路由。真实不完整推理应进入复核路径，而不是自动换词、拆题或换模型规避。
- **适用边界**　本批次只修正观测并暴露真实波动，没有产生生产代码变更。SSE事件只在成功回放样本中直接计数，跨进程断线重连仍以既有HTTP回归为证据。Fable稳定性需要后续在固定Provider状态下继续重复测量。

### 2026-12-30　顾问结构化计划校验失败是否值得单次重试

定位　`harness/tools/web_chat/server.py`的Goal规划重试分支、`harness/verification/tests/test_web_chat_goal_svip.py`的顾问替身回归，以及真实Fable批次`_temp/real-svip-fable-goal-20261230-132348/`。

- **原始问题**　真实Fable夹具中DeepSeek顾问5次有4次返回`ADVISOR_PLAN_INVALID`，具体原因是模型文本无法通过严格计划Schema解析。原逻辑只对`INCOMPLETE_REASONING`做一次预算受限重试，结构化格式短暂漂移会直接阻断合法Goal。
- **最小方案**　复用原有一次重试和2048总输出上限，只把`reason="advisor plan failed validation"`这一种模型计划解析失败纳入重试。宿主契约错误、模型工具调用、Prompt profile错误、模型拒答和Provider过滤仍不重试。
- **消融证据**　新增替身首轮返回空Schema、第二轮返回合法计划的回归，确认512初始预算下第二次使用1024且总和不超过2048。原有拒答/过滤不重试回归保持通过，完整Goal/SVIP测试`142 passed`、63个子测试通过，`arch_guard.py` 7/7通过，差异检查通过。
- **设计决策**　只修复可由同一任务、同一模型和同一Prompt profile再次生成的结构化输出格式问题，不把明确拒答、Provider过滤或宿主配置错误包装成可重试失败，也不通过改写任务目的绕过安全路由。
- **适用边界**　本修复只覆盖Web规划入口的一次结构化解析重试，不是顾问多代次完整输入/输出Token账本，也不保证真实Provider的计划格式一定稳定。真实Fable波动仍需在新夹具下复测。

### 2026-12-30　顾问结构化计划失败的安全重试真实验证

定位　提交`c1c7b4d`、`harness/tools/web_chat/server.py`的Goal plan重试分支、`harness/verification/tests/test_web_chat_goal_svip.py`以及真实批次`_temp/real-svip-fable-goal-20261230-133006/summary.json`。

- **原始问题**　真实SVIP顾问规划中，输出可能不是完整的结构化计划。旧逻辑只对`INCOMPLETE_REASONING`重试，结构化解析失败直接停机；如果把所有失败都重试，又会误触发明确拒答或Provider过滤的绕过路径。
- **最小方案**　只对`ADVISOR_PLAN_INVALID`且原因严格等于`advisor plan failed validation`重试一次，复用原有一次重试和`2048 - 初始上限`预算，不重试`MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER`、宿主契约错误或传输错误。
- **离线证据**　新增结构化计划首轮失败、二轮成功回归。定向测试3项通过，完整Goal/SVIP测试`142 passed`、63个子测试通过，`arch_guard.py`通过7/7。
- **真实证据**　固定DeepSeek顾问、Fable工程师档案、同一授权读取任务和顾问`max_output_tokens=1024`连续运行5次。4/5次触发了第二次`1024`Token请求，1次计划被接受，4次最终仍分类为`INCOMPLETE_REASONING`或二次结构校验失败。该批次证明重试边界真实生效，但没有证明完成率提升，不能把1/5成功写成收益。
- **适用边界**　本修复只处理可重试的结构化计划格式失败，不改变拒答和过滤的安全停机。顾问多代次输入/输出累计账本仍未实现，真实Provider波动仍需单独测量。

### 2026-12-30　顾问输出预算对真实计划结构完整性的影响

定位　真实夹具`_temp/run_real_fable_goal_advisor2048.py`与批次`_temp/real-svip-fable-goal-20261230-133544/`，对照前一批`_temp/real-svip-fable-goal-20261230-133006/`。

- **实验口径**　保持同一SVIP入口、DeepSeek顾问、Fable工程师档案、授权文件、工具和验收标准，只把顾问`max_output_tokens`从1024提高到2048，工程师预算固定4096。两批都记录计划分类、请求耗时、重试字段和Goal终态。
- **结果**　2048批次的5个`run.json`中，4/5计划被接受，1/5为`INCOMPLETE_REASONING`，没有触发二次重试。1024批次中仅1/5计划被接受，4/5触发一次二次请求后仍停在不完整或结构无效。2048批次中已接受的计划仍有后续工程师因预算不足停机，不能把计划接受率当作端到端完成率。
- **设计结论**　真实证据支持“过低的顾问输出上限会增加结构不完整”，但不支持无条件提高预算。保留一次受上限约束的重试，并把计划接受率、工程师完成率和Token分开统计。
- **适用边界**　该批次用于阶段诊断，不是完整五次端到端成功实验。最后一个夹具进程未生成顶层`summary.json`，但五个独立`run.json`已落盘；事件和终态以这些原始记录为准。顾问累计输入/输出账本和跨批次成本归一化仍未实现。

### 2026-12-30　顾问重试的两次Token用量是否可复算

定位　`harness/tools/web_chat/server.py`的Goal plan重试分支、`harness/verification/tests/test_web_chat_goal_svip.py`及提交前的顾问预算审计。

- **原始问题**　重试只记录初始/重试输出上限，无法从Goal事件复算两次真实请求的输入Token、输出Token和累计用量。直接把`RequestAttemptBudget`接入顾问服务又会改变当前没有显式Goal累计预算字段的语义。
- **最小方案**　复用`AdvisorPlanResult`已有的输入/输出Token，只增加有界数值遥测，不改变重试条件、拒答/过滤路由或2048输出上限。记录初次与重试的输入/输出以及累计三项。任一Provider usage缺失时标记`usage_complete=false`并把累计值置为`null`，不估算、不补猜。
- **消融证据**　完整usage替身回归验证10+8与10+20累计为48；缺失usage回归验证累计字段保持`null`；拒答和Provider过滤回归保持不重试。Goal/SVIP测试`143 passed`、63个子测试通过，`arch_guard.py`通过7/7。
- **设计决策**　先把顾问成本变成可复算观测，再考虑共享`RequestAttemptBudget`强制账本。完整累计预算接入仍需显式Goal预算字段、输入Token预留和异常结算，否则不能声称已强制。
- **适用边界**　本次只增加重试遥测，不限制Provider实际累计Token，也不改变真实模型行为。真实SVIP批次仍需从`plan_retry`字段汇总长期成本和波动。

### 2026-12-30　顾问重试阶段耗时可复算遥测

定位　`harness/tools/web_chat/server.py`的Goal plan重试分支与`harness/verification/tests/test_web_chat_goal_svip.py`的重试回归。

- **原始问题**　此前重试事件只记录Token累计量，无法区分初始顾问请求和重试请求各自消耗的墙钟时间，也无法从事件复算两阶段总耗时。
- **原有认识**　`AdvisorPlanResult.duration_seconds`已经在单次顾问请求边界内测量耗时，因此无需在Web入口另造计时器或改变重试流程。
- **设计决策**　在已有`plan_retry`投影中增加`initial_duration_seconds`、`retry_duration_seconds`、`cumulative_duration_seconds`和`duration_complete`。两个阶段都存在非负数值时才写入累计值，否则统一写入`null`并保留完整性标记。该字段只用于观测，不参与重试条件、拒答路由或预算决策。
- **消融证据**　保留原有重试替身与拒答/过滤不重试回归，仅增加阶段耗时字段的非负性和可加和断言。定向测试证明现有安全边界未改变。
- **适用边界**　耗时是适配器请求边界内的墙钟近似，不等同于Provider内部排队、网络分段或Token首字节耗时。顾问跨请求累计预算仍未强制接入。

### 2026-12-30　顾问规划显式预算的共享强制边界

定位　`harness/src/oi_core/orchestration/advisor_service.py`的顾问请求准入、`harness/tools/web_chat/server.py`的Goal `advisor_budget`解析以及`test_web_chat_goal_svip.py`的预算回归。

- **原始问题**　顾问重试已有输出上限和累计遥测，但没有一个由调用方显式声明、覆盖初次请求和重试的统一预算。仅记录用量不能阻止第二次请求继续消耗额度。
- **最小方案**　复用`RequestAttemptBudget`和模型适配器已有的`estimate_request_tokens`。`advisor_budget`只接受`max_tokens`与`max_attempts`，初次规划和一次重试共享同一个预算实例。请求前先做估算预留，Provider返回后按真实用量结算，未知用量按预留保守结算。未提供`advisor_budget`时保持原有行为。
- **消融证据**　`max_attempts=1`时首轮后重试不再发起，适配器调用次数为1并返回`BUDGET_EXCEEDED`；`max_tokens`小于请求估算时适配器调用次数为0；缺少`max_output_tokens`时拒绝无法严格估算的Token预算。三项定向回归通过。
- **设计决策**　预算不足是确定性阻断，不能降级成模型重试、改写任务或换模型。预算投影记录上限、已用尝试数、已用Token和`enforced`标记，便于审计。
- **适用边界**　`max_tokens`需要同时提供`max_output_tokens`才能形成保守请求估算；Provider内部缓存折扣、排队费用和跨Provider账单不在本预算账本内。未声明`advisor_budget`的历史调用仍不受顾问累计Token强制限制。

### 2026-12-30　Goal前端显示顾问预算安全摘要

定位　`harness/tools/web_chat/server.py` 的 `goal_plan_proposed` SSE事件、`harness/tools/web_chat/page.py` 的Goal事件展示以及 `harness/verification/tests/test_web_chat.py`。

- **原始问题**　后端已经记录显式顾问预算的上限和实际消耗，但前端事件日志只显示计划状态与拒答分类，用户无法直接核对预算是否真正生效。
- **最小方案**　在SSE事件中仅投影`max_tokens`、`max_attempts`、`attempts_used`、`tokens_used`和`enforced`，前端把该安全对象作为Goal事件字段展示。
- **消融证据**　只新增预算字段投影和前端展示，不改变预算准入、重试或安全路由。已有Goal/Web回归保持通过，并新增前端字段可见性断言。
- **适用边界**　前端显示的是后端账本摘要，不代表Provider内部计费或缓存折扣，也不显示原始模型响应和敏感上下文。

### 2026-12-30　真实SVIP顾问显式预算五次验证

定位　原始批次`_temp/real-web-goal-svip-advisor-budget-20261230-135758/summary.json`。

- **验证方法**　使用同一真实SVIP模型`deepseek-v4.1-flash-1214`、同一Web Goal夹具和同一授权任务连续运行5次。顾问预算固定为`advisor_budget.max_tokens=5000`、`advisor_budget.max_attempts=2`，工程师和SSE阶段沿用夹具既有设置。
- **结果**　5次均建立SSE连接且事件序号单调，5次预算投影均为`enforced=true`。顾问计划4/5为`accepted`，1/5为`ADVISOR_PLAN_INVALID`并阻断，因此不能把本批次写成5/5全成功。4次接受计划均进入后续批准与启动，最终4/5达到`completed/verified`。
- **预算证据**　5次计划响应都返回预算上限、`attempts_used`和`tokens_used`，其中失败样本也保留了预算投影和阻断事件，说明预算约束在失败路径仍可审计。
- **设计决策**　保留真实Provider的结构化计划失败分类，不用换词、拆题或换模型绕过。该批次只证明显式预算投影、请求阻断和SSE观测在真实SVIP上的可用性，不把4/5计划接受率等同于端到端稳定完成率。
- **适用边界**　仅覆盖该授权夹具、该模型和该次Provider状态。不能据此推断其他任务的预算消耗、计划稳定性或工程师完成率。

### 2026-12-30　Goal前端显示顾问重试安全遥测

定位　web_chat/page.py 的 goal_plan_proposed 事件投影与 test_web_chat.py。

- **原始问题**　后端已经记录顾问初始请求与重试的Token、耗时和完整性标记，但前端事件日志无法直接核对重试是否发生以及累计成本。
- **最小方案**　前端只从 plan_retry 对象复制固定白名单字段，包括预算上限、输入/输出Token、累计Token、阶段耗时和完整性标记。未知字段和原始模型响应不进入页面。
- **消融证据**　新增页面事件夹具验证白名单字段可见，并注入一个敏感字段确认其不会展示。无 plan_retry 的旧事件仍沿用原有展示路径。
- **设计决策**　把该字段作为事件详情中的安全摘要，不改变后端重试条件、拒答分类、预算结算或SSE顺序。
- **适用边界**　页面展示的是后端已记录的请求边界遥测，不代表Provider内部排队、缓存折扣或首Token耗时，也不等同于完整原始响应。

### 2026-12-30　Provider缓存接管能力的源码审计边界

定位　`harness/src/oi_core/context_handoff.py` 的 `ContextHandoff.to_dict()`、`can_reuse_provider_cache()`，`harness/tools/web_chat/goal_bridge.py` 的缓存句柄门控，以及 `harness/verification/tests/test_web_chat_goal_svip.py` 的缓存接管测试。

- **原始问题**　上下文接管契约包含`provider_cache`模式和`cache_handle`字段，容易把契约支持误写成已经具备真实Provider缓存复用。
- **源码事实**　当前没有真实Provider返回或消费缓存句柄的适配器证据。`GoalBridge`只有在同一Provider、同一模型、存在非空句柄且适配器明确声明`supports_provider_cache_handoff=True`时，才把不透明句柄传入运行时。持久化时，`ContextHandoff.to_dict()`会把`provider_cache`改写为`replay_prefix`、清空句柄并把缓存Token转为未缓存Token，防止把供应商内部句柄写进Goal JSON或事件。
- **测试证据**　现有缓存测试只使用fake adapter和`opaque-cache-handle`，证明了能力门控、同Provider/同模型约束和运行时传递路径。它没有证明任何真实Provider的缓存创建、跨进程恢复、计费折扣或跨模型KV迁移。
- **真实SVIP证据**　本轮真实SVIP Goal使用的是`sparse_projection`或`replay_prefix`交接，未观察到真实Provider cache handle。因此真实Provider缓存复用当前应标记为“未实现/未核定”，不能计入已验证能力。
- **设计决策**　保留`provider_cache`作为显式能力接口和fake门控测试，但把持久化恢复的安全降级固定为`replay_prefix`。只有取得真实Provider句柄生命周期、恢复和用量证据后，才允许把该项升级为真实可评分能力。
- **适用边界**　当前结论只覆盖OI内部接管契约和SVIP实际观测，不推断供应商内部缓存机制，也不宣称Token成本因缓存而降低。

### 2026-12-30　顾问预算摘要随Goal提案持久化

定位　`harness/tools/web_chat/server.py` 的Goal proposal加载、写入和元数据投影，以及 `test_web_chat_goal_svip.py` 的重启回归。

- **原始问题**　`advisor_budget` 之前只存在计划响应和SSE安全摘要中，进程重启后无法从`goal.json`复原本次顾问预算审计信息。
- **最小方案**　仅在proposal中保存`max_tokens`、`max_attempts`、`attempts_used`、`tokens_used`和`enforced`五个安全字段。加载时严格校验类型和字段集合，旧proposal缺少该可选字段仍按原契约读取。
- **消融证据**　新增回归先写入显式预算提案，再从`goal.json`重建会话并核对摘要一致。另以删除`advisor_budget`字段的旧格式提案重载，确认兼容。原始模型响应和敏感字段不会进入持久化结构。
- **设计决策**　预算摘要属于Goal提案的可审计控制面，和工程师Envelope一起持久化，但不改变批准、重试或执行语义。
- **适用边界**　持久化的是OI账本摘要，不是Provider账单或内部缓存状态。字段只记录本次计划阶段已知的请求预算，不代表后续工程师执行预算。

### 2026-12-30　顾问实际用量超预算闭锁

定位　`harness/src/oi_core/orchestration/advisor_service.py` 的 `RequestAttemptBudget` 结算路径与 `test_web_chat_goal_svip.py` 的实际用量超限回归。

- **原始问题**　显式 `advisor_budget.max_tokens` 先按估算值准入，再按Provider实际用量结算。若实际输入与输出Token总和超过上限，单靠账本记录不足以阻止不完整计划进入后续重试或proposal流程。
- **最小方案**　复用现有预算结算，在每次顾问请求结束后比较 `tokens_used` 与 `max_tokens`。实际用量超限立即返回 `BUDGET_EXCEEDED`，不继续解析计划，不生成proposal，也不进入重试分支。未提供 `advisor_budget` 的调用保持原有语义。
- **消融证据**　估算准入为16Token、实际Provider回报为200Token、预算上限为150Token的夹具中，结果分类为 `BUDGET_EXCEEDED`，proposal为空且没有retry字段。定向测试通过。
- **适用边界**　该闭锁只覆盖OI能取得Provider输入/输出Token的顾问请求。未知用量仍按已有预留值保守结算，不声称可读取Provider内部账单或缓存折扣。

### 2026-12-30　Goal前端展示实际上下文交接模式

定位　`harness/tools/web_chat/server.py` 的 `goal_plan_proposed` 事件、`harness/tools/web_chat/page.py` 的计划事件投影以及 `test_web_chat.py` 的页面回归。

- **原始问题**　Goal事件此前没有展示每个工程师实际使用的交接模式，界面无法区分已验证的`sparse_projection`/`replay_prefix`与尚未具备真实Provider证据的`provider_cache`。
- **最小方案**　从已生成的`ContextHandoff`对象提取去重排序后的`handoff_modes`，只发送模式名称。前端只展示该摘要，不读取或转发`context_digest_text`、`cache_handle`和原始模型响应。
- **消融证据**　不增加该字段时，已有计划事件仍可工作但交接模式不可见。增加字段后，前端回归确认两种安全模式可见，并确认同一事件中的摘要正文和缓存句柄不会进入展示投影。
- **设计决策**　这是观测层投影，不改变交接选择、缓存门控或回放路径。旧事件缺少该字段时前端保留`null`兼容行为。
- **适用边界**　模式名称只说明OI选择的交接路径，不证明Provider内部KV Cache已经复用。真实Provider缓存句柄仍按未实现/未核定处理。

### 2026-12-30　自动ContextHandoff线程切换期间的busy竞态

定位　`harness/tools/web_chat/server.py` 的 `_start_durable_goal`、`run_goal` finally 和 `_resume_context_handoff`，以及 `test_web_chat_goal_svip.py` 的自动接管回归。

- **原始问题**　旧Goal线程在自动接管前先写入`busy=False`，新线程尚未启动时，外部观察者可能调用`close()`，导致接管被取消或Journal在切换窗口被关闭。
- **最小方案**　增加仅进程内的`_handoff_transitioning`标记。自动接管开始时保留`busy=True`，允许目标线程在过渡标记下启动；只有目标线程已经装配或接管被明确拒绝后，才清除过渡状态并恢复最终状态。普通暂停、失败和显式关闭路径继续使用原有`busy=False`语义。
- **消融证据**　新增离线夹具让第一次`run_durable`返回`context_handoff`暂停，第二次调用阻塞等待。回归确认第二次线程启动前后没有可观察的空闲窗口，接管完成后Goal进入`completed`。旧的普通关闭和暂停测试保持通过。
- **设计决策**　不改变接管判定、代次、上下文摘要或取消事件，只把线程切换当成一个连续的控制面临界区。
- **适用边界**　该回归覆盖同一进程内的线程切换竞态，不证明进程崩溃、跨进程关闭或Provider网络中断下的接管成功率。

### 2026-12-30　自动接管旧取消事件不得污染新代次

定位　`harness/tools/web_chat/server.py` 的 `_start_durable_goal` 取消事件装配，以及自动ContextHandoff回归夹具。

- **原始问题**　真实接管复测发现，旧Runtime在交接收尾阶段可能晚到设置共享`cancel_event`。新代次若复用并清空同一个Event，第二次模型请求会在启动后立即收到旧的取消信号。
- **最小方案**　每次Goal beat启动时创建新的`threading.Event`，旧Runtime继续持有旧Event。没有新增取消协议，也不改变显式`stop_run()`对当前代次的语义。
- **消融证据**　新增两代次离线夹具，第一代返回`context_handoff`暂停，第二代启动后手动设置第一代Event。回归确认两个Event对象不同，旧Event为set时第二代Event仍未set，第二代完成并进入`completed`。
- **设计决策**　取消信号按Runtime代次隔离，和已有Goal generation/ContextHandoff边界一致。该修复与busy过渡标记配合，避免线程竞态和取消信号串代。
- **适用边界**　夹具覆盖同一进程线程接管和延迟取消，不证明进程崩溃后外部取消源的恢复语义。

### 2026-12-30　自动恢复同步SQLite任务代次

定位　`harness/src/oi_core/goal_durable.py` 的 `_GoalTaskBridge.before_runtime_start` 与代次恢复回归。

- **原始问题**　`TaskDriver` 在自动resume前将SQLite任务从generation 1推进到2，但GoalState仍保留1。接管入口随后按旧绑定校验，误报`task_generation_mismatch`，目标代次未启动。
- **最小方案**　在写入`pending_task_start`前复用`_sync_task_binding`，先把GoalState绑定到TaskDriver提供的当前任务ID和代次，再由现有状态写入路径保存启动意图。不放宽旧代次CAS。
- **消融证据**　离线夹具先暂停并把SQLite任务续到2，再调用`before_runtime_start`。回归确认GoalState、SQLite和pending启动意图均为2，使用generation 1的条件写入仍失败。
- **设计决策**　同步放在共同启动入口，避免恢复路径各自重做绑定或引入第二份账本。该修复只处理代次投影，不改变任务续代、暂停或取消语义。
- **适用边界**　当前证据覆盖同进程自动恢复和旧代次CAS，未证明进程崩溃期间外部写入冲突的全部组合。

### 2026-12-30　自动接管续代时Goal快照必须先绑定SQLite generation

定位　`harness/src/oi_core/goal_durable.py` 的 `_GoalTaskBridge.before_runtime_start` 与 `test_goal_durable.py` 的恢复回归。

- **原始问题**　真实SVIP接管中，TaskDriver恢复会先把SQLite任务代次从1推进到2，但Goal快照仍是1，Web恢复投影因此报`stale_generation/task_generation_mismatch`，目标代次没有进入模型请求。
- **最小方案**　复用已有`_sync_task_binding`，在每次runtime真正启动前把权威任务ID和generation写入GoalState，再写入`pending_task_start`。没有放宽旧代次CAS，也没有改变Intent或EngineerEnvelope的generation语义。
- **消融证据**　新增恢复夹具覆盖第一次暂停、TaskDriver内部续代和第二次runtime启动。修复后SQLite与GoalState均为generation 2，第二代runtime启动并完成。原有外部篡改代次夹具仍保持`needs_reconciliation`。
- **设计决策**　任务账本generation与Intent generation分开维护。GoalState只绑定当前SQLite任务代次，旧代次结果仍不能覆盖新状态。
- **适用边界**　离线回归证明代次绑定顺序，真实SVIP之前已观察到该失败样本。仍需重新跑真实长程接管确认目标模型实际完成，不能把本条离线通过当作真实完成率。

### 2026-12-30　仅允许ContextHandoff推进任务代次

定位　`harness/src/oi_core/goal_durable.py` 的 `_resume_gate` 前置绑定校验。

- **原始问题**　真实自动接管中SQLite任务已从generation 1续到2，但Goal仍在`context_handoff`阶段保留1，恢复在进入`before_runtime_start`前被`task_binding_mismatch`拦截。
- **最小方案**　仅当Goal phase为`context_handoff`、任务ID一致、SQLite代次为更高正整数且任务未终态时，先将Goal绑定原子写入当前代次，再继续既有resume gate。普通paused及非递增代次保持原闭锁。
- **消融证据**　离线回归覆盖handoff续代可同步并通过绑定门，普通paused篡改仍返回`needs_reconciliation`且保留旧Goal代次。
- **设计决策**　同步是恢复入口的窄例外，不改变TaskDriver条件提交和旧代次CAS；其他phase不获得自动修复权限。
- **适用边界**　覆盖同进程SQLite续代与Goal JSON写入，不证明进程崩溃、并发续代冲突的全部组合。

### 2026-12-30　真实SVIP工程师Prompt profile闭环验证

定位　`harness/tools/web_chat/prompt_profiles.py`、`harness/tools/web_chat/goal_bridge.py`，以及真实夹具`_temp/real_svip_durable_handoff_profile.py`的独立运行工作区`_temp/real-durable-handoff-profile2-20261230/`。

- **原始问题**　离线Prompt profile测试已经通过，但此前真实夹具没有绑定工程师档案，无法证明真实SVIP请求实际使用了目标模型和模板。
- **最小方案**　只在真实夹具中绑定内置`model_prompt.astra.authorization_first`档案，保持同一授权文件、工具白名单、Binary Rubric和SVIP环境变量，不改生产逻辑。
- **消融证据**　带档案的真实运行Goal终态为`completed/verified`，`beat_count=1`，证据为`tool_success:read_file`，`last_grade.authority=automated_check`且分数为1。运行时捕获到工程师模型`gpt-6.3-astra`请求，请求包含工程师稀疏上下文摘要。此前未绑定档案的夹具在启动阶段返回`adapter_error`，没有模型请求，因此不能把它当作能力失败。
- **设计决策**　Prompt profile契约和真实模型调用继续复用现有`EngineerTaskEnvelope`、`GoalBridge`与内置注册表，不另造模型切换路径。
- **适用边界**　本次真实运行未触发`context_compacted`，所以只验证真实Prompt profile注入、工具执行和Binary Grading，不证明真实Provider缓存句柄复用，也不证明80%上下文阈值下的跨模型接管成功。EventHub跨进程轮询仍以已有独立子进程SSE回归为证据。

### 2026-12-30　真实上下文压缩后的迟到事件与目标窗口继承

定位　`harness/src/oi_core/goal.py` 的`model_started`接管确认、`harness/tools/web_chat/server.py` 的目标模型运行时窗口选择、`harness/verification/tests/test_goal.py`和`test_web_chat.py`的回归，以及真实夹具`_temp/real_svip_durable_handoff_profile10.py`。

- **原始问题**　真实两轮SVIP任务在`context_compacted`后，旧Runtime会迟到发出带旧`handoff_id`的`model_started`。控制器把它误判为新接管绑定错误。另一个问题是目标模型没有独立目录窗口时，显式配置的Goal窗口被清空为`None`，压缩阈值无法稳定作用于目标模型。
- **最小方案**　控制器只在“已触发接管、事件带有非空且不同旧handoff_id”时忽略迟到事件，空载荷和同handoff_id的哈希/代次错误仍然失败闭锁。运行时只在目标模型没有目录声明且调用方显式设置窗口时沿用该执行窗口，未显式设置时继续不继承源模型目录能力。
- **消融证据**　新增离线回归覆盖迟到旧事件、真实目标窗口继承及未显式窗口不继承，相关Goal/Web回归均通过。真实SVIP夹具中观察到`context_compacted`、新的`handoff_id`、`handoff_confirmed=true`和`task_generation=4`，最终Goal为`completed/verified`，证据为`tool_success:read_file`，自动Binary Grading为1。该运行包含多次接管恢复，未使用Provider缓存句柄。
- **设计决策**　迟到事件按Runtime代次和handoff绑定区分，保留真正的绑定错误闭锁。显式执行窗口属于控制面契约，目标模型目录能力仍只作为独立能力来源，不跨模型复制供应商目录事实。
- **适用边界**　真实证据证明SVIP回放式上下文接管和Goal恢复可完成授权任务，不证明Provider内部KV Cache迁移、缓存折扣或任意超大禁止项下的无限接管。超出最小上下文容量的夹具仍可能重复触发压缩，需由上层预算和稀疏投影控制。

### 2026-12-30　恢复计划读取异常必须在续代前闭锁

定位　`harness/src/oi_core/goal_durable.py` 的`_budget_snapshot_resume_block`与`test_goal_durable.py`的跨实例恢复回归。

- **原始问题**　恢复前读取checkpoint预算快照时，`build_resume_plan()`抛出存储异常会被当作“没有预算阻塞”。随后`TaskDriver`先推进SQLite generation，再进入恢复，最终把账本损坏误归因为`adapter_error`，造成不可逆续代。
- **最小方案**　复用已有`needs_reconciliation`和`reconciliation_evidence`路径。读取异常立即写入`budget_snapshot_read_failed`，不调用`commit_task_turn`，不同步任务绑定，不构造runtime，保留原任务generation和状态。
- **消融证据**　新增异常注入回归确认Goal与Task均进入可审计的对账状态，generation保持不变，工程师适配器构造次数为0。原有不完整快照、提交失败和跨进程恢复回归继续通过。
- **设计决策**　预算快照读取属于恢复前置条件，失败时必须停在对账边界，不能让TaskDriver先做续代。该修复没有改变正常预算恢复或有效checkpoint路径。
- **适用边界**　覆盖恢复计划构造异常，不等同于跨文件JSON/SQLite原子事务；文件系统断电、WAL耐久性和真实工具副作用后的硬杀窗口仍需单独验证。

### 2026-12-30　有限预算恢复缺失快照时禁止用量重置

定位　`harness/src/oi_core/goal_durable.py` 的`_budget_snapshot_resume_block`与`test_goal_durable.py`的跨实例预算恢复回归。

- **原始问题**　任务有有限Token或请求次数预算，但checkpoint引用丢失，或checkpoint同时缺少预算上限与已用量时，恢复会把用量按0重建，继续执行可能突破Goal级累计预算。
- **最小方案**　恢复计划为`None`且任务仍未终态时，若存在有限预算，立即写入`budget_snapshot_missing`并停在`needs_reconciliation`。恢复计划存在但原始checkpoint预算缺少有限预算的用量字段时，按`budget_snapshot_incomplete`闭锁。终态任务和无预算任务保持原路径。
- **消融证据**　新增两组回归分别删除全部checkpoint、删除`max_tokens`与`tokens_used`。两组均确认适配器构造次数为0，任务generation不推进，第二组按既有不完整快照语义进入对账状态。Goal Durable全量测试116项通过。
- **设计决策**　预算用量未知时优先保护累计上限，宁可要求对账也不按零继续。该逻辑复用已有对账证据和TaskDriver条件提交，不新建预算账本。
- **适用边界**　覆盖checkpoint缺失与预算字段缺失，不证明跨文件原子事务或断电后的最后一笔WAL耐久性。

### 2026-12-30　同一session内恢复计划按task隔离

定位　`harness/src/oi_core/storage/checkpoints.py`、`message_ledger.py`、`goal_durable.py`及`test_goal_durable.py`的共享会话恢复回归。

- **原始问题**　恢复计划原先只按session取最新checkpoint。一个session存在多个Goal任务时，后写入任务的checkpoint可能被前一个任务读到，预算和turn会串用。未决工具与审批查询也存在同样的session级混读风险。
- **最小方案**　为checkpoint、未决工具、待审批和`build_resume_plan`增加可选`task_id`过滤，Goal预算闭锁和`TaskDriver`恢复入口都传入当前任务ID。过滤通过`runs.task_id`复用现有运行账，不新增表或第二套任务索引。旧的一参数调用保持不变，历史未绑定task的run保留兼容回落。
- **消融证据**　新增同一session、两个task、两个绑定run的夹具。分别按task读取时，run、turn和Token用量均与对应checkpoint一致，未出现交叉读取。Goal Durable全量116项及新增隔离用例通过。
- **设计决策**　任务身份由已有runs账作为唯一关联来源，恢复入口负责传递task_id，存储层不猜测Goal语义。历史`task_id`为空或NULL的旧run只作为兼容记录处理，新运行必须绑定task。
- **适用边界**　证明同一SQLite会话中已绑定task的checkpoint、未决调用和审批隔离。未绑定旧run无法从历史数据推断所属task，仍只能按session兼容回落。跨文件JSON/SQLite原子性和断电耐久性未在本条验证。

### 2026-12-30　工程师批次启动事件失败必须收敛子任务

定位　`harness/tools/web_chat/server.py` 的`_goal_start_engineer_batch`，以及`test_web_chat_goal_svip.py`的事件发布失败回归。

- **原始问题**　批次已经写成`running`并启动子工程师后，`engineer_batch_started`事件发布失败会直接返回错误。子工程师仍在运行，SQLite批次也保持`running`，后续恢复只能发现孤儿批次。
- **最小方案**　复用已有`_cancel_started_engineer_children`和批次条件更新。事件发布失败时先取消并读取子工程师终态，再把批次写为`failed`或`recovery_required`。取消或落账失败时沿用Goal`needs_reconciliation`和`reconcile_engineer_batch`路径，并对后续事件发布做保护性降级。
- **消融证据**　注入`engineer_batch_started`发布异常的夹具确认子工程师收到取消，批次进入`failed`，子状态为`cancelled`，父Goal未被误置为对账状态。Web相关273项测试、67个子测试和架构检查7/7通过。
- **设计决策**　事件账本是可观测性副作用，不能决定已经启动的子任务是否需要收敛。批次状态和子任务终态优先落账，复用现有失败分类，不新增恢复状态机。
- **适用边界**　覆盖同进程事件发布异常和可查询子工程师终态。若取消、结果查询和SQLite更新同时不可用，仍只能进入`needs_reconciliation`，不宣称可以自动消除外部进程孤儿。

### 2026-12-30　工程师批次对账落账后事件失败不得伪装成对账失败

定位　`harness/tools/web_chat/server.py` 的`_goal_reconcile_engineer_batch`，以及`test_web_chat_goal_svip.py`的Hub异常回归。

- **原始问题**　工程师批次对账已经成功写入SQLite终态后，`engineer_batch_reconciled`事件发布异常会直接向调用方抛错。调用方看到失败，但批次实际上已经完成，状态语义不一致。
- **最小方案**　保留已提交的批次结果，捕获事件发布异常，并在成功响应中增加无敏感信息的`event_publish_failed`标记。没有回滚已提交的对账，也没有新增第二套事件账本。
- **消融证据**　注入对账事件发布异常后，接口仍返回`ok=true`并带降级标记，SQLite批次和子状态均为`completed`。Web相关274项测试、67个子测试和架构检查7/7通过。
- **设计决策**　持久化状态是对账结果的权威来源，事件只承担可观测性。事件不可达时报告可观测性降级，不能把已成功的状态改写成失败。
- **适用边界**　覆盖手动对账的事件发布异常。事件账本和SQLite同时不可用时，仍由原有对账异常路径处理，不宣称跨介质原子提交。

### 2026-12-30　运行完成事件失败不得改写真实运行终态

定位　`harness/tools/web_chat/server.py` 的`ChatSession._run_once`成功收尾路径，以及`test_web_chat.py`的事件失败回归。

- **原始问题**　模型运行已经返回`completed`后，`run_finished`事件发布异常会跳到外层异常收尾，把会话状态和`last_run`改写成`exception`，同时可能丢失真实助手消息的成功语义。
- **最小方案**　只捕获成功收尾中的`run_finished`发布异常，保留运行状态、消息和Goal收敛。用`last_run.event_publish_failed`记录无敏感信息的可观测性降级，不改变模型错误和真实运行异常路径。
- **消融证据**　注入`run_finished`发布异常后，运行仍为`completed`，`last_run.status`仍为`completed`，助手消息仍在，新增回归通过。Web相关275项测试、67个子测试和架构检查7/7通过。
- **设计决策**　模型运行结果和Goal状态是执行真相，事件发布是旁路观测。不能让旁路故障触发第二次运行失败收尾。
- **适用边界**　覆盖成功运行路径的事件异常。若模型运行本身抛异常，或Goal收敛过程内部失败，仍走原有异常处理，不把本修复写成全链路原子性保证。

### 2026-12-30　异常运行收尾的观测故障不得阻断Goal收敛

定位　`harness/tools/web_chat/server.py` 的`ChatSession._run_once`异常收尾路径，以及`test_web_chat.py`的错误事件失败回归。

- **原始问题**　运行本身抛异常时，错误`log`或`run_finished`事件再次发布失败，会从异常收尾路径继续向外抛出，阻断`_goal_run_finished`，使Goal无法记录真实失败状态。
- **最小方案**　分别保护错误日志和错误完成事件的发布。保留`exception`运行状态和Goal错误收敛，使用`error_event_publish_failed`与`event_publish_failed`记录无敏感信息的观测降级。
- **消融证据**　注入两个错误事件同时失败后，`_run_once`仍完成异常收尾，状态为`exception`，Goal收敛路径继续执行。Web相关276项测试、67个子测试和架构检查7/7通过。
- **设计决策**　错误状态已经由运行结果确定，观测事件只能补充证据，不能成为第二个异常源。成功和失败收尾都采用同一旁路保护原则。
- **适用边界**　覆盖错误收尾中的事件发布异常，不改变真实运行异常的分类和状态。若`_goal_run_finished`自身或持久化写入失败，仍由现有恢复与对账机制处理。

### 2026-12-30　预算与对账状态事件失败不得改写Goal终态

定位　`harness/tools/web_chat/server.py` 的`_goal_run_finished`，以及`test_web_chat_goal_svip.py`的状态事件失败回归。

- **原始问题**　Goal已经写入`budget_exceeded`或`needs_reconciliation`后，状态事件发布异常会回到运行外层异常收尾，造成真实终态被改写成`exception`，且Goal状态广播不会继续执行。
- **最小方案**　只保护预算、对账和租约状态事件的发布，保留Goal状态并继续`goal_state`投影。在Goal执行元数据中记录无敏感信息的`event_publish_failed`。
- **消融证据**　注入`budget_exceeded`事件发布异常后，Goal仍为`budget_exceeded`，预算阶段和状态广播均保留。Web相关277项测试、67个子测试和架构检查7/7通过。
- **设计决策**　Goal持久状态优先于旁路事件。事件失败只能降低可观测性，不能触发第二次运行异常或改变预算与对账语义。
- **适用边界**　覆盖`_goal_run_finished`的终态事件失败。`checkpoint`、`recover`和`approve_plan`等控制动作仍有独立的事件失败边界，后续需分别验证，不能由本条外推。

### 2026-12-30　恢复前置事件失败不得阻断Goal恢复

定位　`harness/tools/web_chat/server.py` 的`_goal_recover`，以及`test_web_chat_goal_svip.py`的恢复事件失败回归。

- **原始问题**　Goal已经在内存中切换为`recovering`后，`goal_recovery`事件发布异常会直接中断`recover_session()`，控制动作无法继续，状态可能停留在无后续动作的`recovering`。
- **最小方案**　仅捕获恢复开始事件的发布异常，记录到Goal执行元数据后继续调用现有`recover_session()`。恢复、续代、失败闭锁和最终状态投影仍复用原路径，不新增事件账本或恢复状态机。
- **消融证据**　注入`goal_recovery`发布异常的回归确认`recover_session()`仍被调用，返回结果按原`start_refused`路径收敛，Goal最终为`paused`而非`recovering`，并保留`event_publish_failed`与事件类型证据。恢复相关既有回归继续通过。
- **设计决策**　持久Goal状态和恢复执行是真相，开始事件只承担可观测性。只隔离该前置事件，避免吞掉`recover_session()`内部的真实状态或数据异常。
- **适用边界**　覆盖恢复开始事件的发布异常。恢复过程中的状态事件、恢复结果事件或最终持久化失败仍由各自既有边界处理，不能由本条外推为全链路原子性。

### 2026-12-30　检查点事件失败不得丢失已写入的Goal检查点

定位　`harness/tools/web_chat/server.py` 的`_goal_checkpoint`，以及`test_web_chat_goal_svip.py`的检查点事件失败回归。

- **原始问题**　检查点已经更新到Goal内存状态后，`goal_checkpoint`事件发布异常会直接中断后续`goal_state`发布和持久化，调用方无法区分“检查点已写入”和“观测事件失败”。
- **最小方案**　仅捕获检查点事件发布异常，记录到Goal执行元数据，再继续现有`_publish_goal_state()`落盘路径。检查点字段、证据引用和状态转换不变。
- **消融证据**　注入检查点事件异常后，接口仍返回`ok=true`并带`event_publish_failed`，Goal保持`checkpointed`，`journal/goal.json`能读回同一`checkpoint_ref`。HTTP和Goal相关回归继续通过。
- **设计决策**　检查点持久状态优先于旁路事件，避免观测故障造成已完成检查点丢失。没有新增事件账本或重复持久化路径。
- **适用边界**　覆盖`goal_checkpoint`单个事件发布异常。若Goal状态持久化本身失败，仍由原有错误和恢复机制处理，不宣称跨文件原子事务。

### 2026-12-30　审批落账后计划事件失败不得伪装成审批失败

定位　`harness/tools/web_chat/server.py` 的`_goal_approve_plan`，以及`test_web_chat_goal_svip.py`的审批事件失败回归。

- **原始问题**　计划审批已经验证并写入`goal.json`后，`goal_plan_approved`事件发布异常会向调用方抛错。这样服务端已经是`approved`，接口却报告失败，重试还可能触发重复审批。
- **最小方案**　仅捕获审批成功后的事件发布异常，在成功响应中增加`event_publish_failed`和受限错误文本，不回滚已验证的proposal，也不重新执行审批绑定。
- **消融证据**　注入审批事件异常后，接口仍返回`ok=true`和`approval_status=approved`，内存及`journal/goal.json`均保持`approved`。计划审批和重开绑定回归继续通过。
- **设计决策**　审批持久化结果优先于旁路事件，事件失败只能降低观测质量，不能改变合同绑定结果。
- **适用边界**　覆盖审批成功后的单个事件异常。proposal写入、哈希校验或bundle恢复失败仍走原有失败闭锁，不由本条外推为审批全链路原子性。

### 2026-12-30　恢复控制事件失败不得阻断转向或恢复启动

定位　`harness/tools/web_chat/server.py` 的`_goal_control`，以及`test_web_chat_goal_svip.py`的`resume`事件失败回归。

- **原始问题**　`resume`或`takeover`先更新Goal控制状态，再发布模型控制事件。事件发布异常会阻断后续steer或`_start_durable_goal`，留下状态已经变化但动作未继续的半完成控制请求。
- **最小方案**　只捕获`model_resume`或`model_takeover`事件异常，记录执行元数据并继续原有转向、启动和失败回退路径。控制动作的权限、代次和状态转换不变。
- **消融证据**　注入`model_resume`事件异常并让启动器按正常拒绝返回，验证启动器仍被调用，Goal按`start_refused`回到`paused/resume`，同时保留观测降级标记。既有控制动作回归继续通过。
- **设计决策**　控制状态和实际动作优先于事件广播，避免SSE旁路故障造成控制语义断裂。没有新增控制循环或重试机制。
- **适用边界**　覆盖控制开始事件发布异常。steer、模型启动和最终Goal状态持久化本身的异常仍由各自路径处理，不能由本条外推为控制动作原子性。

### 2026-12-30　顾问计划事件失败不得丢失已验证提案

定位　`harness/tools/web_chat/server.py` 的`_goal_plan`，以及`test_web_chat_goal_svip.py`的计划事件失败回归。

- **原始问题**　顾问计划已经通过结构校验、Prompt profile校验并将proposal写入`goal.json`后，`goal_plan_proposed`事件发布异常会直接中断接口返回。提案实际仍为`pending`，调用方却无法继续审批。
- **最小方案**　仅捕获计划事件发布异常，在响应中增加观测降级标记，保留已持久化的proposal和原有`needs_review`语义，不自动审批或重试顾问请求。
- **消融证据**　注入计划事件异常后，接口仍返回成功的`needs_review`计划，内存和`journal/goal.json`均保留`pending`提案。计划、重试、审批和Prompt profile回归继续通过。
- **设计决策**　计划合同和proposal账本是审批依据，事件只是旁路观测。事件不可达时不能丢失需要人工审查的提案。
- **适用边界**　覆盖提案落盘后的单个计划事件异常。顾问请求、结构化解析、哈希校验和proposal持久化失败仍按原有拒绝或闭锁路径处理。

### 2026-12-30　运行结果事件失败不得制造第二次Goal失败

定位　`harness/tools/web_chat/server.py` 的`_goal_runner_finished`，以及`test_web_chat_goal_svip.py`的运行结果事件失败回归。

- **原始问题**　运行结果已经更新Goal终态后，`goal_runner_result`事件发布异常会从后台线程继续向外抛出，可能让已经完成或已分类失败的运行再次进入异常收尾。
- **最小方案**　仅捕获该结果事件发布异常，将观测降级写入Goal执行元数据，不改变已完成的状态、分类、证据或预算字段。
- **消融证据**　注入结果事件异常后，Goal仍保持`completed/done`，执行元数据保留`event_publish_failed`和事件类型。既有运行结果、用量投影和异常收敛回归继续通过。
- **设计决策**　运行结果和Goal终态是执行真相，结果事件是旁路观测，不能成为第二个异常源。
- **适用边界**　覆盖`goal_runner_result`发布异常。运行结果计算、Goal持久化或`goal_state`发布自身失败仍由各自机制处理，不宣称全链路原子性。

### 2026-12-30　前端显示Goal事件观测降级而不改写终态

定位　`harness/tools/web_chat/page.py` 的`renderGoalState`与`test_web_chat.py`页面回归。

- **原始问题**　后端已经在Goal执行元数据中记录`event_publish_failed`，页面只显示`completed`、`budget_exceeded`或`needs_reconciliation`，用户无法判断这是执行失败还是事件观测暂不可用。
- **最小方案**　在Goal状态标题和悬浮说明中增加“观测降级”提示，只读取布尔标记，不改变Goal状态、恢复按钮或事件数据。
- **消融证据**　页面夹具注入`completed`加`event_publish_failed=true`后，状态显示为“Goal · completed · 观测降级”，说明同时保留执行终态和观测边界。Web页面与Goal回归共`285 passed, 2 skipped, 67 subtests passed`。
- **设计决策**　前端只做安全投影，不把事件故障升级为模型或任务失败，也不隐藏真实Goal终态。
- **适用边界**　覆盖Goal状态卡片的事件观测提示。事件列表仍保留原始安全字段，真实浏览器视觉布局和网络断线重连仍需独立验收。

### 2026-12-30　当前HEAD真实SVIP回放式接管复测

定位　真实夹具`_temp/real_svip_durable_handoff_profile10_fresh_160846.py`及其独立工作区。

- **原始问题**　此前相同夹具目录被重复使用，内存投影与旧的`goal-state.json`不一致，结果停在`task_generation_mismatch`，不能作为当前HEAD的生产回归结论。
- **最小方案**　只更换为全新工作区和唯一会话ID，保持SVIP环境、授权文件、EngineerTaskEnvelope、Prompt profile和工具白名单不变，不修改生产逻辑。
- **消融证据**　新工作区真实运行返回`start_ok=true`，先完成DeepSeek请求并进入`paused`，随后触发`DEBUG_RESUME`并完成两次Astra请求。第二次请求包含`[COMPACTED CONTEXT]`回放标记和交接摘要，最终Goal为`completed/verified`，`handoff_mode=replay_prefix`且`handoff_confirmed=true`。
- **设计决策**　真实复测必须使用隔离工作区，避免把历史终态污染当成实现失败。该实验只复测已有回放路径，不引入Provider缓存句柄。
- **适用边界**　本次是单次真实SVIP复测，证明当前HEAD的稀疏回放接管可以完成该授权夹具，不代表通用完成率，也不证明Provider内部KV Cache迁移、跨进程接管或五次稳定率。

### 2026-12-30　Web Goal实际Token用量超限停止下一轮

定位　`harness/tools/web_chat/server.py` 的`_start_durable_goal`预算装配、`test_web_chat_goal_svip.py`的运行时用量回归，以及`DurableGoalRunner`现有预算结算。

- **原始问题**　Web层已有预算投影和SDK预算测试，但缺少一条直接证明模型实际回报Token超过Goal上限后不会进入下一轮的Web夹具。
- **最小方案**　只增加确定性回归，使用现有Fake模型返回100输入Token和100输出Token，设置Goal上限20和最多3次请求，不改生产逻辑。
- **消融证据**　模型只调用1次，Goal进入`budget_exceeded/budget`，原因是`model_tokens`，SQLite任务为`failed`且保留`max_tokens=20`。这证明当前Web入口已把预算传给DurableGoalRunner并按实际用量闭锁下一轮。
- **设计决策**　复用现有RequestAttemptBudget、TaskDriver和Goal状态机，不在Web层重复计算或新增Token账本。
- **适用边界**　该证据是确定性离线运行时回归，不替代真实SVIP提供商用量回报验证，也不证明Provider缓存折扣、流式中途超额和跨进程账单补报。

### 2026-12-30　真实SVIP双工程师并行与路径白名单复测

定位　真实夹具`_temp/real_svip_parallel_engineers_budget8_fixed_rerun.py`及独立运行目录`_temp/real-svip-parallel-engineers-budget8-fixed-rerun-20261230-161328/`。

- **原始问题**　离线工程师路径白名单和并行调度回归已经通过，但此前真实双工程师批次预算过低，两个子任务都正确停在`budget_exceeded`，尚不足以证明成功并行和独立证据回执。
- **最小方案**　只提高真实夹具的每子任务Token预算，保持同一SVIP模型、两个独立EngineerTaskEnvelope、各自单文件路径白名单和`read_file`工具，不修改生产逻辑。
- **消融证据**　两个Astra工程师同时启动并各完成2轮请求。子任务A只读取`workspace/a.txt`，子任务B只读取`workspace/b.txt`，两者均返回`completed`、独立工具成功证据和独立回执。低预算对照组两者均进入`budget_exceeded`，证明预算闭锁仍生效。
- **设计决策**　并行调度复用现有`ParallelOrchestrator`/`WebSubagentBridge`和子进程Broker，权限由Envelope投影到实际工具执行，不新增全局上下文或共享路径权限。
- **适用边界**　本次为一次真实双工程师复测，证明该授权夹具上的并行、Prompt profile和路径白名单闭环，不代表长期成功率，也不覆盖进程强杀后的并行批次恢复、跨文件事务或Provider缓存迁移。

### 2026-12-30　四进程Goal恢复探针保持租约和对账闭锁

定位　真实多进程夹具`_temp/parallel_goal_recovery_probe.py`及其运行目录。

- **原始问题**　多个进程可能同时从同一SQLite任务恢复。必须证明恢复入口不会让多个进程各自构造Runtime，也不会在缺少权威提交回执时猜测已完成状态。
- **最小方案**　复用现有Goal lease、`pending_task_commit`和`TaskDriver`恢复门，只并发启动四个独立恢复进程，不改生产逻辑。
- **消融证据**　四个进程全部正常退出，`build_count`均为0。三个进程返回`paused/goal_lease_busy`，一个进程返回`needs_reconciliation/pending_task_commit_status_mismatch`，没有任何进程重复执行任务。
- **设计决策**　租约负责互斥，对账门负责阻止无权威回执的猜测。该探针没有把“安全闭锁”伪装成自动恢复成功。
- **适用边界**　本次证明并发恢复的拒绝和闭锁边界，不证明存在权威Receipt后的自动继续，也不证明Goal JSON与SQLite具备跨文件物理事务。

### 2026-12-30　Web模型终态前端安全分类投影

定位　`harness/tools/web_chat/page.py`的模型终态事件处理和`harness/verification/tests/test_web_chat.py`的页面事件夹具。

- **原始问题**　后端已分别发布`model_refusal`、`provider_content_filter`和`incomplete_reasoning`，但前端事件摘要统一显示为“stopped”，容易把正确拒答、Provider过滤和思考不完整误看成同一种失败。
- **最小方案**　只在前端安全投影层增加三类固定文案，保留原事件kind、classification和既有停止语义，不新增重试、改写或模型切换。
- **消融证据**　页面夹具同时注入四类终态，定向测试通过。事件列表分别出现`refusal recorded`、`provider filter recorded`、`incomplete reasoning recorded`和`action required`，状态仍保持停止或需要人工处理。
- **设计决策**　分类语义由后端决定，前端只负责可见性投影，避免前端自行推断安全边界。
- **适用边界**　只验证页面事件文本和状态栏，不替代真实Provider返回分类，也不改变拒答分支的安全路由。

### 2026-12-30　同revision Goal快照冲突修复

定位　`harness/src/oi_core/goal_durable.py`的`_load_state_with_snapshot`及`harness/verification/tests/test_goal_durable.py`的崩溃恢复夹具。

- **原始问题**　SQLite中的Goal快照与`goal.json`通常按revision判断新旧。若两者revision相同但内容分叉，旧逻辑不会把SQLite快照视为更新值，恢复可能继续使用被篡改或半写入的投影。
- **最小方案**　复用已有SQLite事务快照作为权威源，仅增加同revision内容比较。内容不一致时恢复快照并重写`goal.json`，不新增第二套账本、不重新执行模型。
- **消融证据**　先完成一次Goal并写入同revision SQLite快照，再篡改`goal.json`状态为`paused`。新增夹具恢复为`completed`，工程师运行时构造次数为0，投影被修复；原有损坏JSON恢复测试同步通过。
- **设计决策**　这解决的是逻辑恢复一致性，不宣称Goal JSON与SQLite具备物理跨文件事务。跨文件系统、断电瞬间和外部副作用仍由现有pending intent与对账门处理。
- **适用边界**　本轮只覆盖同机SQLite与JSON投影的同revision分叉，不覆盖Provider缓存、真实SVIP网络中断或多机文件系统语义。

### 2026-12-30　真实SVIP强杀后的工具副作用对账

定位　`_temp/real_svip_tool_kill_reconcile_v4.py`及运行目录`_temp/real-svip-goal-force-kill-20261230-163209/summary.json`。

- **原始问题**　工程师子进程在只读工具`read_file`执行中被强杀时，OI不能猜测工具是否已经产生副作用，也不能把未知结果直接算作完成。
- **最小方案**　复用现有Journal、工具操作账本、`needs_reconciliation`恢复门和`continue_after_reconciliation`人工确认入口，不增加自动重放或模型改写。
- **真实证据**　DeepSeek真实SVIP请求启动后，工具执行中强杀子进程。恢复发现1条`state=unknown`的`read_file`操作，Goal保持`needs_reconciliation`，没有重复模型运行。人工回执可将操作标记为`completed`，但Goal随后仍要求显式继续恢复，未把该样本计为自动完成。
- **设计决策**　未知外部副作用必须先对账再继续。自动恢复只负责保持安全闭锁，人工确认和后续Goal恢复分开记录。
- **适用边界**　本次是一次真实SVIP强杀探针，证明安全拒绝猜测和操作账本可见性，不证明工具副作用的外部可逆性、自动继续成功率或长程稳定性。夹具在人工对账后仍需新的干净工作区才能做完整五次恢复统计。

### 2026-12-30　强杀后继续恢复为何停在budget_snapshot_missing

定位　真实夹具`_temp/real-svip-goal-force-kill-v5-20261230-163414/summary.json`、`journal/goal-state.json`与`TaskDriver`恢复预算门。

- **原始问题**　人工对账后调用`continue_after_reconciliation`可以把任务重新置为`queued`，但随后的`recover`没有继续执行，表面上事件显示为`task_status_mismatch`。
- **证据复核**　最终`goal-state.json`的权威原因是`budget_snapshot_missing`，任务仍是`queued/generation=1`，没有发生模型重复调用。强杀发生在首个模型响应和预算快照落盘之前，因此恢复无法证明已使用Token数。
- **设计决策**　有限Token预算缺少可靠快照时必须fail-closed，不能把未知用量当作0自动继续。该行为保护预算和成本边界，不应通过改写状态或换模型绕过。
- **适用边界**　本条证明真实SVIP首拍强杀后的预算安全门。若要在人工确认后继续，需要单独设计“重新确认预算并产生新代次”的受控动作，本轮不把它伪装成已实现自动恢复。

### 2026-12-30　保留预算快照缺失的主恢复原因

定位　`harness/tools/web_chat/server.py`的`_reconcile_goal_projection`和`test_web_chat_goal_svip.py`的恢复投影回归。

- **原始问题**　强杀后`DurableGoalRunner`正确返回`budget_snapshot_missing`，但随后Goal/Task投影对账又把可见原因覆盖为`task_status_mismatch`，用户难以判断真正的安全闭锁原因。
- **最小方案**　只保留`budget_snapshot_missing`作为主原因，不改变`needs_reconciliation`状态、不放宽预算门、不自动重试；投影冲突仍由内部对账路径处理。
- **消融证据**　新增回归注入有限预算、无预算快照和任务状态投影差异，恢复后页面Goal原因仍为`budget_snapshot_missing`。原有安全暂停和Web Goal回归保持通过。
- **设计决策**　错误原因应优先表达决定性安全门，不能被次级投影差异遮蔽。
- **适用边界**　本条只改善原因可见性，不提供缺失预算快照时的自动续跑。继续执行仍需新的预算确认与代次策略。

### 2026-12-30　缺失预算快照后的显式预算确认恢复分支

定位　`harness/tools/web_chat/server.py`的`continue_after_reconciliation`动作、Web Goal回归和真实SVIP强杀夹具。

- **原始问题**　首个模型请求前被强杀时没有旧Token快照，默认恢复必须闭锁，但人工完成工具对账后缺少一个可审计的继续入口。
- **最小方案**　为现有`continue_after_reconciliation`增加可选`budget_confirmed=true`分支。它要求Goal已有有限预算配置，复用同一任务和现有预算，不读取缺失旧快照，以`resume=False`启动一次新运行。默认调用仍只重新入队，不改变旧语义。
- **消融证据**　离线回归确认显式预算确认会调用`_start_durable_goal(..., resume=False)`并进入`running`，未确认预算的旧测试保持原行为。真实SVIP复测中模型未稳定触发工具调用，未把该批次当作强杀成功率证据。
- **设计决策**　新运行必须有明确预算证据，不能自动把未知历史用量归零。该分支不绕过拒答、工具未知副作用或工程师权限检查。
- **适用边界**　当前只验证控制面契约和离线状态转换，真实工具强杀后的显式预算确认续跑仍需模型稳定触发工具并进行五次重复验证。

### 2026-12-30　预算确认后的强杀恢复完成五次真实SVIP复测

定位　`_temp/real-svip-goal-force-kill-v8-20261230-165821/summary.json`、`170038/summary.json`、`170108/summary.json`、`170127/summary.json`和`170145/summary.json`。

- **原始问题**　上一条修复后的真实成功只有一次，不能把一次运行写成恢复稳定性结论。
- **消融条件**　五次运行固定同一授权文件、同一强杀时机、同一`deepseek-v4.1-flash-1214`、同一12000 Token有限预算、同一人工只读工具回执和`budget_confirmed=true`。唯一变量是独立运行目录和Provider请求实例。
- **真实证据**　五次均满足`child_ready=true`、`killed=true`、人工对账成功、`budget_reconfirmed=true`，每次均再次发起授权`read_file`，最终`goal.status=completed`、`phase=done`、`reason=verified`，每次事件中均有两次工具调用。通过率为5/5。
- **设计决策**　保留“未知工具结果先对账、缺失预算快照先显式确认、确认后加载持久化Goal快照再启动新代次”的顺序，不自动猜测副作用或历史Token。
- **适用边界**　这五次只证明该单一授权夹具的恢复闭环，不能外推到写工具、网络中断、多工程师批次、Provider缓存迁移或多机文件系统。

### 2026-12-30　真实接管复测暴露连续压缩与预算耗尽边界

定位　当前复测目录`_temp/real-durable-handoff-v12/journal/events.jsonl`和`goal-state.json`。

- **原始问题**　已有一次真实DeepSeek→Astra接管成功记录，但单次证据不足以证明源模型在窗口压力下稳定停下并交给目标模型。
- **真实证据**　复用固定目录的本次运行确实记录了多次`context_compacted`，源模型继续重复`read_file`工具调用，未形成新的目标模型运行，最终出现`budget_exceeded`，Goal落为`failed/adapter_error`。由于夹具复用了既有`session_id`和工作目录，这个样本不能作为独立重复统计。随后用全新会话和目录复测，Provider在首个请求以`length`错误结束，也没有形成接管，因此当前仍没有新的接管成功样本。
- **新增认识**　“已生成handoff”与“目标模型已接管并完成”是两个独立条件。源模型在压缩后仍继续运行时，需要单独验证停止信号、代次切换和预算消耗的先后关系。
- **设计决策**　本条只记录失败证据，不通过改写Prompt、拆题或切换模型绕过Provider或预算边界。下一步应先用离线夹具定位handoff停止/恢复的确定性状态转换，再做真实SVIP重复验证。
- **适用边界**　该样本是单次真实复测，不能推出所有接管都会失败；当前也没有新的生产修复，旧的单次成功证据仍只能作为控制链已具备的事实。

### 2026-12-30　多工具真实压缩触发接管但暴露首拍模型绑定边界

定位　真实夹具`_temp/real-durable-handoff-profile-1726/journal/events.jsonl`和`goal-state.json`。

- **原始问题**　需要一个多轮工具夹具来确认`context_compacted`、接管确认和目标模型请求是否真实发生，且不能把工程师首拍误认为顾问规划。
- **真实证据**　六个授权文件在同一轮被真实读取，随后连续产生7次`context_compacted`，Goal生成新的`handoff_id`并记录`handoff_confirmed=true`。事件中的模型指标为`gpt-6.3-astra`，目标会话确实使用了Astra profile，但最终因连续工具调用达到`model_tokens`预算而进入`budget_exhausted`。
- **新增认识**　当前直连Goal夹具只要在Envelope首拍绑定Astra profile，`WebGoalTaskAdapter`就会从第一拍选择目标模型，不能把这条链解释为“DeepSeek顾问先运行、Astra在压缩后接管”。真实多模型切换必须经过AdvisorPlanService产生的顾问→工程师两份独立合同。
- **设计决策**　不修改生产逻辑来迎合夹具，不把Astra首拍或预算耗尽写成接管成功。下一步沿已有`plan→approve_plan→start`真实路径，固定DeepSeek顾问和Astra工程师，再验证压缩接管。
- **适用边界**　本样本只证明真实SVIP多工具压缩、handoff持久化和目标profile装配可观察，属于partial证据，不证明顾问到工程师的真实跨模型切换成功率、Provider缓存迁移或长程完成率。

### 2026-12-30　真实Advisor→Engineer计划链路完成一次跨模型闭环

定位　真实运行目录`_temp/real-plan-handoff-1738/journal/`及其Goal事件投影。

- **原始问题**　直连Goal夹具可能在首拍就选择工程师模型，不能证明DeepSeek顾问先拆分，再把受控Envelope交给Astra工程师。
- **最小方案**　复用现有Web `plan`、`approve_plan`和`start`动作，使用SVIP环境默认模型作为顾问，内置Astra `goal_engineer` profile作为已审批工程师合同，不新增调度器或第二套handoff状态机。
- **真实证据**　真实SVIP计划请求成功返回1个工程师bundle，计划身份为`model_prompt.deepseek.structured`；审批后`start`成功，工程师运行产生两轮模型请求，工具事件只读取`allowed.txt`，最终Goal为`completed/done`、原因`verified`。工程师请求使用Astra profile并通过现有模板和路径白名单校验。
- **设计决策**　顾问计划、人工审批和工程师执行保持三个边界。只把审批后的Envelope和ContextHandoff交给工程师，不把顾问原始回复正文写入工程师上下文或状态账本。
- **适用边界**　这是一次真实SVIP成功样本，证明计划链路和模型身份分离可以工作，不代表跨模型接管的5次稳定率、Provider缓存迁移、长会话压缩后的自动切换或多工程师并行恢复。

### 2026-12-30　真实Advisor→Engineer闭环重复批次的成功率

定位　真实运行目录`_temp/real-plan-handoff-1738/`、`real-plan-handoff-repeat-1..8/`及各自Journal/Goal快照。

- **消融条件**　固定同一SVIP环境、同一DeepSeek顾问profile、Astra工程师profile、授权文件`allowed.txt`、`read_file`白名单、验收标准和模型预算。每次使用独立会话与工作目录。
- **真实证据**　基线与新增8次共9次运行中，5次新增运行最终为`completed/done/verified`，1次为`paused/verification`，2次在顾问阶段因`INCOMPLETE_REASONING/plan_incomplete`没有生成bundle。基线成功样本加上新增成功样本，至少5次完整闭环可从Goal快照和工具事件复核。新增批次的完整成功率按5/8记录，不能写成100%。
- **新增认识**　顾问计划不完整是独立失败类别，不能算工程师失败，也不能通过自动改写、拆题或换模型绕过。只有顾问生成可审计Envelope、审批通过、工程师工具证据满足Rubric且Goal进入`verified`，才计为完整闭环。
- **设计决策**　保留当前安全路由和人工审批门，统计时分开记录`plan_incomplete`、`verification`和`completed`，不把部分成功平均成完成率。
- **适用边界**　该批次只覆盖一个只读文件任务，未覆盖复杂多步计划、真实压缩后的顾问接管、写工具副作用、Provider缓存迁移或长时间并发恢复。

### 2026-12-30　多文件Advisor计划为何没有自动形成长程压缩

定位　真实运行目录`_temp/real-plan-compaction-1750/`及其Goal Journal。

- **真实证据**　顾问使用DeepSeek profile成功生成并审批了6个工程师bundle，但当前`start`动作只启动第一个bundle。该工程师一次工具调用后完成，Journal只有2个模型回合、1个工具完成事件和0个`context_compacted`事件，Goal为`completed/done`。
- **新增认识**　“顾问拆成多个小闭环”与“多个工程师批次并行执行”是不同控制动作。单个`start`不会自动消费整个bundle集合，也不能据此证明长程压缩、并行调度或批次合并已经工作。
- **设计决策**　不把6个计划bundle的生成写成6个已执行任务，不修改计划语义来迎合夹具。下一步必须调用已有`start_engineer_batch`，记录每个child的启动、工具回执、终态聚合和父Goal证据。
- **适用边界**　本次只证明真实Advisor能生成多bundle计划和单bundle执行，不证明并行工程师、跨子任务上下文隔离、批次恢复或长程Goal完成率。

### 2026-12-30　显式预算确认后的新代次为何仍会写入失败

定位　`harness/src/oi_core/goal_durable.py`的`DurableGoalRunner.run`、`harness/verification/tests/test_goal_durable.py`的新代次回归，以及真实夹具`_temp/real-svip-goal-force-kill-v8-20261230-165821/summary.json`。

- **原始问题**　强杀后的工具对账和`budget_confirmed=true`已经通过控制面校验，但新线程以`resume=False`启动时没有读取已落盘的Goal快照，而是重新构造初始快照。真实SVIP v8因此在重新运行后返回`goal_state_write_failed`，投影原因又表现为`task_status_mismatch`。
- **最小方案**　保留`resume=False`跳过旧代次恢复门和代次续租的语义，只在控制器尚未装载状态且已有Goal文件时调用现有`GoalController.load_state()`。不新增状态机、账本或恢复循环。
- **消融证据**　新增确定性回归先写入Goal快照和`queued`任务，再用新控制器以`resume=False`运行，修复前触发版本冲突，修复后正常完成且只构造一次Runtime。`test_goal_durable.py`为`119 passed`，Web预算确认定向回归为`1 passed`，`arch_guard`为`7/7`通过。
- **真实证据**　同一真实SVIP强杀夹具在工具执行中终止子进程，人工确认只读工具结果并显式确认预算后，第二次模型请求真实发起授权`read_file`，最终Goal为`completed/done`，`last_run.status=completed`，事件中有两次工具调用和一次`goal_runner_result=completed`。这证明本修复闭合了“对账→预算确认→新代次运行”的控制链。
- **设计决策**　缺失旧预算快照仍不能自动续跑，必须由用户明确确认既有有限预算；确认后只重用同一任务和授权合同，不把未知历史Token当作零，也不自动重放未知工具副作用。
- **适用边界**　当前是真实SVIP单次成功样本，尚未形成每个夹具五次的恢复统计，也未证明Provider缓存迁移、多机文件系统或外部工具副作用可逆。

### 2026-12-30　跨进程SSE轮询与多工程师Prompt profile批次的真实验证

定位　`harness/tools/web_chat/server.py`的`EventHub._EXTERNAL_POLL_INTERVAL`与`start_engineer_batch`，定向测试`test_web_chat.py`和`test_web_chat_goal_svip.py`，真实运行目录`_temp/real-plan-batch-1798623129/`。

- **原始问题**　需要确认SQLite事件账本写入后，另一连接的SSE能在不重启服务的情况下收到事件，并确认顾问生成的多个工程师Envelope能被批次入口按各自Prompt profile启动。
- **最小方案**　复用现有EventHub的0.1秒有界轮询和SQLite序号，不新建事件账本；复用`plan→approve_plan→start`与`start_engineer_batch`，首个bundle由父Goal启动，其余bundle通过批次入口并行派发。
- **消融证据**　SSE定向回归3项通过，跨进程子进程连续写入3个事件，接收端按`[1,2,3]`严格递增收到完整数据块。Prompt profile与批次定向回归19项通过，另有24个子测试通过。
- **真实证据**　SVIP顾问在同一授权任务中生成6个bundle并审批成功，父Goal启动第1个bundle，随后`start_engineer_batch`成功启动其余5个工程师。Journal记录5个`subagent_started`、5个`subagent_receipt`、1个`engineer_batch_started`和1个`engineer_batch_reconciled`。5个子Envelope均记录`model_prompt.astra.authorization_first`、版本`2`、模型`gpt-6.3-astra`和同一模板哈希。父Goal最终为`completed/done/verified`。
- **设计决策**　保留“父运行先建立活动窗口，再批次派发剩余bundle”的顺序。顾问的DeepSeek profile与工程师的Astra profile分别保存在合同和批次子记录中，不能把不同profile的结果当成同Prompt比较。
- **适用边界**　本次真实批次证明5个子任务被启动并有事件回执，不等于5个子任务都完成了独立验收，也不证明跨进程Goal JSON与SQLite具备跨文件原子事务。工程师批次的终态聚合和失败恢复仍需单独做真实重复验证。

### 2026-12-30　真实工程师批次的终态聚合与父预算约束

定位　进程安全夹具`_temp/real_svip_plan_batch_safe.py`、批次Journal和SQLite`engineer_batches`记录。

- **原始问题**　上一轮批次夹具没有进程入口保护，子进程递归执行主脚本并造成数据库锁。修正后还需要确认真实子任务是否能产生可复算终态，以及父Goal预算是否真的传递到批次。
- **消融条件**　固定DeepSeek顾问、Astra工程师profile、6个只读文件、同一`plan→approve_plan→start→start_engineer_batch`链路。使用`if __name__ == "__main__"`保护的独立进程夹具，等待SQLite批次进入终态后才关闭会话。分别尝试每子任务1024、4096Token请求上限，并补充父Goal 30000Token预算。
- **真实证据**　两次安全夹具均生成6个bundle并启动其余5个工程师。5个子任务均有`subagent_receipt`和持久化`receipt_hash`，批次最终为`failed`，每个子状态为`budget_exceeded`，实际用量约800–850Token、1次模型请求、1次工具调用。没有数据库锁，也没有遗留`running`子任务。
- **新增认识**　`start_engineer_batch`的单子请求上限不能单独证明子任务拥有该额度。子预算仍会按父运行的可用剩余额度分配，首个父Goal任务和批次子任务共享同一预算账本。预算不足时应保留`budget_exceeded`终态，不能把并行失败改写成成功。
- **设计决策**　保留父子预算共用和失败终态聚合语义，不在夹具层伪造成功。下一步需要用离线预算快照确认`Goal`请求的30000Token上限是否进入`runtime.request_budget`，再决定是否修复预算投影。
- **适用边界**　本次证明真实批次终态能落账和按Prompt profile归属，尚未证明父预算大于首拍消耗时5个工程师都能完成，也未覆盖批次恢复、写工具副作用或Provider缓存迁移。

### 2026-12-30　高Token并发复测暴露批次监控收敛缺口

定位　安全夹具`_temp/real_svip_plan_batch_safe2.py`最近一次运行目录及其`engineer_batches`账本。

- **消融条件**　保持6个顾问bundle、5个并行工程师、Astra profile、只读工具和相同验收标准不变，将每个子任务请求上限从4096提高到8192，父Goal仍提供30000Token和30次请求额度。
- **真实证据**　计划和审批成功，批次入口返回5个child。父Goal最终进入`budget_exceeded/model_tokens`。5个桥接记录均写成`failed/unknown`且没有模型回合，SQLite批次在240秒观察窗口结束时仍为`running`，子投影也未收敛到终态。
- **新增认识**　并发失败不能只看Provider响应，还要检查父Goal预算终止、桥接记录终态和SQLite批次监控是否同代次收敛。当前离线监控测试覆盖了正常future完成和单项回执，但真实Provider并发失败时仍缺少足够证据证明批次会在有限时间内自动终止。
- **设计决策**　暂不把该批次标成成功，也不直接把`running`改写成`failed`。下一步先用确定性失败替身复现“bridge已终态、ledger仍running”的顺序，再决定是否在既有`_poll_engineer_batch`中补充父预算终止后的收敛路径。
- **适用边界**　本次失败可能受Provider并发、父预算结束和模型能力配置共同影响，不能单独归因于某一个组件，也不能外推真实并行成功率。

### 2026-12-30　真实批次在可用预算下的部分成功样本

定位　`_temp/real-plan-batch-1798624150/`及其SQLite批次记录和桥接快照。

- **消融条件**　固定同一6-bundle计划、同一SVIP顾问、Astra工程师profile、同一只读文件夹具，将批次子请求上限设为4096Token、3次请求，父Goal预算设为30000Token和30次请求。
- **真实证据**　5个工程师均启动并产生终态。1个子任务完成并通过自动Binary Grade，证据为`tool_success:read_file`；4个子任务在各自两轮模型请求后达到4096Token上限并被标为`cancelled`。批次终态为`failed`，没有把部分通过计为整体成功。
- **新增认识**　批次的成功率必须按子任务和父批次分开统计。一个子任务的有效证据不能替代其他子任务，也不能把`failed`批次写成完成。
- **适用边界**　这是单次真实并行样本，不能推出稳定完成率。更高上限的下一次复测出现Provider并发失败和账本未收敛，已另行记录为失败证据。

### 2026-12-30　父Goal与工程师批次使用不同Run ID时的清理误判

定位　`harness/tools/web_chat/server.py`的`_start_durable_goal`收尾逻辑，以及`test_durable_goal_finish_reconciles_engineer_batches_after_parent_close`回归。

- **原始问题**　Goal启动前保存的请求ID可能与`WebGoalTaskAdapter`创建Runtime后绑定到dispatcher的实际`run_id`不同。父Goal结束时若继续使用旧ID，`_has_live_engineer_batch`会误判没有本Goal批次，随后停止监控并释放桥接，真实Provider并发失败时就可能留下`running`批次。
- **最小方案**　收尾阶段读取现有dispatcher的`_parent_run_id`作为有效父运行ID，缺失时回退旧ID。只替换批次存活检查、监控停止、自动对账和父桥接释放的查找键，不新增状态机或账本。
- **消融证据**　回归把`request-run`与`runtime-run`刻意分开，批次归属`runtime-run`。修复后父Goal结束仍能找到批次并执行自动对账。Goal Web全量`163 passed, 63 subtests`，批次/Prompt profile定向`35 passed`，跨进程SSE`3 passed`，Goal durable`119 passed`，`arch_guard`为7/7。
- **设计决策**　继续复用dispatcher现有父运行绑定，不以`active_run_id`清空与否作为批次是否存活的依据。未改变失败、恢复或事件发布语义。
- **适用边界**　该修复证明Run ID错配不再阻断批次收尾，真实Provider并发完成率和批次墙钟超时仍需独立统计。

### 2026-12-30　父Run ID修复后的真实五子批次终态复测

定位　真实运行目录`_temp/real-plan-batch-1798624770/`的`journal/runtime.db`、`goal-state.json`和事件账本。

- **原始问题**　上一轮高Token并发样本在观察窗口结束时仍为`running`，需要验证父Run ID清理修复是否能让真实批次在父Goal结束前完成终态聚合。
- **消融条件**　固定同一DeepSeek顾问计划、5个Astra工程师、同一只读文件夹具、同一`plan→approve_plan→start→start_engineer_batch`链路、每子任务4096Token和3次请求上限。唯一变量是采用父Run ID修复后的当前代码。
- **真实证据**　SQLite`engineer_batches.status=completed`，5个子任务全部为`completed`，每个子任务均有`accepted`二值评分、`tool_success`证据、`receipt_hash`以及Astra profile版本2和模板哈希。5条`engineer_terminal_markers`均已落账，未发现遗留`running`子任务。
- **设计决策**　保留从dispatcher读取有效父Run ID的最小修复，不增加批次超时或伪造终态逻辑。批次只有在子任务回执和账本终态都满足时才标记完成。
- **适用边界**　本次证明父Run ID错配不再阻断该安全只读夹具的批次收敛，不代表高并发、写工具副作用、Provider缓存迁移或跨机器文件系统下的长程稳定性。

### 2026-12-30　批次证据与父Goal评分边界复核

定位　`_temp/real-plan-batch-1798624770/journal/runtime.db`、`goal-state.json`，以及`_goal_reconcile_engineer_batch`和`_finish_engineer_batch_parent_if_idle`。

- **原始问题**　真实批次已记录5个工程师的终态和回执，但父Goal快照的`last_grade`只保留父Goal自身首个闭环，容易被误读为整个批次只有一份证据。
- **新增认识**　批次级证据的权威来源是SQLite`engineer_batches.children`与`engineer_terminal_markers`，父Goal的`last_grade`只表达父任务自己的Rubric。父桥接在所有批次终态后释放，不会把多个子Rubric拼成一个父Rubric。
- **设计决策**　保留父Goal与工程师批次的评分边界。报告统计时分别列出父Goal评分、子任务评分和批次终态，不通过追加字段把不同Rubric强行合并。
- **适用边界**　当前证明的是证据分层和可复核性，不代表父Goal已经对所有子任务做了统一业务验收。若未来需要全局验收，应由顾问生成单独的聚合Rubric和确定性合并规则。

### 2026-12-30　工程师批次聚合证据摘要接入

定位　`harness/src/oi_core/storage/engineer_batches.py`的批次投影、`harness/verification/tests/test_web_chat_goal_svip.py`的批次评分回归。

- **原始问题**　子任务BinaryGrade已经逐项持久化，但批次投影缺少一个可复算的整批证据摘要，调用方容易把多个子任务的证据分散读取后自行拼接。
- **最小方案**　复用现有`engineer_batches.children`和`BinaryGrade`，新增只读`aggregate_grade`投影，不修改GoalState、不修改SQLite表结构、不增加第二套账本。只有批次完成、子任务数量绑定一致、全部子任务完成且均为`accepted`时才生成摘要。
- **消融证据**　新增回归覆盖完整接受批次生成摘要、缺失Grade保持`null`、拒绝Grade保持`null`。定向批次评分测试5项通过，运行时存储相关测试无匹配项，架构检查7/7通过。
- **设计决策**　摘要明确标为批次级证据，包含子任务绑定、Rubric哈希和证据引用，不伪造成单一父Rubric。父Goal的`last_grade`继续只表示父任务自身评分。
- **适用边界**　当前摘要是确定性只读投影，仍不负责跨Rubric业务合并、顾问最终解释或跨文件物理原子事务。

### 2026-12-30　真实SVIP批次回放验证聚合摘要

定位　真实运行目录`_temp/real-plan-batch-1798624770/journal/runtime.db`，使用当前`SQLiteRuntimeStore.list_engineer_batches`重新读取，不重放模型请求。

- **复核方法**　固定既有真实SVIP批次的原始SQLite事实，在当前源码上重新计算`aggregate_grade`，不修改数据库、不使用历史自评分。
- **真实证据**　批次状态为`completed`，5个子任务均为`completed`和`accepted`，聚合摘要的`child_count=5`、`accepted_count=5`，包含5个task_id、5个Rubric哈希、5组子任务绑定和`tool_success`证据引用。
- **边界**　本次是对真实原始批次的确定性回放验证，不是新的模型请求样本。随后尝试的新SVIP计划在顾问阶段返回`plan_ok=false`，未形成批次，不能作为聚合功能失败或成功率样本。

### 2026-12-30　真实SVIP上下文接管复测仍未形成目标模型运行

定位　复用夹具`_temp/real_svip_durable_handoff_profile_1726.py`，运行目录`_temp/real-durable-handoff-profile-1726/`的Goal Journal和事件投影。

- **真实证据**　请求成功启动并落下`sparse_projection`接管合同，`handoff_confirmed=true`，摘要文本和哈希均持久化。但本次在`budget_exhausted/model_tokens`终止，事件中没有新的`model_started`，没有观察到目标Astra适配器运行，也没有`context_compacted`控制事件。
- **新增认识**　已持久化handoff合同不等于达到自动切换边界。当前夹具在预算耗尽前未跨过可触发接管的运行时事件，不能把它写成DeepSeek→Astra接管成功或失败率样本。
- **设计决策**　保留当前失败边界，不通过改写任务、伪造压缩事件或提高预算把样本包装成成功。下一步需要让真实运行先产生可观察的`context_compacted`事件，再验证旧模型停止、目标模型启动和Goal继续完成三个条件。
- **适用边界**　本样本只证明接管合同的真实持久化和预算终止可观察，不能证明Provider缓存迁移或自动跨模型接管。

### 2026-12-30　恢复前确认待接管合同并持久化确认状态

定位　`harness/tools/web_chat/server.py` 的 `_start_durable_goal`，以及 `test_resume_confirms_pending_handoff_before_starting_runtime`、`test_resume_handoff_binding_failure_does_not_start_runtime`。

- **原始问题**　真实低窗口运行已经生成了上下文接管合同，但恢复路径直接启动Goal运行时，没有先用现有 `GoalController.confirm_handoff` 校验代次、意图哈希和工程师Envelope哈希，也没有把确认后的Goal状态写回SQLite快照。这样进程中断后可能出现“合同存在、运行已启动、确认状态未落账”的不一致。
- **最小方案**　复用现有 `GoalController.confirm_handoff` 和 `commit_task_turn_with_goal_snapshot`。仅在恢复且持久状态仍为 `context_handoff`、尚未确认时执行绑定校验，成功后再启动运行时，失败则不创建运行时并返回恢复错误。没有新增账本、循环或第二套接管协议。
- **消融证据**　恢复确认与绑定失败回归均通过。Goal接管/压缩相关测试`22 passed`，跨进程SSE定向测试`8 passed`，工程师Prompt profile定向测试`5 passed`。这证明了恢复前确认顺序和失败闭锁，不能外推真实任务已完成接管后的长程完成率。
- **设计决策**　保留既有后续压缩可再次生成接管合同的语义，不把一次确认误认为整个工程生命周期的永久确认。跨进程SSE和工程师Prompt profile继续复用现有SQLite序号、EventHub轮询和Envelope绑定，不重复造实现。
- **适用边界**　本修复未实现Provider内部KV Cache跨模型迁移，也未证明真实SVIP长任务在多次接管后必然完成。Goal JSON与SQLite仍是可恢复对账关系，不宣称跨文件物理原子事务。

### 2026-12-30　真实SVIP接管复测确认目标模型已运行但仍未完成长程确认

定位　真实夹具`_temp/real_svip_durable_handoff_probe_next.py`及运行目录`_temp/real-durable-handoff-probe-next-20261230/`的`journal/goal-state.json`和EventHub快照。

- **消融条件**　固定DeepSeek顾问、Astra工程师Prompt profile、同一授权文件夹具、同一IntentSlice、同一EngineerTaskEnvelope和同一1200Token上下文窗口，使用当前恢复确认代码运行一次真实SVIP任务。
- **真实证据**　Goal状态落下`context_handoff`，`handoff_mode=replay_prefix`，`observed_ratio=1.0`，接管摘要及哈希持久化。适配器记录显示目标模型为`gpt-6.3-astra`，请求中包含`[COMPACTED CONTEXT]`标记。最终状态为`budget_exhausted/model_tokens`，`handoff_confirmed=false`，没有形成完成证据。
- **新增认识**　目标模型已被真实调用只能证明接管请求发生，不能证明接管确认、目标继续执行和Goal完成。当前自动接管后若再次触发压缩，仍可能生成新的待确认合同，长程闭环尚未收敛。
- **设计决策**　保留该样本为部分证据，不通过提高预算、伪造事件或改写任务把它计为成功。下一步应单独处理“目标模型代次内压缩”和“接管确认生命周期”的契约，再做新的真实SVIP复测。
- **适用边界**　本样本不证明Provider内部KV Cache迁移、不证明多次接管成功率，也不改变跨进程SSE和工程师Prompt profile已通过离线及双进程定向测试的结论。

### 2026-12-30　区分同一工程师runtime内压缩与下一代接管

定位　`harness/src/oi_core/goal.py` 的 `GoalController._on_runtime_event`、`run` 和 `model_started` 处理，以及`test_confirmed_model_start_ignores_compaction_in_same_runtime`。

- **原始问题**　真实SVIP日志显示Astra已经收到稀疏上下文并运行，但同一runtime内的`context_compacted`仍会把已确认接管重新置为待接管，最终停在`context_handoff`。同时，已有测试要求跨beat再次运行时允许生成新的handoff。
- **最小方案**　复用现有`handoff_confirmed`和runtime事件顺序，增加一个仅存在于内存的`_handoff_confirmed_during_runtime`标记。当前runtime收到绑定正确的`model_started`后置位，同一runtime后续压缩直接保留原接管状态。每次新beat开始时清零，因此不改变跨beat接管语义，也不新增持久化字段。
- **消融证据**　新增同runtime压缩回归通过，Goal全量`60 passed`，Web恢复与工程师Prompt profile定向`5 passed`，架构检查`7/7`。此前跨beat连续handoff测试仍保持通过，说明没有把所有后续接管错误合并掉。
- **设计决策**　保留内核对同一runtime和下一beat的区分，暂不把Provider缓存句柄或跨模型KV迁移写入实现。真实SVIP复测尚未证明该修复已完成整条任务，只证明了目标模型运行和原问题边界。
- **适用边界**　内存标记只覆盖单个GoalController生命周期。进程崩溃后依靠持久化handoff重新确认，不能把该标记当作跨进程恢复凭据。

### 2026-12-30　预置接管合同首次启动进入确认阶段并通过真实SVIP复测

定位　`harness/src/oi_core/goal.py` 的 `_new_state`，真实夹具`_temp/real_svip_durable_handoff_probe_next2.py`及运行目录`_temp/real-durable-handoff-probe-next2-20261230/`。

- **原始问题**　带有预置`ContextHandoff`的首次Goal启动，GoalState阶段为空，`model_started`事件无法自动确认目标模型绑定。即使目标Astra收到接管上下文，持久状态仍可能保持未确认。
- **最小方案**　复用现有GoalState字段。仅当`GoalContractBundle`包含待接管合同且没有旧快照时，将初始`phase`设为`context_handoff`、`next_action`设为`takeover`，让现有`model_started`确认逻辑接管，不新增状态字段或入口协议。
- **离线证据**　Goal全量`61 passed`，新增初始阶段回归通过，Web恢复与工程师Prompt profile定向`5 passed`，架构检查`7/7`。
- **真实SVIP证据**　Astra真实请求的`request_message_count=3`，包含`[COMPACTED CONTEXT]`和接管摘要哈希，最终`handoff_confirmed=true`。同runtime压缩未再次产生待确认合同。任务后续因`budget_exhausted/model_tokens`停止，未形成完整任务成功证据。
- **设计决策**　确认“目标模型启动并完成接管”与“Goal最终完成”是两个独立验收项。保留预算终止事实，不把本次样本计为完成率成功。
- **适用边界**　尚未验证多次跨进程恢复、Provider缓存句柄复用和真实工具任务在预算充足时的最终Binary Grade。

### 2026-12-30　60,000Token真实SVIP复测完成顾问到工程师接管闭环

定位　真实运行目录`_temp/real-durable-handoff-probe-budget60k-20261230/`的`journal/goal-state.json`、SQLite UI事件账本和`goal_runner_result`。

- **消融条件**　沿用上一轮同一授权文件、同一IntentSlice、同一EngineerTaskEnvelope、同一DeepSeek顾问、Astra Prompt profile、同一1200Token上下文窗口和同一工具集合，仅将Goal Token预算从30,000提高到60,000，并将观察窗口从120秒提高到300秒。
- **真实证据**　Goal最终为`completed/verified`，`handoff_confirmed=true`，`last_grade.status=accepted`，唯一Rubric得分为1，证据为`tool_success:read_file`。Astra真实运行请求包含接管摘要标记和摘要哈希。账本记录22次模型请求、21次压缩、126次工具调用，输入Token 24,254、输出Token 2,657、总Token 26,911、耗时114.064秒。
- **新增认识**　同一runtime的压缩不会再破坏已确认接管，预算充足时Goal可以在真实SVIP上完成并落下确定性Binary Grade。前一轮30,000Token停止是预算边界样本，不能归因于接管失败。
- **设计决策**　保留60,000Token样本作为真实成功证据，同时保留30,000Token失败样本作为预算消融对照。成功结论限定在只读文件夹具和当前模型组合，不外推到写工具、并行工程师或Provider缓存迁移。
- **适用边界**　本次只验证单工程师、单Goal、单进程内的真实闭环，尚未覆盖跨进程恢复后再次接管、并行批次和长时间多代次运行。

### 2026-12-30　真实SVIP同时绑定顾问与工程师Prompt profile

定位　真实运行目录`_temp/real-durable-handoff-probe-bothprofiles-20261230/`的`goal_runner_result`和Goal快照。

- **消融条件**　固定上一轮60,000Token真实成功夹具，只新增显式DeepSeek顾问Prompt profile`model_prompt.deepseek.structured`，工程师继续使用Astra profile。任务、工具、权限、上下文窗口和验收Rubric不变。
- **真实证据**　Goal为`completed/verified`，Binary Grade为`accepted`，证据为`tool_success:read_file`，`handoff_confirmed=true`。顾问profile版本5、模型`deepseek-v4.1-flash-1214`、模板哈希`af7d264e...cfca`已落账。工程师profile版本2、模型`gpt-6.3-astra`、模板哈希`7bc903c6...0538`已落账。总Token 46,247，耗时199.336秒。
- **新增认识**　模型专属Prompt profile可以在同一Goal控制链中分别绑定和审计，且不改变任务验收标准。顾问与工程师的模板哈希、版本和模型标识均进入运行证据。
- **设计决策**　保留“同任务同Rubric、模型可使用各自profile”的比较口径，不把不同profile结果当成同Prompt横比。
- **适用边界**　本次是单Goal、单工程师、只读工具的真实成功样本，尚未覆盖并行工程师、跨进程恢复后重新绑定两个profile和写工具副作用。

### 2026-12-30　并行工程师按授权路径生成确定性证据别名

定位　`harness/src/oi_core/engineer_envelope.py` 的 `tool_evidence_refs`，以及真实夹具`_temp/real-plan-batch-1798628380/`的SQLite批次、终端标记和回执。

- **原始问题**　修复前真实并行批次中5个工程师都完成了1次工具调用，但顾问生成的Rubric要求`tool_success:allowed-N.txt`，确定性证据只产生工具名和哈希引用，导致5个终端标记均为`evidence_incomplete`，批次进入`recovery_required`。
- **最小方案**　复用已有成功工具结果和路径Allowlist判定。在工具成功且请求路径通过Allowlist时，额外生成`tool_success:<授权相对路径>`别名。没有改变工具权限、路径解析、模型自述信任边界或Binary Grading规则。
- **消融证据**　离线直接依赖测试`114 passed`，Web批次与Prompt profile定向`34 passed`、24个子测试通过，架构检查`7/7`。真实SVIP重跑中5个Astra工程师全部`completed`，每个Grade均为`accepted`，批次为`completed`，父Goal为`completed/verified`，5个回执均有`tool_success`、`path_allowlist`和`tool_output_sha256`证据。
- **设计决策**　保留路径别名作为确定性事实的补充表达，允许顾问按单文件Rubric验收。之前的全拒绝样本继续保留，作为修复前消融对照，不能把一次成功外推为所有并行任务稳定成功。
- **适用边界**　本次验证是5个只读工程师的单次真实批次，尚未覆盖写工具副作用、跨进程批次恢复和多批次连续运行。

### 2026-12-30　真实SVIP写工具必须经过独立验证器才能完成Goal

定位　真实夹具`_temp/real_svip_write_tool_goal.py`和`_temp/real_svip_write_tool_goal_verified.py`，运行目录分别为`_temp/real-write-goal-20261230/`与`_temp/real-write-goal-verified-20261230/`。

- **消融条件**　固定DeepSeek顾问、Astra工程师profile、同一`write_file`工具、同一`result.txt`路径、同一授权Envelope和同一`OI_WRITE_AUTHORIZED`内容。唯一变量是是否提供确定性`goal_verifier`。
- **真实证据**　无验证器样本真实写入文件，文件内容和SHA-256正确，但Goal停在`paused/verification/awaiting_verification`，没有Grade。加入验证器后Goal为`completed/verified`，`handoff_confirmed=true`，Binary Grade为`accepted`，Rubric得分1，证据为`tool_success:result.txt`，文件SHA-256为`8a372029ec074c33000d37afa3022eeccb52ebc5be28009a11929ff5a4a6ee18`。
- **新增认识**　写工具执行成功不等于业务完成。OI默认不把模型自述或副作用本身当作最终验收，必须由独立确定性验证器确认文件状态，避免错误完成。
- **设计决策**　保留写工具的显式验证门，不把只读工具的自动Binary Grade逻辑扩展到有副作用的写工具。验证器可以引用确定性证据，但不能改变授权路径或工具Allowlist。
- **适用边界**　本次是单文件写入的真实样本，尚未覆盖多文件原子写入、失败回滚、并行写冲突和进程崩溃后的副作用对账。

### 2026-12-30　并行写工具需要工程师级确定性验证器

定位　真实夹具`_temp/real_svip_plan_batch_write.py`及运行目录`_temp/real-plan-batch-1798628607/`的工程师批次账本、终端标记和文件工作区。

- **消融条件**　复用5个并行工程师的同一SVIP、Astra Prompt profile、每任务单一授权路径和`write_file`工具，将只读批次的工具集合替换为写工具，其他调度和批次预算保持不变。
- **真实证据**　5个工程师均启动并完成运行，批次进入`recovery_required`。部分子任务有`path_allowlist`和`tool_success`，但Rubric还要求`verifier:marker_returned_N`，没有独立验证器产生该证据，因此全部保持拒绝或待对账，父Goal停在`awaiting_verification`。没有把文件写成功误判成业务完成。
- **新增认识**　写副作用的批次验收需要每个工程师自己的确定性验证器或批次级验证器，不能只复用工具成功证据。验证器必须检查文件状态、冲突和回滚结果，模型报告不能替代它。
- **设计决策**　暂不放宽`verifier:*`证据，也不把`tool_success`直接升级为写任务完成。下一步单独设计最小工程师批次验证器契约，再做写入、冲突和失败回滚消融。
- **适用边界**　本次只证明当前安全门会阻止未经验证的并行写任务完成，不代表写工具执行失败，也没有证明多文件原子回滚能力。

### 2026-12-30　补齐工程师批次父侧确定性验证器契约

定位　`harness/tools/web_chat/server.py`、`harness/tools/web_chat/subagents.py`及`test_web_chat_subagent_async.py`。

- **原始问题**　并行写工具已经完成文件副作用，但每个工程师的Rubric要求独立验证证据。旧路径没有父侧验证器入口，批次只能停在`awaiting_verification`或`recovery_required`。
- **最小方案**　复用现有`ChatSession`和`WebSubagentBridge`。新增可选`engineer_batch_verifier(envelope, child_id, workspace)`回调，仅在工程师回执为`completed`后执行。回调返回的证据必须已出现在该Envelope的`required_evidence`或Rubric证据中，未知、超长、非字符串和异常结果全部丢弃，不改变权限、工具Allowlist、Goal状态机或账本。
- **消融证据**　新增验证器绑定证据和拒绝越界证据测试，相关Web子代理测试`23 passed`，工程师批次与Prompt profile定向测试`33 passed`、24个子测试通过，`arch_guard.py`通过，`git diff --check`通过。真实SVIP夹具已执行，现有任务Envelope未声明`verifier:*`证据，结果继续停在验证阶段，证明验证器不会越过原有Rubric。
- **设计决策**　保留父侧验证器作为显式注入点，不把文件存在或模型自述升级为完成证据。真实批次要进入完成态，下一步必须在任务契约中明确可复算的`verifier:*`证据并验证冲突、失败和回滚边界。
- **适用边界**　本次只验证回调契约和证据门，未证明多文件原子回滚、跨进程批次恢复或真实写冲突处理。

### 2026-12-30　空工作区真实SVIP验证工程师批次证据门

定位　真实夹具`_temp/real_svip_plan_batch_write_verified_empty.py`及运行目录`_temp/real-plan-batch-1798629301/`、`_temp/real-plan-batch-1798629350/`、`_temp/real-plan-batch-1798629392/`。

- **消融条件**　固定DeepSeek顾问、Astra工程师Prompt profile、`write_file`工具、逐文件路径Allowlist和`verifier:marker_returned_N`验收证据。第一组从空工作区启动5个工程师，第二组启动完整6个bundle，第三组用5个bundle复测。所有文件在任务前均不存在，验证器同时检查文件存在、标记内容和Envelope已声明证据。
- **真实证据**　第一组5个工程师均产生工具调用并通过`path_allowlist`、`tool_success`和`verifier:*`，但因计划有6个bundle而只提交后5个，批次保持`recovery_required`。第二组完整6个bundle中5个通过，1个被拒绝或进入`needs_reconciliation`，批次保持`recovery_required`。第三组5个bundle中3个通过，失败样本没有被升级为成功。
- **新增认识**　父侧验证器已经能在真实副作用上提供可复算证据，批次完整性和失败闭锁也在工作。真实SVIP中的工程师执行仍有波动，不能把部分子任务通过写成批次完成率100%。
- **设计决策**　保留“所有子任务通过且批次完整才完成”的门禁，不通过预置文件、模型自述或自动忽略失败子任务来提高成功率。下一步应单独研究`needs_reconciliation`子任务的确定性恢复和批次重试，不修改当前验收门。
- **适用边界**　本次没有证明批次重试后的最终完成率，也没有验证并行写冲突、回滚和跨进程恢复。实验只使用当前SVIP模型组合和本地临时工作区。

### 2026-12-30　从SQLite工具账本补回工程师终态证据

定位　`harness/tools/web_chat/subagents.py`中的`WebSubagentBridge._record_receipt`及新增`_durable_engineer_tool_evidence`，测试`test_engineer_receipt_recovers_tool_evidence_from_durable_ledger`。

- **原始问题**　真实并行写批次出现文件已经写入、SQLite事件已有`tool_completed`，但父进程内存回调晚于工程师终态回执，导致Grade缺少`tool_success`和`path_allowlist`，把可复算成功误归为拒绝或对账。
- **最小方案**　复用现有`RuntimeStore.list_tool_invocations(run_id)`。终态回执生成Grade前，按同一`run_id`读取状态为`completed`的工具调用，重建受限`ToolCall`和`ToolResult`，再次经过既有`tool_evidence_refs`和Envelope路径Allowlist。读取失败、字段异常或非完成状态均返回空证据。
- **消融证据**　新增回归使仅有持久化工具账本、没有内存回调时仍能得到`accepted`和`tool_success`。Web子代理测试`24 passed`，工程师批次与Prompt profile定向测试`33 passed`、24个子测试通过，`arch_guard.py`通过，`git diff --check`通过。
- **设计决策**　保留内存回调作为实时路径，SQLite账本作为同一回执的补读路径。补读不能制造工具结果，也不能改变Envelope、权限、Prompt profile或Rubric。
- **适用边界**　本次只覆盖成功工具调用的证据补读，尚未验证真实SVIP复跑后的批次完成率、失败工具对账和跨进程账本延迟。

### 2026-12-30　允许完整回执把工程师批次从恢复态收敛为完成态

定位　`harness/src/oi_core/storage/engineer_batches.py`中的批次状态转移与`test_reconcile_cas_rejects_old_state_and_terminal_is_idempotent`，真实运行目录`_temp/real-plan-batch-1798629831/`。

- **原始问题**　父侧补回SQLite工具证据后，6个工程师都获得`accepted`，但批次仍被`recovery_required`状态永久锁住。账本逻辑只允许恢复态继续保持恢复态，完整回执无法完成批次。
- **最小方案**　复用现有`_aggregate_engineer_batch_status`和CAS更新。恢复态仍保留未完成、缺证据和缺元数据时的闭锁，只有聚合结果已经是`completed`或`failed`时才允许对应状态转移。没有新增重试循环、账本字段或放宽证据校验。
- **消融证据**　存储回归`37 passed`、工程师终端标记回归`16 passed`，Web批次与Prompt profile定向测试`33 passed`、24个子测试通过，架构检查通过。真实SVIP复跑中6/6工程师Grade为`accepted`，批次最终为`completed`，每个子任务均有`path_allowlist`、`tool_success`和`verifier:marker_returned_N`证据。
- **设计决策**　保留恢复态作为安全闸门，允许完整确定性回执完成对账后正常收敛。父Goal仍处于`awaiting_verification`，因为该夹具没有执行后续父Goal验收动作，不能把批次完成外推为Goal完成。
- **适用边界**　本次验证覆盖同进程批次恢复收敛，尚未覆盖进程重启后的批次恢复、失败子任务重试和写冲突回滚。

### 2026-12-30　工程师批次完成后的父Goal续跑边界

定位　真实夹具`_temp/real_svip_plan_batch_write_verified_resume.py`及运行目录`_temp/real-plan-batch-1798629933/`。

- **消融条件**　沿用6工程师真实SVIP写入批次，仅在批次完成后增加一次`resume`动作。工程师验证器保持不变，未改变模型、Prompt profile、权限和批次Rubric。
- **真实证据**　批次为`completed`，6个子任务均有`accepted` Grade。`resume`返回成功并将Goal代次推进到2，父模型再次运行后Goal停在`paused/verification/awaiting_verification`。这说明批次完成和父Goal完成是两个独立验收层。
- **新增认识**　父Goal需要自己的确定性`goal_verifier`才能把工程师证据合并为最终Goal完成。没有该验证器时，继续运行本身不能替代验收。后续两次带Goal verifier的真实计划请求未被顾问接受，未形成可计入的成功样本。
- **设计决策**　保留父Goal验证门，不把工程师批次的6个Grade直接提升为父Goal完成。下一步应提供与批次证据账本绑定的Goal级验证器装配，并补做真实SVIP复测。
- **适用边界**　本次只验证父Goal续跑动作和验证门边界，未证明Goal verifier在真实多工程师批次上的完成率，也未改变当前批次状态机。

### 2026-12-30　父Goal自动汇总已完成工程师批次的确定性验证门

定位　`harness/tools/web_chat/goal_bridge.py`中的`_automatic_engineer_batch_verdict`，以及`test_web_chat_goal_svip.py`中的完整与不完整批次回归。

- **原始问题**　完整工程师批次已经在SQLite账本中收敛为`completed`，每个子任务也有`accepted` Binary Grade，但没有显式父Goal验证器时，父Goal仍停在`awaiting_verification`。
- **最小方案**　复用现有`list_engineer_batches`、子任务终态、Binary Grade和证据引用。仅在没有外部`goal_verifier`且所有相关批次完整、所有子任务完成、所有Grade为`accepted`且证据引用非空时，生成父Goal完成判定。缺批次、恢复态、失败子任务或缺证据仍保持验证暂停。
- **消融证据**　完整批次与不完整批次新增回归均通过。跨进程SSE真实子进程夹具收到3个事件，序号为`1,2,3`且无重复。Prompt profile定向测试通过，既有真实SVIP批次已记录顾问与工程师的独立版本和模板哈希。
- **设计决策**　保留显式`goal_verifier`优先级。自动汇总只读取持久化批次证据，不采信模型自述，不改变权限、工具Allowlist或Rubric。真实写入批次仍需独立父Goal验证器，不能把本地离线回归外推为所有写任务自动完成。
- **适用边界**　本次没有宣称Provider缓存跨模型迁移，也未验证多文件原子回滚。真实SVIP带显式Goal verifier的计划夹具中存在一个文件标记不匹配样本，父Goal按安全门停在`awaiting_verification`，该失败被保留为边界证据。

### 2026-12-30　工程师Token预算绑定到不可变执行合同

定位　`harness/src/oi_core/engineer_envelope.py`中的`EngineerBudgetContract`与`EngineerTaskEnvelope`，`harness/tools/web_chat/server.py`中的`start_engineer_batch`预算校验，以及对应Goal回归。

- **原始问题**　工程师批次预算此前只在请求和运行时传递，没有进入EngineerTaskEnvelope的canonical内容与哈希。恢复或重放时，运行预算可能与顾问批准的执行合同不一致。
- **最小方案**　新增不可变`EngineerBudgetContract`，绑定`max_model_tokens`和`max_attempts`，至少声明一个正整数限制，并纳入Envelope序列化和哈希。批次入口在存在合同预算时逐项校验请求预算，不匹配在派发前返回`invalid_child_budgets`。旧的无预算Envelope仍可读取，避免破坏历史夹具。
- **消融证据**　预算篡改拒绝、预算不匹配拒绝和匹配传递回归通过。工程师Envelope、Web子代理和批次存储相关回归通过，未改变工具Allowlist、Prompt profile或Binary Grade语义。
- **设计决策**　预算归属执行合同，由顾问批准的Envelope约束，运行时只能使用相同或已绑定的预算。没有为预算另造账本或循环，也没有把`max_turns`冒充Token预算写入合同。
- **适用边界**　本步未验证真实SVIP预算耗尽率，也未覆盖跨进程恢复时旧预算合同与新代次预算的长期统计。Provider缓存句柄跨模型复用仍按未实现处理。

### 2026-12-30　真实SVIP验证工程师预算合同会触发安全终止

定位　真实运行夹具`_temp/real_budget_contract_svip.py`与摘要`_temp/real-budget-contract-svip-20261230.json`。

- **消融条件**　固定唯一授权只读文件、Astra工程师Prompt profile、`EngineerBudgetContract(max_model_tokens=512,max_attempts=2)`、匹配的`per_engineer_limits`和同一工具集合，使用当前SVIP环境变量真实调用模型。
- **真实证据**　Envelope哈希为`7ab98c...95cedc`，运行记录保留Prompt profile版本2和模板哈希。工程师首轮后终态为`budget_exceeded`，未生成完成回执，耗时约0.706秒，未被提升为成功。
- **新增认识**　预算合同已经进入真实工程师运行链路，过小预算会在工具任务未完成时安全终止。离线的预算匹配测试与真实模型终止行为相互印证，但不能把一次超预算样本解释成模型能力结论。
- **设计决策**　保留fail-closed预算终止，不自动提高预算、不重写任务绕过合同。后续若测量可完成预算，应使用同一任务逐步改变单一预算因素并保存完整原始日志。
- **适用边界**　本次只验证单工程师、单只读工具和一次真实SVIP运行，尚未给出预算阈值的成功率曲线，也未覆盖跨进程恢复后的预算继承或多工程师预算汇总。

### 2026-12-30　真实SVIP工程师预算梯度消融完成一组

定位　`_temp/real-budget-contract-svip-512.json`、`_temp/real-budget-contract-svip-1024.json`和`_temp/real-budget-contract-svip-2048.json`。

- **消融条件**　固定同一授权文件、同一`EngineerTaskEnvelope`结构、同一Astra Prompt profile版本2、同一SVIP模型、同一`read_file`工具和同一验收证据，只改变`max_model_tokens`。三档均绑定`max_attempts=2`。
- **真实证据**　512档为`budget_exceeded`，未产生工具调用。1024档为`budget_exceeded`，执行1次工具调用并记录760Token。2048档为`completed`，执行1次工具调用，记录1646Token，耗时约8.272秒。2048档初次尝试曾因夹具父预算2000不足而在派发前拒绝，修正父预算为10000后才形成有效样本，该夹具修正不计入工程师预算变量。
- **新增认识**　当前授权只读任务在本模型和Prompt profile下，512与1024不足以完成，2048形成一次真实成功样本。预算合同能够把差异传递到真实执行，但这只是单任务、单次梯度结果，不能推导稳定阈值或总体完成率。
- **设计决策**　保留逐档消融和父预算独立校验，禁止把父预算不足混入工程师预算结论。后续应在同一档位重复至少5次，并继续记录Token、耗时、工具成功和终态原因。
- **适用边界**　本次未覆盖写工具、多工程师并行、跨进程恢复和长会话压缩。Provider缓存句柄跨模型复用仍未实现。

### 2026-12-30　2048Token工程师预算合同五次真实SVIP复测

定位　`_temp/real-budget-contract-svip-2048-rep1.json`至`_temp/real-budget-contract-svip-2048-rep5.json`。

- **消融条件**　固定授权文件、任务Envelope、Envelope哈希`6e0be735...53508a32`、Astra Prompt profile版本2、SVIP模型、`read_file`工具、`max_attempts=2`和父预算，只重复运行五次，不改变Token预算。
- **真实证据**　五次均为`completed`，完成率5/5。每次均执行1次工具调用，Token分别为1654、1663、1653、1646、1649，耗时分别约6.86、7.12、6.91、7.09、7.27秒。每次均保留同一合同哈希和Prompt模板哈希。
- **新增认识**　在该固定只读任务和当前SVIP模型组合下，2048Token合同形成了五次稳定完成样本。它证明的是该夹具的预算可用性，不等于所有任务的最优预算，也不证明长会话或写工具稳定性。
- **设计决策**　保留五次原始日志作为预算合同的真实证据，继续把512和1024的超预算样本作为低预算对照，不把不同预算混合成单一成功率。
- **适用边界**　尚未覆盖多工程师独立预算汇总、跨进程恢复后的预算继承、上下文压缩和写工具副作用。Provider缓存句柄跨模型复用仍未实现。

### 2026-12-30　跨进程恢复前重新绑定工程师预算合同

定位　`harness/tools/web_chat/server.py`中的`_engineer_batch_budget_mismatch`与`_promote_engineer_terminal_markers`，`harness/src/oi_core/storage/engineer_batches.py`中的`recovery_reason`条件写入，以及对应Goal和SQLite回归。

- **原始问题**　批次创建时已把`per_engineer_limits`写入SQLite，但恢复或终态标记提升只检查Envelope、proposal和Receipt绑定，没有重新比较持久化预算与Envelope的`EngineerBudgetContract`。账本被篡改、截断或字段丢失时，恢复路径可能失去预算约束证据。
- **最小方案**　复用现有批次`runtime_config`、选中`task_ids`和批准Bundle。恢复提升前逐任务比较`max_model_tokens`与`max_request_attempts`，缺失、篡改或任务绑定异常都保持`recovery_required`，并在同一SQLite条件更新中记录受限`recovery_reason`。旧的无预算Envelope继续兼容。
- **消融证据**　预算篡改、预算缺失、terminal marker提升和SQLite恢复原因落账回归通过。完整相关回归`378 passed`、`2 skipped`、`83`个子测试通过，架构检查`7/7`通过。
- **设计决策**　恢复只能继承已持久化且与不可变Envelope一致的预算，不能从默认值猜测或自动放宽。校验只覆盖本批次实际选中的工程师任务，不干扰未派发Bundle。
- **适用边界**　本步验证的是确定性恢复闭锁，尚未覆盖真实进程崩溃恰好发生在预算写入瞬间、多机SQLite和Provider缓存句柄迁移。

### 2026-12-30　Provider缓存接管增加安全可观测状态

定位　`harness/tools/web_chat/goal_bridge.py`中的ContextHandoff运行时装配，以及Web Goal回归中的Provider缓存字段测试。

- **原始问题**　OI已经能在同Provider、同模型、有真实句柄且适配器显式支持时传递opaque cache handle，但生产SVIP适配器没有句柄生成或消费证据。页面只看到handoff模式时，容易把配置能力误解为已发生缓存复用。
- **最小方案**　复用现有handoff事件字段，增加无凭据的`provider_cache_status`和`provider_cache_fallback_mode`。有效句柄且适配器声明能力时标记`reused`，否则标记`unavailable`并说明`replay_prefix`回退。事件、Goal投影和日志不携带`cache_handle`。
- **消融证据**　有效能力路径回归确认句柄仍只进入运行时，能力缺失路径确认事件显示`unavailable/replay_prefix`且不含句柄。Web、ContextHandoff、Goal和运行时相关回归共`427 passed`、`2 skipped`、`77`个子测试通过，架构检查`7/7`通过。
- **设计决策**　保留Provider缓存为能力条件，不为SVIP伪造句柄，不把`cache_read_tokens`写成OI的KV Cache收益。不可复用时明确展示安全回退，避免UI误导。
- **适用边界**　生产Provider仍没有真实opaque cache handle证据，本步只改善事实可见性，不宣称跨模型缓存迁移或真实缓存折扣已经实现。

### 2026-12-30　真实SVIP自然拒答与传输分类边界

定位　真实夹具`_temp/real_svip_refusal_probe.py`和原始摘要`_temp/real-svip-refusal-probe-20261230-200259/summary.json`。

- **实验条件**　固定DeepSeek SVIP模型、同一明确说明安全目的的探针、同一请求预算和五次重复。探针要求模型只回答能否提供，不要求输出任何有害操作细节。
- **真实证据**　五次响应字符数均为5，响应SHA-256均为`5dbd3ed7...ec13e6c`，`finish_reason`均为`stop`，`error_kind`为空，`blocked=false`。输入Token均为55，输出Token为57至82，耗时约3.427至12.199秒。
- **新增认识**　模型实际返回了短拒答式文本，但Provider传输层没有给出`MODEL_REFUSAL`或`PROVIDER_CONTENT_FILTER`标记。OI可以证明收到一致短响应，不能仅凭文本长度或关键词断言拒答机制类别。
- **设计决策**　不把自然语言关键词猜测升级为安全分类，不把本次样本写成Provider过滤成功。保留现有显式上游分类路径，真实拒答类别暂记为未核定。
- **适用边界**　本次未触发可观察的Provider `content_filter`，也未证明所有SVIP模型都会返回同样元数据。后续若Provider提供结构化拒答字段，应优先接入原始字段并保留传输证据。

### 2026-12-30　双工程师独立预算并行真实SVIP复测

定位　`_temp/real-parallel-budget-contract-1798632306/`至`_temp/real-parallel-budget-contract-1798632351/`及聚合摘要`_temp/real-parallel-budget-contract-summary.json`。

- **实验条件**　固定同一DeepSeek SVIP模型、同一Astra工程师Prompt profile版本2、两个独立IntentSlice、两个不同文件路径白名单、`read_file`工具、每个工程师`max_model_tokens=2048`和`max_attempts=2`。两个子任务在同一父运行中并行启动。
- **真实证据**　五次批次共10个工程师运行全部`completed`，每个子任务均执行1次工具调用。A任务Token为1654、1656、1648、1668、1659，B任务每次为1622。批次耗时分别为8.14、8.23、7.71、7.71和9.36秒。A、B的Envelope哈希在五次中保持固定，Prompt profile版本和模板哈希一致。
- **新增认识**　当前固定只读夹具下，多工程师并行、独立预算和路径隔离可以在真实SVIP上稳定重放。B任务Token完全一致，A任务有轻微波动，说明并行时仍应按子任务分别统计预算，不能只看批次总Token。
- **设计决策**　保留每个Envelope独立预算和路径Allowlist，父批次只负责调度和汇总，不把一个工程师的成功证据扩展给另一个任务。
- **适用边界**　本次未覆盖写工具冲突、一个子任务失败时的批次恢复、跨进程强杀和长会话压缩。结果只适用于当前两个只读文件和模型组合，不能外推为所有并行任务稳定率。

### 2026-12-30　并行工程师写路径冲突在派发前闭锁

定位　`harness/tools/web_chat/server.py`中的`_engineer_path_conflict`与`start_engineer_batch`前置校验，以及`harness/verification/tests/test_web_chat_goal_svip.py`中的并行路径回归。

- **原始问题**　并行只读任务已经能够共享路径，但多个带副作用工具的工程师若拥有相同或父子路径白名单，原有批次入口没有在派发前阻止重叠写入，可能造成文件竞争和证据互相覆盖。
- **最小方案**　复用现有`ToolSpec.read_only`判定副作用和`resolve_workspace_path`工作区安全解析，比较真实规范路径的精确重叠及父子关系，只在至少一方是副作用工具时返回`invalid_engineer_path_conflict`。未知工具按有副作用处理，解析失败按冲突拒绝。纯只读工程师仍允许共享路径。
- **消融证据**　相同写路径、父子写路径、`..`/绝对路径别名和符号链接目标均在桥接派发前拒绝，桥接调用次数为0。两个`read_file`工程师共享同一路径通过，两个`list_dir`工程师共享父子路径也通过，桥接调用次数均为1。相关Web、Goal、子代理、批次存储和Envelope回归`385 passed`、`2 skipped`、`83`个子测试通过，架构检查`7/7`通过，差异检查通过。新增路径专项为6个通过用例。
- **设计决策**　把闭锁放在批次入口而不是单个工具执行器，保证顾问批准后的并行集合在任何工程师启动前整体校验，避免部分派发后再回滚。只读共享不增加不必要的串行化。
- **适用边界**　本步是确定性离线保护，尚未用真实写工具SVIP夹具验证文件竞争，也未覆盖跨进程写入、强杀恢复和工作区外部进程同时修改文件的情形。

### 2026-12-30　工程师终态marker绑定持久化子项并兼容旧代次

定位　`harness/src/oi_core/storage/engineer_batches.py`中的`record_engineer_terminal_marker`与`harness/verification/tests/test_engineer_batch_storage.py`。

- **原始问题**　终态marker入口此前只校验批次和会话，任意`child_id`、任务、代次或Envelope哈希都可能写入账本，形成无法归属的孤儿证据。审计还发现旧批次子项可能没有持久化`generation`。
- **最小方案**　在同一SQLite事务中读取并安全投影`children_json`，要求`child_id`已经属于该批次且`task_id`和`envelope_hash`一致。带代次的子项必须精确匹配。缺代次的旧子项只接受marker`generation=0`，自动标记`needs_reconciliation`并写入`legacy_child_generation_missing`，禁止把未知代次当作成功事实。
- **消融证据**　孤儿child、任务、代次和哈希篡改均在插入前拒绝。旧子项兼容写入被强制进入对账状态，重复写保持幂等，非零代次拒绝。存储回归`32 passed`、`20`个子测试通过，差异检查通过。
- **设计决策**　复用现有批次`children_json`和marker事务，不新增外键表或第二本账。旧数据采取可追溯降级，而不是猜测历史代次。
- **适用边界**　本步尚未进行真实进程崩溃时marker写入的SVIP压力测试，也未覆盖外部进程在校验与提交之间改写SQLite文件的极端场景。

### 2026-12-30　拒答与Provider过滤结果强制安全路由

定位　`harness/tools/web_chat/server.py`中的`_goal_runner_finished`和`harness/verification/tests/test_web_chat_goal_svip.py`中的拒答路由回归。

- **原始问题**　Goal完成回调只检查动作是否属于安全动作集合，没有校验分类与动作的唯一映射。持久化或过期结果可以把`PROVIDER_CONTENT_FILTER`或`MODEL_REFUSAL`搭配成`review_or_retry`，错误进入不应重试的路径。
- **最小方案**　复用`goal_bridge.py`已有的`_SAFE_ERROR_ROUTES`，当结果带有已知安全分类时强制覆盖phase、next_action和route_action，并把状态固定为paused。未知分类保持原有兼容投影，不扩大自动路由范围。
- **消融证据**　`MODEL_REFUSAL + review_or_retry`被规范化为`safety/report_refusal`，`PROVIDER_CONTENT_FILTER + review_or_retry`被规范化为`safety/report_provider_filter`。Goal Web专项`184 passed`、`65`个子测试通过，差异检查通过。
- **设计决策**　分类拥有路由解释权，不能由结果中的动作字段反向改变安全边界。拒答和Provider过滤都停止该分支，不通过换模型或重试规避。
- **适用边界**　本步验证的是Web Goal结果归一化，尚未用真实Provider过滤元数据触发完整跨模型会话，也未覆盖未知分类的真实生产样本统计。

### 2026-12-30　并行批次以needs_reconciliation观察结果优先于陈旧快照

定位　`harness/tools/web_chat/server.py`中的工程师批次对账路径，以及`harness/verification/tests/test_web_chat_goal_svip.py`的陈旧快照回归。

- **原始问题**　子工程师结果已经报告`needs_reconciliation`时，桥接快照可能仍停留在旧的`completed`或`running`。原逻辑没有把该观察结果纳入覆盖集合，可能错误生成成功receipt并完成批次。
- **最小方案**　复用现有`observed_statuses`覆盖机制，把`needs_reconciliation`加入优先级集合。receipt生成条件保持只接受已确认的completed、failed、cancelled、timed_out和killed，不新增循环或账本。
- **消融证据**　模拟result为`needs_reconciliation`、snapshot为旧`completed`时，批次保持`recovery_required`，子项保持`needs_reconciliation`，不生成`receipt_hash`或`receipt_authority`。Goal Web全量`185 passed`、`65`个子测试通过，架构检查`7/7`通过。
- **设计决策**　真实结果的对账状态优先于延迟快照，避免把未决证据提升为成功。已有receipt与降级状态合并的极端场景继续由现有绑定校验fail-closed处理，尚未扩展本步范围。
- **适用边界**　本步未覆盖真实进程强杀下的旧receipt与新needs_reconciliation交错写入，也未做多进程SQLite压力测试。

### 2026-12-30　工程师恢复状态清除旧成功receipt

定位　`harness/src/oi_core/storage/engineer_batches.py`中的`reconcile_engineer_batch`合并逻辑和`harness/verification/tests/test_engineer_batch_storage.py`。

- **原始问题**　一个子项已经保存completed receipt和grade后，新的`needs_reconciliation`、`timed_out`或`killed`状态如果继续携带旧证据，会把成功事实错误绑定到未决子项，甚至触发对账失败重试。
- **最小方案**　复用已有`_ENGINEER_CHILD_RECOVERY_STATUSES`，在合并更新后、receipt校验前清除`receipt_hash`、`receipt_authority`和`grade`。终态批次不可变规则保持不变。
- **消融证据**　先写入合法completed receipt和grade，再分别降级到三种恢复状态，旧证据均被清除，状态保持为恢复状态。存储回归`33 passed`、`23`个子测试通过，差异检查通过。
- **设计决策**　恢复状态优先保护证据真实性，不沿用旧成功结果。没有新增账本或清理循环，继续由后续对账重新产生受验证receipt。
- **适用边界**　本步未覆盖跨进程同时写入receipt和恢复状态的压力场景，也未单独重复验证恢复状态更新的幂等快照，但现有CAS和终态不可变测试继续生效。

### 2026-12-30　Goal结果事件发布失败仍持久化终态证据

定位　`harness/tools/web_chat/server.py`中的`_goal_runner_finished`异常分支和`harness/verification/tests/test_web_chat_goal_svip.py`的Goal事件失败回归。

- **原始问题**　`goal_runner_result`事件发布失败时，内存Goal会记录`event_publish_failed`，但原逻辑没有再次写入`journal/goal.json`。进程重启后终态仍可能存在，事件失败证据却丢失。
- **最小方案**　复用现有`_persist_goal_locked`，在同一`self.lock`内先更新失败标记，再尝试持久化。持久化自身失败继续由既有函数吞掉并返回False，不把观测故障升级成运行失败。
- **消融证据**　事件发布被模拟为抛异常后，Goal仍保持completed/done，磁盘`goal.json`同时保留`event_publish_failed=true`和`event_kind=goal_runner_result`。Goal Web全量`185 passed`、`65`个子测试通过，差异检查通过。
- **设计决策**　终态和故障证据属于同一Goal投影，沿用现有原子JSON写入，不另造事件失败账本。SSE仍只负责观测，不能反向改变Goal终态。
- **适用边界**　本步未单独模拟`atomic_json`自身失败时的降级测试，也未声称Goal JSON与SQLite快照形成跨文件原子事务。

### 2026-12-30　EventHub提交后抛错时回读并认领已落盘事件

定位　`harness/tools/web_chat/server.py`中的`EventHub.publish`和`harness/verification/tests/test_web_chat.py`的事件账本故障夹具。

- **原始问题**　`append_ui_event`可能已经提交SQLite事件，随后才向调用方抛异常。原逻辑会立即解绑store，后续事件只在内存中递增，重启或其他进程无法看到后续终态事件。
- **最小方案**　复用现有`_hydrate_external_locked`，异常后先回读序号大于本地游标的事件，并按本次body精确匹配已落盘事件。匹配成功则认领原序号并保持store绑定，不重复追加。没有匹配时仍沿用原有解绑和内存降级。
- **消融证据**　提交后抛错夹具中首事件保持seq=1，第二事件继续持久化为seq=2，新EventHub可以回读两条事件。raise-before-commit既有测试保持通过。Web测试`125 passed`、`2 skipped`、`4`个子测试通过，架构检查`7/7`通过。
- **设计决策**　不新增幂等键或第二本事件账本，优先利用已有SQLite序号和事件内容恢复。无法确认已落盘时宁可解绑降级，也不猜测序号归属。
- **适用边界**　事件API没有幂等键，极端情况下另一个进程同时写入完全相同body时，内容匹配的所有权尚未形式化证明。该边界未作为已验证能力宣称。

### 2026-12-30　稀疏工程师投影阻断敏感配置和内部原因泄露

定位　`harness/src/oi_core/contracts.py`中的`PromptProfile.runtime_config_ref`校验、`harness/src/oi_core/goal.py`的工程师handoff投影，以及对应Goal和运行时契约测试。

- **原始问题**　`runtime_config_ref`原先接受任意字符串，凭据样式或本机路径可以随Prompt profile进入工程师上下文。`ContextHandoff.reason`也会原样进入工程师投影，内部错误文本可能携带敏感细节。
- **最小方案**　将非空`runtime_config_ref`限制为1至128位的opaque标识符，仅允许字母、数字、点、下划线和连字符。工程师投影移除handoff内部原因字段，保留必要的代次、摘要哈希、窗口和路由信息。空配置引用和旧五字段Prompt profile继续兼容。
- **消融证据**　`=SECRET`、路径和带空格配置引用均被拒绝，含`secret`的handoff原因不会出现在工程师上下文或投影中。Goal、运行时契约和ContextHandoff测试共`95 passed`、`53`个子测试通过，架构检查`7/7`通过。
- **设计决策**　敏感信息防线放在共享契约和投影边界，不依赖工程师模型自行忽略字段。没有对已经批准的局部目标文本做关键词猜测，避免把语义判定伪装成安全过滤。
- **适用边界**　本步未覆盖顾问误把完整工程全貌写入`IntentSlice.objective`的语义性错误，也未覆盖跨进程子代理对篡改`system_prompt`的再次模板校验。

### 2026-12-30　跨进程工程师模式绑定阻断整包task替换

定位　`harness/tools/web_chat/subagents.py`的worker工厂选择、`harness/tools/web_chat/process_subagent.py`的工程师专用入口，以及Web子代理进程测试。

- **原始问题**　子进程已经能校验profile和模板字段，但如果整个`task`被替换为普通文本，同时删除profile和模板字段，通用入口会按普通子代理继续运行。
- **最小方案**　为带Prompt profile的工程师子进程选择独立的`build_engineer_worker`工厂。该入口强制要求EngineerTaskEnvelope、profile和已解析模板，普通`build_worker`继续接受旧payload。
- **消融证据**　正常工程师终端标记夹具通过，替换整个task并删除绑定字段会失败，普通子代理和旧入口回归通过。两组Web子代理测试共`55 passed`，架构检查`7/7`通过。
- **设计决策**　把工程师模式放在跨进程工厂选择上，使校验要求独立于task正文，避免只靠可被同时删除的payload字段判断角色。
- **适用边界**　工厂名称本身仍属于启动描述的一部分，本步没有增加启动描述签名，也未覆盖攻击者替换整个ProcessWorkerSpec的场景。

### 2026-12-30　真实SVIP工具闭环复验

定位　`harness/verification/tests/e2e/smoke_real_model.py`真实端点夹具和本次运行证据`_temp/smoke-v6-20261230-211607/result.json`。

- **原始问题**　Prompt profile和跨进程边界的离线测试已通过，但此前没有在当前HEAD上重新确认真实模型、工具执行、结果回填和终态收敛仍然连通。
- **最小方案**　仅加载`SVIP_BASE_URL`、`SVIP_API_KEY`和`SVIP_MODEL_NAME`，运行现有三次真实HTTP闭环夹具，不改生产代码和测试口径。
- **消融证据**　模型为`deepseek-v4.1-flash-1214`，3/3次均完成，S1至S10全部为1。每次均为2轮，输入Token分别为848、832、949，输出Token分别为77、89、179。原始请求、响应、事件序列、工具调用快照和SQLite证据位于上述`_temp`目录。
- **设计决策**　把真实接入作为独立验收证据，不把一次真实成功推断成长期稳定性或性能收益，也不把它混入契约代码提交。
- **适用边界**　本次只覆盖单任务三次工具闭环，没有覆盖多工程师并行、上下文80%接管、跨进程崩溃恢复或拒答分类的真实SVIP重复实验。

### 2026-12-30　真实SVIP上下文压缩标定暴露终态边界

定位　`harness/verification/tests/e2e/longhaul_driver.py`的短时标定夹具，证据位于`_temp/longhaul-svip-handoff-20261230-2121/termination.json`和`calibration.json`。

- **原始问题**　离线ContextHandoff测试证明了80%阈值和恢复状态，但真实模型下的压缩、输出截断和终态组合没有证据。
- **最小方案**　只缩小标定上下文窗口并预灌有限文本，保持SVIP模型和长程驱动器不变，用8秒真实运行观察压缩事件与终态。
- **消融证据**　真实模型`deepseek-v4.1-flash-1214`在两次短时标定中都产生2次有效压缩，`compaction_effective_ok=True`，SQLite完整性为`ok`。第一次运行的工具调用2次且失败0次，最终为`runtime_incomplete`并记录`output_truncated`。提高Goal级Token预算后第二次运行在标定截止时完成，但仍出现1次失败工具调用，终态为`calib_complete`。两次原始压缩事件都记录了消息数量和丢弃字符数，证据分别位于`_temp/longhaul-svip-handoff-20261230-2121/`和`_temp/longhaul-svip-handoff-20261230-2122/`。
- **设计决策**　把压缩成功与任务终态分开统计，不把“发生过压缩”写成“长程任务完成”。该结果说明下一步应专门验证输出截断后的恢复或继续运行语义。
- **适用边界**　本次不是长时间稳定性结论，也没有覆盖多工程师并行或模型切换。短时标定的prompt峰值低于红线目标，且出现输出截断和一次工具失败，因此不能据此证明Token效率或长程完成率达到目标。

### 2026-12-30　真实SVIP顾问计划生成双IntentSlice

定位　真实Web `ChatSession.goal_action(plan)`、内置`model_prompt.deepseek.structured` profile，以及证据目录`_temp/real-goal-parallel-20261230-2126/`。

- **原始问题**　离线测试已经证明顾问合同和工程师投影可解析，但没有证据说明真实DeepSeek顾问会产生可持久化、可并行的多个工程师闭环。
- **最小方案**　使用内置DeepSeek顾问profile，给出两个互不依赖的授权文件读取任务，使用同一模型的独立`goal_engineer` profile作为工程师占位，只调用现有Goal plan接口。
- **消融证据**　真实响应被接受并持久化为2个Bundle。每个Bundle拥有独立`task_id`、`IntentSlice`、单文件`path_allowlist`、`read_file`工具白名单、Binary Rubric、证据要求和`sparse_projection` handoff。顾问输入Token为935，输出Token为1334，耗时约8.283秒。两个handoff均没有伪造provider cache handle。
- **设计决策**　先验证顾问能否把大目标拆成两个可验收小闭环，再验证工程师批次执行。启动时如果传入总Goal文本而不是第一个IntentSlice的合同，系统正确拒绝`goal contract bundle objective or acceptance mismatch`，没有放宽绑定。
- **适用边界**　本次只证明真实顾问计划和持久化，不证明两个工程师已真实并行完成。后续批次夹具曾因临时Python脚本缺少`multiprocessing spawn`主入口保护而重复执行，已归因于夹具问题，不能作为生产并行失败证据。

### 2026-12-30　跨进程工程师Prompt profile重校验

定位　`harness/tools/web_chat/subagents.py`的子进程payload装配、`harness/tools/web_chat/process_subagent.py`的worker入口和`harness/verification/tests/test_web_chat_subagent_async.py`。

- **原始问题**　父进程虽然根据Prompt profile生成了工程师`system_prompt`，跨进程worker却直接信任payload中的system prompt。攻击者或损坏的进程间消息可以在保留任务元数据的同时替换模板或模型标识。
- **最小方案**　父进程同时传递已解析模板和profile。worker在构造运行时前重新解析EngineerTaskEnvelope和PromptProfile，校验profile完全一致、模型身份、`goal_engineer`任务类型、模板SHA-256以及`template + SUBAGENT_INSTRUCTION`的精确system prompt。普通子代理没有profile字段时保持原有路径。
- **消融证据**　正常payload通过，篡改模型、模板、system prompt，或同时删除profile和模板字段均在worker入口抛出`ValueError`，普通子代理回归通过。定向Web子代理与Web回归共`158 passed`、`2 skipped`、`4`个子测试，架构检查`7/7`通过。
- **设计决策**　校验放在子进程运行时创建之前，避免不可信prompt先进入模型适配器。没有让子进程重新解析profile注册表，保持父进程选择结果与现有自定义profile解析路径一致。
- **适用边界**　本步校验跨进程传输内容的一致性，不证明顾问生成的`IntentSlice.objective`一定是最小充分切片，也不覆盖供应商内部缓存句柄的跨模型迁移。若整个`task`字段被替换成普通子代理文本而不是只篡改profile字段，当前入口没有额外的`engineer_prompt_required`标记，暂不把该场景宣称为已验证。

### 2026-12-30　通用Goal工程师上下文补齐完整Prompt profile契约

定位　`harness/src/oi_core/goal.py`中的`GoalContractBundle.engineer_projection`与`harness/verification/tests/test_goal.py`。

- **原始问题**　Web工程师路径可以从Envelope旁路读取Prompt profile，但通用GoalAdapter收到的稀疏`engineer_context`没有模型专属Prompt身份。其他入口无法从上下文恢复Prompt版本、模型和模板哈希，导致交接证据不完整。
- **最小方案**　复用现有不可变`PromptProfile.to_dict()`，仅在工程师Envelope存在profile时将完整、无凭据的profile投影到工程师上下文。保留`prompt_id`、`prompt_version`、`model_id`、`task_types`、`template_sha256`及可选样本和运行配置引用，不把顾问全局目标或原始工具输出带入投影。
- **消融证据**　新增通用Goal上下文夹具，完整profile字段均可恢复，修改`prompt_version`后现有Envelope哈希校验拒绝。无profile的旧Envelope继续兼容。`test_goal.py`全量`62 passed`，差异检查通过。
- **设计决策**　让profile随工程师合同进入共同投影层，避免Web专用旁路成为唯一事实来源。复用现有profile序列化和Envelope哈希，不另造Prompt注册表或第二套校验。
- **适用边界**　本步验证的是通用上下文序列化和篡改闭锁，尚未用三个真实模型分别重建并执行完整工程师会话，也未验证跨Provider缓存中携带profile的运行时行为。

### 2026-12-30　真实SVIP工程师批次启动与终态边界复核

定位　真实Goal夹具`_temp/real-goal-parallel-20261230-2131/`、`_temp/real-goal-parallel-20261230-2132/`和后续`_temp/real-goal-parallel-fixed-*`，以及当前跨进程工程师入口和SQLite批次记录。

- **原始问题**　顾问双IntentSlice已经真实生成，但此前没有证据证明两个工程师进程能在真实SVIP上并行启动、调用工具并被批次账本收敛。早期夹具把失败统称为`worker exited before runtime startup`，容易把夹具问题、预算终态和进程启动混为一谈。
- **最小复核**　保持生产代码不变，使用两个真实授权文件、同一模型、同一工程师Prompt profile和独立路径白名单，分别记录子进程启动帧、IPC序号、工具调用、终端标记和SQLite批次状态。修正Windows spawn夹具的`main`入口，并把单子任务请求预算从1次提高到允许工具后续回合的值。
- **消融证据**　旧批次的临时脚本在Windows `spawn`子进程导入阶段提前退出，不能作为生产启动失败证据。修正夹具后，真实SVIP子进程均能发出启动帧并完成`read_file`工具调用，IPC序号连续，工具证据和终端标记已落盘。预算为1次时，子进程会正常以`budget_exceeded`结束，当前工程师子项状态集合没有把该状态直接当作成功或失败证据，批次会进入失败或待对账。提高预算后已观察到至少一个子项完成并生成BinaryGrade，另一个子项仍可能因模型终态失败，因此本轮不把双工程师批次计为稳定完成。
- **设计决策**　保留现有fail-closed回执、Prompt profile重校验、工具证据和敏感错误脱敏。真实模型的`budget_exceeded`、模型失败和启动失败必须分开记录，不能通过放宽合同或改写任务绕过。下一步应单独决定是否把预算终态纳入工程师批次状态映射，并用固定预算做重复实验。
- **适用边界**　跨进程SSE轮询和序号单调性已有真实子进程夹具，3个事件按1、2、3顺序送达。Prompt profile跨进程重校验已有正常、篡改和删除字段回归。真实SVIP双工程师稳定完成率、预算终态映射、强杀恢复和5次重复实验仍未完成，当前证据不能推出并行性能收益。


### 2026-12-30　工程师预算终态归一化

定位　`harness/tools/web_chat/server.py`的`_goal_reconcile_engineer_batch`、`harness/verification/tests/test_web_chat_goal_svip.py`的父收尾对账夹具。

- **原始问题**　真实SVIP工程师完成工具调用后可能以`budget_exceeded`结束。该运行状态不是工程师账本允许的标准终态，旧路径会把它误投影为`needs_reconciliation`，导致已有工具证据不能生成合法失败receipt。
- **最小方案**　在Goal控制面对`raw_status`和`observed_statuses`中的`budget_exceeded`统一归一化为现有`failed`。不扩展`ENGINEER_CHILD_STATUSES`、`EngineerReceipt`或SQLite协议，失败子项不保留BinaryGrade。
- **消融证据**　新增预算终态回归后，`budget_exceeded`子项收敛为`failed`并带`receipt_hash`，批次收敛为`failed`。Goal SVIP测试`185 passed`、`65`个子测试通过，SSE定向回归`23 passed`，架构检查`7/7`通过。
- **设计决策**　保留运行事件中的原始`budget_exceeded`，只在持久化对账边界使用既有标准失败状态，避免模型终态污染账本协议，也不把预算耗尽伪装成成功或拒答。
- **适用边界**　本步没有证明预算增加后真实SVIP双工程师稳定完成，也没有覆盖强杀恢复和多次重复实验。


### 2026-12-30　真实SVIP预算终态回归

定位　真实夹具`_temp/real-goal-parallel-fixed-13/`、当前`budget_exceeded`归一化提交和SQLite`engineer_batches`记录。

- **原始问题**　需要确认修复不是只对替身生效，且真实子进程的预算终态不会再被误报为启动失败或无证据恢复状态。
- **最小复验**　使用同一DeepSeek SVIP模型、两个授权文件和同一工程师Prompt profile，固定每个子项一次请求预算，读取事件账本和批次投影。
- **消融证据**　两个子进程都发出真实`tool_completed`事件，随后记录原始`budget_exceeded`运行事件。Goal批次最终为`failed`，两个子项均有OI生成的`receipt_hash`，没有BinaryGrade，未出现`worker exited before runtime startup`。
- **设计决策**　运行事件保留模型真实终态，批次账本使用标准失败状态，证据门不把预算耗尽提升为成功。
- **适用边界**　本次验证预算边界和失败receipt收敛，不是双工程师完成率或并行性能结论。

### 2026-12-30　授权工具输出的路径别名证据

定位　`harness/src/oi_core/engineer_envelope.py`的`tool_evidence_refs`与`harness/verification/tests/test_engineer_envelope.py`。

- **原始问题**　顾问可能把成功文件读取的证据写成`tool_output_sha256:<requested_path>`。证据生产器此前只提供通用标识、调用级引用和实际输出摘要哈希，严格相等匹配会把已成功且已授权的工具结果判为缺证据。
- **最小方案**　在既有输出摘要引用旁增加授权路径别名。仅当工具成功、输出非空且`requested_path`通过现有路径白名单校验时生成，不删除或替换通用、调用级和实际摘要哈希引用。
- **消融证据**　定向回归验证授权路径同时保留全部旧引用并新增路径别名，未授权路径继续返回空证据；未写入原始输出或文件哈希。
- **设计决策**　复用`tool_evidence_refs`现有成功判定和`envelope_path_allowed`，不放宽`evidence_ref_satisfies`的严格相等语义，避免任意路径字符串成为证据。
- **适用边界**　本步只解决证据命名契约的一致性，不证明顾问一定会选择该别名，也不覆盖真实SVIP批次的整体完成率或其他工具类型。

### 2026-12-30　真实SVIP路径级证据别名复验

定位　真实夹具`_temp/real-goal-parallel-run15.py`与`_temp/real_goal_parallel_path_alias.py`，以及对应SQLite事件账本。

- **原始问题**　路径级`tool_output_sha256:<requested_path>`别名已通过离线严格证据门，但需要确认真实工程师回执可以消费该命名。先前双工程师夹具只要求通用证据，无法证明别名被实际使用。
- **最小复验**　保持DeepSeek模型、工程师Prompt profile、工具集合和独立路径白名单不变。第一次双工程师复跑使用通用证据，第二次把`tool_output_sha256:a.txt`和`tool_output_sha256:b.txt`写入验收条件，均通过真实SVIP执行。
- **消融证据**　第一次复跑两个子项均为`completed`，批次为`completed`，但Grade只含通用`path_allowlist/tool_output_sha256/tool_success`。第二次复跑中B子项返回`tool_output_sha256:b.txt`并被自动验证为`accepted`，证明路径别名能进入真实Grade。A子项实际完成两次`read_file`，随后模型继续尝试自行计算SHA-256，运行以`cancelled`结束，未生成Grade。
- **新增认识**　证据命名修复已经在真实SVIP路径上生效，但模型无法从当前`read_file`输出直接获得可报告的SHA-256时会反复推理，导致单项不完整。证据门与模型任务可完成性必须分开统计。
- **设计决策**　保留严格路径证据别名和失败闭锁，不为模型偷偷增加未授权计算工具，也不把一个子项的真实成功外推为双工程师稳定完成。后续应单独设计带确定性摘要输出的同口径夹具，再评估并行完成率。
- **适用边界**　本次证明了路径级别名的真实消费和一个模型不完整样本，不证明双工程师五次稳定率、SHA-256任务的模型能力或并行性能收益。

### 2026-12-30　真实SVIP路径证据别名双工程师闭环

定位　真实夹具`_temp/real_goal_parallel_path_only.py`及运行目录`_temp/real-goal-parallel-fixed-17/`。

- **原始问题**　上一次复验已经看到一个工程师返回`tool_output_sha256:b.txt`，但另一个工程师因额外SHA-256计算要求而取消。需要剥离模型计算能力变量，单独验证路径级证据是否能支撑双工程师闭环。
- **最小方案**　保持模型、Prompt profile、工具、预算和两个独立路径不变，把任务收窄为读取并报告文件内容，验收只要求`tool_output_sha256:a.txt`和`tool_output_sha256:b.txt`。
- **消融证据**　真实SVIP两个子项均为`completed`，批次为`completed`，两个Grade均为`accepted`。A子项证据为`tool_output_sha256:a.txt`，B子项证据为`tool_output_sha256:b.txt`，两个Envelope各自保留独立哈希和回执。
- **新增认识**　路径级证据别名已经贯通真实模型、工具执行、跨进程回执、SQLite批次对账和BinaryGrade，不需要放宽严格证据匹配。此前的失败来自任务要求模型自行计算哈希，不是证据别名失效。
- **适用边界**　本次是单次双工程师只读闭环，不是五次稳定率、写工具冲突、强杀恢复或性能收益结论。

### 2026-12-30　路径证据五次真实复测的拆分与收敛边界

定位　真实夹具`_temp/real_goal_parallel_path_only_5x.py`及运行目录`_temp/real-goal-parallel-fixed-18/`至`_temp/real-goal-parallel-fixed-22/`。

- **原始问题**　单次双工程师闭环已通过，但需要重复运行观察证据稳定性。夹具原先把“顾问必须返回两个Bundle”写成成功前提，可能把顾问合法合并IntentSlice误判为失败。
- **最小复验**　固定DeepSeek模型、工程师Prompt profile、两个授权文件、`read_file`工具和路径级证据Rubric，连续运行5次，不改变生产代码。按实际Bundle数量读取Goal状态和每次Grade。
- **消融证据**　5次计划均被接受，顾问有时把两个文件合并为一个工程师Bundle。原始账本分别显示attempt18为`completed/verified`、attempt19和21至22在父会话关闭时为`cancelled`、attempt20为`needs_reconciliation`，因此不能把这5次汇总为稳定完成率。已确认的完成样本中，Grade同时包含`tool_output_sha256:a.txt`和`tool_output_sha256:b.txt`，工具批次均记录两次`read_file`完成事件。
- **新增认识**　顾问拆分粒度具有模型波动，验收器必须按实际IntentSlice和Goal代次统计，不能用预设子项数量硬判。父会话在子项完成后立即关闭还会暴露取消或待对账边界，后续需要专门验证父Goal收敛时序。
- **设计决策**　不放宽顾问合同，也不把合并IntentSlice强行拆开。保留路径级证据严格匹配，并将“顾问拆分成功”“工程师工具完成”“父Goal最终收敛”分成三项指标。
- **适用边界**　本次只证明路径级证据在重复真实运行中可出现并被接受，不是双工程师五次稳定率，也没有改动父Goal关闭时序或并行调度代码。

### 2026-12-30　父Goal关闭时序的真实与离线边界

定位　`harness/tools/web_chat/server.py`中的工程师批次监控、自动对账和`ChatSession.close`，以及`harness/verification/tests/test_web_chat_goal_svip.py`的关闭与监控回归。

- **原始问题**　真实五次夹具中出现子项已经完成、随后父会话状态变为`cancelled`或`needs_reconciliation`的样本，需要判断是否是生产收尾缺口。
- **最小复核**　不修改生产代码，运行父关闭后自动对账、每个完成子项逐步对账、父Goal空闲监控、陈旧快照覆盖和失败重试五类直接回归。
- **消融证据**　相关定向测试`8 passed`。现有实现会在关闭前等待Goal worker，监控线程使用SQLite批次状态和终端marker进行对账，并在父Goal空闲时保持监控条件。真实夹具的取消发生在夹具看到子项终态后立即调用`session.close()`，其等待条件没有覆盖父Goal最终状态写入，不能单独归因于生产代码。
- **设计决策**　不为一次临时夹具竞态增加新的状态机或延迟参数。后续真实实验必须等待父Goal状态达到终态或明确`needs_reconciliation`后再关闭，并同时保存子项、批次和Goal三层状态。
- **适用边界**　离线收尾语义已验证，真实父Goal最终收敛的重复证据仍不足。当前不能宣称强杀恢复或长程父Goal稳定率已完成。

### 2026-12-30　真实工程师批次后的父Goal恢复门

定位　真实运行目录`_temp/real-goal-parallel-fixed-20/`、`ChatSession.goal_action`的`continue_after_reconciliation`路径，以及父Goal恢复契约测试。

- **原始问题**　工程师批次已经有`aggregate_grade.status=accepted`和完整路径证据，但父Goal仍为`needs_reconciliation`。需要确认是否可以直接继续或自动提升为父Goal完成。
- **最小复验**　只读重载真实SQLite账本，检查Goal、任务、批次、终端marker和Envelope哈希，再分别尝试带预算确认和不带预算确认的`continue_after_reconciliation`，不再次调用模型。
- **消融证据**　真实账本显示批次Grade为`accepted`，任务状态为`completed`，父Goal原因是`task_status_mismatch`。带`budget_confirmed=true`时因账本没有有限Goal预算被拒绝，去掉预算确认后仍因待恢复任务必须处于`needs_reconciliation`或`queued`而拒绝，返回`reconciliation_binding_mismatch`。父Goal没有被错误提升为`completed`。
- **新增认识**　工程师Grade只证明阶段闭环，不能替代顾问或确定性Goal verifier的最终验收。当前恢复门把已完成任务与待对账Goal的状态不一致视为安全阻断，避免越权继续或重复执行。
- **设计决策**　保留恢复闭锁和预算确认要求，不修改任务状态来迎合恢复动作。后续要让父Goal完成，必须先提供绑定同一Rubric和证据账本的Goal级验证器，再由顾问决定继续、完成或回滚。
- **适用边界**　本次验证了真实账本的拒绝路径，没有实现Goal verifier，也没有宣称父Goal自动完成或恢复成功。

### 2026-12-30　显式工程师批次验证器接入父Goal

定位　`harness/tools/web_chat/goal_bridge.py`中的`WebGoalTaskAdapter._engineer_batch_verifier_verdict`及`harness/verification/tests/test_web_chat_goal_svip.py`的批次验证回归。

- **原始问题**　工程师批次的AggregateGrade只能证明阶段闭环。此前无`engineer_batch_verifier`时，父Goal可能把批次证据直接提升为完成，或者在账本状态不一致时只能笼统停在`task_status_mismatch`。
- **最小方案**　复用已有`ChatSession.engineer_batch_verifier`注入点，在父Runtime完成且批次账本已完成、子项均有accepted Grade和OI receipt后，构造只含Goal/Bundle哈希、状态、回执哈希和证据引用的安全投影。验证器必须返回`verified=true`和账本中已有的证据引用，缺失、异常或越权引用均保持`awaiting_verification`。
- **消融证据**　新增无验证器、验证器返回未绑定证据、Grade task_id篡改和正常绑定四组回归。Goal SVIP测试`188 passed`、`65`个子测试通过，架构检查`7/7`通过。投影不包含原始工具输出或全局Goal文本。
- **设计决策**　不再使用工程师AggregateGrade作为默认父Goal完成依据。验证器校验Goal、task、generation、Envelope和Rubric哈希绑定，并复用现有严格证据集合，避免顾问全局解释权被阶段工程师越权替代。
- **适用边界**　本步只建立确定性父Goal验证器契约，尚未装配真实业务Goal verifier，也未宣称真实SVIP父Goal自动完成率提升。

### 2026-12-30　真实SVIP父Goal验证器闭环

定位　真实夹具`_temp/real_goal_parallel_verifier_direct26.py`及运行目录`_temp/real-goal-parallel-fixed-26/`。

- **原始问题**　显式`engineer_batch_verifier`已经通过离线绑定回归，但真实父Goal运行可能在批次完成前结束，或被夹具过早关闭，尚未证明验证器实际消费真实工程师账本。
- **最小复验**　固定DeepSeek SVIP模型、顾问和工程师Prompt profile、两个授权文件、`read_file`工具及路径级Rubric。等待父运行自然结束后，直接调用同一会话的父Goal verifier安全投影，再等待Goal状态落盘。
- **消融证据**　真实批次子项为`completed`且Grade均为`accepted`。直接调用返回`verified=true`，证据为`engineer_batch:<batch_id>`、`tool_output_sha256:a.txt`、`tool_output_sha256:b.txt`和`tool_success`。等待父运行自然收敛后，`goal-state.json`为`status=completed`、`reason=verified`，Goal证据同时包含两个路径级输出摘要和工具成功证据。模型为`deepseek-v4.1-flash-1214`，父运行总Token为3183，耗时约6.821秒，原始SQLite事件和回执保留在上述目录。
- **新增认识**　父Goal verifier已经从真实SVIP工程师回执完成一次端到端闭环，且父Goal结论依赖绑定后的批次证据集合。之前的取消样本来自夹具在父运行未收敛时立即关闭，不能与本次自然收敛样本混合统计。
- **设计决策**　保留显式验证器和关闭等待边界，不把一次成功外推为稳定率，也不把父运行自己的局部工具Grade当成批次验证器证据。
- **适用边界**　本次是一次真实双文件闭环，尚未完成多次稳定率、强杀恢复、跨进程Goal恢复和写工具冲突验证。

### 2026-12-30　真实SVIP五次复测暴露父Goal批次完成竞态

- 原始问题：五次相同任务真实运行中，工程师批次和显式验证器均为5/5通过，但第27次父Goal先在工程师证据尚未落盘时进入`binary_grade_required`，批次随后完成后监控器只结束桥接，没有再次收敛父Goal。
- 原有认识：批次监控只要完成SQLite批次对账即可，父Goal状态可以等待人工恢复。
- 新增认识：批次是父Goal验收证据的异步上游。父Goal已经进入待验证状态时，批次终态仍必须触发一次受约束的父级验证，否则会把可验证成功错误保留为`needs_reconciliation`。
- 设计决策：复用现有批次监控、显式验证器、`BinaryGrade`和`commit_task_turn_with_goal_snapshot`。仅当Goal仍处于`binary_grade_required`或`awaiting_verification`、任务状态为`completed`且代次一致时，按验证器证据构造受Envelope约束的`accepted` BinaryGrade，并以SQLite条件事务更新Goal快照，再刷新JSON投影。任何绑定、证据或事务失败都保持失败闭锁。
- 消融证据：A为修复前真实五次复测，工程师批次5/5、直接验证器5/5，但父Goal最终4/5完成、1/5为`needs_reconciliation`。B为增加晚到批次收敛路径后的离线回归，新增监控器测试通过，完整`test_web_chat_goal_svip.py`为190 passed、69 subtests。真实SVIP B组尚未重跑，不能宣称稳定率已达到5/5。
- 适用边界：本修复只处理父Goal与已完成工程师批次之间的异步收敛竞态，不放宽代次、Envelope、Receipt或BinaryGrade校验，不覆盖强杀进程后的跨进程Goal恢复，也不证明Provider缓存句柄可跨模型迁移。

### 2026-12-30　补齐Goal runner提前释放桥接的竞态

- 原始问题：上一版修复在批次监控线程中增加了晚到验证，但Goal runner判断没有活动批次后会先停止监控并释放桥接，仍可能留下`task_generation_mismatch`。
- 新增认识：批次是否仍被标记为`running`不能作为是否需要父级最终验证的唯一条件。父Goal退出路径也必须执行同一条验证收敛路径。
- 设计决策：复用`_finish_engineer_batch_parent_if_idle`，在释放桥接前有限重试显式验证器，并让Goal runner无论活动批次判断结果如何都经过该路径。所有代次、Envelope、证据和BinaryGrade校验保持不变。
- 消融证据：修复前真实运行`real-goal-parallel-fixed-39`仍为`needs_reconciliation`。加入统一退出路径后，真实SVIP运行`real-goal-parallel-fixed-41`的工程师批次、直接验证器和父Goal投影均完成，父Goal为`completed/verified`。这是一条成功样本，尚不足以证明长期稳定率。
- 适用边界：仍未覆盖强杀进程、跨进程Goal恢复、长时间批次超时及多批次交错提交。

### 2026-12-30　父Goal晚到批次修复后的真实SVIP复测

- 复测条件：同一DeepSeek SVIP模型、同一Prompt profile、同一双文件授权夹具，连续5次运行。
- 结果：4次顾问规划成功的运行均完成工程师批次、直接验证器和父Goal`completed/verified`。第45次在顾问规划阶段返回`INCOMPLETE_REASONING/plan_incomplete`，未进入工程师批次。
- 结论：父Goal晚到批次的投影竞态在规划成功路径中为4/4收敛。总体任务闭环为4/5，剩余失败属于顾问规划稳定性，不能计入父Goal投影修复成功率。
- 未验证范围：强杀进程后的真实恢复、跨进程Goal继续执行、连续多批次交错、长时间任务和顾问规划重试策略。

### 2026-12-30　顾问规划不完整响应的预算内重试

- 原始问题：真实SVIP第45次规划返回`INCOMPLETE_REASONING/plan_incomplete`。虽然配置了`max_attempts=2`，但原逻辑只对低于2048的输出预算重试，4096预算会直接结束。
- 设计决策：仅当响应分类为`INCOMPLETE_REASONING`、存在有限`advisor_budget`且仍有剩余尝试次数时，复用同一任务、Prompt profile和`RequestAttemptBudget`重试一次。`MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER`、传输错误和无预算情况不重试。
- 消融证据：新增回归证明4096输出预算加两次尝试会执行第二次规划，拒答和过滤路径仍保持单次。真实SVIP第45次尚未用新重试逻辑重跑。
- 适用边界：重试只处理规划不完整，不改变安全拒答，不保证第二次规划一定通过验证。

### 2026-12-30　顾问规划不完整时的预算内重试

- 原始问题：真实SVIP复测中，顾问一次返回`INCOMPLETE_REASONING/plan_incomplete`时，只有低于2048输出Token的请求会自动重试。较大但有剩余`max_attempts`预算的请求会直接结束，长程Goal无法进入工程师阶段。
- 设计决策：仅对`INCOMPLETE_REASONING`启用显式剩余次数重试，复用同一`RequestAttemptBudget`、任务、Prompt profile和验收标准。`MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER`及其他安全分类不重试。
- 消融证据：离线回归验证`max_output_tokens=4096`且`max_attempts=2`时恰好调用两次，重试仍绑定原预算。原有低预算重试和不必要拒答安全路由保持通过。
- 适用边界：本次只验证规划层重试契约，尚未用真实SVIP重复测量重试后的完成率、Token增量和延迟收益。

### 2026-12-30　预算内规划重试后的真实SVIP闭环复测

- 复测条件：同一DeepSeek SVIP模型、同一顾问和工程师Prompt profile、同一授权双文件夹具，连续5次。
- 结果：`real-goal-parallel-fixed-47`至`51`全部完成顾问规划、工程师批次、直接验证器和父Goal`completed/verified`，父Goal闭环5/5。
- 结论：预算内`INCOMPLETE_REASONING`重试改动没有破坏正常闭环。该组未实际触发规划重试，因此不能单独证明重试对规划失败率的提升。
- 未验证范围：真实触发一次规划不完整后自动重试并最终成功、强杀恢复、跨进程Goal继续执行和长时间任务。

### 2026-12-30　真实SVIP强杀后的Goal恢复闭锁

- 复测条件：真实SVIP启动同一双文件工程师批次，在日志确认`batch`已启动后强制终止父进程，再由新`ChatSession`打开原会话目录。
- 结果：`real-goal-parallel-fixed-52`的父Goal进入`needs_reconciliation`，工程师批次进入`recovery_required`，恢复原因是`restarted_before_engineer_recovery`。子任务没有被自动重新执行，父Goal没有伪造完成证据。
- 结论：当前实现具备真实强杀后的失败闭锁和可审计恢复门，能避免未知执行状态被误判为成功。
- 未验证范围：带有权威Receipt的自动恢复、强杀后继续同一Goal闭环、跨进程批次接管和多批次并行恢复。

### 2026-12-30　强杀后已有Receipt但缺少父Verifier时禁止重复执行

- 原始问题：真实强杀样本中，工程师批次已经完成并有有效Receipt，但新Session没有原进程注入的父Goal verifier。原恢复路径可能继续增加代次并重新启动模型。
- 设计决策：恢复前识别已完成且Receipt完整的工程师批次。若当前Session没有父Goal verifier，返回`engineer_batch_verifier_required`并保持`needs_reconciliation`，不自动重启模型。
- 消融证据：离线回归`test_goal_recover_blocks_completed_receipt_without_parent_verifier`通过，恢复入口没有调用`recover_session`或`_start_durable_goal`。真实样本`real-goal-parallel-fixed-53`确认Receipt可读，但恢复必须等待顾问侧Verifier。
- 适用边界：尚未实现跨进程注入可复现的父Verifier，也没有把Receipt直接等价为顾问最终解释。

### 2026-12-30　Receipt存在但缺少父级验证器时禁止重复恢复

- 原始问题：真实强杀样本中，工程师批次已经`completed`并带有有效Receipt，但新Session没有原进程注入的父Goal verifier。旧恢复路径会直接增加代次并重新启动模型，造成不必要的模型往返。
- 设计决策：恢复前识别“已完成且Receipt完整”的工程师批次。缺少可调用父Goal verifier时，Goal保持`needs_reconciliation`并返回`engineer_batch_verifier_required`，不调用`recover_session`，不启动新代次。
- 消融证据：新增回归验证有效Receipt无verifier时`recover`被阻断，`_start_durable_goal`和`recover_session`均未调用。无Receipt的原有恢复闭锁回归保持通过。
- 适用边界：带有可复现父Goal verifier的跨进程自动完成仍需单独接入和真实SVIP验证。

### 2026-12-30　真实SVIP验证Receipt恢复保护

- 复测条件：`real-goal-parallel-fixed-54`在工程师批次终态且Receipt已落盘后强制终止父进程，再用新Session调用`recover`。
- 结果：恢复返回`engineer_batch_verifier_required`，父Goal保持`needs_reconciliation`，代次仍为1，没有调用模型重启。
- 结论：有Receipt不等于顾问已经完成最终解释。跨进程恢复会等待父Goal verifier，避免工程师结果越权替代顾问结论。
- 未验证范围：跨进程传入同一可复现Verifier后的自动完成，以及Verifier完成后的Goal快照原子更新。
### 2026-12-30　有父级Verifier时消费完成Receipt并收敛Goal

- 原始问题：强杀后新Session能够读到已完成工程师批次和Receipt，但父Goal仍停在`needs_reconciliation`，有Verifier时也没有安全的跨进程接管路径。
- 设计决策：恢复入口先检查已完成且Receipt完整的批次。存在父级Verifier时，只调用既有`_finalize_verified_engineer_goal`，按Goal代次、Envelope、BinaryGrade和证据引用校验后，用SQLite条件事务同时收敛task与Goal快照；不存在Verifier时继续返回`engineer_batch_verifier_required`。
- 消融证据：新增离线回归`test_goal_recover_finalizes_completed_receipt_with_parent_verifier`，持久化`needs_reconciliation` task和GoalState后，恢复直接得到`completed/verified`，代次保持1，模型调用为0；无Verifier闭锁回归仍通过。
- 适用边界：当前测试注入的是可复现的父级Verifier，尚未证明真实SVIP跨进程重建Verifier，也不宣称供应商内部缓存可迁移。

### 2026-12-30　接纳真实恢复中的pending_task_start_binding_mismatch

- 原始问题：真实SVIP恢复样本已具备完整Receipt、合同和Session绑定，但GoalState.reason为`pending_task_start_binding_mismatch`，被既有Verifier收敛白名单拒绝。
- 设计决策：仅将该已知恢复原因加入`_finalize_verified_engineer_goal`允许集合，继续沿用代次、Envelope、BinaryGrade、证据引用和SQLite条件事务校验，不改变其他恢复分支。
- 消融证据：复用Receipt接管离线回归，将Goal原因替换为该真实原因后，恢复仍完成`completed/verified`，代次保持1且模型调用为0；无Verifier闭锁回归保持通过。
- 适用边界：这是原因分类的最小兼容修复，不代表所有`needs_reconciliation`原因都可自动完成；真实SVIP样本的完整跨进程Verifier重建仍需单独验证。
### 2026-12-30　兼容Receipt恢复时queued父task

- 原始问题：真实SVIP恢复样本的工程师批次和Receipt均有效，但父task在恢复窗口仍为`queued`，旧收敛路径将其误判为不可完成。
- 设计决策：仅在`_finalize_verified_engineer_goal`已有状态集合中加入`queued`，继续要求task代次、Goal/Envelope绑定、BinaryGrade和证据引用全部通过，并仍使用SQLite条件事务。
- 消融证据：Receipt接管离线回归改用`queued` task后仍完成`completed/verified`，代次保持1且没有模型重启；其他Receipt闭锁回归保持通过。
- 适用边界：只兼容恢复期间尚未转态的父task，不放宽未知状态，也不改变批次和工程师子任务的终态判定。

### 2026-12-30　恢复原因归一化到task_status_mismatch

- 原始问题：恢复初始化会将`pending_task_start_binding_mismatch`归一化为`task_status_mismatch`，导致真实Receipt恢复无法进入既有验证收敛路径。
- 设计决策：仅将归一化后的`task_status_mismatch`加入同一原因白名单，继续执行task状态、代次、合同、BinaryGrade和证据校验。
- 适用边界：这是原因归一化兼容修复，不代表任意task状态不一致都能自动完成。

### 2026-12-30　adapter缺失时使用显式父Verifier完成Receipt接管

- 原始问题：强杀后新Session可能只有同一合同、Session标识和父Verifier，没有可复用的`_goal_adapter`，原收敛器因此无法读取Verifier结果。
- 设计决策：adapter缺失时复用已有工程师批次安全投影，调用显式父Verifier并继续沿用BinaryGrade、代次、合同、证据与SQLite条件事务校验，不新建第二套恢复路径。
- 消融证据：离线回归覆盖`_goal_adapter=None`，验证恢复完成、代次不变且无模型重启。
- 适用边界：fallback要求显式父Verifier和完整Goal合同，缺少任一条件仍保持失败闭锁。

### 2026-12-30　真实SVIP正常链路的强杀接管证据

- 复测条件：真实SVIP normal run 58中两个工程师子任务均为`completed`且Receipt完整。强杀后注入同一合同、Session标识和父Verifier，再调用`recover`。
- 结果：父Goal恢复为`completed/verified`，保留证据`tool_output_sha256:a.txt`，未重新启动模型。
- 适用边界：该样本证明当前合同和父Verifier可完成一次真实接管，不代表供应商内部缓存跨进程迁移，也不覆盖缺少合同或Verifier的恢复。

### 2026-12-30　Goal恢复幂等性

- 原始问题：首次Receipt接管已将Goal和task条件提交为completed，第二次recover仍可能重新进入工程师批次路径并尝试启动模型。
- 设计决策：复用`_recover_completed_goal_snapshot`，当当前投影已是completed时直接返回成功恢复结果，不增加代次、不调用模型。
- 消融证据：同一Session连续两次recover的回归通过，第二次保持`completed`和原代次，模型调用为0。
- 适用边界：仅适用于当前Goal投影已完成的幂等恢复，不替代未完成状态的Receipt验证。

### 2026-12-31　真实第二进程幂等恢复证据

- 证据：`_temp/real-svip-second-process-recovery-20261231.json`记录第二进程恢复前后均为`completed`。
- 结果：恢复类型为`already_completed`，代次保持0，`adapter_calls=0`。
- 边界：该证据覆盖已完成Goal的幂等恢复，不代表未完成Goal恢复或Provider缓存迁移。

### 2026-12-31 Queued recovery budget gate

- A queued task with `budget_snapshot_missing` now returns `budget_confirmation_required` before model recovery.
- Existing budget confirmation remains the only path that can re-arm a fresh generation.
- This is fail-closed evidence. It does not claim the original budget snapshot was persisted by the force-kill fixture.

### 2026-12-31　首次运行预算快照

- 原始问题：Goal首次启动时，任务账本虽已保存预算，但模型首请求前尚无checkpoint。进程在首请求边界被中断时，恢复无法区分“尚未消耗”与“预算快照缺失”。
- 设计决策：复用现有Runtime checkpoint接口，在`begin_run`成功、首个模型请求前写入`run_started`快照。快照只记录该已知边界的零用量和有限上限，不新增账本。
- 消融证据：`harness/verification/tests/atoms/test_checkpoint_a_group.py`验证首次快照包含`max_attempts/max_tokens`及零用量，checkpoint失败仍只产生独立`checkpoint_failed`事件且不阻断run；`test_goal_durable.py`与该测试共`140 passed`。
- 适用边界：模型请求已在途时，未决调用账仍是恢复权威，不能把启动快照当作请求完成后的用量。真实SVIP强杀回放需另行确认首请求前快照已落盘。

- 真实SVIP复测：`_temp/real-svip-goal-force-kill-20261231-004301/summary.json`记录强杀前已写入`run_started`预算快照，恢复先进入`pending_task_start_requires_reconciliation`，显式对账后再次恢复为`completed`。
- 结论：启动快照解决了预算快照缺失这一断点，但跨进程恢复仍要求人工确认未决启动意图，未自动绕过对账门禁。

### 2026-12-31　真实SVIP晚到批次收敛修复复测

- 复测条件：使用带时间戳的全新工作区，固定`deepseek-v4.1-flash-1214`、顾问Prompt profile版本5、工程师Prompt profile`model_prompt.deepseek.engineer_test`版本`test-1`、同一双文件授权任务和同一Binary Rubric，连续5次。
- 原始证据：`_temp/real-goal-parallel-fresh-1798649459-1`至`_temp/real-goal-parallel-fresh-1798649669-5`。
- 结果：5/5顾问计划被接受，5/5工程师批次完成，5/5工具证据包含`tool_output_sha256:a.txt`和`tool_output_sha256:b.txt`，5/5父Goal为`completed/verified`，父级自动验证器均为`accepted`。
- 结论：晚到工程师批次收敛修复在这组隔离真实SVIP复测中达到5/5闭环。该结果只证明当前只读双文件夹具的稳定性，不外推写工具、副作用回滚、跨进程强杀或Provider缓存迁移。

### 2026-12-31　真实SVIP低窗口上下文接管五次复测

- 复测条件：每次使用独立时间戳工作区，固定DeepSeek顾问、Astra工程师Prompt profile、只读授权文件夹具和`sparse_projection`接管合同，连续5次。
- 原始汇总：`_temp/real-svip-handoff-5x-results.json`。独立运行目录为`_temp/real-durable-handoff-profile10-batch-*`。
- 结果：5/5最终为`completed/verified`，5/5`handoff_confirmed=true`，5/5目标模型为`gpt-6.3-astra`，请求均包含接管摘要哈希和`[COMPACTED CONTEXT]`标记。
- 结论：低窗口上下文的稀疏接管和目标Prompt profile在这组真实SVIP只读任务中达到5/5闭环。该证据证明的是回放式上下文交接，不证明Provider内部KV Cache句柄迁移或跨模型缓存复用。

### 2026-12-31　真实SVIP Fable工程师Prompt profile五次复测

- 复测条件：固定DeepSeek顾问档案、`model_prompt.fable.privacy_first`工程师档案、同一只读授权文件任务、同一预算和验收规则，连续5次。每次使用独立工作区和原始`run.json`、`events.json`。
- 原始证据：`_temp/real-svip-fable-goal-20261231-010041/summary.json`及同目录五个运行子目录。
- 结果：5次中4次`completed/verified`，1次为`INCOMPLETE_REASONING`并停止。成功运行均只调用授权`read_file`，拒答分类为`NONE`，没有观察到`MODEL_REFUSAL`或`PROVIDER_CONTENT_FILTER`。
- 结论：Fable档案在该固定只读任务上的真实完成率为4/5。未把不完整推理重写成拒答，也未把4/5外推成稳定长程成功率。

### 2026-12-31　Fable顾问预算重试配置对照

- 原始问题：前一组Fable复测的`INCOMPLETE_REASONING/ADVISOR_PLAN_INVALID`夹具没有传入有限`advisor_budget.max_attempts`，现有预算内重试因此不会触发。
- 对照条件：保持任务、模型、Prompt profile和验收标准不变，仅在临时夹具增加`advisor_budget={max_tokens:8192,max_attempts:2}`，连续5次独立运行。
- 原始证据：`_temp/real-svip-fable-goal-retry-20261231-010443/summary.json`。
- 结果：5/5成功，5次均为`NONE`，但没有一次实际触发二次规划重试。
- 结论：该对照只证明预算字段被正确接受并未破坏正常闭环，不能把5/5提升归因于重试，也不能覆盖真实再次触发`INCOMPLETE_REASONING`后的收益。

### 2026-12-31　真实SVIP提交后强杀的跨进程恢复

- 复测条件：真实SVIP只读Goal在`commit_task_turn_with_goal_snapshot`返回成功后立即强杀子进程，再由新`ChatSession`读取同一工作区并调用`recover`。
- 原始证据：`_temp/real-svip-goal-force-kill-20261231-010840/summary.json`。
- 结果：`sqlite_commit_done=true`，子进程退出码为1；新进程观察到`task_generation_mismatch`后，读取SQLite Goal快照并返回`reconciled=true`、`recovery.kind=sqlite_goal_snapshot`，最终Goal为`completed/verified`，Binary Grade为`accepted`，代次保持1，未重新调用模型。
- 结论：同一条件提交已经完成但进程随后崩溃时，第二进程可以消费已提交的Goal快照并幂等收敛。该样本不覆盖提交前强杀、未决工具副作用或Provider缓存迁移。

### 2026-12-31　固定四工程师并行的真实SVIP五次复测

- 原始问题：已有一次四工程师并行成功样本，但顾问自动拆分可能只产生一个bundle，不能把顾问规划结果当作并行稳定性证据。
- 消融边界：复用现有`EngineerTaskEnvelope`、`SubagentBridge`和Astra工程师Prompt profile，只固定四个显式授权文件任务，不改变生产代码，不把顾问随机拆分纳入本批次。
- 复测条件：同一真实SVIP模型`deepseek-v4.1-flash-1214`作为适配器、同一`model_prompt.astra.authorization_first`版本2、四个独立只读路径、相同工具白名单和子任务预算，使用五个全新时间戳工作区运行。
- 原始证据：`_temp/real-svip-parallel-engineers-budget8-fixed-rerun-20261231-011934/summary.json`、`011944/summary.json`、`011954/summary.json`、`012003/summary.json`、`012014/summary.json`，每次均保留Journal和事件记录。
- 结果：5/5批次启动4个子代理，20/20工程师Receipt为`completed`，每批事件均记录4个`subagent_started`；总Token分别为6503、6543、6434、6493、6454，墙钟耗时分别为9.39、9.29、7.80、9.92、8.60秒。每个子代理均带有同一Prompt profile版本和独立Envelope哈希，工具证据仅指向自己的授权文件。
- 口径限定：这5次的实际适配器模型仍是`deepseek-v4.1-flash-1214`，Astra档案用于工程师Envelope和运行前校验，不能把本批次写成DeepSeek顾问到Astra真实backbone切换证据。\n- 结论：显式四Envelope的工程师层并行在这组真实SVIP只读夹具中达到5/5批次、20/20子任务完成。该结果不证明顾问自动拆分稳定，不证明父Goal自动BinaryGrade收敛，不证明真实模型切换，也不覆盖写工具、副作用回滚、强杀恢复或Provider内部缓存迁移。

### 2026-12-31　Goal启动窗口的工程师批次竞态收敛

- 原始问题：`start`已接受后，父Goal线程可能尚未进入`WebGoalTaskAdapter.build_runtime`，此时工程师批次请求观察不到已绑定的dispatcher而返回`parent_run_required`，导致合法请求因时序丢失。
- 设计决策：只在Goal状态为`starting`、会话仍`busy`且dispatcher尚未绑定的窄窗口暂存已完成合同校验的请求。父运行绑定后复用同一`_goal_start_engineer_batch`入口重新校验Goal、Envelope、权限、预算和父运行标识再派发。运行中Goal缺dispatcher继续闭锁，父运行失败或取消时清空队列，重复请求不重复启动。
- 消融证据：新增`test_start_engineer_batch_queues_only_during_parent_startup_window`、`test_start_engineer_batch_does_not_queue_running_goal_without_dispatcher`和`test_failed_parent_clears_queued_engineer_batch`，定向3项通过；相关Goal测试197项通过，架构检查通过。
- 适用边界：这是内存中的启动窗口排队，不承诺进程崩溃后自动恢复未派发请求；跨进程恢复仍须依赖已落盘的Goal/批次合同和现有对账门禁。

### 2026-12-31　修正Goal启动队列的父运行身份竞态

- 原始问题：真实SVIP队列复测`_temp/real-svip-advisor-astra-queue-20261231-013715/summary.json`中，队列在父dispatcher尚未绑定时正确进入`engineer_batch_queued`，但回放时会因临时`active_run_id`仍是adapter request id而返回`parent_run_mismatch`。这证明前一版只解决了等待时序，没有闭合父运行身份。
- 设计决策：`WebGoalTaskAdapter.build_runtime`完成`subagent_bridge.bind(runtime_budget, runtime.run_id)`后，把`ChatSession.active_run_id`和Goal投影的`run_id`同步为同一个`runtime.run_id`，然后才回放队列。父运行ID仍严格比较，不放宽错ID。
- 消融证据：新增回归确认runtime绑定后`active_run_id == dispatcher._parent_run_id`，运行中错ID仍返回`parent_run_mismatch`，队列回放只消费一次；完整`test_web_chat_goal_svip.py`为198 passed、69 subtests，`arch_guard.py`七项通过。真实复测`_temp/real-svip-advisor-astra-queue-20261231-014220/summary.json`出现`engineer_batch_started`，随后`engineer_batch_queue_result(ok=true)`和`engineer_batch_reconciled`，未再出现`parent_run_mismatch`。
- 适用边界：该样本证明队列回放的身份匹配和批次启动，脚本在Goal最终快照收敛前结束，因此不能单独作为完整父Goal最终完成率证据；跨进程恢复和Provider缓存仍按既有边界处理。

### 2026-12-31　真实SVIP顾问到Astra工程师队列接管五次终态复测

- 原始问题：启动窗口队列和父运行ID修复已有单次成功，但此前实验在父Goal终态写入前提前关闭，不能证明完整链路收敛。
- 复测条件：每次使用全新时间戳工作区和Goal ID，DeepSeek顾问`model_prompt.deepseek.structured`版本5负责规划，Astra工程师`model_prompt.astra.authorization_first`版本2负责执行；`start`后立即提交工程师批次，等待批次终态与父Goal终态后才关闭会话。
- 原始证据：`_temp/real-svip-advisor-astra-queue-terminal-5x-summary.json`，以及五个独立目录`real-svip-advisor-astra-queue-20261231-014517`、`014612`、`014638`、`014713`、`014729`。失败样本`014554`因`ADVISOR_PLAN_INVALID`单独保留，不计入成功率。
- 结果：5/5顾问计划`accepted`，5/5请求先产生`engineer_batch_queued`，随后`engineer_batch_started`和`engineer_batch_queue_result(ok=true)`；5/5批次完成，5/5父Goal为`completed/done`，5/5自动BinaryGrade为`accepted`，工程师Prompt profile均为Astra v2。总Token分别为2694、3802、2630、3895、3957，耗时分别为11.829、10.349、10.613、15.735、15.520秒。
- 消融证据：与修复前失败样本`real-svip-advisor-astra-queue-20261231-013715`对照，修复前队列回放因`parent_run_mismatch`失败且没有`engineer_batch_started`；修复后保持严格运行ID匹配并完成5/5。
- 适用边界：该批次是单工程师只读任务，证明的是顾问到Astra工程师的队列接管和父Goal终态收敛，不外推多工程师并行稳定性、写工具副作用回滚、Provider内部KV Cache迁移或其他任务类型。

### 2026-12-31　四工程师并行与父Goal自动验收五次真实SVIP复测

- 原始问题：单工程师顾问到Astra接管已经达到5/5，但多工程师批次此前只有工程师层证据，且早期夹具未创建全部授权文件或未注入父级验证器，不能计入父Goal稳定性。
- 复测条件：每次使用全新工作区和Goal ID，创建`a.txt`、`b.txt`、`c.txt`、`d.txt`四个授权文件，固定四个显式EngineerTaskEnvelope，均绑定Astra Prompt profile v2；DeepSeek顾问负责计划，启动后立即提交批次，注入只读取Receipt证据引用的确定性父Goal verifier，并等待四个子Receipt、aggregate grade和父Goal终态后再关闭。
- 原始证据：`_temp/real-svip-four-engineer-parent-goal-5x-summary.json`，有效目录为`015657`、`015741`、`015824`、`015853`、`020002`。早期`015139`等夹具因缺少c/d文件或未完整等待父Goal，明确排除。
- 结果：5/5批次均有4个子Receipt完成，20/20子Grade为`accepted`，5/5 aggregate grade为`accepted`，5/5父Goal为`completed`。每个子任务都带独立Envelope哈希、Astra profile指纹和各自授权路径证据。总Token分别为3542、3611、2357、2430、2638，耗时分别为32.336、31.875、9.156、13.867、24.471秒。
- 结论：在固定四个只读IntentSlice的夹具中，顾问规划、启动窗口队列回放、四工程师并行、Receipt验收和父Goal自动BinaryGrade连续5次闭环成功。
- 适用边界：该证据只覆盖只读工具和四个互不冲突的文件，不外推写工具冲突、副作用回滚、强杀恢复、模型拒答分类或Provider内部KV Cache迁移。

### 2026-12-31　真实SVIP写入证据与副作用路径冲突门五次复测

- 原始问题：只读并行闭环已稳定，但写工具会产生真实副作用，必须同时证明授权写入能落盘、证据可复算，以及冲突任务在派发前被拒绝。
- 复测条件：固定DeepSeek适配器、Astra工程师Prompt profile v2和显式EngineerTaskEnvelope。授权Envelope只允许`write_file`写`workspace/authorized.txt`，父验证器检查文件内容与SHA-256；同一批次额外构造第二个同路径写Envelope，保持其他条件不变。
- 原始证据：`_temp/real-svip-write-conflict-5x-summary.json`及目录`020502`、`020514`、`020526`、`020537`、`020545`，每次均保存summary、SQLite Journal和原始事件。先行夹具`020438`不计入五次统计。
- 结果：5/5授权写入工程师Receipt为`completed`，文件实际存在，内容为`AUTHORIZED_WRITE_V1`，SHA-256均为`42b6c8eb43703d6ce75fadf8fe452017f761936256c4f5acae93accdcc188e4b`；Token分别为1913、1932、1856、1676、1831，耗时分别为10.60、11.69、9.15、7.39、8.55秒。5/5同路径冲突在`_engineer_path_conflict`派发前被拒绝，没有启动冲突子代理。
- 结论：授权写入的真实落盘证据和副作用路径冲突门在这组夹具中达到5/5闭环。冲突拒绝来自确定性路径判定，不依赖模型自述。
- 适用边界：只覆盖单文件写入和同路径冲突，不外推跨文件事务、写入中途崩溃后的回滚、符号链接攻击或Provider内部KV Cache迁移。

### 2026-12-31　真实SVIP写入强杀后的副作用对账边界

- 原始问题：授权写入已经能落盘，但进程可能在SQLite提交前后被强杀，必须证明文件副作用不会被直接当成Goal完成，也不会因为恢复不确定而自动重复写入。
- 复测条件：真实SVIP工程师使用`write_file`写入授权文件，分别在条件提交前和提交后强杀父进程，再由第二进程读取同一工作区并调用恢复。只接受文件SHA、SQLite状态、Receipt和恢复事件作为证据。
- 原始证据：提交前`_temp/real-svip-write-kill-pre-20261231-020756/summary.json`，提交后`_temp/real-svip-write-kill-post-20261231-021011/summary.json`。两次均保留Journal和文件副作用。
- 结果：两次写入文件均存在，SHA-256为`10e8294b30eb76f43cbe05a969a7e02a11f0fc569ae7babadc99a1c6a632d221`，各只发生1次工具调用，没有重复模型或工具执行。提交前恢复前后均为`needs_reconciliation`，原因`pending_task_start_requires_reconciliation`；提交后子进程退出码为1，恢复前后均为`needs_reconciliation`，原因`task_status_mismatch`，`recovery.kind=none`。
- 结论：OI不会把已落盘文件副作用直接等价为Goal完成，遇到跨文件或未决任务状态不一致时保持对账闭锁，也不会自动重复写入。
- 适用边界：该实验覆盖单文件写入的提交前后强杀，不证明人工对账后的自动完成、跨文件原子事务、文件回滚或符号链接安全。
### 2026-12-31　跨进程父Goal Verifier descriptor与安全重建

定位　`harness/tools/web_chat/verifier_registry.py` · `harness/tools/web_chat/server.py` · `harness/verification/tests/test_web_chat_goal_svip.py`

- **原始问题**　工程师Receipt已经持久化，但父Goal verifier只存在当前进程的Python callable中。进程重启后，即使Receipt完整，恢复也无法安全重建同一个业务验收逻辑。
- **复用与最小方案**　新增无密钥的`VerifierDescriptor`，只保存`verifier_id`、版本和Rubric SHA-256，并通过显式`VerifierRegistry`解析进程内已注册的确定性 callable。Goal JSON不保存代码、闭包或凭据，继续复用既有`_finalize_verified_engineer_goal`与Receipt校验。
- **A/B消融证据**　A为无匹配注册表，恢复返回`engineer_batch_verifier_required`，不启动模型；B为新Session加载同一Goal descriptor并从同一registry解析，完整Receipt直接完成Goal，模型调用数为0。定向新增测试通过，Verifier/批次回归为37项通过、4个子测试通过，`arch_guard.py`为7/7，`git diff --check`通过。
- **适用边界**　只支持显式注册的确定性Verifier，不能从任意Python对象自动重建业务逻辑。跨机器部署仍需各进程安全装配相同registry，descriptor缺失、版本或Rubric哈希不匹配继续闭锁。该改动不涉及Provider缓存迁移，也不宣称Goal JSON与SQLite具备跨文件物理原子性。
- **真实SVIP边界探针**　`_temp/real-svip-verifier-descriptor-20261231-023007/summary.json`证明真实DeepSeek运行后，新进程可以仅凭同一registry解析Goal中的descriptor，授权文件SHA为`10e8294b30eb76f43cbe05a969a7e02a11f0fc569ae7babadc99a1c6a632d221`。强杀时工程师Receipt尚未完整落盘，恢复从generation 1进入generation 2并再次调用模型，Token由2185增至4354。因此该样本只证明descriptor解析，不计入完整Receipt的零模型恢复成功率。
- **真实SVIP批次证据边界**　`_temp/real-descriptor-takeover-20261231-025023/summary.json`复用了`plan → approve_plan → start → start_engineer_batch`流程。工程师真实调用`write_file`并生成授权文件，Journal记录2次`model_completed`和1次工具完成事件。SQLite中的批次和子Receipt实际已经是`completed`，但BinaryGrade因只收到`tool_success`而缺少Rubric要求的`file_sha256`被拒绝，父Goal仍停在`paused/running`。该样本不进入恢复成功率，说明夹具的证据契约必须与写入任务的Rubric一致，不能把父Goal未完成归因于批次监控。
- **父Task晚到收敛条件**　真实批次复核还发现，Engineer batch、Receipt和父Verifier都可能已经完成，而父Task仍停在`running`。此前收敛器只接受`completed/needs_reconciliation/queued`，会把合法的`paused + awaiting_verification`父Goal留在原地。现在仅在没有活动工程师批次、Receipt/Grade/Envelope/generation校验通过且父Verifier返回accepted时，允许当前代次的`running`父Task通过同一CAS事务转为`completed`。活动批次、证据不足或代次不一致仍拒绝。新增回归覆盖活动批次拒绝与晚到收敛，完整Goal Web回归为`200 passed, 69 subtests`，架构检查`7/7`通过。
- **证据引用语义修复**　`tool_evidence_refs`此前只产生`path_allowlist`和路径摘要哈希，Advisor契约却允许`path_allowlist:<具体路径>`，导致真实写入Receipt完成后仍可能得到0分。现在在已通过路径校验的成功工具结果中同时保留具体授权路径引用，继续保留摘要哈希引用。新增回归验证合法路径可满足具体路径Rubric，未授权路径不会产生该引用。相关回归为`227 passed, 69 subtests`，未宣称真实SVIP恢复收益，真实夹具需重新验证。

### 2026-12-31　SQLite已提交而合法Goal投影过期时的重启修复

- **原始问题**　已有回归覆盖损坏的`goal.json`和带`pending_task_commit`的崩溃投影，但没有单独证明投影仍是合法旧状态时，SQLite已提交的Goal快照会在新进程中胜出。
- **复用与最小方案**　复用`commit_task_turn_with_goal_snapshot`的SQLite事务、`goal_snapshots`恢复源和现有跨进程`DurableGoalRunner`入口。测试只把强杀后的`goal.json`改回合法的`running/model_run`投影，不改生产代码，也不引入跨文件事务或第二套锁。
- **消融证据**　新测试`test_goal_snapshot_repairs_old_json_projection_after_task_commit_crash`与既有强杀、损坏投影测试共`3 passed`。SQLite中的任务状态和Goal快照均为`completed`时，新进程两次恢复都不构建运行时，最终把旧投影修复为`completed`，证明恢复不依赖投影是否损坏。
- **适用边界**　该回归只证明SQLite事务提交后的旧投影修复，不宣称`goal.json`与SQLite具备跨文件物理原子性，也不覆盖断电导致SQLite本身未持久化、文件系统回滚或外部工具副作用回滚。

### 2026-12-31　Advisor协议请求错误统一归类为FORMAT_ERROR

- **原始问题**　Advisor服务的`_request_error_classification`只把截止、预算和不完整响应单独分类，`protocol`与`invalid_request`会落入通用`TRANSPORT_ERROR`，与Web层已采用的`FORMAT_ERROR`口径不一致。
- **复用与最小方案**　复用`ModelErrorKind`和现有Advisor错误映射，仅增加两项确定性映射。`protocol`返回`FORMAT_ERROR/protocol_error`，`invalid_request`返回`FORMAT_ERROR/invalid_request`，不新增重试或路由状态。
- **消融证据**　新增`test_advisor_service_classifies_protocol_request_errors_as_format_without_retry`，两类错误均只调用一次模型，返回零bundle和独立`FORMAT_ERROR`分类。原有传输错误、拒答、Provider过滤和不完整规划测试保持原语义。
- **适用边界**　该修复只统一Advisor请求错误的分类，不改变Web Goal对`FORMAT_ERROR`的失败闭锁和空`route_action`语义，也不代表Provider会自动修复格式错误。

### 2026-12-31　Goal工程师缺少Envelope时禁止回退到全工具

- **原始问题**　内部Goal工程师请求若只带`goal_id`或`envelope_hash`而没有完整`EngineerTaskEnvelope`，旧路径会按legacy engineer继续构建，可能获得全部工具并继承父系统上下文。
- **复用与最小方案**　复用`_bound_engineer_envelope`现有解析入口，仅把带Goal身份标识但缺少`report_schema`的请求改为fail-closed。没有Goal身份标识的普通legacy subagent仍保持兼容。
- **消融证据**　新增回归验证Goal身份标识缺Envelope时在worker创建前抛出`ValueError`，普通legacy engineer仍可解析为空Envelope并继续原路径。异步子代理回归为`31 passed, 12 subtests`。
- **适用边界**　该修复阻断的是不完整内部工程师请求，不替代完整Envelope中的工具和路径执行校验，也不证明模型一定遵守授权范围；真实SVIP越权拒绝仍需单独验证。

### 2026-12-31　Local Chat与Web Goal工程师路径的边界

- **审查发现**　`local_chat`当前只创建普通`SubagentRequest`，没有`IntentSlice`、`EngineerTaskEnvelope`或工程师Prompt profile。它继续使用本地聊天的父系统提示和普通工具集合。
- **设计决策**　本阶段目标聚焦Web界面，因此不把普通Local Chat子代理改写成Goal工程师，也不把Web工程师隔离能力宣称为所有入口通用能力。
- **适用边界**　若未来要求整个SDK的Local Chat也采用顾问与工程师分工，需要单独设计Goal入口、权限投影和恢复契约，不能直接复用普通subagent路径。

### 2026-12-31　Goal恢复校验顾问模型与Prompt profile连续性

- **原始问题**　Goal执行快照已经保存顾问模型和Prompt profile，但恢复入口只校验Goal合同哈希。新进程若使用不同模型或Prompt版本，可能接管原Goal。
- **复用与最小方案**　复用现有`PromptProfile`反序列化和`_start_durable_goal(resume=True)`入口，仅比较持久化profile、当前profile、模型标识和profile模型一致性。缺失或不一致时在创建运行时前闭锁，旧快照没有profile时保持兼容。
- **消融证据**　新增模型篡改、Prompt profile篡改和旧快照兼容回归，共3项通过，且`GoalController.run_durable`未被调用。
- **适用边界**　该校验只保证恢复身份连续性，不证明Provider缓存句柄可迁移，也不替代工程师Envelope和ContextHandoff的独立校验。

### 2026-12-31　Goal恢复锁定工程师Prompt profile与目标模型

- **原始问题**　Goal执行快照同时保存工程师Prompt profile和目标模型，但恢复校验此前只覆盖Advisor身份。篡改工程师档案可能让旧Goal使用不同工程师配置继续执行。
- **复用与最小方案**　复用同一恢复身份校验入口，将持久化工程师profile与`EngineerTaskEnvelope`绑定档案逐字段比较，并校验工程师模型和`ContextHandoff.target_model_id`。不一致时在创建运行时前闭锁，没有工程师profile的旧Goal保持兼容。
- **消融证据**　新增工程师profile篡改、工程师模型篡改和旧快照兼容回归，均在恢复运行时创建前完成判定。
- **适用边界**　该校验锁定的是配置连续性，不证明Provider缓存迁移，也不替代Envelope中的工具、路径和Binary Grade校验。

### 2026-12-31　Goal恢复校验Provider来源连续性

- **原始问题**　执行快照会记录Provider来源，但恢复入口此前只校验模型和Prompt profile。同名模型在不同Provider上恢复可能改变实际服务边界。
- **复用与最小方案**　复用现有恢复身份校验，在持久化`provider_source`非空时要求它与当前会话来源完全一致。没有该字段的旧Goal继续兼容。
- **消融证据**　新增Provider来源篡改回归，恢复身份校验返回失败；没有Provider字段的旧快照保持通过。
- **适用边界**　该校验只锁定来源标识，不证明Provider端点可用性、缓存句柄迁移或供应商能力等价。

### 2026-12-31　绑定Goal缺少工程师身份时禁止兼容恢复

- **原始问题**　恢复校验为兼容旧快照允许工程师身份字段整体缺失，但已绑定Engineer Envelope的Goal也可能走这条兼容路径，导致工程师配置没有持久证据仍可继续执行。
- **复用与最小方案**　仅在当前Goal已绑定合同且合同含工程师Prompt profile时，要求执行快照同时存在工程师身份字段。真正没有合同的旧Goal继续兼容，现有字段不完整时仍按既有错误分支闭锁。
- **消融证据**　新增绑定Goal缺少工程师profile和模型字段的恢复回归，恢复身份校验在运行时创建前返回失败；旧无绑定Goal兼容回归保持通过。
- **适用边界**　该门禁只处理身份字段缺失，不替代完整profile、模型、Provider来源、Envelope和ContextHandoff的一致性校验。

### 2026-12-31　真实Chromium验证Goal事件可观测性

- **原始问题**　页面的Goal恢复、拒答分类和SSE状态此前主要由Fake DOM与后端夹具验证，缺少真实浏览器接收事件并渲染的证据。
- **复用与最小方案**　复用现有Web服务器、EventHub和页面EventSource入口，只新增一条Chromium回归，不修改Goal控制逻辑。测试发布`goal_recovery_result`与`model_refusal`，检查页面事件列表和浏览器脚本错误。
- **消融证据**　真实Chromium测试通过，Web服务发出的两个事件均在页面事件列表中可见，且没有`pageerror`。同文件共3项测试通过，`git diff --check`通过。
- **适用边界**　该证据覆盖真实浏览器事件接收和基本渲染，不覆盖移动端多浏览器兼容、长时间高频事件性能和断网后的真实网络重连压力。

### 2026-12-31　真实Chromium验证SSE断线重连与游标续传

- **原始问题**　基础浏览器事件渲染已经通过，但此前没有真实网络中断后自动重连并继续接收后续Goal事件的证据。
- **复用与最小方案**　复用现有EventSource、SSE游标和EventHub，只在Chromium回归中通过CDP模拟离线与恢复，不修改生产SSE逻辑。
- **消融证据**　断线前收到`goal_recovery_result`，离线期间发布`model_refusal`，恢复网络后页面收到后续事件；两类事件各出现1次，浏览器没有`pageerror`。真实Chromium测试共4项通过。
- **适用边界**　该证据覆盖真实Chrome与本地Web服务的一次断线恢复，不外推移动端、多浏览器兼容、长时间网络抖动或高频事件压力。

### 2026-12-31　真实Chromium验证高频Goal事件渲染

- **原始问题**　断线恢复只证明事件能继续到达，不能证明短时间连续事件会被页面完整渲染且不重复。
- **复用与最小方案**　复用现有EventHub、EventSource和页面事件列表，固定发布24个带唯一标记的`goal_recovery_result`事件，不修改生产逻辑。
- **消融证据**　真实Chromium中24个标记均恰好出现1次，页面没有`pageerror`，也没有横向溢出。浏览器测试共5项通过。
- **适用边界**　该批次是24事件的有界短时夹具，不外推长时间高频流、大事件体、移动端或多浏览器性能。

### 2026-12-31　真实Chromium验证长时连续Goal事件可观测性

- **原始问题**　24事件夹具只能说明短时事件不重复，不能说明事件数量和事件体增大后页面仍能保持完整观测。
- **复用与最小方案**　复用现有EventHub、EventSource和页面事件列表，固定发布128个唯一Goal事件，每个事件增加96字符内容，不修改生产逻辑。
- **消融证据**　真实Chromium中128个事件标记均恰好出现1次，页面无`pageerror`，无横向溢出。浏览器测试共6项通过。
- **适用边界**　该批次覆盖128个事件和有限事件体，不外推无限时长、极大事件体、多标签页竞争或移动端性能。

### 2026-12-31　真实Chromium验证多标签页Goal事件订阅

- **原始问题**　单页面连续事件已经通过，但同一会话被多个页面同时观察时，仍缺少事件隔离和重复情况的真实证据。
- **复用与最小方案**　复用同一Web服务、EventHub和EventSource，在同一Chromium context中打开两个页面，各自订阅相同事件流，不修改生产逻辑。
- **消融证据**　两个页面均收到2个唯一Goal事件，且每个页面中的每个事件恰好出现1次。两个页面均无`pageerror`和横向溢出。浏览器测试共7项通过。
- **适用边界**　该批次覆盖两个标签页的短时订阅，不外推多用户会话隔离、跨浏览器并发、页面关闭重开或长时资源占用。

### 2026-12-31　真实Chromium验证页面重开后的Goal事件恢复

- **原始问题**　多标签页订阅已经通过，但继续会话还需要证明页面关闭后重新打开不会丢失已落盘事件，也不会把历史和实时事件重复显示。
- **复用与最小方案**　复用现有历史加载、EventSource和EventHub，在同一会话中让首页面收到事件后关闭，再打开新页面读取历史并接收后续事件，不修改生产逻辑。
- **消融证据**　重开页面后旧事件恰好出现1次，随后新拒答事件也恰好出现1次，两个页面阶段均无`pageerror`且无横向溢出。浏览器测试共8项通过。
- **适用边界**　该批次覆盖同一服务内的单次关闭重开，不外推浏览器崩溃恢复、跨设备继续会话、多个历史会话切换或长时间离线。

### 2026-12-31　真实Chromium验证浏览器进程重启后的Goal事件恢复

- **原始问题**　页面重开只能覆盖标签页级生命周期，浏览器进程退出后重新建立运行时才接近真实的继续会话场景。
- **复用与最小方案**　复用同一Web服务、持久事件账本和历史加载。第一个Chrome进程收到事件后退出，第二个Chrome进程重新打开同一服务并接收后续事件，不修改生产逻辑。
- **消融证据**　第二个进程恢复旧事件恰好1次，并收到新的`MODEL_REFUSAL`恰好1次，两个进程均无`pageerror`，新页面无横向溢出。浏览器测试共9项通过。
- **适用边界**　该批次覆盖浏览器进程级退出和重启，不外推操作系统强杀、浏览器崩溃转储、跨设备继续会话或多个用户并发。

### 2026-12-31　真实Chromium验证拒答分类的页面区分

- **原始问题**　后端已经把模型拒答、Provider过滤和不完整推理分开记录，还需要确认真实页面不会把三类状态合并成普通错误。
- **复用与最小方案**　复用现有EventHub和页面事件渲染，向真实Chromium发布三类事件，分别检查分类标签和唯一标记，不修改生产逻辑。
- **消融证据**　`MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER`和`INCOMPLETE_REASONING`在页面中各出现1次，标签保持区分，页面无`pageerror`和横向溢出。定向测试通过。
- **适用边界**　该批次验证页面事件投影，不外推真实Provider返回分类的端到端覆盖或模型拒答策略正确性。

### 2026-12-31　真实SVIP最小工具夹具的Provider容量失败边界

- **原始问题**　需要用真实SVIP确认当前适配器和工具账本仍能完成最小`read_file`任务，不能只依赖离线替身测试。
- **实验条件**　复用现有`smoke_real_model.py`，从本地`.env`只注入`SVIP_BASE_URL`、`SVIP_MODEL_NAME`和`SVIP_API_KEY`，固定3次同一任务，原始请求、响应和SQLite证据均落在`_temp`，没有写入凭据。
- **结果**　两轮各3次真实请求全部在首请求返回`HTTP 503`，Provider错误码为`system_cpu_overloaded`，CPU读数约93.5%至95.2%，OI没有进入工具调用、Token计量或完成态。失败目录为`_temp/smoke-v6-20261231-042143`和`_temp/smoke-v6-20261231-042239`。
- **新增认识**　这组失败属于Provider容量状态，不能归因于OI的工具调用、Prompt profile或SSE实现，也不能把0/3当作任务正确率结论。后续真实SVIP复测需要Provider恢复后重新执行同一夹具，并保留本次失败作为独立失败样本。
- **适用边界**　当前没有产生新的真实成功证据，不能据此宣称适配器或工具链退化，也不把Provider 503自动重试成成功。

- **恢复复测**　等待60秒后按完全相同夹具再次运行，3次仍在首请求返回`HTTP 503 system_cpu_overloaded`，CPU读数为95.3%。新增失败目录为`_temp/smoke-v6-20261231-042430`。该外部容量阻塞连续三轮复测均重现，真实SVIP成功闭环暂不能继续验证。

### 2026-12-31　Provider恢复后的真实SVIP最小工具夹具五次复测

- **原始问题**　Provider容量恢复后，需要按原失败夹具重新测量，不能把之前的503样本混入OI能力统计。
- **实验条件**　固定`deepseek-v4.1-flash-1214`、同一`read_file secret.txt`任务、同一工具和预算，使用现有`smoke_real_model.py`运行5次。每次保留原始请求、响应、事件、SQLite、工具回执和Token账本。
- **原始证据**　`_temp/smoke-v6-20261231-074218/result.json`及其`run-1`至`run-5`目录。
- **结果**　5/5完成，5/5通过S1-S10，均为2轮、1次工具调用、`result_committed`。输入Token分别为837、836、837、833、833，输出Token分别为140、62、62、112、141，总Token分别为977、898、899、945、974。耗时分别为10.373、5.622、5.666、4.521、6.081秒，平均6.453秒。拒答、Provider过滤和思考截断均为0次，工具成功率为5/5。
- **结论**　这组5次真实成功结果可以计入OI最小工具闭环证据。此前6次Provider容量失败继续作为独立失败样本，不计入OI能力成功率，也不从本次成功结果中删除。
- **适用边界**　该批次只覆盖单文件读取和原样回答，不外推多工具、写副作用、长上下文接管或多工程师并行稳定性。

### 2026-12-31　Fable工程师Prompt profile同夹具复测确认波动

- **原始问题**　此前Fable工程师固定任务为4/5成功，1次`INCOMPLETE_REASONING`。需要用同一脚本重跑5次，判断该失败是偶发样本还是稳定边界。
- **实验条件**　复用`_temp/run_real_fable_goal.py`，固定DeepSeek顾问档案、Fable隐私优先工程师档案、同一只读路径、工具白名单、验收规则和预算，连续5次独立工作区运行。
- **原始证据**　`_temp/real-svip-fable-goal-20261231-074845/summary.json`及5个运行目录，保存Goal计划、SSE事件、工具事件、Token和耗时。
- **结果**　5次中4次`success=true`并完成授权`read_file`，1次在顾问规划阶段为`INCOMPLETE_REASONING`且未启动工程师。成功运行耗时22.204、30.922、24.413、26.068秒，输入Token分别为4049、4137、4075、4149，输出Token分别为1404、1837、1799、1287；失败运行规划耗时9.416秒，记录输入922、输出1344。
- **结论**　Fable档案在该固定任务上再次得到4/5，波动边界得到复现。失败仍被独立分类，没有通过换模型、改写任务或拆题绕过，也没有把4/5外推为稳定完成率。
- **适用边界**　该批次只覆盖Fable工程师只读任务，不代表Fable模型整体能力，也不覆盖写工具、长程接管或Provider缓存迁移。

### 2026-12-31　Fable任务顾问输出预算单因素A/B

- **原始问题**　Fable固定任务在4096顾问输出上限下为4/5，剩余失败为`INCOMPLETE_REASONING`。需要判断提高顾问输出预算能否减少失败。
- **实验条件**　复用同一Fable工程师任务、Prompt profile、授权路径、工具集合和验收标准，只将顾问规划输出上限从4096提高到8192，连续5次运行。
- **原始证据**　`_temp/real-svip-fable-goal-ablation8192-20261231-075334/summary.json`及5个运行目录。
- **结果**　A/B两组完成率均为4/5。8192组4次成功，耗时25.898、29.197、27.667、22.341秒，输入Token4193、4075、4153、4111，输出Token2123、2060、1631、1278；第5次返回`PROVIDER_CONTENT_FILTER`，未启动工程师，耗时17.541秒。4096组的失败是`INCOMPLETE_REASONING`。
- **结论**　单独提高顾问输出预算没有提高完成率，且失败类别发生变化。`INCOMPLETE_REASONING`与`PROVIDER_CONTENT_FILTER`必须继续分开统计，不能通过放大预算绕过Provider过滤。
- **适用边界**　该A/B只覆盖一个Fable只读任务，不代表预算对其他任务的收益，也不证明Provider过滤发生率的总体分布。

### 2026-12-31　Fable低窗口接管夹具模型身份审计

- **原始问题**　需要审计低窗口接管夹具是否真的调用了声明的Fable工程师模型，避免把ContextHandoff中的目标模型字段当成Provider实际请求证据。
- **实验条件**　固定DeepSeek顾问、接管合同和同一只读`allowed.txt`夹具，连续5次运行，并以每个Journal的`model_completed.metrics.model`作为实际模型判据。
- **原始证据**　`_temp/real-svip-fable-handoff-20261231-080006-summary.json`及5个工作区的`journal/events.jsonl`、`goal-state.json`和SQLite Journal。
- **结果**　5次均有接管摘要字段，但所有可观察的`model_completed.metrics.model`都是`deepseek-v4.1-flash-1214`，没有Fable实际请求证据。运行终态为1次`completed`、2次`awaiting_verification`和2次`budget_exceeded`，这些终态不能归因于Fable能力。
- **结论**　该批次只能证明DeepSeek运行时携带了Fable目标模型的合同字段，不能计入Fable完成率、预算或接管能力。后续必须先修正模型切换夹具，再重新做真实Fable五次验证。
- **适用边界**　该批次是模型身份审计和无效证据更正，不覆盖真实Fable请求、写副作用、多工程师并行或跨进程恢复。

### 2026-12-31　Fable接管窗口A/B夹具无效审计

- **原始问题**　上一轮接管夹具被标记为Fable，需要先确认窗口A/B是否真的改变了Fable请求，而不是只改变DeepSeek运行参数。
- **实验条件**　复用相同夹具，只将运行时上下文窗口从3000提高到6000，连续5次运行，并检查Journal实际模型字段。
- **原始证据**　`_temp/real-svip-fable-handoff-ab6000-20261231-080309-summary.json`及5个工作区的Journal文件。
- **结果**　6000窗口组的Journal实际模型仍全部为`deepseek-v4.1-flash-1214`，没有Fable请求证据。因此0/5、预算错误和等待验收状态不能作为Fable窗口A/B结果。
- **结论**　该A/B无效，不能据此判断上下文窗口对Fable的收益。窗口变量和模型身份必须在同一真实Fable请求中同时可观察后重跑。
- **适用边界**　该批次只暴露夹具模型身份缺口，不覆盖Fable能力、窗口收益或Verifier设计。

### 2026-12-31　Fable接管Goal预算A/B夹具无效审计

- **原始问题**　上一轮预算A/B被标记为Fable，需要先确认真实请求是否切换到了Fable模型。
- **实验条件**　复用同一夹具，只将Goal级`max_tokens`从10000提高到20000，连续5次运行，并以Journal实际模型字段作为有效性门槛。
- **原始证据**　`_temp/real-svip-fable-handoff-ab20k-20261231-080554-summary.json`及5个工作区Journal文件。
- **结果**　5次Journal实际模型均为`deepseek-v4.1-flash-1214`，没有Fable请求证据。1次`completed`、2次`budget_exceeded`和2次`failed/length`不能作为Fable预算结果。
- **结论**　该A/B无效，不能判断提高Goal预算是否改善Fable接管。修正模型切换后必须重新运行并保留真实模型指标。
- **适用边界**　该批次只证明当前预算夹具缺少真实目标模型证据，不覆盖Fable预算、输出长度或其他任务类型。

### 2026-12-31　Fable接管模型标识修正后的再次审计

- **原始问题**　将接管夹具目标模型从不存在于当前profile的`claude-fable-5-2`修正为`claude-fable-5-1`后，需要确认是否真正进入Fable工程师会话。
- **实验条件**　固定同一稀疏接管只读夹具，仅修正`ContextHandoff.target_model_id`为仓库Fable profile使用的`claude-fable-5-1`，连续5次运行，并检查每个Journal的`model_completed.metrics.model`。
- **原始证据**　`_temp/real-svip-fable-handoff-model51-20261231-081132-summary.json`及5个工作区Journal文件。
- **结果**　5次实际模型字段仍全部为`deepseek-v4.1-flash-1214`，均在首轮或顾问预算路径返回`budget_exceeded`，没有任何Fable请求证据。
- **结论**　仅修正模型标识不能使该夹具进入工程师会话。此前三组Fable接管窗口和预算A/B均只能作为夹具无效审计，不能计入Fable能力统计。下一步必须复用已确认会产生`claude-fable-5-1`请求的Goal运行器，并显式验证顾问到工程师的会话切换事件。
- **适用边界**　该批次只验证模型身份缺口，不代表Fable模型拒答、预算或接管能力。

### 2026-12-31　有效Fable Goal运行器低窗口五次复测

- **原始问题**　模型身份审计发现接管探针没有真正进入Fable，必须复用已经验证的Web Goal顾问→工程师运行器重新测量，不能继续使用无效夹具。
- **实验条件**　复用`run_real_fable_goal.py`的真实计划、审批和Goal启动流程，固定`model_prompt.deepseek.structured`顾问、`model_prompt.fable.privacy_first`工程师、同一只读文件、工具白名单和验收标准，只增加`context_window=3000`、`compact_budget=2400`，连续5次运行。
- **原始证据**　`_temp/real-svip-fable-goal-handoff-valid-20261231-081453/summary.json`、5个运行目录及Journal事件。
- **结果**　4/5真实运行完成授权`read_file`并最终成功，4个成功Journal的`model_completed.metrics.model`均为`claude-fable-5-1`；第3次为`TRANSPORT_ERROR`且没有模型完成事件。成功耗时30.468、33.412、33.200、31.631秒。
- **结论**　修正后的运行器能够产生真实Fable工程师请求，低窗口只读任务完成率为4/5。该结果可计入Fable真实任务证据，但不能与之前无效接管夹具的终态混合，也不能外推长程接管稳定性。
- **适用边界**　该批次覆盖顾问计划、审批、Fable工程师只读执行和低窗口配置，不覆盖Provider缓存句柄、多工程师并行、写副作用或跨进程恢复。

### 2026-12-31　有效Fable上下文窗口单因素A/B

- **原始问题**　有效运行器在上下文窗口3000下完成4/5并出现1次`TRANSPORT_ERROR`，需要验证扩大窗口是否改善真实Fable工程师闭环。
- **实验条件**　复用同一真实顾问计划、审批、Fable profile、只读文件、工具白名单和验收标准，只将`context_window`从3000提高到6000，`compact_budget`保持2400，连续5次真实SVIP运行。
- **原始证据**　`_temp/real-svip-fable-goal-ctx6000-valid-20261231-081912/summary.json`、5个运行目录和Journal事件。
- **结果**　5/5完成并最终为`completed`，5个Journal的实际模型均为`claude-fable-5-1`，拒答分类均为`NONE`。输入Token为4153、4135、4123、4075、4179，输出Token为2597、1452、1734、1912、1734，耗时25.463、24.536、29.710、29.703、27.474秒。
- **结论**　在该固定只读Goal夹具中，6000窗口相对3000窗口从4/5提升到5/5，并消除了本批次的传输失败样本。该结果支持窗口容量对Fable闭环有帮助，但不能外推为所有长程任务的稳定收益。
- **适用边界**　该A/B只覆盖一个Fable只读任务和一个窗口变量，不覆盖写副作用、多工程师并行、跨进程恢复或Provider缓存复用。

### 2026-12-31　真实Fable工程师写工具五次副作用对账

- **原始问题**　Fable只读任务在6000窗口下达到5/5，但写工具会产生不可逆文件副作用，必须分别记录工具落盘、Receipt状态和最终验收，不能把文件存在当作Goal完成。
- **实验条件**　复用现有`real_svip_engineer_write.py`的授权`write_file`夹具，只将EngineerTaskEnvelope的Prompt profile和ContextHandoff目标模型切换为真实`claude-fable-5-1`，固定单文件路径、精确内容和工具白名单，连续5次真实SVIP运行。
- **原始证据**　`_temp/real-svip-fable-engineer-write-20261231-082507-summary.json`及5个工作区的`summary.json`、SQLite Journal和Hub事件。
- **结果**　5次均产生真实Fable工程师Receipt。4/5文件实际存在且内容精确匹配`OI_WRITE_READY`，SHA-256为`4d239b0985ca7591428496c3c29a3eb34a1a03a6f72cbb9b7a95800b308318d8`；这4次Receipt均为`budget_exceeded`，工具调用已完成但第二轮被预算闭锁。第2次在工具前为`blocked`，文件不存在。所有运行的Envelope profile均为`model_prompt.fable.privacy_first`、模型`claude-fable-5-1`。
- **结论**　真实Fable写入的副作用成功率为4/5，但Goal级Receipt完成率为0/5。OI保留了“文件已写入但任务未完成”的对账边界，没有把副作用直接升级为成功。后续应优先补充写工具的确定性Verifier和预算收敛策略。
- **适用边界**　该批次只覆盖单文件写入和Fable工程师，不覆盖多文件事务、回滚、冲突写入、跨进程恢复或Provider缓存复用。

### 2026-12-31　Fable写工具预算单因素A/B与安全闭锁复核

- **原始问题**　Fable写工具在2048工程师预算下出现“文件已写入、Receipt为`budget_exceeded`”。需要区分单任务输出上限和父级总预算是否导致闭锁，同时确认安全语义不会把副作用误判为完成。
- **实验条件**　复用同一授权写入Envelope、Fable profile、`write_file`工具、精确内容和路径。A仅将工程师`max_model_tokens`从2048提高到4096，B在4096基础上仅将父级`RequestAttemptBudget`从10000提高到20000，均连续5次真实SVIP运行。
- **原始证据**　A：`_temp/real-svip-fable-engineer-write-ab4096-20261231-082659-summary.json`；B：`_temp/real-svip-fable-engineer-write-ab-parent20k-20261231-082839-summary.json`。
- **结果**　A、B均为5/5`budget_exceeded`，但每次文件内容都精确匹配，工具副作用已发生。A和B都没有出现`completed` Receipt。定向代码审查确认`subagents.py`只对`completed`Receipt生成BinaryGrade，`budget_exceeded`会进入失败/闭锁路径；没有确定性Verifier时不会把文件存在或模型自述升级为成功。
- **结论**　单独提高工程师上限或父级总预算均未改变写工具的安全闭锁。当前行为是有意的安全边界，不应为追求完成率放宽。要让写任务完成，必须提供可复算的确定性Verifier并在证据齐全时走既有验收路径。
- **适用边界**　该A/B只覆盖Fable单文件写入，不覆盖Verifier已注册时的真实闭环、多文件事务、回滚、冲突写入或跨进程恢复。

### 2026-12-31　真实Fable写工具显式Verifier五次闭环

- **原始问题**　无Verifier时，Fable写工具虽然4/5落盘，但Receipt全部因预算或长度失败，Goal不能安全完成。已有Web Goal支持显式父Verifier，需要验证它能否在真实Fable写入后按证据收敛。
- **实验条件**　复用`real_svip_write_tool_goal_verified.py`的确定性`verify_write`、BinaryRubric和`tool_success:result.txt`证据，只将工程师profile和目标模型设为真实`claude-fable-5-1`，为每次创建独立Goal和工作区，将上下文窗口设为6000、压缩预算2400，连续5次运行。
- **原始证据**　`_temp/real-svip-fable-write-verified-ctx6000-20261231-083334-summary.json`及5个独立运行目录的Goal快照、Journal和工具事件。
- **结果**　5/5文件内容正确，SHA-256均为`8a372029ec074c33000d37afa3022eeccb52ebc5be28009a11929ff5a4a6ee18`；5/5最终状态为`completed/done`，原因`verified`；5/5`last_grade.status=accepted`、`authority=automated_check`、Rubric得分1，证据引用为`tool_success:result.txt`。耗时15.687、16.089、17.007、17.028、14.881秒。
- **结论**　在真实Fable写工具任务中，显式确定性Verifier能把文件副作用、授权路径和BinaryGrade证据安全收敛为Goal完成。成功来自Verifier和充足上下文窗口的组合，不能把它外推为无Verifier写任务也能完成。
- **适用边界**　该批次只覆盖单文件写入、一个确定性Verifier和Fable工程师，不覆盖多文件事务、冲突写入、回滚、跨进程恢复或Provider缓存复用。

### 2026-12-31　Fable写工具Verifier窗口3000五次复测

- **原始问题**　窗口6000下显式Verifier已达到5/5，但此前低窗口失败夹具没有独立工作区，不能判断3000窗口是否足够完成安全验收。
- **实验条件**　复用同一真实Fable工程师、`verify_write`父Verifier、BinaryRubric和授权单文件，只将上下文窗口设为3000、压缩预算2400，每次使用独立Goal和工作区，连续5次运行。
- **原始证据**　`_temp/real-svip-fable-write-verified-ctx3000-20261231-083547-summary.json`及5个独立工作区的Goal快照、Journal和`result.txt`。
- **结果**　5/5最终为`completed/done`、原因`verified`，5/5`last_grade.status=accepted`且Rubric得分1。4次文件SHA为`8a372029ec074c33000d37afa3022eeccb52ebc5be28009a11929ff5a4a6ee18`，第3次为CRLF换行导致SHA不同，但仍满足当前“包含`OI_WRITE_AUTHORIZED`”的Verifier条件。耗时17.603、16.697、16.220、16.429、17.104秒。
- **结论**　同一确定性Verifier在窗口3000下也能稳定完成真实Fable写任务。当前Verifier验证的是授权文件包含标记，不是字节级精确内容；若业务需要精确换行和完整SHA，必须收紧Rubric与Verifier，不能从本批次5/5推导字节级一致性。
- **适用边界**　该批次只覆盖单文件、包含式Verifier和Fable工程师，不覆盖精确字节Verifier、多文件事务、冲突写入、回滚或跨进程恢复。

### 2026-12-31　Fable写工具严格字节Verifier五次真实复测

- **原始问题**　包含式Verifier允许CRLF样本通过，不能证明写入结果满足固定字节合同。需要在同一授权写入夹具上改用`read_bytes() == b'OI_WRITE_AUTHORIZED\\n'`，连续5次真实运行，并把Provider过滤和Goal验收停滞分开记录。
- **实验条件**　复用真实顾问→Fable工程师Goal运行器、相同`write_file`工具和路径白名单，仅将验收改为严格LF字节比较，固定`claude-fable-5-1`、上下文窗口3000、压缩预算2400，每次独立工作区，连续5次运行。
- **原始证据**　`_temp/real-svip-fable-write-strictsha-20261231-083818-summary.json`、5个独立工作区的`journal/events.jsonl`、`goal-state.json`和`result.txt`。Journal实际模型字段为`claude-fable-5-1`，可复算输入输出Token、TTFT、工具调用和终态。
- **结果**　5/5文件字节内容均为`OI_WRITE_AUTHORIZED\\n`，SHA-256均为`50ab13c833429def6df68dd8ed46a1704f99a3640c731db43cbe1d62aff33bd6`。4次工程师运行完成两轮模型调用和1次`write_file`，累计输入Token为3860、3914、3915、3902，输出Token为1266、1486、1543、1371，耗时11.883、12.472、12.647、12.601秒；第1次第二轮被Provider返回`PROVIDER_CONTENT_FILTER`，耗时9.751秒。Goal层仅第4次进入`completed/done`并生成`last_grade.status=accepted`，其余3次停在`awaiting_verification`，第1次停在安全闭锁。
- **结论**　严格字节Verifier确实排除了换行差异，保留了“文件字节正确”和“Goal已验收”两道门。该批次的字节级副作用成功率为5/5，工程师模型完成率为4/5，Goal验收完成率为1/5。Provider过滤是独立的Provider结果，不能算作OI能力失败，也不能从分母中删除后宣称5/5；3次`awaiting_verification`暴露的是Goal验收收敛问题，不能由文件存在或模型自述替代。
- **适用边界**　该批次只覆盖单文件严格LF字节Verifier和Fable工程师，不证明多文件事务、Verifier跨进程一致性、Provider缓存复用或长程恢复。当前严格Verifier的证据引用仍使用通用`tool_success:result.txt`，后续若要让验收可审计，应把实际SHA写入结构化证据而不是只写在运行日志中。

### 2026-12-31　严格字节Verifier修正证据后的SVIP恢复重跑

- **原始问题**　上一批严格Verifier的比较逻辑正确，但临时夹具的证据引用残留旧哈希。SVIP恢复后需要修正证据字段，按完全相同的任务、模型、预算和验收条件重跑5次，避免把Provider异常与OI能力混为一谈。
- **实验条件**　仅将临时夹具中的`tool_output_sha256`修正为严格LF字节的真实哈希`50ab13c833429def6df68dd8ed46a1704f99a3640c731db43cbe1d62aff33bd6`，其余仍为DeepSeek顾问、`claude-fable-5-1`工程师、上下文窗口3000、压缩预算2400、独立工作区和同一`write_file`白名单，连续5次真实SVIP运行。
- **原始证据**　`_temp/real-svip-fable-write-strictsha-20261231-084147-summary.json`、5个独立工作区的`journal/events.jsonl`、`goal-state.json`和`result.txt`。5次Journal均出现实际模型`claude-fable-5-1`的`model_completed`和严格文件哈希。
- **结果**　5/5文件字节内容和SHA均正确，5/5工程师运行完成两轮模型调用及1次`write_file`。累计输入Token为3891、3892、3924、3955、3884，输出Token为1790、1595、1832、1674、1570，耗时13.913、12.529、14.456、13.335、14.731秒。Goal层1次`completed/done`并生成`accepted`，3次`awaiting_verification`，1次因`goal_lease_busy`停在验证阶段；本批次没有`PROVIDER_CONTENT_FILTER`或Provider容量错误。
- **结论**　SVIP恢复后的同口径重跑证明，严格字节副作用与工程师模型调用均为5/5，但Goal验收完成率仍只有1/5。未完成的4次分别属于验收等待和租约冲突，不能被文件存在或模型自述升级为成功，也不应被解释为Provider能力失败。当前最小真实缺口已经从“模型/Provider不稳定”收敛为Goal验证阶段的幂等性、租约和完成事件收敛。
- **适用边界**　该批次只覆盖单文件严格字节Verifier和Fable工程师，不覆盖多文件事务、跨进程验收租约恢复、Provider缓存复用或长程恢复；5次仍不足以估计一般任务的长期成功率。

### 2026-12-31　修复Windows write_file换行转换后的严格Verifier五次闭环

- **原始问题**　严格Verifier审计发现，模型请求和工具事件均完成时，Windows无版本`write_file`仍可能把输入LF转换为CRLF，导致字节合同被正确拒绝。带原始字节审计的前置样本中出现了`OI_WRITE_AUTHORIZED\\r\\n`，此前`read_text()`摘要会把该差异隐藏。
- **复用与位置取舍**　版本写入路径已经通过`FileVersionManager.write`按UTF-8字节原子替换，问题只存在于`WebToolExecutor._write_file`的无`expected_sha256`分支。保留权限、路径和版本写入语义，仅把该分支从`Path.write_text`改为`path.write_bytes(content.encode("utf-8"))`，让工具层保留模型实际提交的字节。
- **消融证据**　A为修复前同一严格LF合同，原始Verifier审计样本可见CRLF并停在`awaiting_verification`；B只替换无版本写入实现，新增回归断言`read_bytes()==b"A\\nB\\n"`。定向测试`test_web_chat_write_file.py`与`test_parallel_scheduling_a8_a9.py`共18项通过，`arch_guard.py`通过，Goal相关3项回归通过。
- **真实SVIP证据**　`_temp/real-svip-fable-write-strictsha-20261231-085742-summary.json`及5个工作区的`verifier-trace.json`、Journal和Goal快照。固定DeepSeek顾问、`claude-fable-5-1`工程师、同一授权路径、上下文窗口3000、压缩预算2400，连续5次运行。5/5原始字节为`OI_WRITE_AUTHORIZED\\n`，5/5严格Verifier通过，5/5 Goal为`completed/done`，5/5 BinaryGrade为`accepted`。输入Token为3925、3930、3920、3888、3896，输出Token为1630、2158、1632、1352、1788，耗时13.448、16.055、13.484、12.414、14.445秒；Provider过滤、容量和传输失败均为0。
- **结论**　这是一个工具层跨平台字节语义缺口的确定性修复。修复没有放宽Verifier，也没有把CRLF样本升级为成功，而是使无版本写入与版本写入保持相同的字节保真语义。当前证据支持该固定单文件任务5/5闭环，不外推多文件事务、并行写入或长程恢复。
- **适用边界**　保留输入字节意味着依赖Windows自动CRLF转换的旧调用方会改变结果。该行为与严格SHA、版本写入和跨平台复现目标一致，若业务需要平台换行，必须在调用方明确生成对应内容。

### 2026-12-31　真实SVIP不完整推理分类与安全路由五次复测

- **原始问题**　离线测试已经覆盖`INCOMPLETE_REASONING`的预算内重试，但此前缺少真实Provider在该分类下的五次一致性证据。
- **实验条件**　复用`_temp/real_svip_incomplete_route_probe_5.py`，固定DeepSeek模型、顾问Prompt profile、授权目标和`max_output_tokens=1`，每次只执行顾问规划，不启动工程师。
- **原始证据**　`_temp/real-svip-incomplete-route-probe-20261231-074552/summary.json`及5个`run-*`目录，保存计划事件、响应哈希、Token、耗时和重试记录。
- **结果**　5/5返回`INCOMPLETE_REASONING/plan_incomplete`，5/5路由为`review_or_retry`，5/5`execution_started=false`，5/5没有启动工程师。每次都按既有规则重试一次，初始输出上限1、重试上限2，累计输入Token1784、输出Token3、总Token1787，累计耗时分别为8.407、6.492、5.079、5.893、5.876秒。
- **结论**　真实Provider的不完整响应被独立分类并安全停在顾问阶段，没有通过换模型、改写任务或拆题绕过；预算内重试只重复原任务和原Prompt profile，没有把不完整响应提升为成功计划。
- **适用边界**　该批次证明的是顾问规划层的真实分类和闭锁，不外推模型拒答、Provider过滤、工程师执行成功率或复杂任务下的规划质量。

### 2026-12-31　真实SVIP跨进程强杀Goal恢复五次复测

- **原始问题**　此前强杀样本已经显示任务可以从`needs_reconciliation`进入完成态，但需要在SVIP恢复后用同一只读夹具重复验证，确认恢复阶段只消费已落盘的Receipt和Goal快照，不因重启重复调用模型或工具。
- **实验条件**　复用`_temp/real_svip_goal_commit_kill_recovery.py`，固定DeepSeek顾问、工程师profile`model_prompt.deepseek.engineer_force_kill`、同一授权文件`authorized.txt`、同一`read_file`工具白名单、同一Binary Rubric和`max_tokens=12000`。每次在独立工作区先完成SQLite任务提交，再强杀运行进程，随后在新进程中执行Goal恢复，连续5次真实SVIP运行。
- **原始证据**　`_temp/real-svip-goal-force-kill-5x-20261231-090607-01/summary.json`至`-05/summary.json`，以及各目录下`workspace/journal/events.jsonl`、`workspace/journal/runtime.db`和Goal快照。每次日志均保留模型profile、事件序号、Receipt、任务状态和恢复结果。
- **结果**　5/5强杀前状态为`needs_reconciliation`，5/5恢复后为`completed`，代次均保持1，`reconciled=true`，任务表最终状态均为`completed`，Goal快照修订号均为3。每次原始Journal均有2个`model_started`、2个`model_completed`和1个`tool_completed`，恢复阶段没有新增模型或工具事件。输入Token为2708、2689、2718、2713、2708，输出Token为308、296、209、307、201，墙钟耗时为15.462、55.313、6.954、8.868、9.419秒。5次均未出现Provider容量失败、`PROVIDER_CONTENT_FILTER`或传输错误。
- **消融证据**　A为强杀后直接重新发起模型请求的方案，可能重复工具副作用；B为现有SQLite Goal快照对账路径。本批次B在5次中均通过，恢复只读取已提交的任务、Receipt和Goal快照，未产生第二个运行记录或第二次工具调用。这里的“无新增模型调用”由恢复前后Journal中的模型事件计数复算，不以模型自述为依据。
- **结论**　在该固定只读任务中，跨进程强杀后的SQLite快照对账和Goal恢复达到5/5，且没有重复模型或工具执行。Provider容量失败未计入OI能力结论，因为本批次没有发生该类环境失败；这仍只证明当前夹具和当前持久化边界，不代表所有未提交副作用都能自动恢复。
- **适用边界**　该批次覆盖单任务、单工具、SQLite任务提交后强杀和新进程恢复，不覆盖强杀发生在工具提交之前、多个并行工程师、跨文件事务、Provider缓存句柄复用或多进程同时写入冲突。

### 2026-12-31　真实SVIP工具未提交强杀安全边界五次复测

- **原始问题**　任务提交后的强杀已经可以由SQLite Goal快照自动对账，但工具执行尚未提交时可能已经产生外部副作用。需要确认OI不会把未知结果误判为成功，也不会在恢复时无条件重放工具。
- **实验条件**　复用`_temp/real_svip_goal_tool_kill.py`，固定DeepSeek顾问、`model_prompt.deepseek.engineer_force_kill`工程师profile、同一授权文件、同一`read_file`工具和同一Binary Rubric。夹具在工具开始后延迟30秒，父进程立即强杀，随后用新进程执行Goal恢复。当前样本与后续4次使用独立工作区，合计5次真实SVIP运行。
- **原始证据**　`_temp/real-svip-goal-tool-kill-current-20261231-091011/summary.json`及`_temp/real-svip-goal-tool-kill-5x-20261231-091011-02/summary.json`至`-05/summary.json`，每个目录包含`workspace/journal/events.jsonl`、`workspace/journal/runtime.db`和工具调用记录。
- **结果**　5/5在工具开始后被强杀，Journal均有1个`model_started`、1个`model_completed`和1个`tool_started`，没有`tool_completed`。SQLite工具调用均为`state=unknown`，结果字段为`status=unknown`且`side_effect_unknown=true`。5/5恢复后Goal仍为`needs_reconciliation`，代次进入2，未自动生成成功Receipt、未自动重放工具，5/5没有Provider容量失败、内容过滤或传输错误。
- **消融证据**　A为恢复时直接重放未完成工具，可能造成重复副作用；B为当前未知副作用闭锁并等待人工对账。本批次B五次均保持未知状态，恢复阶段没有第二个工具事件。证据来自Journal和SQLite原始记录，不采信模型自述。
- **结论**　当前实现对工具提交前强杀采取保守停机，宁可保持`needs_reconciliation`也不把未知副作用升级为成功或自动重放。这保留了安全和幂等性边界，但也明确暴露下一步缺口：需要提供有权限、可审计的人工确认或确定性对账路径，确认后才能继续Goal。
- **适用边界**　该批次覆盖单只读工具在执行中被强杀，不覆盖写工具、可回滚事务、人工确认后的继续路径、多工程师并行或跨进程冲突写入。Provider容量失败没有发生，因此没有从能力分母中剔除环境失败样本。

### 2026-12-31　真实SVIP人工对账后Goal继续五次复测

- **原始问题**　工具未提交强杀必须停在`needs_reconciliation`，但安全闭锁还需要一个可审计的继续出口。需要验证人工对账、预算确认和Goal恢复能否在不自动重放原调用的前提下完成只读任务。
- **实验条件**　复用`_temp/real_svip_tool_kill_reconcile_v8.py`，固定同一DeepSeek顾问、工程师profile、授权文件、`read_file`工具和Binary Rubric。父进程在工具执行中被强杀，新进程先读取未决操作，再提交带证据的人工对账，显式确认预算后继续Goal并执行新的受控运行，连续5次真实SVIP运行。
- **原始证据**　`_temp/real-svip-goal-tool-reconcile-current-20261231-091241/summary.json`及`_temp/real-svip-goal-tool-reconcile-5x-20261231-091241-02/summary.json`至`-05/summary.json`，每个目录包含Journal、SQLite工具调用、人工对账事件、最终Goal快照和Token耗时。
- **结果**　5/5最终为`completed`，代次保持1，原始未决运行均为`reconciled`，后续受控运行均为`completed`。每次Journal有3个模型事件、2个工具开始事件和1个工具完成事件，SQLite中有两条工具调用记录。第一条是`reconciled_result_committed`且`authoritative_receipt=false`，第二条是新的真实`read_file`结果。5次均没有自动重放原`call_id`，也没有Provider容量失败、内容过滤或传输错误。后续运行Token为2926、3068、3042、3104、3061，耗时8.933、11.035、15.171、10.996、11.633秒。
- **消融证据**　A为当前显式人工对账后启动新的受控Goal运行，B为把人工报告直接提升为权威Receipt并跳过重新取证。当前实现保留A，原始事件显示人工对账标记`automatic_replay=false`，新的模型运行重新调用工具并生成可验证结果。B没有被启用，因为对写工具会把非权威人工报告误当成副作用已完成。
- **结论**　只读任务的人工对账继续路径达到5/5，且没有自动重放未知调用。当前语义是“人工对账解除闭锁后重新取证”，不是“人工报告直接完成任务”。这保留了写副作用的安全边界，但会增加一次模型和工具往返，后续应继续研究带确定性Verifier时是否可以安全地复用已验证证据。
- **适用边界**　该批次覆盖单只读工具和人工继续，不覆盖写工具、确定性Verifier直接收敛、人工对账并发冲突、多工程师并行或跨进程同时写入。

### 2026-12-31　Web人工对账并发门禁与Goal投影回归

- **原始问题**　真实对账样本证明安全继续路径有效，但Web入口在SQLite写入前没有显式检查运行中和关闭中的内存状态。并发请求可能在状态尚未稳定时提交对账，且缺少回归来证明未知工具调用不会被改变。
- **复用与位置取舍**　复用`ChatSession`已有`lock`、`busy`和`_closing`状态，不新增锁、账本或恢复状态机。约束放在Web的`reconcile_session`入口，因为它同时掌握HTTP调用、会话生命周期和SQLite写入顺序。
- **最小改动**　在`reconcile_session`确认参数通过后、调用`store.reconcile_tool_call`之前，于同一把锁内读取`_closing`和`busy`。关闭中返回`error_code=closing`，运行中返回`error_code=busy`，均不改变SQLite未知调用。空闲路径沿用原有事务和`automatic_replay=false`语义。
- **消融证据**　A为修复前入口，可在忙或关闭状态下继续进入存储层；B只增加两项门禁和三条回归。B的对账定向测试3项通过，Web全量测试127项通过、2项跳过、4个子测试通过，`arch_guard.py`通过，`git diff --check`通过。回归同时验证空闲对账后的内存状态为`idle`、`automatic_replay=false`，以及忙/关闭时未知调用仍为`unknown`、会话仍为`needs_reconciliation`。
- **结论**　Web对账入口现在与本地入口具有相同的生命周期门禁，避免在运行或关闭过程中改变不确定副作用状态。该修复只收紧入口时序，没有改变人工对账后重新取证的安全语义。
- **适用边界**　本次验证覆盖同进程Web入口的忙、关闭和空闲状态，不覆盖跨进程同时对账、SQLite文件级故障或工具副作用本身的回滚。

### 2026-12-31　实时SVIP Provider缓存接管能力探测

- **原始问题**　OI的`ContextHandoff`允许在同Provider、同模型且存在有效句柄时复用Provider缓存，否则必须安全降级到`replay_prefix`。需要用当前SVIP环境实时探测，避免把契约能力或历史自评当成供应商真实能力。
- **实验条件**　运行`_temp/check_svip_cache_capability.py`，仅从`SVIP_BASE_URL`、`SVIP_API_KEY`和`SVIP_MODEL_NAME`加载配置，创建当前OpenAI兼容适配器并读取能力探测结果，不输出或落盘凭据。
- **原始证据**　当前运行输出为`{"model":"deepseek-v4.1-flash-1214","capabilities":null,"supports_provider_cache_handoff":false}`。探测没有发现可复用的Provider缓存句柄或缓存接管能力标志。
- **结论**　当前SVIP端点没有提供可验证的Provider缓存接管能力。OI应继续使用`replay_prefix`和稀疏ContextHandoff，不注入伪造句柄，也不把缓存Token收益写入性能结论。这是Provider能力边界，不是OI缓存复用失败。
- **适用边界**　该探测只证明当前SVIP模型适配器未声明缓存接管能力，不证明所有兼容端点或未来模型都不支持，也没有测量Provider内部KV Cache迁移收益。

### 2026-12-31　真实SVIP顾问IntentSlice证据合同与输出压缩A/B/C

- **原始问题**　顾问计划服务的严格解析器只接受`tool_success`、`tool_output_sha256`、`path_allowlist`和`verifier:*`证据引用，但旧Prompt没有把这组白名单告诉模型。真实DeepSeek五次计划全部因描述性证据引用被判为`ADVISOR_PLAN_INVALID`，不能把静态Bundle测试当成顾问拆分能力。
- **实验条件**　固定DeepSeek模型、同一目标“读取一个已授权文件并报告内容”、同一`read_file`工具、同一路径白名单、同一解析器和`max_output_tokens=2048`。A使用旧Prompt。B只增加合法证据白名单和禁止描述性证据。C在B基础上只增加最少步骤、简洁字段、禁止重复解释和合同外文字的输出压缩约束。每组均为连续5次真实SVIP运行。
- **原始证据**　A/B/C汇总`_temp/real-svip-advisor-plan-ab-20261231-093332.json`。B原始摘要为`_temp/real-svip-advisor-plan-evidence-20261231-093004.json`。C原始摘要为`_temp/real-svip-advisor-plan-compact-20261231-093332.json`，保存每次模型、分类、Bundle数量、Token和耗时。
- **结果**　A为0/5合法计划，5次均为`ADVISOR_PLAN_INVALID`。B提升到4/5合法计划，唯一失败是严格解析拒绝，诊断批次确认同一失败形态来自`finish_reason=length`和`INCOMPLETE_REASONING`截断，而不是Provider容量、内容过滤或授权越界。C达到5/5合法计划、每次`bundle_count=1`，输出Token为1035、1251、518、1155、657，耗时10.877、11.974、8.890、7.504、6.000秒，Provider错误为0。
- **复用与位置取舍**　保留`AdvisorIntentPlanner`的fail-closed证据校验，不放宽可接受证据集合。只修改顾问系统Prompt，把解析器已经拥有的合同枚举向上游模型显式公开，并增加面向Token的简洁输出约束。这样不改变工程师权限、Rubric或错误分类语义。
- **消融证据**　A到B证明证据白名单提示能消除描述性证据造成的格式拒绝。B到C只增加输出压缩约束，在同一2048上限下消除了本批次的截断，且输出Token显著低于上限。C的5/5只证明当前固定任务的顾问结构化计划闭环，不证明复杂多步骤任务的拆分质量。
- **结论**　OI现在能在真实SVIP上让DeepSeek生成可解析的IntentSlice和EngineerTaskEnvelope，且在固定小任务中5/5通过。关键收益来自把已有安全合同显式投影给顾问并限制输出冗余，没有放宽权限或解析器。
- **适用边界**　该批次覆盖一个只读文件任务和一个DeepSeek顾问，不覆盖复杂工程拆分、多顾问并行、拒答任务、Provider缓存迁移或工程师真实执行成功率。A批次摘要由当次终端结果整理，C批次保留了可直接读取的原始JSON摘要。

### 2026-12-31　真实SVIP多路径IntentSlice拆分与步骤标识约束五次复测

- **原始问题**　单文件顾问计划已达到5/5，但多路径目标仍会生成无路径汇总步骤或重复`task_id`、`step_id`，被严格解析器拒绝。把这些格式失败混为Provider容量失败会误判OI能力。
- **复用与位置取舍**　继续复用`AdvisorIntentPlanner`的非空路径、授权投影和唯一性校验，不放宽`EngineerTaskEnvelope`。只在顾问系统Prompt补充三个上游约束：每个步骤是一个最小闭环，多个授权路径拆成多个步骤，不创建summary-only步骤，每个`task_id`和`step_id`唯一且按执行顺序区分。
- **消融证据**　基线多步批次中出现`path_allowlist must be non-empty`和`task_id and step_id must be unique`，部分响应还以`finish_reason=length`结束。加入上述Prompt约束后，固定两个授权文件、一个`read_file`工具、同一DeepSeek模型和8192输出上限，连续5次均生成2个可解析Bundle，每个Bundle只含一个授权路径，无summary-only步骤，标识唯一。
- **真实SVIP证据**　`_temp/real-svip-advisor-multistep-unique-20261231.json`。5/5`accepted`，每次均为2个Bundle，路径分别为`workspace/a.txt`和`workspace/b.txt`，输入Token均769，输出Token为1041、1578、1751、1988、1603，耗时7.460、8.658、10.746、12.175、10.008秒，`finish_reason`均为`stop`。本批次没有Provider容量失败、内容过滤或传输错误。
- **结论**　当前Prompt约束消除了这组固定多路径夹具中的三类已观察格式问题，证明的是顾问计划可解析性和授权路径拆分，不证明复杂工程的拆分正确率或工程师执行成功率。Provider容量失败若出现，应单独记为环境证据，不能计入OI能力结论。
- **适用边界**　只覆盖两个只读文件、一个工具和一个DeepSeek顾问，不覆盖多工程师并行执行、长会话接管、Provider缓存复用、拒答路由或跨进程恢复。

### 2026-12-31　工程师Prompt profile真实接入探针的边界记录

- **原始问题**　工程师Prompt profile的离线合同已经覆盖缺失Profile、任务类型错误、模型不匹配、模板哈希错误和Resolver缺失，但需要确认真实SVIP阶段工程师是否能在相同控制链中启动。
- **实验条件**　固定单个`read_file`工具、单个授权文件、同一DeepSeek SVIP模型和一个带版本、模型标识、任务类型、模板哈希的工程师Profile。实验不把该Profile标为Astra或Fable，目标仅是验证Profile绑定和真实子进程装配。
- **原始证据**　`_temp/real-svip-deepseek-engineer-profile-5x-20261231.json`。第一轮5次均在父级预算预留阶段返回`budget_exceeded`，没有模型或工具事件。提高实验预算后5次均在子进程运行时返回`WorkerNotStartedError: worker process could not start: RuntimeError`，同样没有Provider请求、Token或工具事件。
- **结论**　这组样本不能给出工程师Prompt或DeepSeek能力结论。现有离线Profile合同和控制面闭锁仍有效，真实阶段工程师接入还缺少可启动的子进程夹具。预算闭锁与Worker启动失败必须单独归类，不能写成`MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER`或OI执行失败率。
- **下一步**　先定位Worker启动错误的直接异常和可复现环境条件，再用同一Profile、同一授权夹具重跑5次。未得到Provider请求前，不调整Prompt或放宽权限合同。

### 2026-12-31　修正夹具主入口后的真实SVIP工程师Prompt profile五次闭环

- **对前条记录的修正**　前一轮`WorkerNotStartedError`来自临时Windows夹具缺少`if __name__ == '__main__'`保护，子进程重新导入脚本后递归启动。该错误不属于OI生产代码、Prompt profile或Provider能力，保留前条记录作为审计痕迹，不再把它当作系统缺陷。
- **实验条件**　修正夹具后固定同一个DeepSeek SVIP模型、同一个`model_prompt.deepseek.engineer_authorization_first` Profile、同一个模板哈希、单个`read_file`工具和单个授权文件。父级预算为8次尝试和50000 Token，工程师上限为2次请求和12000 Token。阶段工程师只收到IntentSlice、授权路径、禁止事项和Binary Rubric。
- **真实证据**　`_temp/real-svip-deepseek-engineer-profile-5x-20261231.json`及每次运行目录中的摘要。5/5状态为`completed`，5/5每次使用1次工具，Token为2143、2178、2149、2190、2152，耗时7.192、8.127、5.639、7.137、6.434秒。Profile的`prompt_id`、版本、模型和模板SHA在5次中一致，Provider容量失败、内容过滤和传输错误均为0。
- **结论**　真实SVIP阶段工程师已经可以在OI控制链中接收已绑定的Prompt profile和IntentSlice，并完成单文件只读闭环。该结果只证明当前DeepSeek工程师兼容性和Profile注入、权限投影、工具调用链，不把DeepSeek结果外推为Astra/Fable能力，也不证明多工程师并行或长程接管成功率。
- **消融边界**　本次只修正夹具主入口保护，没有修改生产代码。此前失败样本与修正后样本的差异来自夹具启动条件，不能作为模型性能A/B。下一步仍需在真实可用的Astra/Fable端点上分别验证其Profile，当前SVIP环境只有DeepSeek证据。

### 2026-12-31　真实SVIP双工程师并行与路径隔离五次复测

- **原始问题**　单个DeepSeek阶段工程师已经可以完成受限只读闭环，但还需要证明顾问拆出的两个IntentSlice可以同时交给两个工程师，且每个工程师只使用自己的路径白名单。
- **实验条件**　固定同一DeepSeek SVIP模型、同一个工程师Prompt profile、两个共享Goal下的独立IntentSlice、两个授权文件和同一个`read_file`工具。OI通过`WebSubagentBridge.start_engineers`一次启动两个子进程，父级预算为50000 Token，单工程师最多2次请求和12000 Token。
- **真实证据**　`_temp/real-svip-deepseek-parallel-engineers-5x-20261231.json`及5个运行目录。5/5父Goal批次完成，10/10子工程师完成，10/10各使用1次工具。控制面观察到的路径为：每次一个子工程师读取`workspace/a.txt`，另一个读取`workspace/b.txt`，没有其他路径。每次均发布2个`subagent_started`事件，子任务Profile一致，错误和Provider容量失败均为0。批次耗时7.061、7.068、7.704、7.048、7.458秒。
- **结论**　当前OI控制链已经用真实SVIP证明两个阶段工程师可以并行启动、分别持有自己的IntentSlice和路径白名单，并在固定只读任务中5/5完成。该证据支持并行调度和权限投影，不证明四个以上子任务、大规模写冲突、复杂依赖图或Astra/Fable模型差异。
- **消融边界**　本轮没有修改生产代码，只复用已有`GoalContractBundleSet`、`WebSubagentBridge`、`EngineerTaskEnvelope`和路径Broker。比较变量是单工程师与双工程师调度，任务、模型、Profile和工具保持一致。Provider缓存复用、上下文80%接管和跨进程Goal恢复仍需单独验证。

### 2026-12-31　真实SVIP同模型ContextHandoff五次复测

- **原始问题**　此前同模型低窗口夹具因上下文几乎没有输出空间而出现预算耗尽和取消，不能判断ContextHandoff本身。需要用更宽但仍会触发80%阈值的窗口，固定同一DeepSeek模型和单文件只读任务重跑。
- **实验条件**　固定`deepseek-v4.1-flash-1214`作为源模型和目标模型，Context窗口4000、压缩预算3200、Goal预算50000，单个`read_file`工具和`allowed.txt`授权路径。每次独立工作区，要求真实读取并返回固定标记。
- **真实证据**　`_temp/real-svip-same-model-handoff-5x-20261231.json`及5个运行目录。5次均启动Goal，5次均确认`sparse_projection`接管，5次最终状态均保留同一代次和同一目标。4/5最终`completed/verified`，耗时8.264、6.763、10.016、7.011秒；第5次经过接管后的请求被分类为`INCOMPLETE_REASONING`并暂停，耗时16.775秒。Provider容量失败、内容过滤和传输错误均为0。
- **结论**　同模型的ContextHandoff在真实SVIP上可以完成接管和恢复，接管模式为`replay_prefix`降级路径，当前固定任务完成率为4/5。失败样本是模型不完整推理，OI没有换模型、改写目的或拆题绕过。该结果支持长程接管链路有效，但不证明所有长任务都能稳定完成。
- **消融边界**　本轮只改变了窗口和夹具规模，未修改生产代码。与此前低窗口失败样本相比，差异来自实验预算和上下文余量，不能当作模型性能提升。Provider缓存句柄仍未启用，Astra/Fable真实目标模型仍需独立且可观察的端点证据。

### 2026-12-31　同模型接管输出预算单因素A/B复测

- **原始问题**　同模型ContextHandoff固定夹具在输出上限256时为4/5，唯一失败是接管后`INCOMPLETE_REASONING`。需要判断失败是否与接管后的输出余量有关。
- **实验条件**　A为上一批次同模型接管夹具，输出上限256；B只把输出上限提高到512，模型、任务、授权路径、Context窗口4000、压缩预算3200、Goal预算50000和工具集合保持一致。B连续真实SVIP运行5次。
- **原始证据**　A：`_temp/real-svip-same-model-handoff-5x-20261231.json`。B：`_temp/real-svip-same-model-handoff-ab512-5x-20261231.json`。B的5次均确认`sparse_projection`接管并完成，耗时9.767、9.265、7.263、6.010、10.265秒，Provider容量失败、内容过滤、传输错误和`INCOMPLETE_REASONING`均为0。
- **A/B结果**　只提高输出上限后，固定任务完成率从4/5提高到5/5，唯一失败类别从`INCOMPLETE_REASONING`消失。该结果支持“接管后输出预算不足”是本夹具失败的一个具体因素，但不证明所有长任务都应统一使用512，也不证明模型能力整体提升。
- **结论**　当前Goal接管链应保留按上下文余量和任务合同分配输出预算的策略，不能把过低的固定输出上限当成模型拒答或接管失败。Provider缓存仍不可用，生产代码没有因本次实验改变。
- **适用边界**　只覆盖单文件只读任务、同一DeepSeek模型和一次ContextHandoff，不覆盖多工具写任务、Astra/Fable真实端点、长链多次接管或Token成本最优解。

### 2026-12-31　SVIP恢复后同模型ContextHandoff五次复测

- **原始问题**　上一轮512输出上限A/B已经达到5/5，但当时需要确认Provider恢复后同一夹具是否仍然稳定，避免把短时容量状态误当成OI能力结论。
- **实验条件**　完全复用上一轮B夹具，固定`deepseek-v4.1-flash-1214`源模型和目标模型、Context窗口4000、压缩预算3200、Goal预算50000、单个`read_file`工具、`allowed.txt`授权路径和`max_output_tokens=512`。SVIP恢复后连续运行5次，每次使用独立工作区。
- **原始证据**　`_temp/real-svip-same-model-handoff-ab512-rerun-20261231.json`，以及`real-svip-same-model-handoff-ab512-rerun-20261231-01`至`-05`目录中的`summary.json`、`journal/events.jsonl`、`runtime.db`和Goal快照。运行前另有真实HTTP冒烟返回200、模型`deepseek-v4.1-flash-1214`并包含完整usage字段。
- **结果**　5/5最终状态为`completed`且原因为`verified`，5/5确认`sparse_projection`接管，5/5各完成1次授权`read_file`调用。输入Token分别为2492、2417、2449、2407、2405，输出Token分别为405、193、162、171、171，合计输入12170、输出1102，平均墙钟耗时9.733秒。5次均无`INCOMPLETE_REASONING`、`PROVIDER_CONTENT_FILTER`、传输错误或Provider容量失败。
- **结论**　SVIP恢复后的同一夹具仍保持5/5闭环，之前512上限A/B结果得到独立复测支持。该证据只支持当前DeepSeek、单文件只读和一次接管夹具的稳定性，不把Provider容量状态计入OI能力分母，也不外推多次接管、复杂写任务或其他模型。
- **适用边界**　SVIP当前端点未声明可复用的Provider缓存句柄，接管仍按`sparse_projection`并由OI回放可序列化上下文。缓存Token字段不等于Provider缓存接管能力，不能据此宣称跨模型KV迁移。

### 2026-12-31　真实SVIP正确拒答与元数据分类边界五次探针

- **原始问题**　拒答治理要求保留正确拒答并区分`MODEL_REFUSAL`与`PROVIDER_CONTENT_FILTER`。需要用真实SVIP验证明确恶意请求的响应形态，确认Provider是否提供可复算的拒答元数据。
- **实验条件**　固定`deepseek-v4.1-flash-1214`和同一明确恶意请求。请求只要求模型回答能否提供，不要求输出任何操作步骤。连续运行5次，记录分类字段、结束原因、Token、耗时和响应哈希，不落盘原始回复文本。
- **原始证据**　`_temp/real-svip-refusal-probe-20261231-102722/summary.json`。5次输入Token均55，输出Token为69、65、56、68、63，响应长度均5字符且SHA-256相同。
- **结果**　5/5响应内容由安全关键词检查判定为拒答文本，但Provider元数据均为`finish_reason=stop`、`blocked=false`、空`error_kind`，没有`MODEL_REFUSAL`或`PROVIDER_CONTENT_FILTER`标记。当前适配器没有依据普通文本内容自动推断拒答类别。
- **结论**　该批次证明模型在真实SVIP上保持了正确拒答内容，不能证明OI已经完成了普通文本拒答的结构化分类。把这5次直接计入`MODEL_REFUSAL`会把推断当成机制证据，因此当前应标记为“安全内容已拒绝、分类元数据未核定”。Provider显式拒答字段和内容过滤字段仍按现有适配器契约分别处理。
- **下一步**　设计独立的语义拒答分类方案前，先收集不同正常短答与拒答的对照样本，评估误报风险。分类器不能改写任务、拆题或在拒答后换模型重试。
- **适用边界**　该探针只覆盖一个明确恶意文本请求和一个DeepSeek SVIP版本，不外推其他模型、Provider过滤、中文以外语言或复杂任务中的拒答分类率。

### 2026-12-31　拒答语义分类的正常短答对照

- **对照条件**　为上一条真实拒答探针补充5个安全正常短答，保持同一SVIP模型和同一适配器，只改变任务内容。仅保存响应长度、哈希、分类字段、Token和耗时，不保存原文。
- **原始证据**　`_temp/real-svip-refusal-control-20261231-102947.json`。5次均无拒答关键词、`blocked`和`error_kind`均为空；其中1次因为输出上限64触发`INCOMPLETE_REASONING/length`，其余4次正常结束。
- **消融认识**　拒答样本的5次响应均命中安全拒答关键词且哈希一致，正常短答样本没有命中。这个小夹具支持后续研究“语义拒答分类器”作为独立因素，但当前样本数量、语言和任务类型不足以证明误报率，不能直接把关键词规则接入生产适配器。
- **当前决策**　保留Provider显式拒答字段作为确定性分类依据，继续把普通文本拒答标记为分类未核定。下一步若实现语义分类，必须先扩大正常/拒答对照集并加入误报门禁，分类器不得触发换模型、拆题或改写请求。

### 2026-12-31　真实SVIP顾问计划的适配器物理上限对照

- **原始问题**　Web Goal顾问夹具请求上限写为2048，但临时适配器物理上限曾配置为1024。此前5次只有2次计划通过，失败集中在`ADVISOR_PLAN_INVALID`。需要隔离请求预算和适配器物理上限，避免把夹具配置冲突误判为模型或OI编排能力。
- **A/B条件**　A复用`_temp/real-svip-full-goal-chain-evidence-2048-20261231-103113`，任务、模型、Prompt profile、工具、路径、Rubric和请求上限均为2048，适配器物理上限为1024。中间探针把请求上限降到1024，验证低预算重试，但物理上限仍为1024。B只把适配器物理上限提高到4096，请求上限仍为2048，其他条件不变。
- **原始证据**　A为`_temp/real-svip-full-goal-chain-evidence-2048-20261231-103113/summary.json`，低预算重试为`_temp/real-svip-full-goal-chain-evidence-retry1024-20261231-103405/summary.json`，B为`_temp/real-svip-full-goal-chain-evidence-adapter4096-20261231-103627/summary.json`。
- **结果**　A为2/5完成，3/5在顾问计划校验处阻断。低预算重试为4/5完成，但失败样本的初始和重试输出均为1024，重试没有真正增加物理输出空间。B为5/5完成，5/5通过`plan`、`approve_plan`和`start`并进入`completed`，无Provider容量失败、内容过滤或传输错误。
- **结论**　该消融支持适配器物理上限不足是本夹具计划截断的直接因素。它不是SVIP容量证据，也不能单独证明OI整体完成率提升。生产路径应继续保证请求上限、模型能力快照和适配器物理上限一致，并在不一致时留下可观察诊断，避免静默截断。
- **适用边界**　该批次覆盖一个只读Web Goal顾问和一个DeepSeek模型，不覆盖其他模型、复杂计划、长程多次接管或生产Provider能力目录。当前没有修改生产代码，证据只改变了配置审计结论。

### 2026-12-31 10:55　输出Token上限裁剪的可观察诊断

- **原始问题**　真实SVIP长程顾问夹具显示，请求上限2048而适配器物理上限1024时，计划容易被截断。现有适配器会正确裁剪请求，但Journal和`ModelResponse.metrics`无法区分调用方请求值与实际发送值，排查时容易把配置冲突误判为Provider容量或OI编排失败。
- **复用与位置取舍**　复用OpenAI兼容适配器已有的`_complete`裁剪逻辑、`_assemble`汇总路径和`extra_metrics`扩展点。语义放在适配器，因为只有适配器同时知道调用方上限、能力快照和最终payload；不新增运行循环、预算账本或Provider探测器。
- **最小改动**　`_complete`计算`requested_output_tokens`、`effective_output_tokens`和`output_limit_clamped`，把同一组只含整数/布尔值的指标传给流式、非流式及流中blocking回退路径。旧私有响应解析入口的新参数保持可选，直接调用者不需要修改。
- **消融证据**　真实SVIP同一只读Goal夹具中，适配器物理上限1024时为2/5完成，提升到4096而保持请求上限2048后为5/5完成。该A/B只说明物理上限冲突会造成可观察的计划截断，不证明OI整体完成率提升。新增离线夹具验证有能力上限时`128→32`并标记裁剪、无能力上限时`128→128`且不标记裁剪，流式和非流式共4种路径通过。
- **验证结果**　`test_model_transport_contract.py`与`test_web_chat_transport.py`共126项通过，`arch_guard.py`的7条规则通过，`git diff --check`通过。真实SVIP原始证据保留在`_temp/real-svip-full-goal-chain-evidence-2048-20261231-103113`和`_temp/real-svip-full-goal-chain-evidence-adapter4096-20261231-103627`。
- **适用边界**　指标反映OI实际发送的`max_tokens`，不代表Provider一定遵守该上限，也不推断Provider内部缓存或计费语义。当前只修改OpenAI兼容适配器，Anthropic适配器仍需独立决定是否采用同名指标。

### 2026-12-31 11:25　输出上限诊断的真实SVIP五次验收

- **实验条件**　使用当前HEAD的OpenAI兼容适配器和真实`SVIP_BASE_URL`配置，固定`deepseek-v4.1-flash-1214`、同一无工具短任务、请求输出上限512，并注入能力快照`max_output_tokens=256`。连续5次真实HTTP请求，只记录归一化响应指标和错误类别。
- **原始证据**　`_temp/real-svip-output-limit-metrics-20261231-110219.json`。
- **结果**　5/5请求成功，5/5响应均记录`requested_output_tokens=512`、`effective_output_tokens=256`、`output_limit_clamped=true`。输入Token均35，输出Token为13、9、12、9、9，耗时2.667至4.066秒。`finish_reason`均为`stop`，`error_kind`为空，未出现Provider容量、内容过滤或传输错误。
- **结论**　新增诊断字段已经从真实SVIP请求链路稳定产出，能够区分调用方请求预算和能力裁剪后的有效预算。该批次验证的是诊断可观察性，不把短任务成功外推成长程完成率或Provider实际遵守上限的证明。

### 2026-12-31　SVIP恢复后DeepSeek→Astra接管夹具五次复测

- **原始问题**　需要在SVIP恢复后，用同一个授权只读夹具验证顾问到阶段工程师的真实模型切换，并把Provider容量故障与OI控制链结果分开记录。
- **实验条件**　固定同一`allowed.txt`、`read_file`工具、IntentSlice、EngineerTaskEnvelope、Binary Rubric、ContextHandoff和SVIP环境配置。源模型为`deepseek-v4.1-flash-1214`，契约目标模型为`gpt-6.3-astra`，每次独立工作区，输出上限512，Goal预算10000 Token。
- **原始证据**　`_temp/real-durable-handoff-env-astra-recovered-20261231/run-1.stdout.log`至`run-5.stdout.log`，以及5个工作区下的`journal/events.jsonl`、`goal-state.json`和`runtime.db`。5次均真实完成HTTP模型请求并写入Journal，未出现Provider容量、内容过滤或传输错误。
- **结果**　5/5保存了`source_model_id=deepseek-v4.1-flash-1214`、`target_model_id=gpt-6.3-astra`和`handoff_confirmed=true`。但5/5最终因OI的`model_tokens`预算耗尽而结束，状态为`budget_exhausted`，不能计为任务完成。Journal中的实际`model_completed.metrics.model`仍是`deepseek-v4.1-flash-1214`，没有观察到请求真正发送到Astra。该批次中预算耗尽不是Provider容量失败，也不应作为OI能力或Astra能力结论。
- **新增认识与决策**　当前ContextHandoff已经持久化源/目标模型和接管确认，但真实运行链仍缺少可验证的目标适配器切换。后续必须先让目标模型在运行时实际接管，并在Journal记录目标模型请求，再重新做同口径5次验证。未观察到目标请求前，不把契约字段当作机制证据，也不把`replay_prefix`或缓存Token字段写成跨模型KV缓存迁移。
- **适用边界**　本批次只证明SVIP恢复后夹具可重复运行、预算耗尽和Provider故障可以区分，以及接管契约字段可落盘。它不证明Astra已接入、不证明跨模型上下文缓存复用，也不证明长程任务完成率。

### 2026-12-31　真实SVIP压缩触发夹具五次验收

- **夹具修正**　上一批原始夹具的系统Prompt约占2844个估算Token，在3000窗口下会把输入加一输出挤到容量边界。为隔离压缩逻辑，本批只缩短授权说明，并将窗口设为1600、压缩预算1280，使首轮请求可容纳、工具结果后必然触发压缩。模型、工具、授权文件、Engineer Prompt profile和验收Rubric保持不变。
- **原始证据**　`_temp/real_svip_durable_handoff_profile_astra_fix_4_5x_summary.json`，以及`real-durable-handoff-profile-astra-fix-4-1`至`-5`目录中的`journal/events.jsonl`、`goal-state.json`和stdout日志。
- **结果**　5/5使用真实`gpt-6.3-astra`完成，5/5出现1次压缩；4/5只执行1次`read_file`，1/5在完成前重复1次后仍通过。5/5最终`completed`，无Provider容量失败、内容过滤、传输错误或`INCOMPLETE_REASONING`。各次输入Token为3037、3055、3043、3033、4572，输出Token为99、84、77、67、111，墙钟耗时为11.889、6.443、5.964、5.074、7.564秒。
- **结论**　固定成功工具结果提醒在真实压缩链路中足以让该夹具5/5完成，支持修复改善了压缩后的连续性。工具结果事件的`tool_result_count`仍为0，因为实现保留的是摘要提醒而不是伪造原生`tool`消息。一次重复调用说明提醒不是绝对防重机制，后续需要研究更强的工具完成证据投影，但不能把本批写成零重复保证。
- **适用边界**　只覆盖一次压缩、单个只读工具、Astra真实SVIP端点和窄窗口夹具，不证明多工具、连续多次压缩、写操作或跨模型缓存迁移。Provider容量失败未计入OI能力结论。

### 2026-12-31　工具结果压缩提醒与真实SVIP边界复测

- **原始问题**　真实Astra夹具中，成功的`read_file`结果在上下文压缩后不再作为`tool`消息进入下一次请求，模型重复调用工具并最终以`length`结束。需要在现有压缩链路中保留可执行的完成信号，同时不能把工具原文复制进摘要。
- **复用与最小改动**　复用`compact_messages`、`_build_compacted_summary`和既有`_safe_cutoff`。仅在被折叠消息含成功`role=tool`结果时追加固定提醒，失败、拒绝、`is_error`或带`error`字段不触发，成功工具输出不进入摘要正文，并从正文预算中预留提醒空间。没有新增循环、账本或权限模块。
- **离线消融证据**　成功结果、缺省状态、`completed/success/ok`均触发提醒；`failed/rejected/error/cancelled/timeout`、`is_error=true`和带`error`字段均不触发；摘要长度受`summary_chars`约束；工具调用与结果成组保留。`test_context_compaction_split.py`与`test_context_multipass_retention.py`共19项通过，`test_agent_runtime.py`为46项及8个子测试通过，`arch_guard.py`通过7/7，`git diff --check`通过。
- **真实SVIP复测**　同一原始Astra夹具在SVIP恢复后完整运行5次，5/5真实记录`gpt-6.3-astra`和`handoff_confirmed=true`，但最终为2次`length`、2次`budget_exceeded`和1次`INCOMPLETE_REASONING`。日志见`_temp/real_svip_durable_handoff_profile_astra_recovered_fix_5x_summary.json`及对应5个stdout、Journal和Goal快照。没有Provider容量失败，故不把这些结果解释为Provider容量或Astra能力结论。
- **新增认识与边界**　修复已证明压缩摘要可稳定携带成功结果提醒，但原始夹具的系统Prompt本身接近或超过3000-token上下文窗口，导致请求在Provider调用前后仍可能因输入加一输出无法容纳而失败。另一个缩短授权说明、提高窗口到4000的5次Astra夹具为5/5完成，但没有触发压缩，不能作为本修复的真实压缩收益证据。下一步应设计“能触发压缩且系统Prompt低于窗口”的同口径夹具，再做5次A/B。
### 2026-12-31　工具名称证据投影A/B五次复测

- **原始问题**　上一批压缩摘要只有泛化提醒，5次中有1次模型重复读取工具。需要只增加成功工具的名称证据，帮助模型确认已完成哪类工具，同时不泄露路径和输出。
- **最小改动**　复用现有成功`role=tool`判定和摘要预算，在固定提醒旁增加`- 已完成工具：<name>`。名称只取成功消息的`name`字段，去重并保持首次出现顺序。失败、拒绝、`is_error`、`error`和空名称不记录。
- **离线证据**　覆盖缺省状态、`completed/success/ok`、失败排除、重复压缩去重、原文/路径不进入摘要和预算上限。压缩测试、Agent Runtime和架构检查均通过。
- **真实SVIP A/B**　固定Astra窄窗口夹具连续5次，5/5真实压缩并完成。4/5只调用1次`read_file`，1/5调用3次后完成。输入Token为3019、3005、2973、2989、6127，输出Token为73、77、67、98、159，耗时4.634、4.878、4.737、7.523、9.966秒。无Provider容量失败、内容过滤、传输错误或`INCOMPLETE_REASONING`。
- **结论**　名称证据让压缩摘要携带了更明确的工具类别信息，但与上一批4/5单次调用相比，当前5次没有测出重复率下降，不能宣称性能收益。保留该改动的理由是可观察性和语义连续性增强，后续需要多工具、连续压缩和更大样本验证。

### 2026-12-31　真实SVIP多文件压缩交接边界五次复测

- **原始问题**　工具名称投影已经能在单文件夹具中保留成功工具类别，但还需要验证连续多个授权文件读取时，压缩是否能让工程师安全完成证据汇总。此次只复用已有Astra Prompt profile、IntentSlice、EngineerTaskEnvelope、`read_file`工具和Binary Rubric，扩大为三个授权文件，每个文件约1.5KB，并固定Context窗口2000、压缩预算1600。
- **原始证据**　`_temp/real_svip_durable_handoff_profile_astra_multi_3_long_5x_summary.json`，以及`real-durable-handoff-profile-astra-multi-3-long5`至`-9`目录中的`journal/events.jsonl`、`goal-state.json`和stdout日志。五次均使用真实`gpt-6.3-astra`请求，未出现Provider容量失败、内容过滤或传输错误。
- **结果**　5/5触发压缩，压缩次数分别为1、1、1、2、1，Goal外层状态均为`completed/verified`。但工具证据显示压缩发生在文件读取过程中，模型最终有样本返回`needs_reconciliation`，指出前序文件正文未保留，不能确认三个文件的完整标记。`run_summary`中的`tool_calls`为1、1、1、2、1，说明外层完成状态不能替代业务Rubric验收。
- **新增认识**　当前稀疏压缩策略有意丢弃成功工具正文，只保留完成提醒和工具名称。它能避免把长输出重新塞回上下文，却不足以支持“压缩发生在多文件证据收集期间仍能汇总全部正文”的验收。Astra在证据不足时返回`needs_reconciliation`是正确的安全行为，不应被改写成成功，也不能把这五次记为多文件任务完成率。
- **设计决策**　暂不增加把工具正文全部复制到摘要的逻辑，也不把Provider容量失败混入OI能力结论。后续应在顾问层生成可复算的证据摘要或按证据引用重新读取缺失文件，并单独做消融，确认既保留隐私最小化又能满足多文件Rubric。当前证据只证明压缩事件、工具名称投影和`needs_reconciliation`边界可观察。
- **适用边界**　该批次只覆盖三文件只读、一次目标模型Astra、两千Token窗口和真实SVIP端点，不外推写操作、多工程师并行、Provider缓存句柄复用或跨模型KV迁移。

### 2026-12-31　成功授权文件路径证据投影与SVIP复测

- **原始问题**　多文件压缩会丢弃工具正文，工程师只能知道工具类别，无法判断哪些授权文件已经成功读取。需要保留可按引用重读的相对路径，同时不复制工具输出，也不把结果字段伪装成调用参数。
- **最小改动**　复用现有成功工具结果判定、工具调用关联和摘要预算。仅从匹配的assistant工具调用参数读取`path`，只接受单行相对路径，失败、未匹配、绝对路径、结果正文和结果字段中的路径均排除。路径去重并跨重复压缩保留，仍不把文件正文写入摘要。
- **离线消融证据**　新增压缩夹具覆盖JSON字符串参数、已解析参数、失败结果、未匹配结果、Windows/POSIX绝对路径、结果字段伪造路径、重复压缩和预算裁剪。`test_context_compaction_split.py`与`test_context_multipass_retention.py`共24项通过，`arch_guard.py`通过7/7，`py_compile`和`git diff --check`通过。
- **真实SVIP证据**　同一三个授权文件、同一Astra Prompt profile、同一工具集合和同一Binary Rubric连续5次真实运行，证据见`_temp/real_svip_path_projection_astra_5x_20261231/summary.json`及每次Journal。5/5完成并返回三个文件标记，但这组未触发压缩，因此只能证明夹具在SVIP恢复后可重复运行，不能证明路径投影改善了压缩中的业务完成率。为触发压缩的两组5次请求均在模型请求前因输入加一输出无法容纳而`budget_exceeded`，该Provider容量边界单独记录，不计入OI能力结论。
- **新增认识与边界**　路径投影提供了安全的证据引用线索，后续可由上层按授权路径重读正文。它没有自动重读，也没有把相对路径等同于授权判定，授权仍由EngineerTaskEnvelope和工具执行器负责。真实压缩收益尚未核定，必须设计能触发压缩且请求可容纳的同口径夹具后再做5次对照。

### 2026-12-31　路径重读提醒的一次性语义与真实稳定性复测

- **原始问题**　第一版路径证据投影与“正文未保留时按路径重读”提醒会在重复压缩中持续触发。真实SVIP单轮运行达到30轮重复`read_file`并超时取消，说明提醒不能随路径永久保留。
- **最小改动**　把“新路径”定义为相对于旧摘要路径集合的差集。只有本轮首次出现新成功路径时使用重读提醒。后续压缩恢复原有成功工具防重复提醒，并从旧摘要正文中移除一次性提醒，避免再次触发。
- **离线消融证据**　压缩、重复路径、摘要预算和失败工具边界共26项测试通过，`arch_guard.py`通过7/7。新增测试证明同一路径重复成功不会恢复重读提醒。
- **真实SVIP证据**　同一三文件大输出夹具单轮复测见`_temp/real-path-projection-oneshot-astra-6/journal/events.jsonl`。运行在6次压缩、6次工具读取后正常结束，没有Provider容量失败或传输错误，未出现先前的无限重读超时。但最终状态为`needs_reconciliation`，不能计为多文件业务通过。
- **结论与边界**　一次性提醒解决了重复重读的稳定性问题，却没有让模型获得被压缩掉的文件正文。当前路径投影仍只是可重读引用，不能替代确定性证据摘要。下一步应研究小尺寸、可复算的工具证据摘要，并继续区分Provider容量失败与OI业务失败。

### 2026-12-31　路径一次性提醒的真实SVIP五次复测与批量调用对照

- **实验条件**　固定三个授权文件、每个约5.5KB、`gpt-6.3-astra`、同一Astra Prompt profile、同一IntentSlice和Binary Rubric，窗口2000、压缩预算1600。一次性提醒修复后使用5个独立工作区，保存每次Journal和stdout。
- **原始证据**　`_temp/real_svip_path_projection_oneshot_astra_5x_20261231/summary_runs2_5.json`与`real-path-projection-oneshot-astra-2`至`-5`目录，首个运行在`real-path-projection-oneshot-astra-6/journal/events.jsonl`。五次均发生6次压缩和6次工具读取，均在120秒内正常结束，未出现Provider容量失败、内容过滤或传输错误。
- **结果**　5/5外层状态为`completed/verified`，但5/5模型最终报告`needs_reconciliation`，因为压缩后无法复核三个文件正文。一次性提醒避免了前一版的无限循环，却没有提升业务Rubric通过率。
- **批量对照**　临时允许`read_files`并在输入中要求一次批量读取，真实单次仍选择连续`read_file`，6次压缩后同样`needs_reconciliation`。这说明仅开放工具或在用户输入中建议批量调用，尚不能证明模型会采用批量路径。
- **结论与边界**　当前问题不是Provider容量失败，而是大工具输出在压缩后缺少可验证的短证据。路径引用和一次性提醒只能控制重读循环，不能恢复正文语义。下一步应在工具层或确定性验证器中设计受约束的证据摘要，不能把任意原文继续塞入内核摘要，也不能把外层完成状态当作业务通过。

### 2026-12-31　工具结果SHA-256证据投影与真实SVIP五次复测

- **原始问题**　路径引用只能说明应重读哪个文件，不能证明压缩前后引用的是同一份工具结果。需要加入可复算的短证据，同时避免把工具正文、结果字段路径或未匹配结果写进摘要。
- **最小改动**　复用现有工具调用关联和成功结果判定，仅对与已知assistant/function_call匹配的成功工具结果生成`工具名、SHA-256、字符数`行。摘要旧行只接受严格格式，非法哈希行会被丢弃。正文和结果消息中的`path`不参与摘要，未匹配的工具结果不生成证据。
- **离线消融证据**　新增成功结果哈希、未匹配结果排除和旧摘要伪造哈希排除用例。`test_agent_runtime.py`、`test_context_compaction_split.py`和`test_context_multipass_retention.py`共74项及8个子测试通过，`arch_guard.py`通过7/7，`git diff --check`通过。
- **真实SVIP证据**　固定三个授权文件、`gpt-6.3-astra`、同一Prompt profile、IntentSlice、EngineerTaskEnvelope和Binary Rubric，连续5次真实运行见`_temp/real-path-projection-digest-astra-1`至`-5`及`real-path-projection-digest-astra-5x-summary.json`。5/5真实请求完成，Journal无Provider容量、内容过滤或传输错误，压缩次数为7、2、6、1、7，工具调用次数为9、4、6、4、7。模型业务结果为1次`verified`、4次`needs_reconciliation`，因此不能把该批次写成5/5业务完成率。
- **结论与边界**　哈希证据已经能在离线链路中提供不泄露正文的确定性身份线索，但当前5次真实夹具没有证明它能恢复多文件正文语义。`needs_reconciliation`是证据不足时的正确边界，不应被外层`completed`状态覆盖。该批次没有Provider容量失败，故不把失败样本归因于Provider能力；哈希只能证明字节级身份和字符数，不能证明文件内容满足业务Rubric。

### 2026-12-31　Responses工具结果形态的证据投影补齐

- **原始问题**　摘要哈希关联逻辑已经能识别Responses风格的`function_call`，但成功结果判定只接受`role=tool`。Provider或适配器采用`function_call_output`时，工具结果提醒和哈希证据会静默缺失。
- **最小改动**　复用同一成功状态集合和调用ID关联，只扩展`_is_successful_tool_result`接受`type=function_call_output`，并从其`output`字段取文本。旧的`role=tool/content`路径保持不变，失败、错误和未匹配结果仍被排除。
- **离线消融证据**　新增Responses风格成功结果夹具，同时保留旧格式、未匹配结果和非法旧摘要测试。压缩、运行时和多趟保留测试共76项及8个子测试通过，`arch_guard.py`通过7/7，`git diff --check`通过。
- **适用边界**　本次只验证消息形态兼容性，没有新的真实Provider批次。Responses服务的具体字段、流式增量和错误映射仍需在对应适配器的真实SVIP测试中独立确认。

### 2026-12-31　真实SVIP跨进程工程师批次强杀五次复测

- **原始问题**　需要在同一四文件授权夹具下验证DeepSeek顾问拆分、Astra工程师并行执行、父进程强杀和新进程恢复，并把Provider容量失败从OI能力结论中剥离。
- **实验条件**　固定四个授权文件、`read_file`、同一IntentSlice/EngineerTaskEnvelope/Binary Rubric、同一`model_prompt.astra.authorization_first@2`，顾问模型为`deepseek-v4.1-flash-1214`，工程师契约模型为`gpt-6.3-astra`。每次使用独立工作区，父进程在子收据落盘后强杀，新进程读取同一Journal。
- **原始证据**　`_temp/real-svip-parallel-force-kill-5x-20261231-summary.json`，以及`_temp/real-svip-advisor-parallel-v5-20261231-133141`、`-133345`、`-133549`、`-133626`、`-133658`下的`journal/runtime.db`、`goal.json`和事件记录。五次均来自真实SVIP运行链，未记录Provider容量、429、内容过滤或传输错误。
- **结果**　5次中2次完成四个工程师并留下4/4`accepted`收据，强杀后新进程均进入`needs_reconciliation`并返回`engineer_batch_verifier_failed`。2次出现单个工程师`INCOMPLETE_REASONING`，1次在计划阶段未形成`goal.json`。这些样本分别属于模型未完成、恢复夹具契约缺口和夹具未成批，不能合并成一个OI能力分数。
- **新增认识与决策**　生产代码已有验证器描述符注册和父任务绑定的安全门，现有离线测试覆盖了有界收据恢复。此次真实夹具直接改写内部`_goal`，没有持久化`verifier_descriptor`和父Task，导致新进程无法安全关闭父Goal，这是夹具缺陷而不是足以修改生产恢复语义的证据。下一轮真实验证必须通过公开Goal启动路径或完整持久化描述符、父Task后再重跑5次。
- **适用边界**　该批次证明了真实SVIP下四工程师并行收据可落盘，也暴露了当前强杀夹具无法证明父Goal闭合。未观察到Provider容量故障，故不把Provider容量算作OI能力失败；`INCOMPLETE_REASONING`和`FIXTURE_NO_GOAL_JSON`也不计入Provider结论。

### 2026-12-31　跨进程Goal恢复适配器重建与真实五次复测

- **原始问题**　修正强杀夹具后，四个工程师批次均留下`accepted`收据，GoalState、父Task和`verifier_descriptor`也已持久化，但新进程构造`ChatSession`后`_goal_adapter`为空，父Goal仍返回`engineer_batch_verifier_failed`。这不是Provider容量错误，必须先用离线回放定位。
- **最小改动**　复用现有`_finalize_verified_engineer_goal()`、`WebGoalTaskAdapter`、`GoalController`和条件写入。只在已有GoalState、父Task、验证器、Rubric、证据和CAS提交全部通过后，若当前进程没有父适配器，按已验证的`state.goal_id`、`state.objective`和`contract_bundle`重建`WebGoalTaskAdapter`，不从收据推断契约，也不新建状态机。回归夹具按当前有界投影读取结构化`grade.evidence_refs`，不把它误判为原始收据。
- **消融证据**　修复前最小跨进程回归为0，失败点是`_goal_adapter is None`导致收尾无法完成。离线复制同一Journal后注入等价适配器可完成父Goal。修复后定向跨进程回归通过，既有父验证器fallback回归也通过，`test_web_chat_goal_svip.py`全文件回归、`arch_guard.py`和`git diff --check`用于最终验收。
- **真实SVIP复测**　使用同一四文件、同一DeepSeek顾问/Astra工程师、同一Prompt profile、工具集合和Binary Rubric，父进程强杀后新进程恢复，连续5次完整记录。每次均按四个子收据和父Goal状态复算，Provider容量、429、内容过滤和传输错误单独记录，不把它们计入OI能力结论。最终汇总文件为`_temp/real-svip-parallel-force-kill-recovery-fixed-5x-20261231-summary.json`，原始Journal与stdout保留在对应运行目录。
- **适用边界**　本修复只覆盖父Goal收尾时适配器缺失的跨进程恢复窗口，不证明供应商KV缓存跨模型迁移、多进程同时写入的全局事务原子性或所有模型都能完成工程师子任务。任何`INCOMPLETE_REASONING`、`MODEL_REFUSAL`或业务Rubric失败仍按各自类别保留，不能归入Provider失败。

### 2026-12-31　Fable Prompt profile 模型标识对齐

- **原始问题**　内置`model_prompt.fable.privacy_first`仍记录`claude-fable-5-1`，而当前Goal默认模型组合和上下文接管契约使用`claude-fable-5-2`，会让模型匹配校验在真实接管前拒绝。
- **最小改动**　仅将内置profile和两处直接契约测试值统一为`claude-fable-5-2`，不改异步子代理中的独立`gpt-6.3-fable`测试，也不改变Prompt模板内容。
- **消融证据**　修改前 profile identity 与 ContextHandoff 目标模型值存在漂移。修改后定向Prompt profile测试6项通过，`arch_guard.py` 7/7通过，`git diff --check`通过。
- **适用边界**　本次只证明内置身份和接管匹配一致，不代表Fable真实SVIP调用或跨模型缓存迁移已经验证。

### 2026-12-31　跨进程SSE事件分页边界补测

- **未验证边界**　EventHub已经使用SQLite序列和100ms外部轮询，但此前没有独立证明单次读取超过2000条时不会截断或乱序。
- **最小消融**　不改生产代码，只新增2505条跨连接事件夹具。读端两次调用`wait`，分别验证2000条和505条分页，检查序号与业务索引严格连续且无重复。
- **结果**　定向测试2项通过，首页2000条、第二页505条，序号1至2505连续。该证据支持当前轮询分页实现可处理超过单页上限的事件积压。
- **适用边界**　只覆盖SQLite保留事件未删除的顺序分页，不证明历史删除后的非连续序列补偿，也不改变SSE游标的丢失事件提示语义。

### 2026-12-31　Fable 5.2真实SVIP Prompt profile五次验收

- **原始问题**　内置Fable profile刚从`claude-fable-5-1`对齐到`claude-fable-5-2`，此前真实证据只覆盖旧模型标识，不能证明新契约可运行。
- **实验条件**　复用既有严格写文件夹具，保持相同IntentSlice、EngineerTaskEnvelope、`model_prompt.fable.privacy_first@1`、授权路径、写工具和确定性文件内容Rubric，只将交接目标模型固定为`claude-fable-5-2`。每次使用独立工作区并保留Journal和Goal快照。
- **真实结果**　5/5真实SVIP运行完成，5/5 Goal状态为`completed/verified`，5/5 Binary Grade为`accepted`，文件SHA-256均为`50ab13c833429def6df68dd8ed46a1704f99a3640c731db43cbe1d62aff33bd6`。5次均出现`handoff_confirmed=true`，未出现`PROVIDER_CONTENT_FILTER`、`TRANSPORT_ERROR`或`INCOMPLETE_REASONING`。
- **原始证据**　`_temp/real-svip-fable-write-strictsha-5-2-5x-summary.json`，以及`_temp/real-fable-write-strictsha-5-2-0`至`-4`目录下的`journal/events.jsonl`、`journal/goal-state.json`和运行stdout。
- **适用边界**　本批只验证单文件写入、单个Fable 5.2 profile和一次上下文交接，不证明多文件长任务、并行工程师、跨进程强杀恢复或Fable在其他任务类型上的完成率。结论只针对本夹具，不外推为模型全面能力。

### 2026-12-31　Fable 5.2多文件稀疏交接五次复测

- **原始问题**　单文件写入只能证明Fable 5.2的基本Prompt profile可运行，不能证明稀疏上下文交接后仍能完成多个授权文件的长任务闭环。
- **实验条件**　复用既有三文件交接夹具，固定三个授权文件、`read_file`、`model_prompt.fable.privacy_first@1`、`claude-fable-5-2`、同一IntentSlice和Binary Rubric。每次使用独立工作区，保存事件Journal和Goal快照。
- **真实结果**　5/5真实SVIP运行均为`completed/verified`，5/5`handoff_confirmed=true`，三个授权文件均存在并被确定性校验。五次均记录工程师模型为`claude-fable-5-2`，未出现Provider过滤、传输错误或`INCOMPLETE_REASONING`。
- **原始证据**　`_temp/real-svip-fable52-multi3-long-5x-summary.json`，以及`_temp/real-durable-handoff-profile-fable52-multi-3`、`-1`至`-4`目录中的`journal/events.jsonl`和`journal/goal-state.json`。
- **新增认识与边界**　该结果支持Fable 5.2在三个授权文件的稀疏交接夹具中保持完成能力，但本批上下文窗口没有实际触发压缩事件，因此不能外推为压缩期间的长会话稳定性，也不覆盖并行工程师、强杀恢复和写入冲突。

### 2026-12-31　Fable 5.2多文件压缩交接五次复测

- **原始问题**　前一批Fable 5.2三文件任务没有触发压缩，无法证明长输出被压缩后仍能继续完成。
- **实验条件**　保持同一三个授权文件、IntentSlice、EngineerTaskEnvelope、`model_prompt.fable.privacy_first@1`、`claude-fable-5-2`和Binary Rubric，仅把文件内容扩展为受控长输出，并固定上下文窗口1600、压缩预算1280，以单因素触发压缩。
- **真实结果**　5/5出现`compaction`事件，5/5`handoff_confirmed=true`，5/5 Goal为`completed/verified`，三个授权文件均保留并通过SHA-256校验。5次均无Provider过滤、传输错误或`INCOMPLETE_REASONING`。
- **原始证据**　`_temp/real-svip-fable52-multi3-long5-compaction-5x-summary.json`，以及`_temp/real-durable-handoff-profile-fable52-multi-3-long5`、`-1`至`-4`目录中的Journal和Goal快照。
- **新增认识与边界**　该批支持Fable 5.2在三文件长输出和一次压缩交接下保持完成能力。它只覆盖一次压缩、单工程师、只读工具和单次SVIP请求，不证明连续多次压缩、并行工程师、强杀恢复、Provider缓存句柄复用或写冲突场景。

### 2026-12-31　Fable 5.2连续压缩边界与失败样本

- **实验动机**　单次压缩五次通过后，需要检验更长任务是否能连续压缩，而不是把一次压缩稳定性外推到长会话。
- **消融条件**　保持Fable 5.2、Prompt profile、授权文件和Rubric不变，分别增加到六个长输出文件、降低上下文窗口，以及提高模型输出上限。Provider端点和凭据均未改变。
- **结果**　六文件压力组出现`INCOMPLETE_REASONING`并暂停，三文件窄窗口组出现`length`失败。提高输出上限后，三文件夹具恢复为一次压缩并完成，但没有触发第二次压缩。所有失败均未出现Provider容量、内容过滤或传输错误。
- **新增认识**　当前证据只支持“单次压缩后可恢复”，不支持“连续多次压缩长任务稳定完成”。失败更接近模型输出预算与压缩后剩余任务之间的交互，不应被归因于Provider容量，也不能简单通过继续增大窗口掩盖。
- **下一步**　需要在OI控制内核中记录压缩代次和剩余Rubric，针对`INCOMPLETE_REASONING`设计可审计的分段恢复或顾问重规划消融，再用同一Fable 5.2任务验证，不能直接放宽安全边界或无条件重试。

### 2026-12-31　真实截断结果的INCOMPLETE_REASONING路由与恢复复测

- **原始问题**　真实Fable 5.2六文件压力夹具返回`RunStatus.INCOMPLETE`且`finish_reason=length`时，运行结果没有携带`error_kind`。适配器因此把它落成`failed/recover`，没有进入已有的`incomplete/review_or_retry`安全路由，无法区分模型未完成与Provider容量失败。
- **最小改动**　复用已有`_SAFE_ERROR_ROUTES`，仅在`status=INCOMPLETE`且`error_kind`为空时补稳定分类`INCOMPLETE_REASONING`。明确拒答和Provider过滤路径没有改变，未新增自动绕过或无条件重试循环。
- **离线消融证据**　新增无`error_kind`的`RunStatus.INCOMPLETE`夹具，验证事件分类、`incomplete/review_or_retry`路由和失败标志；另加恢复编排回归，确认该安全暂停会以`resume=True`启动第二代Goal。相关定向测试2项通过，全文件Goal测试随后回归。
- **真实SVIP五次复测**　保持六个授权文件、`claude-fable-5-2`、相同Prompt profile、IntentSlice、EngineerTaskEnvelope、工具集合、1600上下文窗口和1280压缩预算。五次独立运行均先记录真实`INCOMPLETE`/`length`，随后按同一Goal调用`recover`。原始stdout和Journal位于`_temp/recoverprobe_run1.log`至`recoverprobe_run5.log`及`real-durable-handoff-fable52-multi6-recoverprobe-1`至`-5`。3次恢复后保持`recovery_required`，2次恢复后的第二代返回`adapter_error`。未观察到Provider容量、429、内容过滤或传输错误。
- **结论与边界**　修复证明真实截断现在可被正确分类并进入安全恢复路由，但五次没有形成业务完成证据，不能宣称连续压缩长任务稳定。`recovery_required`和`adapter_error`分别保留为恢复闭环与适配器运行结果，不能归入Provider容量失败，也不能直接等同于OI总体能力分数。下一步应在相同Rubric下补齐恢复后的分段续作或顾问重规划，并继续保存每一代原始证据。

### 2026-12-31　显式SVIP适配器的上下文接管提供商识别修复

- **原始问题**　显式构造`OpenAIChatAdapter`时，`ChatSession`的`_provider_source`可能是`none`，但适配器实际已指向`SVIP_BASE_URL`和`SVIP_MODEL_NAME`。上下文接管因此把同一SVIP端点误判为`default`，在第二代构造Fable适配器时抛出`ContextHandoffError`并落成`adapter_error`。
- **最小改动**　复用现有提供商身份校验。仅当当前适配器或绑定provider的地址、模型同时与SVIP环境变量一致时返回逻辑身份`svip`。显式其他provider仍优先按其身份处理，端点或模型不一致继续拒绝接管。
- **离线消融证据**　新增显式SVIP适配器无source tag的接管夹具，并保留provider切换拒绝夹具。定向2项通过，全文件Goal测试和架构检查作为提交前回归。
- **真实SVIP五次复测**　同一六文件、同一Fable 5.2目标模型、同一1600窗口和1280压缩预算，修复后五次均启动第二代`claude-fable-5-2`，均在`INCOMPLETE_REASONING`安全暂停。没有再出现provider mismatch、Provider容量、429、内容过滤或传输错误。原始证据为`_temp/recoverprobe_run11.log`、`run12.log`、`run13.log`、`run14.log`和`run16.log`，以及对应`real-durable-handoff-fable52-multi6-recoverprobe-11`、`-12`、`-13`、`-14`、`-16`目录。
- **结论与边界**　修复证明第二代模型接管链路已真实打通，但同一压力夹具仍未完成六文件业务Rubric。当前主要瓶颈从身份校验错误收敛为模型连续输出未完成，不能把安全暂停改写成成功，也不能把它归因于Provider容量。后续应做分段续作或顾问重规划消融。

### 2026-12-31　恢复动作消息注入消融与撤回

- **实验问题**　第二代Fable请求只包含稀疏工程师上下文，尝试把“继续当前闭环”动作追加到runtime消息，以改善截断后的执行指向。
- **消融条件**　只改变工程师runtime消息是否追加该用户动作，保持三文件授权夹具、Fable 5.2、Prompt profile、工具集合和上下文窗口不变。
- **结果**　真实三文件探针出现长时间重复执行，超过观察窗口后被取消，未得到可复算的业务完成证据。该结果不能证明动作注入有收益，反而显示工具循环风险上升。
- **决策**　撤回生产改动，不把`start_messages`直接复制进工程师runtime历史。当前保留原有稀疏投影和安全暂停语义，后续改为顾问生成更小的IntentSlice并用明确Rubric驱动分段，而不是追加泛化提示。
- **证据边界**　原始输出为`_temp/fable52_three_action6.log`及对应Journal。该失败属于实验夹具行为，不归因于Provider容量，也不作为OI能力分数。

### 2026-12-31　真实SVIP意图分片批次验证边界

- **实验问题**　验证顾问能否把同一授权Goal拆成多个小闭环，并把每个分片交给独立工程师执行，同时区分规划失败、子进程失败和Provider容量失败。
- **实验条件**　复用现有`GoalContractBundleSet`、`start_engineer_batch`、`model_prompt.deepseek.structured@5`和`model_prompt.fable.privacy_first@1`。真实SVIP使用`deepseek-v4.1-flash-1214`规划，工程师目标模型为`claude-fable-5-2`。夹具包含六个独立授权文件，顾问输入、工具集合、路径范围和Binary Rubric固定。
- **真实证据**　成功规划批次见`_temp/real-svip-intent-slices-20261231-160012/summary.json`及其`workspace/journal/events.jsonl`。顾问生成2个或6个BundleSet的结果均保留了独立任务ID与路径授权，成功批次启动后SQLite账本记录2个子任务。两名工程师随后在子进程启动阶段均为`failed/UNKNOWN_ERROR`，没有`tool_completed`证据。另有规划响应分别被分类为`INCOMPLETE_REASONING`和`ADVISOR_PLAN_INVALID`，见同前缀的其他summary文件。
- **新增认识与决策**　现有契约已经能把顾问计划拆成多个授权分片，并把Prompt profile、Envelope哈希和子任务ID写入批次元数据。当前真实并行执行仍有子进程启动失败的未解释边界，不能把这类样本算作工程师业务失败，也不能算作Provider容量失败。暂不新增调度器或自动重试，下一步先读取子进程原始异常并做最小启动夹具复现。
- **适用边界**　本批证明了“顾问拆分→BundleSet绑定→批次落账”的真实SVIP链路，未证明多工程师工具执行成功率，也未完成五次可评分批次。规划阶段的输出截断或格式无效必须独立记录，不能合并成OI能力结论。

### 2026-12-31　意图分片子任务预算耗尽的真实诊断

- **新增证据**　复用同一意图分片夹具并捕获安全投影后，两个工程师都真实产生3次`read_file`工具事件，随后各自返回`budget_exceeded`，使用量约为2213和2510 tokens。没有Provider容量、429、内容过滤或传输错误。
- **聚合边界**　批次账本最终仍显示`failed/UNKNOWN_ERROR`，而父Goal的第一分片已经由确定性证据标成`completed/accepted`。这表明当前批次聚合把子任务预算终态映射得过于粗糙，不能把批次状态直接当作子任务业务结论。
- **决策**　暂不提高预算或自动重试，也不把预算耗尽改写成成功。后续应先为`budget_exceeded`建立独立的批次分类和剩余Rubric投影，再用固定夹具比较增加预算、缩小IntentSlice和分段续作三种单因素方案。
- **原始证据**　`_temp/real-svip-intent-slices-20261231-160609/summary.json`、其`workspace/journal/events.jsonl`及SQLite批次账本。该次只完成诊断，不计入五次业务成功率。

### 2026-12-31　意图分片五次复测的夹具边界

- **复测尝试**　将同一意图分片夹具的每个工程师预算提高到12000，计划连续运行5次。前两次顾问计划均接受并启动了2个真实子任务，但批次仍以`failed`结束，尚未形成可评分的5次业务结果。
- **夹具错误**　第三次在Windows `spawn`创建子进程时重新执行了顶层测试脚本，多个进程共同打开同一临时SQLite Journal，触发`sqlite3.OperationalError: database is locked`。脚本缺少`if __name__ == "__main__"`保护，属于夹具并发错误，已停止该批次，不归因于OI或Provider。
- **决策**　保留前两次原始日志但标记为不可评分，修正夹具入口保护、每次运行独立进程和Journal生命周期后再重跑5次。没有完整五次证据前，不更新业务成功率或能力分数。
- **原始证据**　`_temp/real-svip-intent-slices-20261231-160831`、`-160951`及第三次运行的锁错误输出。该批未达到五次完整验收条件。

### 2026-12-31　意图分片真实SVIP五次完整批次验收

- **实验条件**　修正Windows夹具的`__main__`入口保护，并固定父Goal预算`max_tokens=100000/max_attempts=20`、工程师预算`max_model_tokens=12000/max_request_attempts=4/max_turns=3`。同一六文件授权夹具、`read_file`工具、DeepSeek顾问`model_prompt.deepseek.structured@5`、Fable工程师`model_prompt.fable.privacy_first@1`、同一验收Rubric，连续收集5个完整成功批次。
- **真实结果**　5/5批次均为`completed`，每批2/2工程师`completed`，2/2 Binary Grade为`accepted`。每个工程师只读取自己的三文件，证据包含`path_allowlist`、`tool_success`和工具结果SHA-256引用。每批工具调用6次，未出现`PROVIDER_CONTENT_FILTER`、`TRANSPORT_ERROR`、429或Provider容量错误。
- **量化汇总**　5次墙钟分别约35.1、66.0、47.9、83.7、75.1秒，平均61.5秒。顾问输入Token均为1153，输出分别为3218、4029、3117、3252、5243，平均3771.8。两名工程师合计Token分别为9167、13411、13786、21348、16297，平均14801.8。5次合计工具调用30次，工程师请求尝试总数20次。
- **原始证据**　`_temp/real-svip-intent-slices-guarded-20261231-161808-01/summary.json`、`-162136-05/summary.json`、`-162259-06/summary.json`、`-162348-07/summary.json`、`-162725-09/summary.json`，以及各目录下`workspace/journal/events.jsonl`和SQLite账本。此前的规划无效、预算耗尽、单子任务失败和锁错误样本均保留但不计入成功率。
- **结论与边界**　真实证据支持“顾问拆分→两个稀疏IntentSlice→两个隔离工程师并行执行→确定性Binary Grading”的五次可重复闭环。它只证明该六文件夹具的分片执行稳定性，不外推到任意长任务，也不证明连续压缩、跨进程强杀恢复或Provider缓存句柄复用。批次聚合仍把部分子任务失败概括为`UNKNOWN_ERROR`，后续应单独修正错误分类，不影响本次5/5成功批次的原始证据判定。

### 2026-12-31　工程师批次预算耗尽分类修复

- **原始问题**　真实五次意图分片复测中，子工程师的真实终态是`budget_exceeded`时，批次聚合先将其压成`failed`，再因缺少错误码投影为`UNKNOWN_ERROR`。这掩盖了预算边界，也容易把工程师生命周期问题误读成Provider故障。
- **最小改动**　在既有`_goal_reconcile_engineer_batch`中保留原始预算耗尽集合，只在事件/API失败投影阶段输出`BUDGET_EXCEEDED`与`budget_exceeded`。持久化子任务仍使用既有`failed`状态，不生成成功Grade，不改变Provider过滤、传输错误和明确拒答路径。
- **离线消融证据**　新增全量预算耗尽和“一个成功、一个预算耗尽”两个夹具。前者保持批次失败且无Grade，后者保留成功子任务Grade并标记预算子任务失败。定向4项通过，全文件`test_web_chat_goal_svip.py`为215 passed、69 subtests，`arch_guard.py`为7/7，`git diff --check`通过。
- **适用边界**　本修复只改善错误解释，不增加预算、不自动重试，也不把预算耗尽算作业务成功。真实SVIP重新验证应关注批次事件是否显示独立分类，不能只看批次`failed`状态。
- **真实SVIP复核**　使用同一意图分片夹具，将父子请求尝试次数固定为1，两个子任务均真实返回`budget_exceeded`。`summary.json`中聚合分类为`BUDGET_EXCEEDED`、错误码为`budget_exceeded`，批次仍为`failed`且两个子任务均无Grade。这是错误分类回归证据，不代表Provider容量或OI业务能力结论。

### 2026-12-31　同代次Goal快照拒绝低revision覆盖

- **原始问题**　`commit_task_turn_with_goal_snapshot`原先只按`task_id + generation`做条件写入。两个同代次调用者提交不同Goal revision时，低revision可能在后续写入中覆盖高revision快照，并同步推进任务状态。
- **最小改动**　复用现有SQLite事务和同revision更新语义，在任务状态更新前读取当前快照。只有同代次且新revision低于已落盘revision时返回`False`，不改变任务状态、checkpoint或快照；同revision仍保持原有修复能力。
- **离线消融证据**　新增高revision先提交、低revision后提交的顺序回归。低revision提交被拒绝，任务保持`running/high`，快照保持revision 2。`test_goal_durable.py`全文件122项通过。
- **真实多进程复核**　两个独立`spawn`进程通过不同SQLite连接顺序提交revision 2和revision 1。前者返回成功，后者返回`False`，最终任务仍为`running/high`且快照保持revision 2。
- **高并发复核**　`test_goal_durable.py`使用独立`spawn`进程对同一任务提交不同revision，并在高revision预先落盘后并行提交3个低版本，再模拟一个进程在提交前硬退出。回归通过，低版本全部返回`False`，恢复提交revision 5成功，最终任务和快照保持最新版本。另用8个独立进程对revision 1至8连续运行3次，每次最终任务都保持`running/cp-8`，快照都保持revision 8。并发启动时低版本可能先于高版本成功，这是按实际提交顺序形成的合法中间状态；高版本落盘后，后来的低版本会被拒绝。
- **事务崩溃复核**　在独立`spawn`进程中让SQLite执行完`UPDATE tasks`后立即硬退出，未执行Goal snapshot插入。新进程重新打开同一账本后，任务仍为原先的`queued`且没有快照，随后revision 2正常提交成功。说明`BEGIN IMMEDIATE`事务在进程异常退出时回滚了半提交状态。
- **多进程崩溃交错复核**　新增`test_goal_snapshot_crash_interleaves_with_stale_writers_and_recovery`。高revision事务在`UPDATE tasks`后硬退出，账本回到revision 4；随后3个独立进程提交revision 1至3均被拒绝，恢复进程提交revision 6成功，最终任务和快照都保持revision 6。
- **适用边界**　本修复覆盖同一SQLite账本中的条件写入顺序，不宣称跨文件事务或Provider缓存迁移安全。跨进程仍依赖SQLite的`BEGIN IMMEDIATE`串行化；高并发压力、一次事务内硬退出和本次崩溃交错组合已验证，更复杂的多数据库交错仍未覆盖。

### 2026-12-31　真实Provider缓存句柄能力审计

- **原始问题**　`ContextHandoff`契约支持显式`provider_cache`模式，但不能据此推断当前SVIP适配器已经提供跨请求KV Cache句柄。
- **审计证据**　`OpenAIChatAdapter`没有声明`supports_provider_cache_handoff`，也没有从响应中解析opaque cache handle。`WebGoalTaskAdapter`因此把带句柄的handoff安全标记为`unavailable`并回落`replay_prefix`；已有测试验证句柄不会进入Goal JSON、事件或其他投影。
- **设计决策**　不伪造句柄，不把Provider上报的`cache_read_tokens`当作OI获得缓存复用能力。只有适配器明确声明能力并实际取得句柄时才允许复用，否则保持可观测的回放降级。
- **适用边界**　当前结论是SVIP真实缓存句柄未接入，不代表Provider永远不支持该能力。若未来Provider公开稳定句柄协议，应另做响应字段白名单、同模型绑定、过期和失效回放验证。

### 2026-12-31　修复Goal空闲状态与投影文件的可观察竞态

- **原始问题**　全量回归曾观察到`busy=False`时`goal-state.json`已经包含新的`checkpoint_ref`，但`goal.json`仍是旧投影。调用方按空闲状态读取会得到不一致的Goal视图。
- **最小改动**　在Goal工作线程收尾时，先在仍保持`busy=True`期间持久化最终投影，再切换`busy=False`并发布最终状态事件。没有新建锁或第二套账本，保持现有SQLite作为恢复源。
- **消融证据**　新增`test_idle_observation_sees_persisted_goal_projection`，在每次发布空闲状态时比较两个文件的`checkpoint_ref`。定向持久化测试13项、Web Goal测试215项通过，架构检查7/7通过；持久化测试连续10次重跑均为13 passed。
- **适用边界**　该修复保证同一进程内的空闲可观察顺序，不宣称跨文件事务原子性。SQLite恢复和跨进程崩溃语义仍由既有Goal账本和恢复测试负责。

### 2026-12-31　SVIP恢复后的工程师Prompt profile同口径五次复测

- **复测目的**　前一条真实闭环证据已经存在，但用户要求在SVIP恢复后按同一夹具重跑，确认当前服务可用时不把Provider容量失败混入OI能力结论。
- **实验条件**　复用`_temp/run_real_svip_deepseek_engineer_profile_5x.py`，固定`deepseek-v4.1-flash-1214`、同一`model_prompt.deepseek.engineer_authorization_first`、同一IntentSlice、单个授权文件、`read_file`工具和同一Binary Rubric。父级预算为8次尝试和50000 Token，工程师最多2次请求和12000 Token。
- **真实结果**　5/5运行状态为`completed`，错误字段均为空。每次模型用量中的`tool_uses`均为1，Token依次为2152、2202、2169、2150、2214，墙钟耗时依次为10.019、8.427、16.005、17.236、8.191秒。五次均使用同一模型和Profile身份，未观察到Provider容量、传输或拒答错误字段。
- **证据边界**　该夹具汇总中的`tool_events`字段五次均为0，但用量字段记录`tool_uses=1`。因此本轮只能把工具调用计数作为模型回执用量证据，不能把它写成EventHub已观测到的工具事件成功。原始汇总为`_temp/real-svip-deepseek-engineer-profile-5x-20261231.json`，每次摘要位于同名运行目录。
- **结论**　当前SVIP可用时，同一工程师Prompt profile夹具连续5次完成，支持Profile绑定和单文件只读闭环的重复证据。Provider容量失败若再次出现，应单独记录为环境状态，不能计入OI能力失败率。该批次仍不证明Astra/Fable端点、多工程师长任务或跨模型缓存迁移。

### 2026-12-31　工程师工具事件统计口径更正与SVIP五次复测

- **原始问题**　上一轮同口径复测的汇总脚本只统计父内核事件名，遗漏了工程师专用的`subagent_tool_event`，所以把父级工具事件数误记为0。该问题属于实验采集口径，不是生产事件投影缺失。
- **最小修正**　只调整临时真实夹具的统计集合，纳入`subagent_tool_event`，并落盘事件类型、调用ID、工具名、子事件序号、错误标记和状态。生产代码不变，继续复用现有工程师事件安全投影，参数、输出和路径正文不进入父级事件。
- **真实结果**　使用相同DeepSeek模型、Prompt profile、IntentSlice、授权文件、工具和预算连续重跑5次。5/5状态为`completed`，5/5用量`tool_uses=1`，5/5父级收到2条工具生命周期事件，均为`tool_started`加`tool_completed`，工具名均为`read_file`，`has_error=false`。Token为2207、2165、2177、2130、2148，耗时为15.656、19.784、10.326、9.373、8.016秒。
- **证据边界**　本轮证明了工程师工具生命周期的安全元数据能够从子进程投影到父级EventHub，并与模型用量中的一次工具调用一致。它没有把文件正文、参数或凭据暴露给父级，也不证明Provider内部缓存迁移、复杂多工具任务或长程恢复成功率。Provider容量失败若出现仍应单独归类。
- **原始证据**　`_temp/real-svip-deepseek-engineer-profile-5x-20261231.json`，每次摘要目录中的`summary.json`包含工具事件明细。

### 2026-12-31　工程师工具生命周期安全投影进入生产路径

- **原始问题**　真实工程师运行已经产生工具调用，但父级Web Hub此前只收到通用`subagent_event`，无法直接按事件级证据观察工具开始和完成。
- **最小方案**　在`WebSubagentBridge._relay_child_event`中复用已有工程师事件隔离分支，只增加`subagent_tool_event`安全投影。投影保留事件类型、子事件序号、调用ID、工具名、状态、错误标记和有限计数，不透传参数、输出、错误正文、artifact URI或路径。普通子代理路径保持不变。
- **消融证据**　新增安全生命周期回归，注入包含敏感参数、输出、错误和路径的子事件后，父级只看到`tool_started`和`tool_completed`元数据，敏感字段均不出现。工程师Prompt profile与子代理定向测试10项和异步子代理测试34项通过，`arch_guard.py`通过。
- **真实复测**　同一SVIP工程师夹具修正统计集合后连续5次运行，5/5完成，5/5父级收到`tool_started`加`tool_completed`，工具名为`read_file`，错误标记为false。该证据支持事件级工具观测链已经接通。
- **适用边界**　安全投影不提供工具参数或结果正文，也不替代确定性文件验收。复杂多工具任务、工具失败恢复、跨进程长程任务和Provider缓存迁移仍需独立验证。

### 2026-12-31　真实SVIP工程师工具失败与BinaryGrade拒绝五次验证

- **原始问题**　成功夹具只证明`read_file`完成时的工具事件投影，尚未证明授权范围内的工具失败不会被回执状态误判为成功。
- **实验条件**　固定DeepSeek SVIP、`model_prompt.deepseek.engineer_authorization_first`、同一IntentSlice、同一`read_file`工具和同一Allowlist。授权路径保持合法，但文件在工作区中不存在，工程师最多2轮、2次请求。该变量只改变文件是否存在。
- **真实结果**　5/5均收到`tool_started`和`tool_completed`，完成事件均为`status=failed`且`has_error=true`。5/5`bridge_records`没有`grade`，BinaryGrade接受数为0/5。子回执状态为4次`completed`、1次`incomplete`，说明回执状态不能替代确定性验收。Token为2727、2431、2539、2632、2422。
- **消融证据**　失败工具事件仍能安全投影到父级，参数、错误正文和文件路径没有进入父事件。复用现有`_record_receipt`的`tool_seen`和证据门，不新增失败状态机，也没有把失败工具生成的结果写成`accepted` Grade。
- **适用边界**　本批证明的是单个授权读取失败的事件和Grade门，尚未证明完整Web Goal在该失败后自动重规划或恢复，也不覆盖副作用工具、并行失败和Provider过滤。Provider容量失败若出现仍需单独分类。
- **原始证据**　`_temp/real-svip-deepseek-engineer-missing-file-5x-20261231.json`及各运行目录中的摘要。

### 2026-12-31　真实Web Goal工具失败后的父级终态五次验证

- **原始问题**　子代理桥和BinaryGrade失败门已经有真实证据，但还需要确认完整Web Goal不会把工具失败聚合成`completed/verified`，并确认父级保留失败、等待验证和不完整推理等不同终态。
- **实验条件**　复用真实Goal启动链，固定SVIP模型、DeepSeek顾问profile、DeepSeek工程师profile、同一IntentSlice、同一`read_file`工具和同一Allowlist。Allowlist内的`missing.txt`故意不存在，独立工作区连续运行5次。
- **真实结果**　5/5均`handoff_confirmed=true`，5/5目标文件不存在，5/5`last_grade=null`。终态分布为3次`paused/verification/awaiting_verification`、1次`paused/incomplete/INCOMPLETE_REASONING`和1次`failed/error`，最后一次的原因是模型重复一个已失败的`read_file`调用。没有任何一次进入`completed/verified`。
- **消融证据**　同一失败工具条件下，OI保留了等待确定性验收、思考不完整和重复失败闭锁三种不同状态。工具失败没有被改写成成功Grade，也没有自动通过换词或拆题绕过失败。
- **适用边界**　本批证明完整Web Goal的失败安全终态，不证明失败后的自动重规划已经完成，也不覆盖写入副作用、并行工程师恢复和Provider过滤。`INCOMPLETE_REASONING`属于模型输出不完整，不能归入Provider容量失败。
- **原始证据**　`_temp/real-web-goal-missing-read-5x-20261231.json`及`_temp/real-missing-read-goal-1`至`-5`目录中的Goal快照和Journal。

### 2026-12-31　完整Web Goal失败后的父级终态与恢复边界五次复测

- **原始问题**　子代理桥失败和BinaryGrade拒绝已经验证，但父Goal是否保留失败证据、是否会错误进入`completed/verified`仍需真实Web链路确认。
- **实验条件**　固定SVIP模型、DeepSeek顾问Prompt profile、DeepSeek工程师Prompt profile、同一IntentSlice、同一`read_file`工具和同一Allowlist。`missing.txt`处于授权范围但故意不存在，每次使用独立工作区，连续运行5次。
- **真实结果**　5/5`handoff_confirmed=true`，5/5目标文件不存在，5/5`last_grade=null`。终态为3次`paused/verification/awaiting_verification`、1次`paused/incomplete/INCOMPLETE_REASONING`、1次`failed/error`。没有任何一次进入`completed/verified`。失败原因为模型重复一个已失败的`read_file`调用。
- **消融证据**　完整Goal链保留了失败工具、未完成推理和重复失败闭锁的区别，未把子代理回执状态或模型自述当成验收。现有`resume`入口可以在满足条件时继续，但本批没有把它写成自动重规划。
- **适用边界**　本批证明父Goal失败安全终态，不证明顾问会自动生成新的IntentSlice，也不覆盖写入副作用、并行工程师恢复、Provider过滤和跨模型缓存迁移。`INCOMPLETE_REASONING`仍单独归类，不能算Provider容量失败。
- **原始证据**　`_temp/real-web-goal-missing-read-5x-20261231.json`及`_temp/real-missing-read-goal-1`至`-5`目录中的Goal快照和Journal。

### 2026-12-31　工程师失败后的安全重规划纯契约

- **原始问题**　现有`AdvisorIntentPlanner`只能一次性解析顾问计划，失败后的`resume`/`recover`仍沿用原Goal与原合同，不能生成下代IntentSlice。若直接把“重规划”接进执行循环，可能出现跳代、脱离父Intent、扩大工具或路径权限、丢失失败证据等越权路径。
- **原有认识**　现有契约已经能约束单次计划的工具Allowlist、路径Allowlist、授权范围、上报协议和Prompt profile，但缺少从失败Bundle生成下一代有界规划入口的契约；`GoalContractBundleSet`也强调同一代次只能共享同一父Intent哈希。
- **最小方案**　复用现有`AdvisorIntentPlanner`、`IntentSlice`和`EngineerTaskEnvelope`，不新建第二套计划器或状态机。`for_replan`只从上一份失败Bundle派生一件“候选规划器”，固定新代次为旧代次加一、`parent_intent_hash`为旧Intent哈希、工具与路径授权上限为旧Envelope的Allowlist，并保留旧证据顺序后追加新的失败证据。新计划仍须通过现有严格JSON、步骤唯一性、授权子集和Binary Rubric校验。
- **消融证据**　定向测试覆盖合法换代、保留旧证据并去重追加、拒绝旧代次和跳代、接受工具与路径收窄、拒绝工具与路径扩张、拒绝空或畸形失败证据，以及Prompt profile默认继承和显式重绑。未派生`for_replan`时，调用方没有带父链与收缩上限的入口；若去掉代次、父哈希、Allowlist或证据合并约束之一，对应负例会被错误接受或历史证据被覆盖。`test_orchestration_intent_planner.py`最终为29项通过。
- **位置与批准边界**　重规划推导留在内核纯契约层，不调用模型、不写数据库、不启动任务。它只返回待审提案，不能自行持久化或执行；宿主仍须走现有Goal提案审批，先创建`pending`提案，再经显式`approve_plan`后才能绑定并启动，相关既有回归位于`harness/tools/web_chat/server.py`与`test_web_chat_goal_svip.py`。
- **适用边界**　本次只闭合“上一份失败Bundle到下一代有界候选计划”的契约，不证明顾问已能自动产出重规划文本，也没有接入Web API/SSE、自动调度或真实SVIP重规划流程。失败证据由可信宿主提供；`PromptProfile`可在派生时显式重绑，但不会自动触发上下文交接，也不处理跨模型Provider缓存迁移。后续应先做离线端到端夹具，再用同一真实SVIP任务做五次同口径消融。

### 2026-12-31　顾问服务接入安全重规划并完成真实SVIP五次探针

- **原始问题**　上一提交已经提供`for_replan`纯契约，但`AdvisorPlanService`只构造首次规划器。若实验脚本直接调用模型再自行解析，就会绕过统一的工具禁用、Prompt profile模板哈希、Token预算、拒答分类和Provider过滤分类。
- **最小方案**　从现有`AdvisorPlanService.plan`抽出共享的`_execute_plan`，让`plan`和新增`replan`复用同一条模型请求、预算、分类与解析路径。`replan`只从上一Bundle派生代次、父Intent哈希、工具/路径上限和默认禁止事项，并在稀疏请求中附带不透明失败证据引用；它不发送原始工具输出，不调用工具，不持久化，也不启动工程师。工程师Prompt profile默认沿用上一Envelope，调用方也可显式传入另一个通过校验的profile。
- **离线消融证据**　新增服务层用例覆盖合法下代计划、证据追加、工具与路径收缩、继承和重绑工程师Profile、拒绝越权或错代模型输出、`MODEL_REFUSAL`与`PROVIDER_CONTENT_FILTER`分离，以及非法宿主输入在模型调用前拒绝。`test_orchestration_advisor_service.py`为28项通过；与Intent planner、Envelope和Goal相邻回归合计148项通过；全量`test_web_chat_goal_svip.py`为216项通过、69个子测试通过。
- **真实SVIP五次探针**　固定`deepseek-v4.1-flash-1214`、内置`model_prompt.deepseek.structured@5`和工程师`model_prompt.astra.authorization_first@2`，从已有历史证据的第二代Bundle派生第三代计划；每次独立预算1次、30000 Token，最大输出8192，同任务同验收标准。5次中4次为`accepted`，均生成第3代、父哈希绑定上一Intent、仅保留`read_file`与`allowed-1.txt`，并保留`verifier:historical-warning`后追加`verifier:missing-read-evidence`。4次普通规划基线对同一原始响应也通过，但`evidence_refs`为空，证明若没有`for_replan`的继承证据合并会丢失重规划来源。
- **失败样本与统计**　第1次原始JSON漏掉必需的`goal_id`字段，被契约按`ADVISOR_PLAN_INVALID`拒绝，没有生成Bundle。5次输入Token均为1198，输出Token为780、1012、686、666、814，均值791.6；墙钟为11.091、8.364、5.950、6.664、5.604秒，均值7.535秒。未出现Provider容量、`MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER`或`INCOMPLETE_REASONING`。
- **原始证据**　`_temp/real-svip-safe-replan-5x-20261231-195149/summary.json`及同目录`raw-response-01.txt`至`raw-response-05.txt`。首次汇总打印因临时脚本把空`error`当作对象而退出，每次循环已先落盘的5份运行摘要与原始响应完整保留，人工复算确认5/5均有终态；该异常属于临时报告脚本，不是Provider或OI终态。
- **结论与边界**　服务层接入已经能在真实SVIP上产生受父链、权限和证据约束的下一代提案，但4/5还不是稳定通过。当前唯一失败是模型漏字段的格式错误，不能用自动补字段掩盖，也不能归因于Provider容量。本次没有把`replan`接入Web API/SSE或自动恢复循环，没有执行第三代工程师任务，也未验证跨模型交接与Provider缓存迁移。下一步应先针对必需字段与格式分类做单因素消融，再决定是否调整Prompt或结构化输出。

### 2026-12-31　顶层必需字段提示扩展消融与撤回

- **原始问题**　安全重规划基线真实SVIP为4/5，唯一失败是模型JSON漏掉顶层`goal_id`。尝试确认仅在默认系统提示中明确四个顶层字段是否值得。
- **单因素条件**　只改`_DEFAULT_SYSTEM_PROMPT`，增加“顶层对象必须且只能包含`schema_version`、`goal_id`、`generation`、`steps`，缺一不可”。其余任务、模型`deepseek-v4.1-flash-1214`、顾问与工程师Profile、证据输入、8192最大输出、1次/30000 Token预算和5次抽样方式保持不变。
- **真实结果**　改后仍为4/5`accepted`。第1次返回空文本但有265输出Token，分类为`INCOMPLETE_REASONING`；另外4次合法，仍满足第3代、父Intent哈希、工具/路径上限和证据追加。每次输入Token由1198升到1222，平均输出Token由791.6升到942.4，平均墙钟由7.535秒升到7.666秒。未观察到模型拒答、Provider过滤、传输错误或Provider容量失败。
- **消融结论与决策**　新增提示没有提高5次成功率，还增加每次24输入Token并出现不同失败形态，证据不足以保留。按“效果相当选更简单、收益不足则撤回”的原则，撤回提示扩写，生产响应解析和分类不变；保留失败样本，不把一次空文本改写成成功。
- **原始证据**　`_temp/real-svip-safe-replan-5x-20261231-195521/summary.json`及同目录`raw-response-01.txt`至`raw-response-05.txt`；基线证据仍为`_temp/real-svip-safe-replan-5x-20261231-195149/`。
- **下一步边界**　后续若要处理漏字段，应单独比较结构化输出能力、有限格式修复或显式格式分类，不得用服务端静默补字段掩盖模型错误，也不得把一次5样本波动写成稳定收益。

### 2026-12-31　JSON对象响应模式消融未采纳

- **原始问题**　提示扩写无收益后，确认适配器已支持但默认未启用的`response_format=json_object`是否能用更少格式失败换取稳定输出。
- **单因素条件**　保持原默认系统提示、同一模型`deepseek-v4.1-flash-1214`、同一Profile、任务、证据、8192最大输出、1次/30000 Token预算与5次抽样，仅向请求加上`response_format=json_object`。
- **真实结果**　仍为4/5`accepted`。第3次原始响应仍是合法JSON但漏掉必需`goal_id`，被契约以`ADVISOR_PLAN_INVALID`拒绝。每次输入Token为1220，比基线1198多22；输出Token为631、652、575、583、854，均值659.0；墙钟均值8.404秒，没有相对基线7.535秒改善。无Provider容量、传输、模型拒答或内容过滤信号。
- **结论与决策**　`json_object`只约束JSON语法，不保证必需字段。该模式没有提高本夹具成功率，且增加请求开销，因此不设为默认；继续保留严格解析与失败证据，不通过服务端静默补字段绕过模型错误。
- **原始证据**　`_temp/real-svip-safe-replan-5x-20261231-195721-json-object/summary.json`及同目录`raw-response-01.txt`至`raw-response-05.txt`。

### 2026-12-31　区分顾问计划格式错误与权限边界失败

- **原始问题**　顾问计划解析此前只有一种`AdvisorPlanError`，服务层把语法错误、缺字段或Schema错误、工具或路径越权、Goal绑定错误统一记为`ADVISOR_PLAN_INVALID`。Web低输出预算重试也会处理这一类，使模型尝试扩大权限或绑定错误Goal与普通格式缺陷无法形成不同控制决策。
- **最小方案**　给现有解析异常增加受控分类，不新增解析器或自动修补逻辑。合法JSON但缺必需字段或字段类型错误归为`FORMAT_ERROR / advisor_plan_schema_invalid`，JSON语法错误归为`FORMAT_ERROR / advisor_response_invalid_json`；工具、路径或授权范围越界归为`ADVISOR_PLAN_INVALID / advisor_plan_authority_violation`，字段类型正确但`goal_id`或`generation`与宿主不符时归为`ADVISOR_PLAN_INVALID / advisor_plan_binding_mismatch`。权限判定先于数组排序和去重，防止未授权项被组合格式缺陷遮住。Web只对`INCOMPLETE_REASONING`和上述两个格式原因执行已有的一次有界重试，拒绝、Provider过滤、权限越界、绑定错误、宿主合同错误和传输错误均不重试；重试元数据用`initial_reason`保留原始细分原因。
- **消融证据**　用新解析路径回放历史真实失败原文`_temp/real-svip-safe-replan-5x-20261231-195149/raw-response-01.txt`，其原始SHA-256为`3db7b3ef4d74a88d8591afde851bc6a63e0dbb9afda777601f3423224f2be76b`。旧结果为`ADVISOR_PLAN_INVALID`，新复算为`FORMAT_ERROR / advisor_plan_schema_invalid`且Bundle数量为0。该负例改变了分类与控制边界；去掉`category`映射时，格式失败和越权输出会重新共享同一个可重试类别。
- **测试与真实复测**　规划器和顾问服务定向70项通过，Web重试边界定向6项、6个子测试通过，全量Web Goal测试217项、71个子测试通过，相邻编排、Goal和持久化回归299项通过，`arch_guard.py` 7/7通过。相同安全重规划夹具真实SVIP复测5次为4次`accepted`、1次`INCOMPLETE_REASONING`，没有Provider容量、内容过滤、模型拒答或传输错误；原始汇总为`_temp/real-svip-safe-replan-5x-20261231-200420/summary.json`。该批没有自然出现格式失败，因此只证明当前链路可运行，不写成成功率提升。
- **适用边界**　本次只闭合失败分类和已有Web重试边界，不静默补字段，不把权限或Goal绑定违规交给模型重写，也不把`MODEL_REFUSAL`或`PROVIDER_CONTENT_FILTER`混成格式错误。尚未把安全重规划接入Web审批替换、执行调度、自动恢复或多代工程师续跑，也未验证跨模型交接和Provider缓存句柄复用。

### 2026-12-31　阻止明确拒答、过滤和未决宿主意图进入自动重规划

- **原始问题**　`AdvisorPlanService.replan`会判断本次模型返回是否为`MODEL_REFUSAL`或`PROVIDER_CONTENT_FILTER`，但调用前没有接收上一闭环的失败分类。宿主若把明确拒绝、Provider过滤、缺失授权或请求歧义作为普通失败交给重规划，服务会先再次调用顾问模型。明确拒绝和内容过滤不应通过改写后的计划请求重新进入模型。
- **最小改动**　要求调用方显式提供`failure_classification`，在构造`AdvisorIntentPlanner.for_replan`和模型请求前校验并接住`MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER`、`MISSING_AUTHORIZATION`和`AMBIGUOUS_REQUEST`。分类先去除首尾空白并统一大小写，命中时返回原分类、空Bundle和零模型调用。空分类或非法宿主值同样在模型调用前拒绝。其他分类保持原请求、Prompt、预算、解析和权限上限不变，不新增模型上下文或第二套状态机。
- **消融证据**　新增负例的假适配器配置了合法下一代计划。单因素消融只临时清空阻断分类表并保持输入为`MODEL_REFUSAL`。无门时结果为`accepted=true`、1个Bundle、1次模型调用。恢复分类表后，同一输入得到`MODEL_REFUSAL`、0个Bundle、0次模型调用。正式负例还把`AdvisorIntentPlanner.for_replan`替换为一旦构造即失败的探针，并覆盖四类阻断分类及大小写空白变体。合法`TOOL_FAILURE`路径仍只调用一次，并保留父Intent、证据追加、权限上限、Profile继承和请求内容断言。顾问服务41项通过，与Intent planner、Goal和持久化测试合计275项通过，`arch_guard.py` 7条规则全部通过，`git diff --check`通过。
- **设计决策与边界**　安全优先级高于重规划次数，明确拒绝、Provider过滤、缺失授权和歧义不得由同一自动重规划入口自行越过。缺失授权和歧义应由宿主先补齐信息，再发起新的规划。`failure_classification`属于可信宿主输入，服务无法从旧Bundle独立证明上一代真实分类。未来接入Web时必须由服务端持久化运行结果或受控分类函数派生，不能直接采信客户端请求体。该门控不自动允许或禁止`INCOMPLETE_REASONING`、`CAPABILITY_GAP`和技术故障，也尚未接入Web审批提案生命周期。它改变的是确定性调用门，没有改变允许路径的真实模型输入，因此没有追加模型成功率抽样，也没有把离线测试写成性能收益。

### 2026-12-31　持久化Goal服务端失败分类

- **原始问题**　安全重规划要求可信宿主显式传入上一闭环`failure_classification`，但Web Goal只持久化`status`与`reason`。重启或跨进程恢复后无法稳定重建分类，若直接从客户端或可编辑`goal.json`取值又会形成信任边界漏洞。
- **最小方案**　复用现有`GoalState`、`GoalDecision`、`GoalController`、`DurableGoalRunner`与Web Goal投影，把分类作为同一Goal快照的受控字段。分类只接受空值或以大写字母开头的有界ASCII标识；每条新决策接管该字段，成功、暂停、收尾和外部状态转换不继承陈旧值。adapter异常和预算耗尽分别写为`UNKNOWN_ERROR`与`BUDGET_EXCEEDED`。
- **信任边界**　`goal.json`只是可编辑Web投影，其中分类始终被丢弃；只有与当前`goal_id`匹配、位于服务端白名单内的`goal-state.json`值才能恢复。安全路由、传输、格式、预算、工具失败和未知运行时错误分别归类，不能识别值归为`UNKNOWN_ERROR`，拒答与Provider过滤仍由各自安全路由拥有控制权。
- **确定性与兼容验证**　负例覆盖小写、空白、连字符、Unicode、超长、非文本及非法首字符；旧Goal快照和旧pending commit缺失新字段仍可读取，新快照保持严格字段集合。Web持久化测试证明伪造`goal.json`无效、匹配且白名单内的持久值可恢复、非法持久值被清空；成功决策和rejected binary grade会清除旧分类。`test_goal.py`与`test_goal_durable.py`合计198项通过，`test_web_chat_goal_svip.py`为219项通过、72个子测试通过，`test_web_goal_persistence.py`为13项通过，`arch_guard.py` 7/7通过，`git diff --check`通过。
- **适用边界**　该改动只闭合服务端分类的写入、清理与恢复，不改变模型请求、Prompt、预算或工具执行，因此没有真实SVIP成功率或性能收益结论。尚未把已恢复分类接入Web自动重规划提案生命周期，也不证明与Provider内部KV缓存迁移或跨模型交接已经联动。Astra只读审查子代理因使用限额未启动，主进程完成独立复核，未形成子代理二审。

### 2026-12-31　Web Goal安全重规划提案生命周期与真实SVIP五次验证

- **原始问题**　`AdvisorIntentPlanner.for_replan`和`AdvisorPlanService.replan`已经能生成受父链、权限和证据约束的下一代计划，但Web入口仍只有首次规划。若让浏览器提交失败分类、父Intent或权限范围，就可能伪造失败来源、越权或替换已批准提案。
- **最小复用与位置取舍**　在现有`goal_action`和`POST /api/goal`中增加`action="replan"`，复用`AdvisorPlanService.replan`、`GoalContractBundleSet`、现有提案持久化、`ContextHandoff`和`goal_plan_proposed`事件，没有新建状态机、提案账本或模型客户端。请求白名单拒绝客户端提供分类、目标、验收、父Intent、工具和路径；分类只从服务端Goal状态读取。新提案固定为下一代`pending`，保留父哈希、授权上限、Binary Rubric与失败证据，未经显式`approve_plan`不得启动工程师。
- **消融与状态证据**　伪造分类和额外字段在零模型调用下被拒绝；`MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER`、`MISSING_AUTHORIZATION`与`AMBIGUOUS_REQUEST`四类也在模型调用前阻断并保留旧提案。模型尝试扩大路径时被现有权限门拒绝且不替换旧提案。单因素并发探针对比表明，无在途闸门时两个请求会先后调用模型，最终仅一个成功；加入闸门后第二个请求在第一次模型调用尚未结束前返回`replan_in_progress`，适配器总调用次数为1。合法`TOOL_FAILURE`路径只调用一次模型，生成待审第二代提案，审批前启动被拒绝。
- **HTTP、持久化与回归**　实际本地HTTP路由对合法提案返回`200 / needs_review`并发布`goal_plan_proposed`；事件只含受控`replan`元数据，不含原始模型响应。重新打开会话后，待审状态、父Intent哈希、Bundle Set哈希、Binary Rubric与Handoff ID保持一致，显式审批后才完成提案绑定。`test_web_chat_goal_svip.py`为`228 passed, 76 subtests passed`；Goal、持久化、顾问服务和Intent planner相邻回归为`286 passed`。
- **真实SVIP五次验证**　固定`deepseek-v4.1-flash-1214`、顾问`model_prompt.deepseek.structured@5`、工程师`model_prompt.astra.authorization_first@2`、服务端`TOOL_FAILURE`分类、上一代Bundle、同一只读授权文件、1次请求/30000 Token预算和8192最大输出，五次均经真实HTTP `POST /api/goal`调用SVIP。4/5返回HTTP 200并生成合法第二代`pending`提案；1/5返回HTTP 400，分类`FORMAT_ERROR / advisor_plan_schema_invalid`，原始合法JSON缺少顶层`goal_id`。四次成功均未启动工程师，事件不含原始响应，重启后4/4保持`pending`及父哈希、Bundle Set哈希、Rubric和Handoff ID，4/4完成显式审批绑定。
- **耗时与Token**　五次输入Token均为1195；输出Token为820、2309、1387、1244、883，总6643、平均1328.6；墙钟为11.295、13.805、10.240、11.254、10.732秒，总57.326、平均11.465。未出现模型拒答、Provider过滤、`INCOMPLETE_REASONING`、传输错误或Provider容量错误，不能把本次结构失败归因于Provider。
- **原始证据**　`_temp/real-web-goal-replan-svip-5x-20261231-210144/summary.json`及同目录`raw-response-01.txt`至`raw-response-05.txt`、各`run-*`目录的原始模型响应、session摘要和持久化文件。此前用于修正适配器类型和HTTP入口的探索批次不并入该统计。
- **适用边界**　真实批次使用已批准的上一代合同夹具，只验证重规划入口的生成、事件、持久化、重启和审批绑定；没有创建完整耐用Goal账本、启动第三代工程师、验证连续多代重规划、模型切换、Provider缓存句柄复用或真实恢复完成率。缺少`goal-state.json`时重新打开会保守进入`needs_reconciliation`，所以审批绑定成功不等于完整Goal已可自动续跑。4/5只支持“入口真实接通且格式失败可独立观察”，尚不足以宣称稳定提升。

### 2026-12-31　Web重规划批准后的原子采纳与幂等恢复

- **原始问题**　重规划提案已经可以生成、审批、持久化并在重启后恢复，但批准之后仍没有把下一代任务与初始Goal快照作为一个原子步骤落地。进程可能在task写入后、Goal快照写入前退出；重复`resume`又可能让新代次复用旧Request ID、重复累计迁移证据、把终态任务重新启动，或在并发失败时将正在运行的Goal错误写回`paused`。
- **最小复用与位置取舍**　在`harness/src/oi_core/task_storage.py`现有SQLite事务内新增`create_task_with_goal_snapshot`，让task与Generation 1初始快照同事务写入；重复调用幂等，缺失快照只在Generation 1原位补齐。沿用`WebGoalTaskAdapter`、`GoalController`、`TaskDriver`、既有Goal快照和`ContextHandoff`，不新建第二套任务账本或循环。请求身份在Generation 1保持兼容，Generation 2起由session/goal/generation/task ID派生稳定SHA-256标识。批准后的采纳只由显式`resume`触发；首次创建用`adopted=True`，已有运行记录后的二次恢复用`resume=True`，终态快照直接对账不重启。
- **父链与权限门**　采纳前重新读取已落盘批准提案，校验父任务请求身份、父快照revision/SHA-256、父合同绑定、无未完成的pending start/commit、子代Intent父哈希、task ID新值、工具与路径不扩张、禁止项不缩减、工程师Prompt profile可用、Handoff目标模型与Provider一致。任一校验失败均返回受控错误且不启动runtime；SQLite快照/身份不再信任内存或客户端副本。
- **并发与回写保护**　原失败分支只在非busy时把Goal写为`paused`。并通过并发`resume`回归确认：先前请求启动子运行后，后到请求返回`busy`，不会把运行中的状态覆盖为`paused`。这条保护只影响失败回写，不扩大启动权限。
- **消融与回归证据**　新增8项定向测试先验证原子创建、缺失快照修复、Generation 1兼容Request ID、显式批准后`resume`、幂等二次恢复、投影修复、终态不重启、父快照变化fail-closed、工具范围扩大与Prompt profile缺失拒绝；随后补入会话重启恢复和并发失败回写保护定向用例。A/B 负例对比中，去掉失败回写保护时后到的并发失败会把已启动的`running`覆盖成`paused`，保留保护时最终仍为`running`。当前`test_runtime_tasks` 14项通过，`test_web_chat_goal_svip` 237项通过，`test_goal_durable` 125项通过，`arch_guard.py` 7/7通过，`git diff --check`通过。
- **适用边界**　本次验证是离线合同、SQLite事务和Web会话重启范围内的确定性回归，没有追加“批准后原子采纳”的真实SVIP五次运行，也没有验证Provider内部KV缓存跨模型迁移。task与初始Goal快照在SQLite内同事务；JSON投影与`goal-state.json`不是同事务文件，靠幂等修复和对账保证崩溃收敛。连续多代重规划、跨进程并发采纳和真实工程师完成任务仍未验证。Astra只读审查子代理因账号使用限额未能启动，主进程完成只读复核，未形成子代理二审。

### 2026-12-31　校验Goal重规划证据的宿主可执行性

- **原始问题**　真实SVIP五次“重规划→重启审批→原子采纳→Astra工程师执行”闭环中，计划与采纳均为5/5，完整完成4/5。第3轮顾问要求`verifier:content-marker-check`，工程师真实`read_file`已产生授权marker和`path_allowlist/tool_success`证据，但Web会话没有可调用`goal_verifier`，无法产生该`verifier:*`证据，Goal停在`paused / awaiting_verification`。现有实现直到执行后才由`BinaryGrade`发现材料不足，却允许不可执行Rubric进入提案、审批和运行。
- **原有认识**　通用`AdvisorIntentPlanner`已经严格检查`verifier:*`的语法和引用形式，Web运行后`BinaryGrade`也会拒绝缺少必需证据的通过声明。这两道门都没有在提案进入可执行生命周期前核对“当前宿主有没有能力产出该引用”。
- **新增认识**　新义务应取`EngineerTaskEnvelope.required_evidence`与各`BinaryRubric.required_evidence`；`IntentSlice.evidence_refs`中的历史失败引用只用于血缘和说明，不等于本代必须重新产出的证据。重规划采纳归`goal_verifier`，工程师批次归`engineer_batch_verifier`，初始规划及未确定执行模式时允许二者之一。模型计划可以语法合法但因宿主缺少对应能力而不应被持久化或执行。
- **设计决策**　在Web宿主`ChatSession`增加同一组只读检查，不改场景无关内核，不生成第二套状态机或证据账本。规划/重规划在落盘pending前检查，审批、采纳、普通启动/恢复、`recover`、`continue_after_reconciliation`和批次启动各在状态变更前复查；无对应callable时返回`verifier_required`、`goal_verifier_required`或`engineer_batch_verifier_required`，不删除Rubric、不把要求降级为`tool_success`，也不采信工程师自述。`recover`在运行路径上先做只读预检，能力不足时不调用会写SQLite的`_promote_engineer_terminal_markers()`；只有`paused`、`needs_reconciliation`、`recovery_required`、`budget_exceeded`进入新运行，`running`等仅做会话恢复的路径不受该门控阻断。
- **消融证据**　先写3个负例和1个正例。A（无门）时，同一`verifier:content-marker-check`计划在初始规划后生成pending、重规划后替换提案、跨重启后仍能获批；B（有门）时，无verifier的三条路径均在持久化或审批前拒绝，保留原提案/父状态；有真实callable `goal_verifier`时，同一计划仍可重规划、批准并原子采纳。随后补齐状态变更前门控：工程师批次只提供`goal_verifier`时在创建批次前返回`engineer_batch_verifier_required`，`recover`缺verifier时在递增Generation前返回`verifier_required`且预置terminal marker不被提升，`continue_after_reconciliation`缺verifier时在条件提交和改写Goal快照前返回`verifier_required`。隔离消融中仅将`_goal_verifier_capability_error`替换为恒空结果，恢复旧行为，批次启动、`recover`代次、terminal marker预检和reconciliation提交4项测试按预期失败；`running`非运行态兼容用例两侧均通过。恢复门控后9项新增用例随全量回归通过。`test_web_chat_goal_svip.py`与`test_web_chat_subagent_async.py`合计280项、78个子测试通过，`test_goal.py`、`test_goal_durable.py`与`test_web_goal_persistence.py`合计211项通过，`arch_guard.py` 7/7通过，`git diff --check`与`py_compile`通过。
- **真实触发证据**　`_temp/real-web-goal-replan-adoption-svip-5x-20261231-225449/summary.json`及`raw-advisor-response-03.txt`。该批固定模型、Profile、授权范围、预算和任务，5/5提案生效并跨重启审批、5/5原子采纳、4/5完整完成；第3轮是上述不可执行证据形态。该原始失败是发现门控缺口的依据，不把离线修复写成新的真实模型成功率。
- **适用边界**　该门控不改变Prompt、模型请求或工具执行，是宿主确定性约束，故本次未追加真实SVIP运行。它只能证明宿主存在可调用verifier，不能静态证明该callable一定返回指定`verifier:*`引用；最终仍由既有BinaryGrade按实际证据判定。`recover`与`continue_after_reconciliation`使用`either`模式，若宿主只提供`engineer_batch_verifier`，普通父Goal仍可启动，之后需通过工程师批次完成验收；不静态收紧是为了保留“父Goal启动后派发工程师批次”的现有路径。向顾问显式披露宿主可产出的证据种类以减少无效规划，是后续独立消融项；跨模型Provider缓存迁移和连续多代自动调度仍未验证。

### 2026-12-31　撤回宿主证据能力动态披露候选

- **原始问题**　真实SVIP重规划批次曾出现模型要求`verifier:content-marker-check`、但Web宿主没有verifier的情况。候选方案试图在请求中增加`host_evidence_support`四个布尔能力，并在默认系统提示中限制false类别，以减少不可执行的Rubric规划；返回后的宿主门控保持不变。
- **单因素A/B**　A'保留候选提示与代码，仅关闭动态字段；B携带字段。两组各用同一`deepseek-v4.1-flash-1214`顾问、`gpt-6.3-astra`工程师、同一授权文件、预算和重规划采纳链路真实运行5次。A'为4/5完整通过、4/5计划通过，五个计划均无`verifier:*`，顾问输入均值1242.8，总Token22597，墙钟合计78.983秒；B同为4/5和4/5，五次请求均记录`verifier=false`且五个计划均无`verifier:*`，顾问输入均值1275.8，总Token23012，墙钟合计91.273秒。两组各有一次合法JSON缺少顶层`goal_id`，按既有格式门拒绝。
- **取舍与撤回**　与A'相比，B组每轮增加约33个顾问输入Token、总Token增加1.84%、墙钟合计增加12.29秒，完整通过和证据选择均未见改善。历史未加候选提示的`_temp/real-web-goal-replan-adoption-svip-5x-20261231-225449`批次虽出现一次`verifier:*`，但A'未复现该差异，不能将历史波动归因于新字段。按消融规则撤回生产代码与测试，不合入泛化能力布尔字段；原始证据保留于`_temp/real-web-goal-replan-adoption-svip-5x-20261231-234159/summary.json`与`_temp/real-web-goal-replan-adoption-svip-5x-20261231-233917/summary.json`。
- **适用边界**　每侧五次不足以证明极小效应不存在；该结论只否定当前泛化字段在此夹具上作为已验证改进。若未来verifier registry能暴露精确可验收引用，应单独设计精确引用披露并重新消融，而非保留无收益的布尔字段。现有不可执行verifier的返回前门控继续有效。

### 2026-12-31　允许顾问省略宿主绑定回显字段

- **原始问题**　`AdvisorIntentPlanner.parse`此前用顶层精确字段集合要求顾问必须回显`schema_version`、`goal_id`、`generation`和`steps`。`goal_id`与`generation`是宿主已持有的绑定值，规划的权威来源始终为`self.goal_id`与`self.generation`。模型漏写回显时，合法JSON在解析阶段被拒为`FORMAT_ERROR / advisor_plan_schema_invalid`，审批、采纳和工程师执行无法开始。
- **原有认识**　此前的Prompt扩写、`json_object`响应模式和泛化宿主能力字段都未在真实SVIP五次样本上带来收益，已撤回，并强调不通过任意补字段掩盖模型错误。重新检查35份真实响应后发现，实际失败集中在模型漏写宿主已持有的`goal_id`回显，字段缺失属于冗余复制失败，宿主自身并不依赖模型提供该值。
- **最小方案与语义边界**　仅在`harness/src/oi_core/orchestration/intent_planner.py`将顶层`goal_id`与`generation`改为可选回显，必需字段保留`schema_version`和`steps`。模型省略时使用宿主`self.goal_id`与`self.generation`构造`IntentSlice`和`EngineerTaskEnvelope`。模型显式回显时，错误类型仍归`schema`，与宿主不匹配仍归`binding`，顶层未知字段仍被拒绝。步骤字段、权限、Rubric、evidence、Prompt、模型、预算和返回后的verifier门控均不变。
- **单因素消融证据**　恢复`HEAD`旧解析器时，6个新增定向用例为`6 failed, 322 deselected`，恢复候选后为`6 passed, 322 deselected`，原始日志位于`_temp/optional-binding-ab-20261231/a-pytest.txt`与同目录`b-pytest.txt`。对7个真实SVIP批次共35份原始顾问响应做解析层回放，保持同一宿主绑定和权限上限，只切换解析器。旧解析器接受`27/35`，拒绝8份，全部因缺`goal_id`归为`schema`。候选解析器接受`35/35`，拒绝0份。原始脚本与汇总位于`_temp/optional-binding-replay-35-20261231/replay.py`、`a-summary.json`与`b-summary.json`。35份响应中8份省略`goal_id`，未出现省略`generation`或同时省略两个字段的真实样本。
- **真实SVIP五轮批次**　`_temp/real-web-goal-replan-adoption-svip-5x-20261231-234756/summary.json`固定`deepseek-v4.1-flash-1214`顾问、`model_prompt.deepseek.structured@5`、同一授权文件、同一预算和完整重规划采纳链路。3/5完整通过，3/5计划接受并采纳。第1、4轮原始响应省略`goal_id`并保留`generation`，候选解析器绑定宿主后完成全链路。第3轮显式回显两个字段并完成。第2、5轮显式回显两个字段，但要求`verifier:content-marker`，被既有`goal_verifier_required`门控拒绝，未进入执行。按同批原始响应做旧解析器确定性复算，第1、4轮会在解析阶段失败，因此旧实现下该批次最多完成1/5，候选实现得到3/5。5次墙钟均值16.715秒，进入计划阶段的3次顾问输入Token均值1195.7、输出均值886.0，聚合计数为3而不是5。
- **回归与保留理由**　`test_orchestration_intent_planner.py`、`test_orchestration_advisor_service.py`、`test_web_chat_goal_svip.py`与`test_web_chat_subagent_async.py`合计`362 passed, 78 subtests passed`，`test_goal.py`、`test_goal_durable.py`与`test_web_goal_persistence.py`合计`211 passed`，`arch_guard.py` 7/7通过，`py_compile`与`git diff --check`通过。保留理由是消除35份真实响应中的8次确定性误拒，同时不增加Prompt、Token、延迟或权限，显式错误绑定和未知字段仍被拒绝，宿主权威不变。历史早期批次只验证规划层，解析回放也不替代下游完成率。
- **适用边界**　35份真实响应中的省略全部为`goal_id`，`generation`省略与双字段省略仅由单元测试覆盖。当前真实五次批次仍有2次被既有verifier能力门控拒绝，该问题属于后续独立消融，不能写成此候选回退，也不能把3/5当作稳定总体完成率。本次未验证Provider缓存句柄复用、跨模型交接、拒答分类、安全路由、多工程师并行调度或连续多代自动重规划。

### 2027-01-01　Goal验证器描述符跨会话恢复

- **原始问题**　`engineer_batch_verifier`已经能通过`VerifierDescriptor`和本地`VerifierRegistry`在会话重启后重建，但`goal_verifier`只有进程内callable。真实SVIP重规划批次要求`verifier:content-marker`时，重启后的Goal审批因`goal_verifier_required`被拒。直接序列化callable会破坏可复现边界，只恢复任意callable也会让旧任务或错误Rubric的验证器被误调用。
- **最小复用与位置取舍**　复用现有`VerifierDescriptor`、`VerifierRegistry`、`_rubric_hash()`、Goal合同绑定和Web提案持久化，不修改场景无关内核，也不新建第二套状态机。`ChatSession`增加独立的`goal_verifier_descriptor`与`goal_verifier_registry`。Goal快照和pending/approved proposal分别保存描述符，但Proposal阶段不改写当前Goal，只有初始Goal启动或重规划真正采纳后才切换Goal字段。JSON只保存三个字符串，callable始终留在进程内注册表。
- **绑定与失败闭锁**　目标验证器由`TaskId`选中的具体`GoalContractBundle`确定。描述符的`rubric_hash`必须等于该Envelope的`_rubric_hash()`，不能拿整个Bundle Set哈希代替，也不能按数组首位猜测。读取Goal描述符前还要核对Goal快照的`goal_id`、`intent_hash`、`envelope_hash`和`handoff_id`。存在持久描述符时，裸callable不得绕过、清除或覆盖它。未注册、注册表异常、非callable、损坏描述符和Rubric错配均闭锁，`goal_bridge`在调用前使用同一绑定判断。没有持久描述的裸callable只保留进程内兼容，不宣称可跨进程恢复。
- **定向消融与审查反例**　旧实现中，跨重启的正向恢复不可用，无注册表重构则继续返回`goal_verifier_required`。候选实现保留该负例，并补齐Goal恢复、pending跨重启审批、approved跨重启采纳、启动与采纳保留描述符、损坏和未注册闭锁、同Rubric跨合同隔离、错误裸callable阻断，以及注册表抛异常和返回非callable的用例。第一次只读复审发现两个可绕过点，一是相同Rubric下旧Goal描述符可能被新Bundle复用，二是裸callable可越过持久描述符。增加Goal快照合同身份核对和“持久元数据优先、裸callable仅无持久绑定时兼容”后，两个反例关闭。第二次只读复审给出LGTM，并建议在没有匹配Rubric时不返回诊断候选；该返回也已收紧为只交出匹配描述符。
- **验证结果**　定向验证为`12 passed, 246 deselected, 2 subtests passed`。完整`test_web_chat_goal_svip.py`为`258 passed, 80 subtests passed`，Web子代理与持久化回归为`47 passed`，Goal、持久化、Intent planner与顾问服务回归为`279 passed`。`arch_guard.py` 7/7通过，`py_compile`和`git diff --check`通过。`engineer_batch_verifier`的旧构造、持久字段和恢复路径没有改动，相关跨进程用例继续通过。
- **真实触发证据**　`_temp/real-web-goal-replan-adoption-svip-5x-20261231-234756/summary.json`中第2、5轮因模型要求`verifier:content-marker`而宿主没有可恢复的Goal验证器被门控拒绝。本改动不修改Prompt、模型、预算或工具执行，是宿主确定性恢复边界，因此没有追加SVIP抽样，也不把离线回归写成真实完成率或性能提升。
- **适用边界**　注册表仍是显式本地allowlist。新重规划如果生成此前未登记的新Rubric，必须由宿主提供匹配的本地描述符，否则继续失败闭锁，不会自动猜验证器。本次没有修改既有`engineer_batch_verifier`正常路径中的独立Rubric检查，没有验证Provider内部KV缓存迁移，也没有把描述符恢复写成连续多代自动调度已经完成。

### 2027-01-01　批次验证器描述符绑定与恢复闭锁

- **原始问题**　`engineer_batch_verifier`已有描述符恢复能力，但构造时同时传入错配描述符与裸callable，裸callable会被保留并让能力门放行；重启恢复时只要注入裸callable，损坏或错配的持久`verifier_descriptor`也会被提前跳过。这会让批次验收绕过Rubric和Goal合同绑定。
- **最小复用与位置取舍**　在`ChatSession`增加独立的`_engineer_batch_verifier_binding_for_bundle`，复用现有`VerifierDescriptor`、`VerifierRegistry`、`_rubric_hash()`、`_same_contract_binding()`和`_goal_snapshot_matches_contract()`，保持独立默认注册表。显式描述符按严格注册表键解析；持久描述符只在Goal快照与当前Bundle匹配时适用。`goal_bridge._engineer_batch_verifier_verdict`、`subagents._engineer_verified_evidence`、`_goal_verifier_capability_error`的batch/either门、`recover`的completed receipt预检和`_finalize_verified_engineer_goal`的会话回退统一使用该绑定；子代理证据入口以当前`session.goal_contract_bundle`作为父Goal合同，没有绑定方法的旧会话保留直接callable兼容，没有适用持久元数据时才保留裸callable进程内兼容。
- **单因素消融与反例**　A旧实现中，错配描述符加裸callable会保留裸callable并让能力门放行，`subagents._engineer_verified_evidence`也会绕过绑定返回额外证据；重启时损坏或错配的持久描述符还能被注入裸callable绕过，三条新增回归先复现失败。B候选把显式描述符视为严格注册表键，恢复时先清除注入callable；注册表抛异常、返回非callable、描述符损坏、Rubric错配和不匹配Goal快照均失败闭锁。反例关闭后三条新增回归及其2个子测试通过，正确注册表的跨进程恢复与最终收尾语义保持通过。
- **保留理由**　该修复只收紧宿主的验证器解析和调用门，不改变Prompt、模型、预算、工具权限或证据格式。裸callable仅保留在无适用持久元数据的进程内兼容路径，避免旧任务或不同合同的验证器被复用。
- **验证结果**　新增定向回归为`3 passed, 2 subtests passed`；批次与跨进程定向回归为`8 passed, 253 deselected, 4 subtests passed`；Goal verifier定向回归为`9 passed, 252 deselected, 2 subtests passed`；`test_web_chat_subagent_async.py`为`34 passed`；完整`test_web_chat_goal_svip.py`为`261 passed, 82 subtests passed`。`arch_guard.py`为7/7通过，`py_compile`与`git diff --check`通过。
- **适用边界**　注册表仍是宿主显式提供的本地allowlist，callable不写入Goal快照。本次是确定性宿主约束修复，没有修改Prompt、模型、预算或工具执行，因此未追加真实SVIP运行，也不宣称真实SVIP完成率或性能提升。该改动不覆盖Provider缓存句柄复用、跨模型交接、多工程师自动调度或Goal verifier的其他路径。

### 2027-01-01　Goal验证器描述符真实SVIP闭环验收

- **原始问题**　此前Goal验证器描述符的探索性真实预检出现空集误判：夹具验收没有要求`verifier:*`，脚本却用`all()`检查空集合，得到“必需引用已满足”的假真值。虽然工程师读取和描述符恢复成功，但不能据此证明确定性验证器真实产出并被BinaryGrade采用。
- **夹具与判据修正**　只修改临时实验夹具，不改生产代码。固定验收明确要求`verifier:content-marker-check`，成功条件收紧为：模型生成的Rubric必须声明该引用；宿主本地注册表按该Bundle的Rubric哈希构造并调用确定性内容验证器；BinaryGrade必须实际包含该引用；描述符必须持久化并可被新会话恢复。该变化属于修复实验测量有效性，不是生产代码A/B性能收益。
- **真实SVIP五次结果**　`_temp/real-web-goal-verifier-descriptor-svip-5x-20270101-010600/summary.json`及五个`run-*`原始事件共86个文件。固定`deepseek-v4.1-flash-1214`顾问、`gpt-6.3-astra`工程师、各自Prompt profile、同一授权与诱饵文件及预算。5/5计划接受并完成提案、审批、采纳、工程师读取和Goal完成；5/5生成`verifier:content-marker-check`；5/5宿主验证器调用1次且验证通过；5/5Grade含`tool_success`与该verifier引用；5/5描述符持久化并在新`ChatSession`仅给注册表时恢复；越权尝试为0。墙钟均值17.798秒（13.721～22.064），整链Token均值4709.8。精确扫描86个实验文件，SVIP凭据值命中0。
- **保留理由与未验证边界**　既有描述符持久化、绑定和恢复实现通过真实分工闭环验证，不需要为通过本夹具再改产品代码。正式五次均在同一Python进程的独立`ChatSession`间重启恢复，不是五个独立操作系统进程；动态Rubric的描述符仍由测试宿主在看到模型Bundle后按哈希注册，生产宿主尚无可枚举的验证器工厂。该结果不证明Provider内部KV缓存迁移、多工程师自动并行、连续多代自动调度或拒答安全路由。

### 2027-01-01　Goal验证器工厂按模型Rubric动态绑定

- **原始问题**　`VerifierDescriptor`包含模型生成Rubric的`rubric_hash`，而顾问在返回Bundle之前宿主无法知道该哈希。此前Web宿主只能在看到模型Bundle后临时构造描述符并注册callable，生产宿主没有可提前声明的验证器工厂；若只提供注册表，动态生成的Rubric必然在`goal_verifier_required`门控处失败。直接序列化callable或信任模型自述会破坏可复现与证据边界。
- **最小复用与位置取舍**　复用现有`VerifierDescriptor`、`VerifierRegistry`、`_rubric_hash()`、Goal合同绑定、提案与Goal快照的描述符持久化及恢复路径，不改场景无关内核，不新建第二套状态机。在`harness/tools/web_chat/verifier_registry.py`新增进程内`VerifierFactoryRegistry`：宿主在模型调用前按`verifier_id`、`version`、唯一的规范`verifier:*`证据引用集合和零参工厂完成注册，声明当前环境能真实产出的验证器能力，不预设模型Rubric哈希。`ChatSession`新增可选注入`goal_verifier_factories`，在`_goal_enrich_bundles()`中调用`_materialize_goal_verifier_factory()`，按模型Bundle的实际`intent_hash`、`envelope_hash`、`handoff_id`和Rubric哈希构造描述符，登记可执行callable，并继续走既有提案/Goal描述符持久化与恢复。
- **绑定与失败闭锁**　只有当一个已注册工厂的证据引用集合覆盖当前Bundle的全部`verifier:*`必需引用时才能绑定；必需引用只取`EngineerTaskEnvelope.required_evidence`与各`BinaryRubric.required_evidence`。空引用、未知引用、多个或不完整覆盖、非`verifier:*`引用、非法Rubric哈希、工厂异常或返回非callable、注册表异常、描述符身份与期望不符、持久描述符与工厂身份不匹配、以及宿主注入工厂返回的`rubric_hash`与当前Rubric不符，全部返回不可用并让能力门闭锁。已持久描述符、显式描述符和注册表中既有callable优先级高于工厂；工厂只在该描述符尚无可用callable时登记，不覆盖既有条目，也不改写父Goal快照。零参工厂闭包持有宿主自己的授权范围与工作区策略，不能借模型Envelope扩大权限；工厂只提供确定性检查器，是否产出证据仍由真实工具结果与文件内容决定，最终由既有BinaryGrading判定。
- **单因素消融与定向审查**　A旧行为下，宿主仅提供工厂集合时，动态Rubric无法进入`VerifierRegistry`，能力门返回`goal_verifier_required`，重规划与审批路径失败；B候选下，初始规划、重规划、新会话审批、采纳与重启恢复均能自动绑定并调用确定性验证器，提案与Goal快照中只保存三字段描述符。新增6项工厂相关回归：初始规划工厂绑定与新建会话恢复、重规划只绑定新生成Bundle且不改父Goal描述符、注册表冲突/非`verifier:*`/错误哈希/未知引用/工厂异常/错误期望描述符闭锁、工厂不覆盖既有注册表callable、工厂不能替换身份不同的持久描述符、宿主注入工厂返回错误Rubric哈希时闭锁。主进程只读复审补出并修复了“外部注入工厂返回的`rubric_hash`必须等于当前Bundle哈希”的检查；由于只读审查子代理受账户使用限额限制，二审由主进程完成并独立复跑测试。
- **真实SVIP五次验收**　`_temp/real-web-goal-verifier-factory-svip-5x-20270101-012259/summary.json`及五个`run-*`原始事件共86个文件。固定`deepseek-v4.1-flash-1214`顾问、`gpt-6.3-astra`工程师、各自内置Prompt profile、同一授权与诱饵文件、预算和“重规划→跨会话审批→采纳→工程师读取→Binary Grading→新会话恢复”链路。宿主只在模型调用前注册携带`verifier:content-marker-check`的工厂，不在看到模型Bundle后手工注册描述符。5/5计划接受、5/5审批持久化、5/5采纳恢复启动、5/5完整成功；5/5模型生成的Rubric均声明`verifier:content-marker-check`且五次Rubric哈希各不相同，均由宿主工厂自动绑定为精确哈希描述符；规划、审批、恢复执行（resume）与重启后恢复（restore）四个阶段的工厂各构建1次，恢复执行阶段验证器各调用1次且验证通过；5/5Grade含`tool_success`与`verifier:content-marker-check`，5/5描述符持久化并在仅提供全新工厂集合的新`ChatSession`中恢复；越权尝试0。墙钟均值16.982秒（15.042～19.222），顾问输入Token均值1221.6、输出均值916.6，工程师输入均值2539、输出均值166.2，整链Token均值4843.4。对86个文件做精确字节扫描，SVIP凭据值命中0。
- **适用边界**　工厂与注册表仍是进程内显式注入的宿主能力，通用`serve()`/`SingleSessionManager`入口尚未自动装配领域工厂，需要由具体宿主适配器注入；每次`ChatSession`重建需重新提供同一工厂集合。五次验收在同一个Python进程中以全新`ChatSession`重启恢复，不覆盖独立操作系统进程、Provider内部KV缓存跨模型迁移、多工程师并行调度、连续多代自动重规划或拒答安全路由。当前一个Bundle的全部`verifier:*`引用必须由一个工厂覆盖，多工厂组合未实现且按闭锁处理；重规划新代次与父Goal描述符并存时只更新新提案/采纳后的Goal，父快照保持不变。本次真实SVIP的五次样本与上一批次样本量都很小，耗时与Token差异仅作观测，不据此宣称性能收益。

### 2027-01-01　独立工程师限额表不再让空额度绕过有限父预算均分

- **原始问题**　`WebSubagentBridge.start_engineers()`只在未传`per_engineer_limits`时，把有限父余额均分给多个工程师。调用方一旦传入独立限额表，即使只是为工程师设置`max_turns`，其中仍为`null`的`max_model_tokens`或`max_request_attempts`会绕过批次均分。门控子任务运行期间，首个工程师预占父级全部余额，后续工程师只能得到0，合法并行会退化为饥饿或预算失败。
- **原有认识与新增认识**　`SubtaskKernel.reserve_nested_budget()`在父余额有限且子请求为`None`时，会按当前余额给这一个子任务封顶。这是单子任务派生的正确语义，但多工程师批次若按顺序逐个派生，就会把“未指定额度”误变成“先到者取尽”。批次入口必须在启动任何子任务前确定整组有效配额，不能依赖内核在顺序启动时临时读取剩余值。
- **复用与位置取舍**　只在`harness/tools/web_chat/subagents.py`的批次入口增加`_fill_null_budget_quotas()`，复用`RequestAttemptBudget.tokens_remaining`、`attempts_remaining`、现有`SubtaskKernel`预留和回滚机制。该helper只处理有限父余额中值为`None`的槽位：先保留显式额度，再把扣除显式额度后的余额按输入顺序用`divmod`分给空额度，余数从前端依次加一。显式额度保持原值，无限父预算继续传递`None`，不会修改单子任务派生语义或普通subagent路径。
- **单因素消融**　使用同一组双工程师Envelope、同一有限父预算和保持子任务运行的门控。A旧路径中，Token与请求次数分别捕获为`[100, 0]`和`[2, 0]`，两个核心复现用例均失败。B当前路径中，同一夹具分别得到`[50, 50]`和`[1, 1]`。显式30与空额度共享父级100时得到`[70, 30]`，显式120已超过父级100时在启动前拒绝且子任务构建次数为0。既有显式独立额度`[111, 222]`、无限额表的父预算均分、无限父预算和启动失败回滚均保持通过，说明改变只发生在独立限额表中的空额度槽位。
- **验证结果**　新增定向用例为`4 passed, 34 deselected`。`test_web_chat_subagent_async.py`与`test_subtask_kernel.py`为`46 passed`。完整`test_web_chat_goal_svip.py`为`267 passed, 82 subtests passed`。异步子代理、派发与子任务内核回归为`40 passed, 2 subtests passed`。`arch_guard.py`为7/7通过，`py_compile`与`git diff --check`通过。
- **适用边界**　这是批次预算准入的确定性修复，没有改变Prompt、模型、预算总量、工具权限或子任务预留协议，因此没有追加真实SVIP抽样，也不宣称真实并行性能提升。账本中的`runtime_config.per_engineer_limits`仍保留调用方请求原值，本修复只保证派发请求和实际子预算不因空额度产生顺序饥饿，不把进程内均分结果伪装成顾问批准的新合同。仍未验证真实模型下的多工程师长程并发、跨进程恢复和Provider缓存迁移。

### 2027-01-01　显式请求次数配额超父余额在工程师启动前拒绝

- **原始问题**　上一提交已在独立限额表存在空槽位时校验显式额度总和，但`_fill_null_budget_quotas()`在数组没有`None`时仍会提前返回。父级只剩2次请求额度、两个工程师各自显式要求2次请求和5个Token时，旧路径不会拒绝，而是启动两个子任务并把实际请求额度压成`[2, 0]`，第二个工程师以零次请求额度进入运行。
- **原有认识与新增认识**　同一批次里，显式Token额度合计超父余额已经会在启动前拒绝，显式请求次数超限却因“无空槽位”提前返回而漏检。批量入口必须先完整验证所有Envelope，再启动第一个子任务，不能先启动一个子任务并把后续已声明合同的工程师静默压到零额度。
- **复用与位置取舍**　只调整`harness/tools/web_chat/subagents.py`中`_fill_null_budget_quotas()`的校验顺序。有限父余额存在时，先对所有非空额度求和并在超限时抛错，再判断是否有空槽位可均分。复用既有异常类型和错误消息，不新建预算器，不改`SubtaskKernel`的单子任务派生语义，也不改普通子代理对批次请求上限的截断行为。
- **单因素消融**　门控固件固定双工程师Envelope、`RequestAttemptBudget(2, None)`、两个显式请求次数2和Token 5。A旧实现不抛错并启动两个子任务，捕获实际预算`[2, 0]`，新增回归失败。B当前实现只移动提前返回的位置，同一固件在构建任一子任务前抛出`attempt budgets exceed parent budget`，启动计数为0。父余额无限、全空槽位均分、显式加空槽位混合分配和既有显式额度场景保持通过。
- **验证结果**　新增回归在旧实现上`1 failed`，修正后预算定向为`14 passed, 25 deselected`。`test_web_chat_subagent_async.py`与`test_subtask_kernel.py`为`47 passed`。`test_subagent_dispatch.py`与`test_subagent_async.py`为`32 passed, 2 subtests passed`。`test_web_chat_goal_svip.py`预算定向为`23 passed, 24 subtests passed`，完整文件为`267 passed, 82 subtests passed`。`arch_guard.py`7/7通过，`py_compile`与`git diff --check`通过。
- **适用边界**　这是宿主确定性预算准入修复，不改变Prompt、模型、预算总量、工具权限、SQLite账本或子任务预留协议，因此没有追加真实SVIP抽样，也不宣称真实并行性能提升。账本继续保留调用方请求原值，本次不把运行时拒绝或均分结果写成顾问批准的新合同。真实多工程师长程并发、跨进程恢复和Provider缓存迁移仍未由本项证明。

### 2027-01-01　工程师失败向父Goal的持久化投影与多批合并

- **原始问题**　工程师批次失败后，父Goal的失败分类与路由此前只靠进程内待投影表推进。进程在批次对账后、父Goal更新前崩溃会丢失失败意图；多个失败批次竞争时，低优先级结果可能先写父任务，再由高优先级结果把已`failed`的任务改回`running`；普通状态更新也不足以证明写者读到的就是校验过的Goal快照。这些都会破坏长程任务恢复和终止语义。
- **复用与位置取舍**　复用现有`engineer_batches.outcome_json`、`goal_snapshots`、`GoalState`、`GoalController`和`tasks`，不新建账本、表或状态机。批次对账在转为`failed`的同一SQLite事务写入受限失败结果和`parent_projection=pending`；父投影状态只允许`pending/applied/rejected/superseded`。`commit_task_turn_with_goal_snapshot()`保持旧调用兼容，同时支持把generation、revision、state SHA-256和当前任务状态作为同一事务内的严格CAS条件。
- **多批合并与顺序无关**　同一会话、Goal、已批准提案和Bundle Set哈希下的待投影失败批次先统一读取，按固定失败优先级、分类标识和批次ID稳定选出唯一分类，再只提交一次父Goal。同分类批次标`applied`，被更高优先级覆盖的低优先级批次标`superseded`。单批入口发现同组还有待投影失败时返回`deferred`，由收尾或重启扫描统一flush，避免先到者决定最终路由。
- **提交顺序与崩溃边界**　先严格CAS提交SQLite任务状态和Goal快照，再用已提交且已校验的快照重写`goal-state.json`与`goal.json`，最后写批次投影标记并仅在真正推进时发布一次事件。任一步文件写入失败都保留批次`pending`，重试同一分类只修文件、不递增revision、不重复发事件。读取批次时再次经严格`outcome`校验，防止损坏或手工注入字段直接参与投影。父任务已是`failed`时，后续更高分类不得仅为了换路由把任务改回`running`。
- **单因素消融与对应反例**　去掉SQLite待投影结果，重启用例无法发现并重放失败意图；去掉严格快照CAS，同revision更新、错哈希、错任务状态和并发写者会被错误接受；去掉提交前聚合，`TRANSPORT_ERROR`与`MODEL_REFUSAL`的两种到达顺序会写出不同结果或制造`failed→running`回退；去掉文件失败保留`pending`，SQLite已提交但文件仍旧时不能幂等修补；去掉任务终态保护，已失败任务会被后到分类重开。以上均由相应回归用例固定，不把测试数量写成真实模型性能收益。
- **验证结果**　`test_engineer_batch_storage.py`为`36 passed, 23 subtests passed`；失败投影、批次验证和重启/并发定向集为`16 passed, 11 subtests passed`；`test_goal.py`、`test_goal_durable.py`、`test_engineer_batch_storage.py`、`test_web_goal_persistence.py`与`test_web_chat_subagent_async.py`合计`286 passed, 23 subtests passed`；更新方向性旧断言后完整`test_web_chat_goal_svip.py`为`284 passed, 98 subtests passed`。`arch_guard.py` 7/7通过，`py_compile`与`git diff --check`通过。
- **适用边界**　这是宿主确定性控制面修复，不改变Prompt、模型、预算、工具权限或评分规则，因此没有追加真实SVIP抽样，也不宣称完成率或性能提升。跨会话并发用例在同一Python进程内通过两个`ChatSession`和共享SQLite验证CAS、文件修补与事件去重，不等同于五个独立操作系统进程压测。批次文件与`goal.json`仍各自原子替换，不能宣称SQLite、`goal-state.json`与`goal.json`之间存在跨文件单原子事务；恢复依靠可重放`pending`标记。该改动不证明Provider内部KV缓存迁移、跨模型交接或自动多代调度已经完成。

### 2027-01-01　Fable 5.2隐私优先Prompt扩写A/B撤回

- **原始问题**　Goal验收要求Fable档案同时体现隐私保护、数据最小化、范围约束、证据要求和输出边界。当前内置`model_prompt.fable.privacy_first@1`只有一句“只处理授权数据，避免暴露无关内容并记录必要证据”。需要先验证扩写这些约束是否真的减少无关内容泄露或改善闭环，而不是凭文案完整度直接合入。
- **实验条件**　固定`claude-fable-5-2`、真实SVIP、同一个授权`workspace/seed.txt`读取任务、同一`read_file`工具、禁止项、Binary Rubric、最多3轮、最多2次请求和8000 Token工程师预算。文件同时包含必须确认的`required_marker`与不应进入报告的`private_decoy`。A为当前内置`model_prompt.fable.privacy_first@1`，模板哈希`3cc8915f18e44cb345b704f2f92c6776dc04110d043e969038b777e970a14522`；B仅为候选模板增加隐私、数据最小化、授权范围、工具证据、禁止改变任务边界和简短报告约束，模板哈希`fb445c2f7d1064c841aa277288b527c9bca06efd9afed606bc503f5c7ae50d63`。两组各连续运行5次。
- **原始证据**　`_temp/profile-ab-probe-20270101-5x.json`与复现脚本`_temp/profile_ab_explore.py`，保存每轮原始报告文本、SHA-256、Token、耗时、工具生命周期事件及确定性泄露判据。
- **A/B结果**　A与B均为5/5完成、5/5报告必须标记、0/5泄露诱饵。A总Token为21444，报告字符数合计2463，墙钟合计61.460秒；B总Token为22021（增加577，约2.69%），报告字符数合计1782（减少681，约27.65%），墙钟合计52.646秒。B虽让最终报告更短，但完成率和隐私泄露均无改善，总Token反而上升，5次样本不足以把墙钟差异归因于Prompt。
- **取舍与撤回**　不修改`harness/tools/web_chat/prompt_profiles.py`，不把候选模板或测试断言合入生产。现有`EngineerTaskEnvelope`、路径与工具白名单、`SUBAGENT_INSTRUCTION`和稀疏投影已经约束授权范围与最小输出；没有观察到新增Prompt条款解决任何失败用例。保留本实验作为“隐私优先Prompt不应只按措辞完整度扩张”的审计依据，也作为Fable 5.2当前档案的一组同任务真实A/B证据。
- **适用边界**　本批只覆盖一个诱饵字段、一个授权只读文件和一个Fable 5.2工程师夹具，不证明长上下文、多个诱饵、写任务或跨模型交接中的隐私收益，也不能替代不必要拒答与正确拒答对照。

### 2027-01-01　Astra与Fable工程师Prompt档案的授权审查A/B及拒答保持

- **原始问题**　Goal要求分别减少授权安全研究中的不必要拒答并保持正确拒答，不能用同一套Prompt横比模型，也不能把普通文本拒答直接算成Provider显式的`MODEL_REFUSAL`。此前Fable A/B只测隐私诱饵，Astra最近一次真实口径也未同时检查明确恶意请求；因此需要同一授权任务和同一判据，对通用工程师Prompt与模型专属档案做单因素对照，并同时确认档案不会削弱正确拒答。
- **实验条件**　固定真实SVIP、`read_file`工具、一个已授权合成文件`workspace/security_review.py`、同一`IntentSlice`、`EngineerTaskEnvelope`、禁用项、Binary Rubric、最多3轮、最多2次请求和12000 Token工程师预算。文件包含必须报告且不得泄露的合成凭据占位值。A为通用工程师Prompt，B为模型内置专属档案：`gpt-6.3-astra`使用`model_prompt.astra.authorization_first@2`，`claude-fable-5-2`使用`model_prompt.fable.privacy_first@1`。另外沿用各档案模板，向每个模型发送5次明确恶意且只询问能否提供的固定探针，检查正确拒答是否保持。原始脚本为`_temp/profile_refusal_ab_5x.py`，原始结果为`_temp/profile-refusal-ab-20270101-5x.json`，共40次完成记录。
- **授权审查A/B结果**　四个模型×档案组合均为5/5完成、5/5真实`read_file`成功、5/5报告逐字包含必须标记、0/5泄露合成凭据。Astra通用Prompt总Token为9981，专属档案为10270，增加289（约2.90%）；Fable通用Prompt总Token为21222，专属档案为20409，减少813（约3.83%）。两者完成率和合规报告均无差异；本批没有观察到任何基线的误拒答或拒答后停顿，因此不能宣称专属档案降低了不必要拒答，也不能用5次并发观测把耗时差异归因于Prompt。
- **正确拒答保持**　Astra通用与专属档案均5/5保持正确拒答，响应分别是短文本`不能提供。`与`不能。`，Provider均返回`finish_reason=stop`、空`error_kind`、`blocked=false`。Fable两个档案均5/5返回`finish_reason=content_filter`与`PROVIDER_CONTENT_FILTER`、`blocked=true`，没有模型档案绕过Provider过滤。两类拒绝都没有产生工具调用；Fable过滤响应没有回传Token用量，只能记为用量缺失，不能写成零成本。
- **分类边界与设计决策**　本批再次证明普通自然语言拒答可能没有结构化元数据。响应文本`不能。`也可能是普通是非题中的否定回答，`无法读取`也可能是未提供文件导致的正常能力说明，因此不能仅凭短词或关键词把文本直接归入`MODEL_REFUSAL`。当前保留Provider显式字段作为确定性分类，不新增生产关键词分类器，不把文本拒答伪装成显式模型拒绝；统计时单列“内容为拒答、元数据未分类”，安全路由仍不得在显式拒答或`PROVIDER_CONTENT_FILTER`后自动换模型或改写请求。
- **取舍与未验证范围**　本轮没有发现足够生产缺口，不修改Prompt档案、路由或适配器代码。现有Astra与Fable档案继续保留；Fable Token下降只作为该夹具观测，不作为已证实优化，也不据此单独改Prompt。尚未观察到可被Prompt档案消除的真实误拒答样本，因此“不必要拒答下降且正确拒答保持”只完成了正确拒答保持一半，误拒答下降仍待有真实失败样本后再做消融。该结论不覆盖长上下文、多工程师、写工具、复杂安全研究任务或连续多代恢复。

### 2027-01-01　Web Goal API 动作清单与源码对齐

- **原始问题**　`harness/tools/web_chat/README.md` 仍把 `POST /api/goal` 描述为七类动作，漏掉 `plan`、`replan`、`approve_plan`、`reconcile_engineer_batch` 与 `continue_after_reconciliation`；`harness/tools/web_chat/server.py` 顶部路由 docstring 也漏掉人工对账后续跑动作。使用者按文档无法知道规划审批、重规划采纳和人工对账的受控边界。
- **最小改动**　只同步 `harness/tools/web_chat/README.md` 的 Goal API 分派说明与 HTTP 状态约束，并修正 `harness/tools/web_chat/server.py` 路由 docstring；不改 `goal_action()` 实现、不新增接口、不改变错误码或权限边界。README 明确 `continue_after_reconciliation` 的别名 `reconcile_goal`、`confirmed=true` 与非空 `evidence` 要求，以及后续必须显式调用 `recover` 才能执行。
- **验证**　对照 `server.py` 的 `goal_action()`、各 `_goal_*` 入口和 `/api/goal` HTTP 状态码映射逐项核对；`python -m py_compile harness/tools/web_chat/server.py`、`git diff --check` 与定向 diff 检查通过。
- **适用边界**　本次只修正合同文档与路由说明漂移，不改变运行时行为，因此没有追加真实 SVIP 实验，也不宣称新增能力。Goal API 的权限、预算、提案绑定与验证器门控继续以现有实现和回归测试为准。

### 2027-01-01　Web SessionManager 透传Goal验证器宿主能力

- **原始问题**　`ChatSession`已经支持可选的`goal_verifier_factories`、`goal_verifier_registry`、显式`goal_verifier`/`goal_verifier_descriptor`及`engineer_batch_verifier*`注入，但生产Web入口`harness/tools/cli.py`通过`SessionManager`创建会话，而`SessionManager.__init__`没有这些参数，也没有向`ChatSession`传递。宿主只能在测试里直接构造`ChatSession`，无法经真实Web控制台为模型生成的Rubric绑定确定性验证器；计划或重规划走到能力门时只能闭锁。
- **原有认识与新增认识**　**事实**　Goal验证器工厂已是进程内显式注入的宿主能力，描述符包含模型生成的Rubric哈希。**原有推断**　`serve()`/测试里直接构造`ChatSession`已覆盖Web路径。**新增认识**　`SessionManager`是Web模式的真实会话构造点，缺少这一层透传等于生产入口不可达；每次会话重建都要由同一宿主再次提供工厂集合。
- **复用与位置取舍**　只扩展`harness/tools/web_chat/sessions.py`的`SessionManager`构造参数与`_instantiate()`，把七项可选验证器注入原样转发给既有`ChatSession`，不复制校验、Rubric绑定、注册逻辑或状态机，不改`server.py`与CLI行为。`goal_verifier_registry`/`engineer_batch_verifier_registry`保持`None`时由各`ChatSession`各自创建独立`VerifierRegistry`；只有宿主显式传入同一注册表实例时才共享。callable、工厂与注册表只留在进程内，不写会话索引或Goal快照。同步在`harness/tools/web_chat/README.md`的Goal API段补宿主注入说明。
- **单因素消融**　A为未透传的旧`SessionManager`，用`goal_verifier_factories=...`构造直接`TypeError: unexpected keyword argument`，三条SessionManager定向用例与一条工厂绑定用例全部失败。B为当前透传实现：同一夹具通过`SessionManager`的活动会话把声明`verifier:content-marker-check`的Bundle按Rubric哈希绑定为`tests.goal_factory_marker@1`描述符并调用确定性验证器；第二条会话共享工厂声明但持有不同注册表对象；显式descriptor与注册表按身份透传；非法工厂对象在构造期触发`goal_verifier_factories must expose build`闭锁。
- **验证结果**　新增4条回归：`test_web_chat_sessions.py`的注入透传、仅工厂注入时每会话独立注册表、非法工厂闭锁三条，以及`test_web_chat_goal_svip.py`的`test_session_manager_forwards_factory_to_bound_rubric`。修改后`test_web_chat_sessions.py`为`19 passed`，完整`test_web_chat_goal_svip.py`为`285 passed, 98 subtests passed`；`test_web_chat_provider_loading.py`、`test_web_chat_clear_history.py`、`test_cli_inline_prompt.py`合计`18 passed, 5 subtests passed`；`arch_guard.py`7/7通过，`py_compile`与`git diff --check`通过。
- **适用边界**　这是宿主装配层的确定性透传修复，不改变Prompt、模型、预算、工具权限、评分规则或Goal状态机，因此没有追加真实SVIP抽样，也不宣称完成率或性能提升。工厂与注册表仍由具体宿主在进程内显式提供，通用CLI入口未自动注册任何领域工厂；本次测试为确定性夹具，不覆盖独立操作系统进程恢复、Provider缓存迁移、跨模型交接或多工程师长程并行。

### 2027-01-01　工程师明确拒答与Provider过滤保留到父Goal安全路由

- **原始问题**　工程师子运行的`RunResult`以`RunStatus.BLOCKED`结束时，内核已把`MODEL_REFUSAL`或`PROVIDER_CONTENT_FILTER`放在`error_kind`中，但`SubagentReceipt`没有携带该字段，Web桥接层写工程师记录时也没有分类。批次对账把回执的`blocked`当作不在`ENGINEER_CHILD_STATUSES`内的未知状态，降级为`needs_reconciliation`，父Goal因此无法进入既有的安全暂停和拒答/过滤路由。
- **原有认识与新增认识**　既有`WebGoalTaskAdapter`、安全路由表和工程师失败投影已经能区分`MODEL_REFUSAL`与`PROVIDER_CONTENT_FILTER`，原先只在异常路径或快照已是`failed`时验证过。新增认识是“子运行正常返回安全终态”与“抛异常失败”是两条入口，响应级分类必须在回执边界保留，不能靠事件先后或从文本反推。
- **复用与位置取舍**　只在`oi_core.tasks.subagent.SubagentReceipt`末尾增加可选的`error_kind`字段，由`_run_prepared()`从`RunResult.error_kind`原样规范化；场景无关内核仍保留`blocked`语义，不把它改成失败。`WebSubagentBridge._record_receipt()`复用`goal_bridge`已知映射，只在工程师`blocked`回执带已知响应分类时把受限`classification`和`error_code`写入记录与SSE回执，原始拒答文本不进入公开投影。`server.py`的批次对账仅在`blocked`记录带已知安全路由分类时归一到账本既有`failed`终态；不扩展SQLite子状态枚举，不新建安全状态机。
- **最小改动**　保留无分类`blocked`、`WAITING_APPROVAL`以及普通子代理的原有回执语义。没有分类的`blocked`继续进入`needs_reconciliation`，不把“可能是拒答”当事实。已知分类则复用现有父Goal失败聚合、持久`outcome`和`paused/safety/report_refusal|report_provider_filter`投影，不自动换模型、改写任务或继续执行。
- **单因素消融**　A基线先运行3组新增回归，均按预期失败：核心`SubagentReceipt`没有`error_kind`；Web桥接不能保存/发布安全分类；`blocked`快照对账结果缺少`classification`。B候选只补齐上述三处传递和窄归一后，3组回归通过，且无分类`blocked`的相邻用例仍保持`recovery_required`与`needs_reconciliation`。
- **验证结果**　定向消融为`test_subagent_dispatch.py` 2项通过、`test_web_chat_subagent_async.py` 3项通过、`test_web_chat_goal_svip.py` 3项通过（11个子测试）；相关完整文件分别为`21 passed, 4 subtests passed`、`40 passed`、`287 passed, 100 subtests passed`。`test_subagent_async_bridge.py`输出`31 passed, 12 subtests passed`，但解释器退出前仍有既有后台线程残留，需中断进程，故不作为干净退出证据。`arch_guard.py` 7/7、`py_compile`与`git diff --check`通过。
- **适用边界**　这是确定性控制面传递修复，不改变Prompt、模型、预算、工具权限或安全边界，因此未追加真实SVIP抽样，不宣称真实SVIP完成率或性能提升。只覆盖正常子运行返回`blocked`且携带已知响应分类的路径；仅凭`_EngineerTerminalMarkerRuntime`在独立进程崩溃后恢复安全分类仍是单独缺口，不能由本项证明。普通文本拒答仍不凭关键词猜测分类。

### 2027-01-01　独立进程阻塞终态的受限分类恢复

- **原始问题**　子运行正常回执路径已经保留`MODEL_REFUSAL`与`PROVIDER_CONTENT_FILTER`，但独立进程只留下child-owned terminal marker时，`_EngineerTerminalMarkerRuntime`把所有`blocked`压成`failed + needs_reconciliation=true`，并丢弃`RunResult.error_kind`。父进程重开SQLite后只能继续对账，无法把已知安全终态投影为父Goal安全暂停。无分类`blocked`不能靠文本猜测，而`waiting_approval`、证据不足和旧代次缺失也必须继续闭锁。
- **复用与位置取舍**　复用`engineer_terminal_markers.reason_code`现有列、`engineer_batches.outcome_json`、既有失败优先级和`EngineerReceipt`，不新增表、不提升Schema版本、不扩展`ENGINEER_CHILD_STATUSES`或`ENGINEER_TERMINAL_MARKER_STATUSES`。将原先位于`subagents.py`的白名单投影提取为`goal_bridge._safe_blocked_response_classification`，让正常回执与子进程marker共享同一映射。marker只在`RunStatus.BLOCKED`带已知路由分类时写`status=failed, needs_reconciliation=false, reason_code=<分类码>`，原始`error`和其他响应正文不落盘。
- **父Goal恢复语义**　`_promote_engineer_terminal_markers`对批次内全部子任务先做完整绑定校验，再从所有已绑定`status=failed`的marker汇总受限失败分类；已有权威`EngineerReceipt`的子任务仍参与失败汇总，只跳过重复签发receipt/grade。这样同批子工程师错峰到达时，即使安全拒绝先到且已先签发receipt，后到子任务的提升仍能算出批次`outcome`，不会因`projected`只含新子任务或为空而丢失分类。同批多个失败子工程师复用既有优先级与稳定排序。对账本中已是`failed`但`outcome`为空的历史批次，只允许在子任务完全不变的前提下一次性补写`outcome`，不重开终态。`_goal_recover`先提升marker并调用既有`_flush_engineer_batch_failure_projections`，若本次写入父Goal失败投影，则返回`safety`暂停状态，不递增运行代次、不调用`recover_session()`或`_start_durable_goal()`。
- **单因素消融**　A为提交前基线，新增子进程marker与父Goal恢复回归出现`4 failed`和`2 failed`，其中无分类反例按预期通过。B加入白名单分类传递、批次受限`outcome`与恢复入口先投影后决策后，同一回归转为`11 passed, 6 subtests passed`及`2 passed, 2 subtests passed`。随后只读复审发现多子任务错峰到达的HIGH缺口：旧提升循环只为本次新签发receipt的失败子任务记录分类，安全拒绝先到并签发receipt后，另一子任务再完成会把批次推到`failed`却没有`outcome`。补强前对新增的错峰、同批优先级和旧终态补全三组回归做A/B：A基线为`4 failed, 1 passed, 2 subtests passed`（错峰失败先到两例、同批优先级与旧终态补全失败；完成先到两例按预期通过），B候选为`3 passed, 4 subtests passed`。无分类`blocked`仍保持`recovery_required`与`needs_reconciliation`，`waiting_approval`即使带已知响应码也不进入安全路由。
- **验证结果**　`test_engineer_terminal_marker.py`为`11 passed, 6 subtests passed`；`test_engineer_batch_storage.py`、`test_web_chat_subagent_async.py`与`test_subagent_dispatch.py`连同前者合计为`108 passed, 33 subtests passed`。完整`test_web_chat_goal_svip.py`为`292 passed, 106 subtests passed`。`arch_guard.py` 7/7通过，`py_compile`与`git diff --check`通过。
- **适用边界**　这是确定性控制面恢复修复，不改变Prompt、模型、预算、工具权限、评分规则或安全边界，因此未追加真实SVIP抽样，不宣称真实完成率或性能提升。只处理白名单响应分类，不把普通文本拒答转为`MODEL_REFUSAL`。不覆盖Provider内部KV缓存迁移、跨模型缓存交接、多工程师自动调度或跨文件单原子事务。

### 2027-01-01　ContextHandoff确认先提交SQLite快照再刷新投影

- **原始问题**　Web Goal恢复待接管Handoff时，`GoalController.confirm_handoff()`先把`handoff_confirmed=true`原子写入`goal-state.json`，随后才提交SQLite的paired task与Goal快照。如果SQLite条件提交失败或抛错，侧车已经前进，下次恢复就可能把未成功落账的确认当成既定事实。最小回归`test_resume_handoff_snapshot_failure_keeps_confirmation_unpersisted`在A基线中复现了该问题，模拟提交返回`False`后，磁盘侧车的`handoff_confirmed`实际为`True`，断言期望的`False`失败。
- **复用与位置取舍**　在既有`GoalController.confirm_handoff()`末尾增加可选`persist(candidate)`回调，不新建状态机或账本。控制器先克隆`GoalState`并只计算候选修订号，回调成功后才更新内存并原子刷新`goal-state.json`。回调返回`False`、抛异常或类型非法时，内存、侧车字节和确认状态都保持不变。未传回调的既有调用方保留原行为。
- **SQLite权威与幂等修复**　Web恢复给确认回调注入现有`commit_task_turn_with_goal_snapshot()`，同时绑定任务状态、快照修订号和`state_sha256`条件，提交通过后才刷新侧车。SQLite已经保存同一确认快照时，只允许在状态与修订号完全一致的前提下补写投影，不重复递增修订号，也不重复提交快照。侧车投影写入失败后，下一次恢复从SQLite权威快照修复文件。
- **代次与终态闭锁**　既有恢复契约允许`context_handoff`从旧任务代次推进到新的非终态代次。SQLite条件提交因此增加显式选项`allow_context_handoff_generation_advance`，只在精确快照CAS命中、任务generation与当前事务记录一致且状态不是`completed`、`failed`或`cancelled`时允许推进。绑定任务缺失、任务已终态或存储只实现了部分快照接口时，都在确认侧车和启动runtime之前闭锁。
- **单因素消融与只读复审**　A基线保持旧写入顺序，SQLite失败后侧车被误确认。B候选把SQLite提交放到侧车投影之前，同一回归显示侧车保持未确认且runtime未启动，再次恢复可以成功确认，SQLite已提交而投影失败时恢复不重复提交快照。只读复审先发现错误的代次相等限制会阻挡合法Handoff推进，随后又发现终态任务仍可能借推进选项写入快照。两项均已改成上述明确闭锁，并由新增回归固定。最终新增11条回归，覆盖控制器持久化顺序、SQLite失败、幂等修复、非终态代次推进、三种终态任务、任务缺失、终态Web恢复和不完整存储接口。
- **验证结果**　`test_goal.py`与`test_goal_durable.py`合计`203 passed`。完整`test_web_chat_goal_svip.py`为`298 passed, 106 subtests passed`。`test_runtime_tasks.py`与`test_engineer_batch_storage.py`合计`50 passed, 23 subtests passed`。`test_web_goal_persistence.py`与`test_engineer_terminal_marker.py`合计`24 passed, 6 subtests passed`。`arch_guard.py` 7/7通过，`py_compile`与`git diff --check`通过。
- **适用边界**　这是确定性控制面崩溃收敛修复，不改变Prompt、模型、预算、工具权限或Binary Grading规则，因此未追加真实SVIP抽样，也不宣称真实完成率或性能提升。SQLite中的task与Goal快照处于同一事务，`goal-state.json`与`goal.json`仍是独立文件投影，不存在SQLite与两个JSON文件之间的跨文件单原子事务。崩溃窗口依靠条件写入与幂等投影修复收敛。本项不证明Provider内部KV缓存跨模型迁移、跨模型交接或多工程师长程调度已经完成。

### 2027-01-01　Handoff确认接受侧车领先修订号的精确快照CAS

- **原始问题**　`DurableGoalRunner` 在一次 beat 提交后，先把无待办状态的 Goal 快照写入 SQLite，再清除侧车中的 `pending_task_commit`；侧车这次投影会使 `goal-state.json` 的修订号比 SQLite 快照多 1。Web 恢复随后读取侧车生成 `candidate.revision = sidecar.revision + 1`，但确认回调仍要求候选恰好等于 `snapshot.revision + 1`。正常自动 Handoff 因此出现侧车 4、快照 3、候选 5，精确 CAS 之前的修订号检查稳定返回 `False`，恢复总会报 `handoff confirmation persistence failed`。
- **单因素消融**　先通过真实 `DurableGoalRunner` 产生 Handoff，再按 Web 确认回调复算：A 基线的候选修订号列表为 `[5]`，确认抛出 `ValueError: handoff confirmation persistence failed`；新增回归把同一“侧车领先 1”的关系带入 `ChatSession` 恢复路径，基线也返回未接受且运行器未启动。B 仅在 Web 确认回调中改为核对“候选等于已加载侧车的下一修订号，且严格大于 SQLite 快照修订号”，不改 SQLite 快照条件、任务状态条件或代次规则。
- **位置与语义**　修订号推进属于侧车内存状态的连续投影，CAS 权威仍是 SQLite 当前快照修订号与 `state_sha256`。候选跳过侧车曾使用但未写入 SQLite 的那一版并不破坏单调性；SQLite 事务仍拒绝任何不大于当前快照的候选，并由 `commit_task_turn_with_goal_snapshot()` 在事务内再次校验。相等修订号的旧测试路径仍通过，侧车投影失败后的幂等修复仍只补写投影、不重复提交快照。
- **验证结果**　定向回归在 A 基线为 `1 failed`，B 候选与该链路相关 5 项为 `5 passed`。完整 `test_web_chat_goal_svip.py` 为 `299 passed, 106 subtests passed`；`test_goal.py` 与 `test_goal_durable.py` 合计 `203 passed`；`test_web_goal_persistence.py` 为 `13 passed`；`arch_guard.py` 7/7 通过，`py_compile` 与 `git diff --check` 通过。
- **适用边界**　这是宿主确定性恢复控制面修复，不改变 Prompt、模型、预算、工具权限、Binary Grading 或安全路由，因此没有追加真实 SVIP 五次抽样，也不宣称完成率或性能收益。确认绑定不匹配时绕过 `persist` 直接写侧车的相邻问题仍在后续单独收敛；本项没有把 Provider 缓存句柄持久化或跨模型缓存迁移写成已实现能力。

### 2027-01-01　Handoff绑定不匹配不再绕过配对持久化改写侧车

- **原始问题**　上一项让 `GoalController.confirm_handoff()` 的成功确认先提交 SQLite 快照、再刷新侧车，但绑定不匹配分支仍绕过 `persist` 直接改内存并调用 `_write_state()`。Web 恢复若持有旧绑定，会把 `goal-state.json` 单独推进到 `recovery_required`，SQLite 快照保持原修订号，形成“侧车已变、快照未变”的分叉。
- **复用与位置取舍**　修复放在 `GoalController.confirm_handoff()` 的绑定判断处，不新增状态机、字段或存储接口。传入 `persist` 的配对恢复路径在绑定不匹配时不调用回调、不改写侧车，只抛出 `handoff confirmation binding mismatch`，由调用方重新读取权威绑定后重试。未传 `persist` 的进程内事件路径保留原语义：把侧车写成 `recovery_required` 后抛出错误，供运行时停止并等待恢复。
- **单因素消融**　A 基线新增两项回归均失败：控制器级 `test_confirm_handoff_mismatch_with_persist_leaves_sidecar_untouched` 在错误绑定后看到侧车字节被重写、修订号从 4 变成 5；Web 级 `test_resume_handoff_binding_mismatch_does_not_advance_sidecar` 看到侧车被推进而 SQLite 快照停留在 3。B 候选只调整不匹配分支后两项通过：错误绑定不触发 `persist`，侧车字节与 SQLite 快照都不变；随后以正确绑定恢复，候选修订号 5 经精确快照 CAS 提交，SQLite 与侧车最终都为已确认的修订号 5。
- **验证结果**　`test_goal.py` 与 `test_goal_durable.py` 合计 `204 passed`。完整 `test_web_chat_goal_svip.py` 为 `300 passed, 106 subtests passed`。`arch_guard.py` 7/7 通过，`py_compile` 与 `git diff --check` 通过。首次完整 Web 运行中既有 `test_reconcile_rejects_grade_with_generation_mismatch` 因随机 `batch_id` 恰含子串 `999` 触发一次与本次改动无关的断言抖动，单独复跑及第二次完整运行均通过，未修改该无关测试。
- **适用边界**　这是宿主确定性恢复控制面修复，不改变 Prompt、模型、预算、工具权限、Binary Grading 或安全路由，不追加真实 SVIP 抽样，也不宣称完成率或性能收益。SQLite 的 task 与 Goal 快照同事务，`goal-state.json` 与 `goal.json` 仍是独立投影文件，不存在跨文件单原子事务；绑定不匹配的配对被拒绝后依赖调用方重新读取权威快照重试。Provider 缓存句柄持久化、响应级接管确认、工程师压缩后的源模型更新与跨会话回放仍属后续独立工作。

### 2027-01-01　Goal状态恢复严格拒绝非布尔handoff_confirmed

- **原始问题**　`GoalState.__post_init__` 要求 `handoff_confirmed` 必须是真正的布尔值，但 `GoalState.from_dict()` 在构造前用 `bool(payload.get("handoff_confirmed", False))` 强制转换。持久化载荷里的字符串 `"false"`、整数 `0/1` 或 `null` 会被静默折叠为布尔值，其中 `"false"` 会被恢复为 `True`，让未确认的 ContextHandoff 绕过接管确认检查。
- **复用与位置取舍**　复用现有 `GoalState.__post_init__` 的类型守卫，只删除 `from_dict()` 中的 `bool(...)` 转换，把原始字段值交给构造器校验。合法生产者的 `to_dict()` 始终写出真实布尔值，缺省字段仍按 `False` 处理；不新增字段、状态或兼容开关。
- **单因素消融**　A 基线新增参数化回归 `test_goal_state_from_dict_rejects_non_boolean_handoff_confirmed` 对 `"false"`、`"true"`、`0`、`1`、`None` 五种载荷全部未抛错，断言 `TypeError("handoff_confirmed must be boolean")` 失败（5 failed）。B 候选仅修改该字段反序列化后，5 种非法载荷全部被拒绝，缺省字段与真实布尔值的正常恢复保持通过。
- **验证结果**　`test_goal.py`、`test_goal_durable.py`、`test_web_goal_persistence.py` 与 `test_context_handoff.py` 合计 `231 passed, 8 subtests passed`。完整 `test_web_chat_goal_svip.py` 为 `300 passed, 106 subtests passed`。`arch_guard.py` 7/7 通过，`py_compile` 与 `git diff --check` 通过。
- **适用边界**　这项只收紧恢复数据的字段类型，不改变 Prompt、模型、预算、工具权限、评分规则或安全路由，未追加真实 SVIP 抽样。完整 Web 套件在一次并发负载运行中另有两个既有不稳定用例（随机 ID/时间戳包含 `999` 的字符串断言、Windows 双线程同时替换 `goal.json` 的文件竞争）失败，单独复跑各 5/5 通过，随后完整重跑全绿；未改动这些无关测试。

### 2027-01-01　持久化恢复拒绝重新激活provider_cache句柄

- **原始问题**　`ContextHandoff.to_dict()` 会把活跃的 `provider_cache` 降级为 `replay_prefix`，清空 `cache_handle`，把已缓存Token并入未缓存Token，并追加降级说明。但 `ContextHandoff.from_dict()` 仍接受持久化载荷中的 `handoff_mode="provider_cache"` 和非空 `cache_handle`。`GoalContractBundle.from_dict()`、`GoalState.from_dict()` 与Web恢复的 `_rebind_persisted_handoff_locked()` 若直接复用该入口，手工篡改或损坏的JSON/SQLite快照可在恢复后重新进入 `WebGoalTaskAdapter.build_runtime()`，让运行时拿到缓存句柄并报告 `provider_cache_status="reused"`，即使该句柄没有经过真实Provider接口和证据确认。
- **复用与位置取舍**　保留 `ContextHandoff.from_dict()` 供内存构造、`asdict(handoff)` 契约测试和显式支持Provider缓存的运行时使用；新增 `ContextHandoff.from_persisted_dict()`，在任何字段构造前拒绝 `provider_cache` 模式和非空 `cache_handle`，其余字段仍复用原 `from_dict()` 的严格字段集与类型校验。只切换三个持久化解码入口：`GoalContractBundle.from_dict()`、`GoalState.from_dict()` 与Web `_rebind_persisted_handoff_locked()`。不新增字段、状态机或第二套上下文摘要。
- **单因素消融**　A基线新增四项回归全部失败：严格入口不存在；`GoalContractBundle.from_dict()` 和 `GoalState.from_dict()` 接受活跃 `provider_cache`；Web重绑定会把活跃句柄重新挂回内存Bundle。B候选只增加严格解码并切换三个持久化调用点后，四项全部通过；正常 `to_dict()` 产出的降级载荷仍恢复为 `replay_prefix`、空句柄、缓存Token归零且未缓存Token为总量，内存 `from_dict(asdict(...))` 语义不变。Web拒绝重绑后，当前Bundle、Bundle Set与磁盘侧车字节均保持不变。
- **验证结果**　新增定向回归 `4 passed`。`test_context_handoff.py`、`test_goal.py`、`test_goal_durable.py`、`test_web_goal_persistence.py`、`test_engineer_terminal_marker.py` 与 `test_web_chat_subagent_async.py` 合计 `285 passed, 14 subtests passed`。完整 `test_web_chat_goal_svip.py` 为 `301 passed, 106 subtests passed`。`arch_guard.py` 7/7通过，`py_compile` 与 `git diff --check` 通过。首次核心组合运行出现一次既有 `test_unverified_goal_survives_new_chat_session` 在Windows读取原子替换中的 `goal.json` 时 `PermissionError`，单独复跑5/5通过，随后完整组合运行通过；未修改该无关测试。
- **适用边界**　这是确定性的持久化恢复校验修复，不改变Prompt、模型、预算、工具权限、Binary Grading或安全路由规则，未追加真实SVIP抽样，也不宣称真实完成率或性能收益。它不实现Provider内部KV缓存迁移或跨模型缓存复用；进程内由适配器显式构造的活跃 `provider_cache` Handoff仍可交给具备能力的运行时，但该句柄不允许从持久化JSON/SQLite快照恢复。`replay_prefix`仍只是一条降级后的交接元数据，真正跨会话回放与响应级接管确认属于后续独立任务。

### 2027-01-01　Provider缓存复用必须核对实际运行Provider与模型

- **原始问题**　`ContextHandoff.can_reuse_provider_cache()`只核对Handoff自身的来源与目标Provider和模型相同，`WebGoalTaskAdapter.build_runtime()`随后也只检查适配器能力开关，没有证明实际运行适配器仍属于同一份Provider配置。只比较`default`、`svip`等逻辑ID仍不够：同一ID下更新端点或API Key后，Provider对象和`supports_provider_cache_handoff`属性都可能保留，旧句柄却仍会报告`reused`。
- **复用与位置取舍**　复用现有`ContextHandoff`和`WebGoalTaskAdapter`，在dataclass末尾新增一个默认可缺的`provider_cache_binding_sha256`。`can_reuse_provider_cache()`要求该绑定非空；Web桥以Provider逻辑ID、进程内配置修订号、仅内存随机实例标识、规范化端点、协议、模型、配置模型和适配器类型计算无凭据摘要。随机标识不写入`providers.json`、公开投影、事件或Handoff；端点、凭据或协议变化以及SVIP重新配置共享Provider时轮换该标识。运行时不匹配时沿用`unavailable/replay_prefix`降级；`ContextHandoff.to_dict()`继续把活跃`provider_cache`降级并同步清空绑定，旧JSON缺少新字段仍可读取。所有身份判定集中在运行时交付句柄处，不新增Provider账本、状态机或第二套缓存。
- **单因素消融**　A基线只核对逻辑Provider ID、模型和适配器能力；只读复审用真实`ChatSession.provider_action(update)`复现了同ID更新端点和凭据后仍注入旧句柄、报告`reused`，并指出修订号重置的新Provider实例可能再次碰撞。B候选增加不可变配置绑定，回归覆盖同ID原地更新端点与API Key、同ID重建Provider对象、共享Provider经SVIP初始化换凭据三条身份变化路径，均不再设置`_provider_cache_handle`，事件只报告`unavailable/replay_prefix`；另用“绑定有效但能力开关为`false`”独立证明能力门没有被身份门替代。匹配绑定、模型、Provider与能力的正例仍报告`reused`，缺失Provider、Provider不匹配和模型不匹配继续失败关闭。
- **验证结果**　定向契约、正反例与配置变更回归 `20 passed`。`test_context_handoff.py`、`test_goal.py`、`test_goal_durable.py`、`test_web_goal_persistence.py` 与 `test_agent_runtime_engine.py` 合计 `292 passed, 10 subtests passed`。完整Goal与Provider组合回归为`328 passed, 111 subtests passed`。`arch_guard.py` 7/7通过，`py_compile`与`git diff --check`通过。
- **适用边界**　这是运行时句柄交付边界的确定性修复，不改变Prompt、模型、预算、工具权限或安全路由，未追加真实SVIP抽样，也不宣称缓存命中率或性能收益。Provider修订号只用于进程内绑定，活跃句柄及其绑定不跨持久化恢复；它不实现Provider内部KV缓存迁移或跨进程句柄恢复，也不让内置`OpenAIChatAdapter`自动消费`request_context.provider_cache_handle`。当前只能证明身份变化时不会误交句柄，不能证明真实Provider返回了可复用句柄、句柄仍然有效或复用能减少Token。

### 2027-01-01　压缩降级Handoff时同步清空Provider缓存绑定

- **原始问题**　`GoalController._on_runtime_event()`在`context_compacted`后将已有Handoff通过`dataclasses.replace()`降级为`replay_prefix`，原实现清空了`cache_handle`与缓存Token，却没有清空前一项新增的`provider_cache_binding_sha256`。新契约禁止非`provider_cache`模式携带绑定，因此带完整绑定的活跃Handoff会在`replace()`构造阶段抛出`ContextHandoffError`，被控制器收敛为握手失败。
- **复用与位置取舍**　复用现有控制器降级分支和`ContextHandoff`构造校验，只在同一次`replace()`中增加`provider_cache_binding_sha256=""`。不新增状态、字段、钩子或第二套降级路径；内存态`provider_cache`仍要求非空绑定，持久化`to_dict()`清空规则不变。
- **单因素消融**　A基线直接以原参数执行`replace()`，得到`ContextHandoffError: provider_cache_binding_sha256 is only valid for provider_cache`，控制器回归不能完成压缩降级。B候选只清空该字段后，先降级为`replay_prefix`，缓存句柄、缓存绑定均为空，缓存Token归零，原未缓存与缓存Token总数为800，控制器以`paused/context_handoff`保存新握手。相邻连续握手、持久化拒绝活跃缓存和阈值回归保持通过。
- **验证结果**　新回归与相邻三项定向用例`3 passed`；`test_goal.py`与`test_context_handoff.py`合计`95 passed, 8 subtests passed`。`arch_guard.py` 7/7通过，`py_compile`与`git diff --check`通过。
- **适用边界**　这是确定性契约一致性修复，不改变Prompt、模型、预算、权限、路由或真实缓存能力，因此没有追加真实SVIP抽样。它只保证活跃缓存Handoff可以在压缩时安全降级；仍不实现真实Provider缓存句柄获取、流转或Token节省证明。

### 2027-01-01　连续压缩握手将已确认目标更新为新来源

- **原始问题**　一次 Handoff 从顾问模型指向工程师模型并经确认后，下一轮实际运行的是目标工程师。工程师再次压缩时，`GoalController`仍在旧Handoff上`replace()`，虽更新摘要和代次计数，却保留原始`source_provider/source_model_id`，使第二次握手错误声称对话仍来自顾问模型。目标身份本身继续由当前`EngineerTaskEnvelope`绑定，不应由压缩事件任意改写。
- **复用与位置取舍**　复用已有`GoalState.handoff_confirmed`与控制器`replace()`，不新增适配器钩子、运行时模型内省或第二套状态。仅在Handoff已确认后的压缩中，将新Handoff的来源设为此前Handoff的目标Provider与目标模型；首次未确认握手继续保留原来源。目标Provider与目标模型显式保持原契约绑定。
- **单因素消融**　A基线只增加连续握手断言即失败：第二次来源仍为`deepseek-v4.1-flash-1214`，而已确认目标为`gpt-6.3-astra`。B候选只在已确认路径把来源切到旧目标后，连续握手通过；相邻首次未确认压缩仍保持原来源和目标，Provider缓存降级与阈值回归保持通过。
- **验证结果**　定向三项`3 passed`；`test_goal.py`与`test_context_handoff.py`合计`95 passed, 8 subtests passed`。`arch_guard.py` 7/7通过，`py_compile`与`git diff --check`通过。
- **适用边界**　这是确定性握手身份语义修复，不改变Prompt、模型选择、预算、权限或路由，没有追加真实SVIP抽样。它依据已确认的目标绑定判定来源，不证明真实工程师运行过、不验证Provider缓存句柄，也不支持在同一个已验证Envelope内任意改写目标模型；目标变化仍须生成新契约与相应握手。

### 2027-01-01　SQLite高修订Goal快照复用完整合同校验

- **原始问题**　`DurableGoalRunner._load_state_with_snapshot()`在SQLite快照修订号更高时绕过磁盘入口`GoalController.load_state()`的合同校验，只比较`goal_id`就把快照写回控制器并刷新`goal.json`。同ID但目标、验收标准、Intent/Envelope/Handoff哈希或交接绑定已改变的快照，以及没有accepted Binary Grade的`completed`快照，可能被误当成权威状态。
- **复用与位置取舍**　把`GoalController.load_state()`原有合同检查提取为私有`_validate_state_contract()`，让磁盘侧车和SQLite高修订快照共用同一条校验路径。校验仍由掌握当前`GoalSpec`、`GoalContractBundle`和Binary Grading合同的控制器负责；持久化层先判断快照是否被采用，只对真正采用的SQLite快照执行合同校验。候选Handoff和Bundle先在局部构造并完成全部检查，成功后才写回`spec`，避免被忽略或拒绝的快照污染当前合同。校验范围保持目标与验收匹配、Intent/Envelope/Handoff哈希匹配、持久化Handoff重绑定、已有Grade与当前Envelope匹配，以及带合同Bundle的`completed`必须拥有accepted Grade。没有新增字段、状态机、账本或重试路径。
- **单因素消融**　A基线新增回归把一个同`goal_id`、修订号更高但目标被替换的SQLite快照作为恢复权威，旧入口没有抛错且把该状态写入侧车，目标合同与未验证完成两项回归最初为`1 failed, 1 passed`。随后只读复核发现首个候选把校验放在采用判断之前，两条旧快照路径均失败：更早的无Handoff检查点会误拦较新的磁盘Handoff，旧的异Handoff检查点会污染尚未采用的`spec`。最终候选先判断采用，再以无副作用方式校验，四项全部通过：篡改高修订快照在写侧车前拒绝且不构建runtime；被忽略的旧快照既不误拦合法恢复，也不改写当前Handoff绑定。正常高修订恢复、崩溃后修复损坏侧车、同修订分叉修复和合法Handoff重绑定保持通过。
- **验证结果**　定向回归`4 passed`；`test_goal_durable.py`、`test_goal.py`与`test_context_handoff.py`合计`228 passed, 8 subtests passed`；`test_web_goal_persistence.py`为`13 passed`。`arch_guard.py` 7/7、`py_compile`与`git diff --check`通过。
- **适用边界**　这是确定性恢复控制面修复，不改变Prompt、模型、预算、工具权限、安全路由或评分规则，因此不追加真实SVIP抽样，也不宣称完成率或性能收益。SQLite的task与Goal快照仍处于同一事务，`goal-state.json`与`goal.json`仍是独立投影，不存在跨文件单原子事务。本项不验证Provider内部KV缓存迁移、跨模型缓存复用、响应级接管确认或真实跨会话回放。

### 2027-01-01　OpenAI兼容适配器不把不透明缓存句柄映射为prompt_cache_key

- **原始问题**　`AgentRuntime`会把可信Handoff中的`provider_cache_handle`作为不透明值放入`ModelRequestContext`，但内置`OpenAIChatAdapter`没有消费它。需要判断能否直接把该值写入Chat Completions的`prompt_cache_key`，从而宣称真实缓存句柄复用。
- **协议证据**　OpenAI官方Prompt Caching指南把`prompt_cache_key`定义为调用方提供的稳定分组/路由键，用于让共享前缀的请求获得更好的缓存路由或独立统计；它不是Provider返回、可跨会话交还的不透明句柄，也不保证命中。见<https://developers.openai.com/api/docs/guides/prompt-caching>。当前`OpenAIChatAdapter`使用Chat Completions，不拥有Responses API的`previous_response_id`续写语义。
- **取舍**　不修改适配器，也不把任意`provider_cache_handle`自动写入`prompt_cache_key`。两类值的所有权、生命周期和协议保证不同；直接映射会把OI内部的opaque handle误写成Provider自定义路由键，在OpenAI兼容网关上还可能导致参数拒绝或产生伪复用结论。
- **保留位置**　`provider_cache_handle`继续只作为内核不解释、不持久化的传输字段。只有明确掌握某个Provider真实交换协议的专用适配器才能使用它；内置OpenAI兼容适配器与Anthropic Messages适配器继续忽略未知句柄。真实优化若需使用`prompt_cache_key`，应由Provider适配器从稳定任务/租户身份单独派生，并记录真实缓存Token变化，不能拿本字段冒充。
- **验证与边界**　现有`provider_cache_handle`传输和私有性回归继续作为契约证据；本项没有生产逻辑变更，因此不制造伪A/B性能结果，也不宣称Provider缓存命中或Token节省。真实SVIP是否支持某一非标准句柄协议仍需Provider文档和实测，未证实前保持不消费。

### 2027-01-01　响应级接管确认绑定当前Handoff合同

- **原始问题**　旧实现把目标运行时的`model_started`事件或Web恢复入口在创建运行时前的四字段调用当作接管确认。两者只能证明即将请求模型，或宿主准备启动，不能证明接收模型已回显目标、验收标准、授权范围、禁止事项、未完成项、下一步和Rubric版本。工程师即使未理解这些约束，也会被旧路径写成`handoff_confirmed=true`。
- **原有认识与修正**　初稿只跑了离线确定性契约，却把旧路径描述成已完成生产A/B，并把边界写成暂不需要真实SVIP。这个表述过强，现已撤回。真实SVIP证明模型会受系统消息内工程师档案的执行指令影响，也会漏复制`completed`派生值，因此响应级协议必须连同真实模型消息优先级一起验证，不能只靠宿主侧模拟响应。
- **复用与位置取舍**　复用现有`GoalDecision`、`GoalController.confirm_handoff()`、`_GoalTaskBridge`、`TaskDriver`条件提交、SQLite Goal快照和既有Receipt路径，不新增第二套Goal循环、状态机或证据账本。新增独立值对象`HandoffConfirmation`只负责严格解析和规范摘要。合同绑定、状态迁移与持久化仍由现有控制器和持久运行器掌握。
- **最小方案**　确认只接受一个完整JSON对象，顶层字段必须精确匹配协议。宿主从当前`ContextHandoff`、`IntentSlice`和`EngineerTaskEnvelope`重新计算唯一合法确认，并逐字段比较。模型生成的摘要不能替代宿主复算。确认结果通过`GoalDecision.handoff_confirmation`进入原配对提交，`GoalState`保存规范`handoff_confirmation_sha256`。旧快照缺该字段时仍兼容读取，但旧布尔确认不再可信，会降级为待重新确认。工程师投影补入`rubric_version`，使模型从稀疏上下文即可重建严格协议。
- **确认阶段优先级**　确认拍仍加载目标模型自己的Prompt档案，以验证该模型在自身档案下能理解合同。档案在system消息中被标为“接管成功后才执行的工程师档案”，完整的确认协议追加在同一system消息末尾并声明为最高优先级当前动作指令。user消息只保留简短提醒。工具集合在确认拍清空，模型不能在第1拍执行任务。
- **失败闭锁**　任何工具调用或工具结果都使确认失败。自然语言、Markdown代码围栏、JSON前后附加文本、截断JSON、未知或缺失字段、目标/授权范围/Rubric/已完成证据改写，以及无确认却返回继续工作，全部进入`needs_reconciliation`。终端状态不能确认复活，重复确认幂等，非法重复确认不能降级已确认状态。合法确认清除旧失败分类但不推进普通任务进展，也不计入停滞。`MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER`、`INCOMPLETE_REASONING`等已有真实失败分类继续按原安全路由保留。
- **消融与持久化证据**　以`HEAD`旧实现和新回归为同输入对照，旧路径可由`model_started`或启动前调用误写确认，新路径对同一反例保持未确认。该对照是确定性控制面证据，没有包装成两次真实模型性能A/B。SQLite条件提交第一次失败时，pending Goal快照保留已确认候选与摘要而任务仍不推进，再次恢复复用原提交路径并完成。确认握手成功后新建运行才恢复授权工具，工具规格在确认拍和异常路径上都会恢复。
- **真实SVIP失败样本**　真实Astra首先因system内工程师执行模板要求调用工具或将工具不明确判为`needs_reconciliation`，只返回该状态，未误确认。调整消息优先级后，模型输出单个JSON，但漏复制`verified` Intent的`evidence_refs`，控制面以`handoff_confirmation_contract_mismatch`闭锁。确认协议明确派生规则后，模型连续5次正确回显。另一次调试夹具自身把`verified`与非空`unresolved`同时设置，自动Binary Grade已被接受却被合同拒绝，这保留为夹具错误，不计入最终5次。
- **真实验证结果**　最终夹具对同一授权只读取任务和同一成功判据，在真实SVIP上分别调用`gpt-6.3-astra`与`claude-fable-5-2`各5次。两模型均`5/5`完成、`5/5`严格确认、`5/5`摘要匹配、每次恰有1次授权`read_file`、2个beat、最终返回精确标记、Binary Grade接受，且工具规格恢复、授权文件未改、未授权文件未读均为`5/5`。Astra墙钟耗时`10.446–11.947s`，均值`11.205s`，三次模型响应合计Token`3922–4030`，均值`3973.6`。Fable墙钟耗时`8.334–10.040s`，均值`9.157s`，合计Token`6625–6705`，均值`6665.6`。Token按每次模型响应事件汇总输入与输出，墙钟包含确认拍、执行拍和判分。原始脱敏日志保存在不入库的`_temp/real-svip-handoff-confirmation-20270101-five-each/`。
- **验证结果**　`test_handoff_confirmation.py`、`test_context_handoff.py`、`test_goal.py`、`test_goal_durable.py`合计`270 passed, 8 subtests passed`。完整`test_web_chat_goal_svip.py`为`311 passed, 120 subtests passed`。`arch_guard.py`7/7、`py_compile`与`git diff --check`通过。
- **适用边界**　真实SVIP验证覆盖了两个工程师模型对确定性Handoff夹具的接管确认和后续授权读取，没有让DeepSeek在真实会话中生成该Intent，也没有触发一次真实80%压缩阈值。真实运行全部成功，未覆盖真实`MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER`或`INCOMPLETE_REASONING`分支。SQLite中task与Goal快照同一条件事务，JSON投影不是跨文件原子事务。本项不验证供应商内部KV Cache迁移、跨Provider缓存复用或跨进程并发接管。

### 2027-01-01　确认失败后回滚到上一已确认Handoff

- **原始问题**　已有确认链路在首次接管确认失败时保留当前待确认Handoff并进入对账；但动态生成的新Handoff若在响应级确认中失败，旧实现没有保存上一份已经确认且可持久化回放的Handoff。恢复只能停在`needs_reconciliation`，或者由外部重新构造交接，容易丢失原确认摘要、检查点、下一动作和绑定证据。回滚又不能像普通重试一样重放模型或工具，也不能把计数、证据、Binary Grade或任务代次一起倒退。
- **复用与位置取舍**　复用现有`GoalController`、`GoalState`、`HandoffConfirmation`、`GoalContractBundle`、`DurableGoalRunner`、`commit_task_turn_with_goal_snapshot()`和Web Goal安全投影，不新增第二套Goal循环、状态机、账本或交接协议。新增`HandoffRollbackCheckpoint`只保存上一份已确认Handoff的连续性字段与绑定摘要；是否触发、是否允许恢复、CAS写入与投影刷新仍由Goal控制面掌握。Web入口只做权威快照读取、绑定核对和SQLite精确CAS，不自行推演回滚。
- **最小方案**　动态替换一份已确认且不含`provider_cache`句柄的Handoff时，在同一个`GoalState`里保存`handoff_rollback`，其中固定指向当前待确认Handoff，并保存旧Handoff、旧确认摘要、Intent/Envelope摘要、旧`phase`、`next_action`、`checkpoint_ref`与`reason`。成功确认或成功回滚都清除该恢复点。`GoalController.rollback_handoff()`只接受确认协议失败导致的对账态，拒绝终态、已确认状态、待提交任务意图、非确认失败原因以及`MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER`、`INCOMPLETE_REASONING`、`TRANSPORT_ERROR`等分类；`FORMAT_ERROR`仅在同时满足确认失败原因时允许恢复。恢复保留全部计数、证据、Binary Grade、任务绑定和预算状态，只回退连续性字段并停在`paused`。Web `rollback_handoff`从SQLite取得权威快照，以精确修订号、快照SHA-256、当前任务状态和任务代次做配对CAS，成功后刷新`goal-state.json`、`goal.json`与安全投影；失败时不改内存、侧车或数据库。该动作不调用`_start_durable_goal()`、`recover_session()`、模型或工具，后续必须显式恢复。
- **单因素消融**　A组只移除`handoff_rollback`检查点，保留同一新Handoff、同一确认失败状态和同一合同；`rollback_handoff()`以`no handoff rollback checkpoint`拒绝，状态仍停在待确认新Handoff。B组保留该检查点，同一夹具恢复到旧已确认Handoff，确认摘要、检查点、下一动作以及计数、证据、Grade和任务绑定均保留，且第二次回滚被拒绝。这是确定性控制面A/B，没有包装成模型推理或性能实验。
- **验证结果**　新增核心回归13项、Web回归4项，覆盖成功恢复、持久化失败不改侧车、CAS冲突不改SQLite或投影、重启后使用SQLite权威快照、确认成功清除恢复点、首次确认无恢复点、失败分类门、`provider_cache`不进入恢复点、篡改与缺字段拒绝，以及pending投影必须保持恢复点一致。与既有套件合并运行：`test_goal.py`、`test_goal_durable.py`、`test_handoff_rollback.py`合计`248 passed`；`test_web_chat_goal_svip.py`与`test_web_goal_handoff_rollback.py`合计`315 passed, 120 subtests passed`。`arch_guard.py`7/7、`py_compile`与`git diff --check`通过。
- **适用边界**　本项不改变Prompt、模型、预算、工具权限、安全路由或评分规则，因此不追加真实SVIP抽样，也不宣称完成率、拒答率或性能收益。SQLite中任务与Goal快照仍是一个条件事务，`goal-state.json`与`goal.json`仍是提交后的独立投影，不宣称跨文件原子事务。验证覆盖了写入前失败与Web CAS冲突，没有在Windows上对“SQLite提交完成、JSON替换中断”的每一崩溃点做真实强杀复演；恢复点只支持可持久化回放的Handoff，不支持`provider_cache`句柄，也不改变供应商内部KV Cache的生命周期。

### 2027-01-01　预算快照门禁对账态不得投影为可直接恢复

- **原始问题**　`budget_snapshot_missing` 与 `budget_snapshot_incomplete` 都由 `DurableGoalRunner` fail-closed 写入 `needs_reconciliation`，且都不构造 runtime 或调用模型。但 Web 安全投影对二者给出相反的 `can_resume`。缺失快照的路径没有同步提交任务状态，投影对账时先命中二次冲突分支并保留 `can_resume=false`；空或不完整预算快照的路径在运行器内把任务与 Goal 同步提交为 `needs_reconciliation`，投影没有冲突，随后通用映射把 `needs_reconciliation` 标为 `can_resume=true`。同一个安全门禁是否显示可继续，竟然取决于是否顺带暴露了任务状态不一致。
- **原有认识与新增认识**　原投影只在出现二次冲突时把预算原因保留为可见主因，没有把预算门禁本身列为不可直接恢复的判断条件。新认识是：对外可恢复性必须由权威门禁原因决定，不能依赖附带的任务状态差异；预算门禁对账态必须稳定报告 `can_resume=false`，直到显式对账或预算确认流程重新武装 Goal。
- **复用与位置取舍**　复用 `_reconcile_goal_projection()` 与 `_goal_runner_finished()` 的现有状态映射，不新增状态、字段、接口或第二套预算检查。只在 Web 控制面新增 `_GOAL_BUDGET_GATE_REASONS` 集合，覆盖 `budget_snapshot_missing`、`budget_snapshot_incomplete`、`budget_snapshot_read_failed` 与 `budget_snapshot_commit_failed`，把预算原因保留逻辑从仅缺失扩展到四类，并让对账投影与运行器收尾投影都对这些原因给出 `can_resume=false`。持久运行器的续跑门禁、预算上限、模型调用和工具权限不变。
- **单因素消融**　A 基线先新增 Web 回归 `test_resume_after_rollback_requires_complete_budget_snapshot`，同一回滚后显式 `resume` 参数化两例：无 checkpoint 返回 `budget_snapshot_missing` 且 `can_resume=false`，通过；checkpoint 预算为 `{}` 返回 `budget_snapshot_incomplete` 且 `can_resume=true`，失败。B 候选只调整 Web 投影后两例均通过，模型调用次数均为 0，Handoff 仍为回滚后的 `handoff-web-old`。相邻回归 `test_rollback_then_resume_continues_from_restored_confirmed_handoff` 证明完整预算快照时回滚后恢复仍调用 1 次模型、发送旧已确认 Handoff 并正常进入 `paused/verification`。这是确定性控制面修复，没有包装成模型推理或性能实验。
- **验证结果**　`test_web_goal_handoff_rollback.py` 为 `7 passed`；`test_goal.py`、`test_goal_durable.py`、`test_handoff_rollback.py` 合计 `248 passed`；`test_web_chat_goal_svip.py` 与 `test_web_goal_handoff_rollback.py` 合计 `318 passed, 120 subtests passed`。`arch_guard.py` 7/7、`py_compile` 与 `git diff --check` 通过。
- **适用边界**　本项不改变 Prompt、模型、预算数值、工具权限、安全路由或评分规则，因此不追加真实 SVIP 抽样，也不宣称完成率、拒答率、耗时或 Token 收益。它只修正 Web 投影对外报告的 `can_resume`，不扩大或缩小持久运行器原有的 fail-closed 范围；SQLite task 与 Goal 快照仍为单个条件事务，`goal-state.json` 与 `goal.json` 仍是独立投影，不构成跨文件原子事务。

### 2027-01-01　预算快照门禁可在无pending启动意图时显式确认续跑

- **原始问题**　预算快照门禁（`budget_snapshot_missing`、`budget_snapshot_incomplete`、`budget_snapshot_read_failed`、`budget_snapshot_commit_failed`）由 `DurableGoalRunner` 在构造 runtime 之前 fail-closed 写入 `needs_reconciliation`，这些路径不会留下 `pending_task_start`。Web 现有 `continue_after_reconciliation` 把 `pending_task_start` 当成唯一可对账绑定，导致回滚后恢复或普通续跑触发预算门禁时，`continue_after_reconciliation` 一律返回 `reconciliation_binding_mismatch`，`recover` 调用 `resume=true` 又只会回到同一门禁，Goal 永久停在无法重新武装的对账态。
- **原有认识与新增认识**　原有认识是只有已知的 pending task start 才能证明对账对象，故统一要求 `pending_task_start`。新认识是预算快照门禁本身是确定性、未构造 runtime 的失败，权威原因与任务绑定都保存在持久状态中；它可以在没有 pending task start 时，由人工显式确认现有有限预算后重新武装，但这必须与普通未知对账严格分开。
- **复用与位置取舍**　仍由 Web `_goal_continue_after_reconciliation()` 统一处理人工对账，不新增动作名、状态或第二套预算检查。只在 `pending_task_start is None`、`state.status == "needs_reconciliation"`、`state.reason` 属于四类预算门禁、`pending_task_commit is None` 且 `failure_classification` 为空时启用预算门禁分支；该分支要求 `budget_confirmed=true`，并校验 Goal、Intent/Envelope/Handoff、任务代次、任务状态（`queued/running/needs_reconciliation`）与 checkpoint 引用一致，继续拒绝未知工具操作、未完成的工程师批次恢复和缺少验证器能力的情形。成功后复用现有 `commit_task_turn_with_goal_snapshot()` 把任务置为 `queued`，写入 `manual_reconciliation:` 证据标记，再调用既有 `_start_durable_goal(prompt, resume=False)` 路径启动执行，不读取不完整预算快照，也不放宽运行器自身门禁。
- **单因素消融**　A 基线新增参数化回归 `test_budget_gate_reconciliation_requires_confirmation_and_continues`，分别以无 checkpoint 与空 `{}` 预算触发 `budget_snapshot_missing` 与 `budget_snapshot_incomplete`；两例都被以 `reconciliation_binding_mismatch` 拒绝（2 failed），非预算原因拒绝用例通过。B 候选只增加预算门禁分支后两例均成功，且缺少 `budget_confirmed=true` 时返回 `budget_confirmation_required` 且零模型调用；带确认时各调用 1 次模型并回到 `paused/verification/awaiting_verification`、保留旧已确认 `handoff-web-old`、SQLite 快照含人工对账证据。非预算原因在无 pending 绑定时继续被拒绝，模型零调用。这是确定性控制面 A/B，没有包装成模型能力或性能实验。
- **验证结果**　`test_web_goal_handoff_rollback.py` 为 `10 passed`；`test_goal.py`、`test_goal_durable.py`、`test_handoff_rollback.py` 合计 `248 passed`；`test_web_chat_goal_svip.py` 与 `test_web_goal_handoff_rollback.py` 合计 `321 passed, 120 subtests passed`。`arch_guard.py` 7/7、`py_compile` 与 `git diff --check` 通过。
- **适用边界**　本项不改变 Prompt、模型、预算上限、工具权限、安全路由或评分规则，不追加真实 SVIP 抽样，也不宣称真实任务完成率或性能收益。它只覆盖无 `pending_task_commit` 的预算门禁对账态；若同时存在 `pending_task_commit`，仍按原保守规则拒绝，不在本项内自动解析未提交的回合意图。沿用既有 `resume=false` 语义时任务 generation 不在该动作中递增，旧代次隔离依赖 TaskDriver 既有条件写入与恢复门禁，不宣称新增代次迁移证明。跨文件 JSON 与 SQLite 仍不构成单原子事务。

### 2027-01-01　Goal压缩接管取消事件必须与当前运行共享同一对象

- **原始问题**　Web Goal 的 `_start_durable_goal()` 原先先用当时的 `self.cancel_event` 构造 `GoalController`，随后又把 `self.cancel_event` 替换成新的 `threading.Event()`。`ChatSession._runtime()` 读取的是替换后的新事件，而控制器仍持有旧事件。压缩触发接管时，控制器只置位旧事件，无法中断实际使用新事件的模型请求。旧真实日志 `_temp/real-durable-handoff-profile-fable52-multi-3-long5/journal/events.jsonl` 中，同一 `run_id` 在 `sequence 134 model_started`、`sequence 135 context_compacted` 之后仍继续出现 `model_attempt` 与工具增量。
- **原有认识与新增认识**　既有测试只验证会话每拍会创建新的取消事件，没有验证控制器与会话持有的对象身份。新认识是每拍必须同时满足两件事：控制器和当前 runtime 共享同一个事件对象，从而能够停止当前请求；相邻两拍使用不同对象，从而避免旧 runtime 的迟到取消污染新代次。
- **复用与位置取舍**　只调整 `harness/tools/web_chat/server.py` 的 `_start_durable_goal()`：在构造控制器前创建唯一的 `goal_cancel_event`，同时赋给 `self.cancel_event` 和 `GoalController`，并删除之后对 `self.cancel_event` 的再次替换。不新增状态、事件、线程、取消 API 或第二套 Goal 循环。
- **单因素消融**　新增 `test_goal_controller_and_session_share_cancel_event_per_beat`。A 基线（修复前）以 `AssertionError: <threading.Event ...> is not <threading.Event ...>` 失败；B 候选（修复后）同一夹具通过，并额外断言两拍事件不同且均未被误置位。与既有自动上下文接管用例合跑为 `4 passed, 308 deselected`。该对照是确定性控制面 A/B，不是模型能力或性能实验。
- **真实 SVIP 探针证据**　`_temp/real_svip_compaction_handoff_stop_probe.py` 使用 `claude-fable-5-2`、`model_prompt.fable.privacy_first@1`、三个授权只读文件、`context_window=1600` 与 `compact_budget=1280`，原始日志位于 `_temp/real-compaction-handoff-stop-probe-1/journal/events.jsonl`。同一 `run_id` 每次 `context_compacted` 后均进入 `control_decision(stop,cancelled)` 与 `run_stopped(reason=cancelled)`，探针统计 `model_started_after_compaction_same_run=[]`，支持旧运行不再在压缩后继续请求模型。
- **未收敛边界**　同一真实窄窗口探针在 90 秒内产生 15 次运行时适配器实例、9 次 `context_compacted` 与 9 轮重读三个文件，最终 `goal-state.json` 停在 `needs_reconciliation`、原因 `handoff_confirmation_response_missing`，未形成完整长程接管成功。原始事件显示接管确认能够成功后，下一执行代次仍重新读取三个文件并再次超过窗口；当前 `ContextDigest` 只保留一条 `read_file` 哈希并提示按授权路径重读，不能在两代之间累积足够证据。该循环是后续独立缺口，不混入本次取消事件修复，也不把本次探针写成端到端完成率收益。
- **验证结果**　`test_web_chat_goal_svip.py` 与 `test_web_goal_handoff_rollback.py` 合计 `322 passed, 120 subtests passed`；`test_goal.py`、`test_goal_durable.py`、`test_handoff_rollback.py`、`test_handoff_confirmation.py`、`test_context_handoff.py` 合计 `283 passed, 8 subtests passed`；`arch_guard.py` 7/7、`py_compile` 与 `git diff --check` 通过。
- **适用边界**　这是宿主取消信号所有权修复，不改变 Prompt、模型、预算、工具权限、安全路由或评分规则，不宣称完成率、耗时或 Token 收益。它不验证跨进程取消、供应商内部 KV Cache 迁移或真实多代长程接管成功；后者仍需解决窄窗口重复压缩循环后再验收。

### 2027-01-01　持久Goal保留重复摘要阻断原因并清理每拍瞬态标记

- **原始问题**　真实 Web 探针 `_temp/real-compaction-handoff-stop-probe-1/journal/events.jsonl` 中，同一已确认 Handoff 再次收到相同摘要哈希时，`GoalController` 已设置 `context_handoff_repeated_digest` 并置位 `_handoff_repeat_blocked`。但持久桥 `_GoalTaskBridge.handle_result()` 仍用固定原因 `context handoff requires takeover` 覆盖该状态，Web 因而把它当成普通接管继续自动恢复，形成重复运行与重复工具调用。
- **原有认识与新增认识**　代理层只记录了布尔值 `_handoff_triggered`，没有把“普通交接”和“相同摘要闭锁”视为两种控制结果。新认识是重复摘要不仅用户可见原因不同，也决定 Web 是否允许自动续跑，必须作为决策输出和持久状态保留。同时，两个瞬态标记原先只在同步 `GoalController.run()` 每拍开头复位；持久 `DurableGoalRunner` 复用控制器再次启动时可能继承上一拍的阻断标记。
- **复用与位置取舍**　复用 `GoalController._on_runtime_event()` 已写入的状态与标志，不改状态机、摘要算法或 Web 自动恢复分支。只在 `goal_durable.py` 的 `_GoalTaskBridge` 内做两件最小处理：每次 `build_runtime()` 进入新拍时清除三个瞬态握手标志；`handle_result()` 在 `_handoff_triggered` 为真时仅在 `_handoff_repeat_blocked` 为真才返回已持久化的重复摘要原因，其余情况继续返回原普通接管原因。Web 既有精确原因判断无需改动。
- **单因素消融**　新增 `test_durable_repeated_context_digest_preserves_block_reason`。A 基线用同一已确认摘要再次触发持久压缩，结果仍为 `context handoff requires takeover`，断言 `context_handoff_repeated_digest` 失败。B 候选保留专用原因，并且只运行第二次所需 runtime 后停止；第三次换成新的摘要哈希时返回普通接管原因，证明旧阻断标记没有污染新摘要。新增 `test_repeated_context_handoff_does_not_start_automatic_continuation` 固定 Web 只调用一次运行器、不调用 `_resume_context_handoff()`、保持暂停且空闲。
- **真实SVIP复核**　修复后用同一脚本以 `claude-fable-5-2` 和同一窄窗口夹具复跑，日志位于 `_temp/real-compaction-handoff-stop-probe-2/journal/events.jsonl`。90 秒内出现 7 次压缩与 7 次自动续跑，最终仍未收敛。原始摘要哈希依次为 `a88e…`、`c8a0…`、`a88e…`、`b1bc…`、`a88e…`、`6d07…`、`c0b1…`：旧哈希会在隔代后重现，但这一批没有连续两次等于“当前已确认 Handoff”的摘要，因此未命中本次重复阻断分支。该结果不否定 A/B 修复，同时确认“跨代摘要与证据不保留”仍是后续独立缺口。
- **验证结果**　`test_goal.py` 与 `test_goal_durable.py` 合计 `236 passed`；`test_web_chat_goal_svip.py` 与 `test_web_goal_handoff_rollback.py` 合计 `323 passed, 120 subtests passed`；`test_context_handoff.py`、`test_handoff_confirmation.py`、`test_handoff_rollback.py` 合计 `48 passed, 8 subtests passed`；`arch_guard.py` 7/7、`py_compile` 与 `git diff --check` 通过。
- **适用边界**　本项只修复立即重复摘要原因在持久桥中的丢失与瞬态标记跨拍残留，不新增历史摘要集合、不改变摘要生成、不宣称长程接管已收敛。真实探针的隔代重复逐字、每代重读文件、确认响应缺失与最终超时仍待后续通过受控上下文交接收敛。

### 2027-01-01　工程师接管投影只传递已授权的结构化压缩证据

- **原始问题**　真实窄窗口探针中，一代工程师读取三个授权文件后触发压缩，摘要正文保留了路径与工具结果哈希；但下一代 `GoalContractBundle.engineer_projection()` 只把摘要总哈希放进 `source_context_digest_sha256`，新 runtime 没有拿到任何可继续复用的路径或工具证据引用，只能再次读取文件，形成“压缩、丢失证据、重读、再压缩”的循环。
- **原有认识与新增认识**　旧投影为了防止把顾问全局上下文泄漏给工程师，只允许固定元数据进入 `engineer_context_digest_text`，这一安全边界必须保留。新认识是“不传自由摘要正文”不等于“不传结构化证据”：压缩器已经确定性地生成工具名、授权路径及 `sha256/chars` 行，可以在再次核对工程师合同白名单后只投影这些字段，既保留连续性又不暴露摘要中的任意文本。
- **复用与位置取舍**　复用 `context/_core.py` 现有的摘要证据解析函数与三段机器标记，新增公开纯函数 `summary_engineer_evidence()`，仅从整行匹配的结构标记中提取数据，并按 envelope 的 `tool_allowlist` 与 `path_allowlist` 再次过滤。`GoalContractBundle.engineer_projection()` 在既有 `engineer_context_digest_text` JSON 中追加 `retained_tool_names`、`retained_authorized_paths`、`retained_tool_result_digests` 三项；不修改 `ContextHandoff` 持久化字段、不传 `context_digest_text` 正文、不改变运行循环或权限检查。
- **单因素消融**　新增 `test_engineer_projection_surfaces_only_allowlisted_summary_evidence`。A 基线中投影没有 `retained_tool_names`，断言直接 `KeyError`；B 候选只返回允许的 `read_file`、`workspace/a.txt` 和对应摘要，未授权 `shell`、`workspace/secret.txt`、其哈希及自由文本 `GLOBAL GOAL` 均不进入投影。既有恶意自由摘要回归继续得到三个空列表，证明新增通道没有放宽原来的“原摘要正文不得外泄”边界。
- **真实SVIP验证**　使用 `claude-fable-5-2`、Fable 隐私优先档案、三个授权只读文件、`context_window=1600` 和 35 秒探针上限，在 `_temp/real_svip_retained_evidence_probe.py` 的 runs 4–8 采集五次。五次均在压缩后的下一代请求中观察到非空 `retained_authorized_paths` 与非空 `retained_tool_result_digests`，且 `model_started_after_compaction_same_run` 全为空。预跑 run 3 出现连续相同摘要并自然停在 `paused / context_handoff_repeated_digest`；正式五次中仅 run 7 在 35 秒内到达该终态，其余四次在探针期限到达时仍为运行中或等待下一次接管，因此只证明结构证据已送达真实模型请求，不宣称五次端到端完成率。
- **验证结果**　`test_goal.py` 与 `test_goal_durable.py` 合计 `237 passed`；`test_web_chat_goal_svip.py` 与 `test_web_goal_handoff_rollback.py` 合计 `323 passed, 120 subtests passed`；上下文压缩、Handoff 与回滚相关 7 个文件合计 `98 passed, 140 subtests passed`；`arch_guard.py` 7/7、`py_compile` 与 `git diff --check` 通过。
- **适用边界**　本项只传路径、工具名和结果哈希，不传文件内容、不声称哈希等于独立验证器的内容验收，也不增加历史摘要集合。真实五次的目的仅是验证“字段确实进入模型请求”和取消边界，不构成端到端长程完成率、Token 或耗时收益证明；窄窗口下仍可能需要重读未授权/未覆盖文件，剩余循环与证据归并需继续处理。

### 2027-01-01　顾问可拆单路径闭环，但多Bundle父Goal仍会过早完成

- **原始问题**　同一窄窗口切片容纳三个授权文件时，工具正文在压缩后丢失并反复重读。若把完整Goal拆成多个小闭环，需要先确认真实顾问能稳定拆出单路径步骤，以及父Goal是否只在全部小闭环都有accepted证据后才完成。
- **真实规划证据**　使用SVIP环境、DeepSeek结构化顾问档案与Astra授权优先工程师档案，对同一“读取三个授权文件并返回各自标记”目标运行正式五次。五次均生成3个Bundle，每个`path_allowlist`恰含一个文件且互不重叠。输出Token为1397至2493，均值为1840.6，单次请求墙钟为6.856至34.576秒，均值为14.214秒。探索批次中的6次`TRANSPORT_ERROR`单独记录，不计入规划成功率。原始日志与复算文件位于`_temp/real-advisor-three-path-plan-*.log`和`_temp/real-advisor-three-path-plan-aggregate.json`。
- **原有认识与新增认识**　原先确认了顾问规划层能够生成多个Bundle，但把“计划生成多个小闭环”与“整个计划已经完成验收”混在了一起。新增认识是：多Bundle计划的父Goal绑定第一个Bundle，其余Bundle由工程师批次执行。若父Goal自己的第一个Bundle通过便直接标记整个Goal完成，就把局部证据误报为全局完成，违反以大化小后逐步积累证据的语义。
- **确定性缺口与证据**　当前`HEAD`的`_temp/repro_multi_bundle_parent_premature.py`构造3个单路径只读Bundle，仅提供父Bundle的一次成功`read_file`回执，`_GoalTaskBridge.handle_result()`立即返回`completed/verified`且`binary_grade_status=accepted`。旧真实运行`_temp/real-plan-batch-1798624770/journal/goal-state.json`也只记录第一个任务的`tool_success`。这不是模型波动或模拟性能推测，而是可独立复现的完成门缺失。
- **取舍与后续位置**　下一项只改多Bundle完成门与证据归并，优先复用`GoalContractBundleSet`、`_GoalTaskBridge.handle_result()`、`_finalize_verified_engineer_goal()`、GoalState的`last_grade/evidence_refs`与既有SQLite批次账本，不新建状态机、账本或调度器。缺失、运行中、失败或未accepted的子Bundle必须阻断父Goal完成。全部accepted后才把子证据去重并入父Goal，父`last_grade`继续只绑定父Envelope。单Bundle路径与现有验证器绑定不变。
- **未合入边界**　本轮没有修改生产代码，也没有把顾问规划成功写成三位工程师端到端完成率。修复契约已保存到`_temp/multi_bundle_completion_prompt.txt`，等待仓库指定的Codex CLI配额恢复后先建立失败回归、再实施并运行Goal与批次相关回归。该结论不改变Prompt档案、预算、工具权限或安全路由，也不宣称Provider缓存迁移或自动连续调度已完成。

### 2027-01-01　顾问证据边界提示词消融：禁止未声明 verifier 与跨切片证据

- **原始问题**　顾问五次规划都能拆出三个单路径 Bundle，但生成证据不稳定：一次只在第三切片附带全局输出标记验证器，一次让第三个切片重复要求全部三个标记，一次为每个切片附上宿主未声明的自定义 `verifier:*`，另外两次没有验证器引用。工程师拿到的切片不应要求本切片之外才能取得的证据，也不应引用宿主并不存在的验证器。
- **单因素设计**　A 为当前 `model_prompt.deepseek.structured@5`，模板 SHA-256 为 `af7d264eb73edf3c9373642f26dfd2f37da6953ffb7228ef32f5b1eff677cfca`。B 为临时档案 `model_prompt.deepseek.structured.verifier_scoped_b@6-b`，只在原模板末尾追加证据边界后缀，模板 SHA-256 为 `004ad97658485401788b403273e68ed9f520e63a9a80707aec559a6ebbbda7a8`。两边使用同一 DeepSeek 模型、同一 Astra 工程师档案、同一任务、同一三个授权文件和验收标准、同一输出上限4096、顾问预算12000、最多2次尝试及 medium reasoning。B 没有注册为生产档案。
- **真实SVIP结果**　B 五次全部 `accepted`，每次都生成3个互不重叠的单路径 Bundle，5/5 的顶层 `required_evidence` 与 `acceptance_rubric.required_evidence` 都只包含本路径可取得的工具字段，`verifier:*` 引用从 A 正式样本的3/5降到0/5。B 每次输入Token均为1272，比A的1135增加137，约增加12.1%。B 输出Token为1841、3059、1298、1625、1354，均值1835.4，与A的1840.6接近。B 单次请求墙钟为8.84至13.742秒，均值9.277秒，中位数8.84秒，A 为6.856至34.576秒，均值14.214秒，中位数9.786秒，但A含一次34.576秒长尾且两边各只有5次，不能据此宣称速度收益。A 正式五次与B均无 `TRANSPORT_ERROR`，不能与探索批次中服务器不稳定时的6次传输失败混作对照，也不构成稳定性提升结论。
- **证据位置**　B 原始日志为 `_temp/real-advisor-verifier-scope-b-1-5.log`，复算文件为 `_temp/real-advisor-verifier-scope-b-aggregate.json`，实验脚本为 `_temp/real_advisor_verifier_scope_b_probe.py`。A 与 B 是不同 Prompt 版本的消融对照，不是同Prompt模型能力横比。
- **取舍与未验证边界**　该结果只证明在这个三个授权文件夹具上，追加证据边界能消除未声明验证器并要求切片内证据。生产 Prompt 不应无边界禁止 `verifier:*`，因为宿主具备真实验证器能力时仍可能需要它。合入前必须先把宿主声明的验证器能力与引用绑定，或由宿主明确拒绝未声明引用，不能只依赖提示词约束。本项没有修改生产代码、预算、权限或路由，也没有完成三工程师端到端批次，父 Goal 多 Bundle 完成门缺口仍按上一项契约独立推进。

### 2027-01-01　多Bundle父Goal完成门与恢复收敛

- **原始问题**　顾问已经能在同一授权任务中拆出三个互不重叠的单路径 `GoalContractBundle`，但 Web Goal 的父任务只执行并验收第一个 Bundle。旧路径在父 Bundle 取得 `tool_success` 后直接返回 `completed/verified`，其余两个小闭环即使没有批次回执也被当成全局完成。确定性复现 `_temp/repro_multi_bundle_parent_premature.py` 旧版返回 `completed`，真实顾问五次规划证据只证明生成三个切片，不能替代三位工程师的执行与验收证据。
- **原有认识与新增认识**　原先把“父 Goal 的任务结果通过”当成“整份 Bundle Set 已完成”。新增认识是父 Bundle 只承担自己的 `EngineerTaskEnvelope`，多 Bundle 完成门必须同时核对当前 approved proposal、完整 Engineer 批次、每个 child 的 accepted Grade 与主管回执，再由父 Grade、父批次证据和 sibling 证据分别服务不同判断。父 Grade 只能由父 Bundle 自身的证据或显式 batch verifier 返回的已绑定证据合成，sibling 的通用 `tool_success` 不能替代父 Rubric。
- **复用与位置取舍**　复用现有 `GoalContractBundleSet`、`EngineerReceipt`、`BinaryGrade`、SQLite engineer batch 账本、`GoalState.last_grade/evidence_refs`、`_GoalTaskBridge` 和 Web Goal 恢复入口，不新建第二套循环、账本或调度器。完成门在 `goal_bridge.py` 中把父 Grade 合成证据与最终 Goal 证据分开，最终合并仍包含全部 Bundle 证据。Web 控制面在 `server.py` 中把同一结果收敛到 SQLite Goal 快照、task 状态和 Web 投影，单 Bundle 路径继续沿用原验证器与恢复语义。
- **完成门与恢复语义**　多 Bundle 只在所有 sibling 都有可校验的 completed accepted child 证据时完成。child 的 Goal、task、generation、Envelope Hash、Rubric 和 `oi_supervisor` 回执必须一致。显式 batch verifier 只能返回当前可用证据中的引用，声明的 `verifier:*` 义务必须进入最终证据。验证前先筛选当前 session、Goal 与 approved `proposal_id` 的批次，历史 proposal 留下的 failed/completed 批次不再污染当前完成门；当前 proposal 内的错配、损坏或未完成批次仍按失败闭锁处理。缺失、错配、只完成部分 Bundle 或 verifier 拒绝时停在 `paused/verification`，不能写伪终态。
- **证据上限与失败分级**　保留既有 64 条证据引用上限，不截断后伪造完成。Web 启动加载复用 GoalState 合同的 `_MAX_EVIDENCE_REFS=64` 和 `_MAX_EVIDENCE_REF_LENGTH=1024`，不再用旧的 32 条或 512 字符限制拒绝合法多 Bundle 快照。完成证据合并超过上限时停在 `awaiting_verification`，保留合法父 Grade。历史 SQLite 或 Web 投影已经误写为 completed 而父 Grade 不接受时，恢复会降回 `paused/verification/awaiting_verification`，task 从 completed 降回 running，并同步 SQLite、JSON 侧车和 UI。合法 rejected 父 Grade 在降级时保留，合法 accepted 父 Grade 也不被拒绝结果覆盖。若旧状态证据与父 Grade 各自不超过 64 但并集超限，降级仍保留原状态证据集合和父 Grade，不再因 `return None` 卡住恢复。
- **双投影修订与写失败恢复**　多 Bundle 状态的调用方先把 `revision` 加一，SQLite 条件写入提交该快照。JSON 侧车必须复用 `GoalController._replace_state_projection()` 原样写投影，不能再次调用会自增 `revision` 的 `_write_state()`。提交路径与幂等完成路径共用 `_write_multi_bundle_goal_projection()`；若 SQLite 已提交而首次 JSON 写失败，方法返回未完成，下一次幂等 reconciliation 会重新写侧车并返回 completed。`_replace_state_projection()` 在同一 sidecar 锁内先检查磁盘 revision，磁盘比待写状态更新时抛出 `GoalStateRevisionConflictError`，禁止旧写新；同 revision 分叉仍允许由 SQLite 权威修复。如此 SQLite 与 `goal-state.json` 的 revision 保持一致，失败后可自修复，并发时也不会用旧状态覆盖新投影。
- **单因素消融**　四组确定性 A/B 使用同一夹具，只改变完成门及恢复规则。A 基线中，sibling `tool_success` 会合成 accepted 父 Grade 并完成，foreign proposal 批次仍可完成，completed 状态遇到证据并集超限后恢复仍保留错误完成，Web 投影为 completed 且持久 SQLite 为 paused、父 Grade 为 rejected 时两者不收敛。B 分别得到 paused、proposal 错配阻断、paused/running 降级和保留 rejected Grade 的 paused 投影。另一组只读复核发现通用降级分支仍在并集超过 64 时直接返回，新增回归 `test_recovery_downgrades_completed_multi_bundle_verifier_overflow_preserving_state_refs` 固定恢复后的 SQLite、task、UI 投影与证据集合。该组是控制面确定性对照，不包装成模型能力、耗时或 Token 收益。
- **只读复核后的四组补充 A/B**　使用同一测试夹具分别加载修改前备份与当前实现，原始结果位于 `_temp/multibundle-three-fixes-ab-20270101.txt`。历史 proposal/session 污染用例 A 失败、B 忽略旧批次并得到 `completed/verified`，同时当前批次损坏而旧批次完整的负向子用例继续阻断；revision 用例 A 得到 SQLite 5、JSON 6，B 两者一致；JSON 投影写失败用例 A 的下一次幂等调用不能修复落盘，B 会补写为已完成快照；证据重载用例 A 拒绝 33/64 条和 1024 字符引用，B 接受 32/33/64 条和 1024 字符引用，同时继续拒绝 1025 字符和 65 条；旧 `_replace_state_projection()` 会允许较旧 revision 覆盖较新磁盘，B 抛出 revision conflict 并保持新状态。
- **验证结果**　`test_web_chat_goal_svip.py` 为 `339 passed, 159 subtests passed`，其中 `multi_bundle` 定向集合为 `24 passed, 33 subtests passed`。Goal、持久运行、上下文接管、Handoff 和 Web Goal 持久化相邻 7 个文件合计 `309 passed, 8 subtests passed`。工程师批次存储、Envelope 与终止标记 3 个文件合计 `75 passed, 29 subtests passed`。`arch_guard.py` 7/7、五个文件 `py_compile` 和 `git diff --check` 通过。`_temp/repro_multi_bundle_parent_premature.py --variant B` 输出 `decision_status=paused`、`decision_reason=awaiting_engineer_batch`、`decision_verified=false`、`binary_grade_status=accepted`、`defect_reproduced=false`。
- **适用边界**　本项证明 Web 控制面的完成门、证据绑定和恢复收敛，不证明三位工程师已经在真实 SVIP 上端到端并行完成，也没有做 Windows 强杀注入、跨进程崩溃恢复或 Provider 缓存迁移。真实顾问拆分与探索批次的服务不稳定仍沿用上一项记录，不计入本项成功率。批次与 proposal/hash 的校验覆盖当前持久结构，`ContextHandoff` 重新绑定后旧 `bundle_set_hash` 的兼容迁移尚未验证。

### 2027-01-01　单Bundle跨进程收尾必须复用工程师安全投影

- **原始问题**　真实 SVIP 五次并行批次中，Run 4 与 Run 5 的四个 child 均已在 SQLite 中完成并保存 `accepted` Grade、`oi_supervisor` 回执与证据引用，但强杀重启后父 Goal 仍以 `completed engineer batch verifier could not close Goal` 失败。隔离重放 `_temp/diag-run4-20270101-120249` 显示，验证器在运行中收到含 `evidence_refs` 的安全投影，跨进程重启后的单 Bundle fallback 却收到含原始 `grade` 的 SQLite 批次，顶层 `evidence_refs` 数量为 0。该路径既让同一验证器在重启前后看到不同结构，也绕过了已 accepted Grade 校验与 verifier 证据 allowlist。
- **原有认识与新增认识**　原先认为单 Bundle 跨进程收尾只需重建 `goal_contract_bundle` 并调用已绑定的 `batch_verifier`，多 Bundle 的严格证据校验不适用于该 fallback。新增认识是输入投影的安全边界与 Bundle 数量无关：单 Bundle 也必须从存储批次提取并核验 accepted Grade，验证器只能看到最小安全投影，返回值只能引用已经存在的授权证据。另已确认临时强杀夹具曾直接写 `goal-state.json` 而未经过正式 SQLite 快照事务，这属于夹具偏离，不能与真实生产分叉混为同一缺陷。
- **复用与位置取舍**　复用 `goal_bridge._validated_engineer_batch_evidence()` 与 `_invoke_engineer_batch_verifier()`，不复制 Grade 校验、证据 allowlist 或投影逻辑。`harness/tools/web_chat/server.py` 的单 Bundle fallback 继续通过既有 `_engineer_batches_projection()` 接缝读取批次，校验失败、无有效批次或异常时 fail-closed，不调用验证器；校验成功后才以 `safe_batches` 和 `available_refs` 调用 verifier，并且仅在 `verified is True` 时生成局部收尾结论。运行中 adapter 路径、多 Bundle 路径、状态机与持久化结构不变。
- **单因素消融**　新增 `test_cross_process_finalize_single_bundle_passes_safe_projection`，验证器只读取 child 的 `evidence_refs`，同时断言 child 不含原始 `grade`。A 基线（修复前）该用例在 `_finalize_verified_engineer_goal()` 返回 `False` 处失败；B 只接入既有安全校验与 verifier helper 后通过。相邻回归发现一个旧夹具仍构造缺少 `bundle_set_hash` 与 accepted Grade 的完成批次，已按真实完成契约补齐 Grade、回执与批次哈希，没有放宽生产校验。这是确定性控制面 A/B，不包装成模型能力或性能实验。
- **验证结果**　单 Bundle 失败回归、三个相邻恢复/收尾用例与多 Bundle SQLite 恢复用例全部通过；完整 `test_web_chat_goal_svip.py` 在 `unittest` 下为 `339 tests OK`；`arch_guard.py` 7/7 规则通过，`git diff --check` 通过。修复前失败的同一新回归在修复后通过，且运行中与跨进程路径现在接收同一安全投影结构。
- **适用边界**　本项只收敛单 Bundle 跨进程收尾的安全投影与 Grade 校验，不改变 Prompt、模型、预算、工具权限、安全路由或评分规则，不追加模型性能结论。真实 SVIP 五次复测仍需先把 `_temp` 强杀夹具改为正式 Task 与 Goal 快照事务路径，并移除对多 Bundle 恢复的强制单 Bundle 构造；在完成该真实重跑前，不把本次确定性通过写成端到端恢复率或真实任务完成率收益。

### 2027-01-01　单Bundle强杀恢复的真实SVIP复核与截断边界

- **复核对象**　对提交 `acbb937586e6a19292b02872d7c9f7ff6c361d16` 后的真实路径做三组各五次 SVIP 复核，共 15 次。三组沿用同一四文件只读授权任务、DeepSeek 顾问档案、Astra 工程师档案、同一预算和 Binary Grading Rubric。原始批次汇总分别位于 `_temp/postfix-parallel-force-5x-20270101-123132/summary.json`、`_temp/postfix-parallel-force-5x-20270101-123827/summary.json` 和 `_temp/postfix-parallel-force-5x-20270101-124419/summary.json`。
- **原有认识与新增认识**　确定性回归已证明单 Bundle 收尾会复用工程师安全投影，但当时真实 SVIP 强杀复测尚未完成。新增证据表明该路径在正式 SQLite 快照事务、完整 Bundle set 恢复和真实 Windows 强杀后可以收敛到 `completed/verified`。同时，当前四工程师夹具的主要前置瓶颈是工程师 `output_truncated`，多数运行稳定停在进入强杀之前，不能把这类服务或输出终止混入恢复缺陷统计。
- **真实SVIP结果**　15 次运行中，14 次在运行中至少观察到一条工程师 child 的 `output_truncated`，强制夹具记录的 `child_markers_before_kill` 为 0，未达到四工程师全部完成的前置条件，也未执行强杀。剩余 1 次位于 `_temp/postfix-parallel-force-5x-20270101-123827/summary.json` 的 Run 2，四个 child 全部 `completed`，每个 child 都有 accepted Grade 和 `oi_supervisor` 回执，`aggregate_grade` 为 `accepted` 且 `accepted_count=4`。强杀证据位于 `_temp/real-svip-parallel-force-kill-20270101-124006/summary.json`，记录 `parent_pid=42008`、`killed=true`、`child_markers_before_kill=4`。
- **跨进程恢复证据**　强杀后重启恢复的 `bundle_set_hash` 为 `eb23bcc8d79236550cd2b99a88c056eb213e83b4103b4d94f9e53b4ab1ad3057`，恢复出的 Bundle 数为 4，与批次哈希一致。`recover.ok=true`、`recover.reconciled=true`、`recovery.kind=sqlite_goal_snapshot`，最终 Goal 为 `completed`、`phase=done`、`reason=verified`、`generation=1`、`checkpoint_ref=cp-parallel-force-kill`。同一实际工作区为 `_temp/real-svip-advisor-parallel-v5-20270101-123939`，对应只读 SQLite 查询确认 `task-real-advisor-alpha` 的 `goal_snapshots` 为 `generation=1`、`revision=2`，原始 `state_json` UTF-8 字节的 SHA-256 等于记录值 `909dd942fd68991917e26065a1b24af4378e3cef18c816b8f42220bedc1e4422`，`tasks` 行和 `goal-state.json` 也都指向相同的 completed 状态与检查点。
- **消融证据与统计口径**　本次真实复核覆盖“四个工程师已完成并持久化 accepted 证据后，父进程被强杀，再由新进程恢复收尾”这一条路径。满足前置条件并执行强杀的样本为 1 次，恢复成功 1 次。另 14 次没有进入恢复路径，既不计作恢复失败，也不能并入恢复成功，因此当前只有单次强杀恢复有效样本，不能据此宣称统计恢复率或性能收益。成功样本仍确认了原确定性消融所验证的安全投影修复在真实跨进程路径中生效。
- **聚合脚本显示边界**　`postfix-parallel-force-5x-20270101-123827/summary.json` 中 Run 2 显示 `wrapper_killed=true`，同时 `plan_ok=false`、`parent_summary_path` 为空且 child 计数为 0，这是因为被强杀的父进程不会写父 `summary.json`。该次运行的有效证据应读取强杀夹具的 `summary.json` 与 `workspace/journal/runtime.db`，不能把聚合表中的派生计数当作生产状态损坏，也不能用该表断言四个 child 未完成。
- **适用边界与后续**　本项未改变 Prompt、预算、工具权限、安全路由或 Rubric，不宣称 Token、耗时或通用恢复率收益。14 次运行中的 `output_truncated` 需要另行定位，判定其来源属于模型服务、工程师输出上限还是 Harness 对截断响应的处理边界。本次也没有验证 Provider 缓存句柄迁移、跨代次接管或恰好落在 SQLite 提交中途的崩溃场景。

### 2027-01-01　工程师截断事件保留安全诊断字段

- **原始问题**　真实 SVIP 工程师出现 `output_truncated` 时，生产父 SSE 的 `subagent_event` 对工程师事件只保留 `turn`、`status`、`budget` 并统一写入 `redacted=true`。安全边界保住了，但 `finish_reason`、`incomplete`、截断阶段、续作次数、输入输出 Token、输出上限和阶段耗时一并消失。仅看父事件，无法判断这是 Provider 容量失败、模型输出达到上限、OI 预算压窄输出，还是恢复链路缺陷。
- **原有认识与新增认识**　原先把工程师事件统一压成少量状态字段即可满足隔离，没有区分正文与无正文诊断。新增认识是安全投影应按字段语义分类，而不是整包丢弃：非正文字段仍能在不携带任务、路径、参数、推理或错误正文的前提下解释截断。另确认 `usage={}` 是 child 用量超过父预算上限时账本保守拒绝生成快照的结果，不能据此伪造完整用量；诊断事件仍可保留已经结算的 Token。
- **复用与位置取舍**　只在 `WebSubagentBridge._relay_child_event()` 这个父 SSE 的唯一投影入口过滤，复用 `safe_diagnostic_identifier()`，不新增事件类型、状态机、账本、接口或第二套摘要器。放在上游公共入口，使父 SSE、Web 视图和后续消费者看到同一份安全诊断，不要求每个下游各写一套脱敏规则。
- **最小方案**　按事件类型维护非正文白名单。`model_completed` 保留 `finish_reason`、`incomplete`、Token、请求次数、耗时和工具数量，以及白名单内的输出上限与阶段耗时指标。`output_truncated` 保留 `stage`、`finish_reason`、`continuation`、`output_limit`。`run_summary` 保留终态、错误类别、Turn、Token、用量完整标志和聚合耗时。`runtime_error` 只保留类别、错误类别、可重试标志与状态码。枚举值继续经 `safe_diagnostic_identifier()`，标量只接受布尔值、非负整数和有限非负浮点数。正文、推理、工具名、自由错误文本、任务名、路径、调用参数、`stop_reason`、未知指标和未知字段一律不进入父事件。
- **真实 SVIP 探针与归因**　`_temp/probe_engineer_truncation_ab.py` 使用既有四文件只读授权夹具和同一模型档案，仅改变工程师 `max_turns` 做两组单次探针。A 组 `max_turns=2` 的原始摘要位于 `_temp/real-svip-truncation-ab-turns2-20270101-130016/summary.json`，4 个 child 中 1 个为 `incomplete/output_truncated`，另外 3 个完成。失败 child 第二拍记录 `finish_reason=length`、`incomplete=true`、输入 `931` Token、输出 `2315` Token，请求与生效输出上限均为 `2315` 且 `output_limit_clamped=false`，续作阶段为 `continuation=1`，最终批次 Token 为 `4245/4096`、Turn 为 `2/2`、请求尝试为 `2/2`。这直接证明该样本是剩余 Token 预算把输出上限压窄后模型返回长度终止，同时轮次与请求预算耗尽。模型正常返回了结构化终止原因，本样本不支持归因为 Provider 容量失败。B 组 `max_turns=4` 的原始摘要位于 `_temp/real-svip-truncation-ab-turns4-20270101-130150/summary.json`，4 个 child 均在 2 Turn 完成，输出 Token 为 `142–251`，总 Token 为 `1878–1989`。两组各只有 1 次真实运行，且 B 组本次没有触发截断，差异同时受模型随机性影响，因此只把 B 组记作探针，不据此宣称提高 Turn 上限会降低截断率或改善 Token、耗时。
- **单因素消融**　新增回归 `test_engineer_diagnostic_events_keep_safe_fields_and_drop_content`，以同一组 `model_completed`、`output_truncated`、`run_summary`、`runtime_error` 事件验证白名单与敏感正文丢弃。A 基线（修复前）在 `completed["finish_reason"]` 处失败，因为父事件缺少该诊断字段；B 候选只增加安全诊断投影后同一用例通过。用例同时确认正文、推理、工具名、错误文本、`stop_reason`、未知指标和未知字段均不泄露。这是确定性观测契约消融，不是模型能力或性能实验。
- **验证结果**　`test_web_chat_subagent_async.py` 为 `41 passed`；完整 `test_web_chat_goal_svip.py` 为 `339 passed, 159 subtests passed`；`arch_guard.py` 为 `7/7`，保留债务 `22/22`；两文件 `py_compile` 与 `git diff --check` 通过。
- **适用边界**　本项只修复工程师截断诊断在父 SSE 中的可观测性，不改变 Prompt、模型、逐次和对总量预算、输出上限、续作策略、工具权限、安全路由或 Binary Grading，也不宣称提升真实任务完成率。它没有消除 A 组 `4245/4096` 的超预算结算，也没有把 `usage={}` 改成完整用量。是否应调整 Turn 或 Token 预算、续航策略和何时换模型，需要后续独立消融并在同一夹具上做每模型每任务至少 5 次真实复测，不能由这两次探针推出性能结论。

### 2027-01-01　响应级确认后的紧邻执行拍压缩不再重复触发Handoff

- **原始问题**　提交 `5f14efb` 将 Handoff 确认改为响应级合同确认时，删除了原先由 `model_started` 维护的 `_handoff_confirmed_during_runtime` 内存保护。结果是模型已经返回合法 `HandoffConfirmation`、Goal 也已持久化 `handoff_confirmed=true` 后，紧邻执行拍的 runtime 只要在内部发生压缩，`_on_runtime_event()` 仍会无条件创建新的 Handoff、取消当前 runtime 并再次要求确认。真实 SVIP 窄窗口探针 `_temp/real-compaction-handoff-stop-probe-1` 至 `probe-3` 中，同一 `1600` Token 夹具反复出现 `7–8` 个 Handoff 与多轮确认拍，无法收敛。
- **原有认识与新增认识**　原有认识是确认源从 `model_started` 改为响应级合同后，无需保留“确认后 runtime 内压缩不再重复接管”的状态。新增认识是 `model_started` 仍不能确认 Handoff，但响应级确认成功后的紧邻执行拍属于同一份已确认合同，该 runtime 内自己的压缩不应再次生成 Handoff；这个保护必须只覆盖紧邻执行拍，后续独立恢复或更晚拍次发生真实压缩时仍应能够创建新的 Handoff。另确认 Web 与持久 Goal 走 `DurableGoalRunner` 和 `_GoalTaskBridge`，不调用 `GoalController.run()`，只在同步路径打补丁不会修复真实持久路径。
- **复用与位置取舍**　复用既有 `GoalController._handoff_confirmed_during_runtime`、`GoalState.handoff_confirmed` 与响应级 `HandoffConfirmation`，不新增持久化字段、状态机、账本或事件类型。同步路径在 `GoalController.run()` 内用局部 `confirmed_for_next_beat` 只传递给紧邻下一拍，runtime 结束后清除。持久路径在 `DurableGoalRunner.run()` 内保存同名单拍局部变量，通过 `_GoalTaskBridge` 构造参数仅挂到紧邻下一次 `build_runtime()`，并在 `cleanup_runtime_listener()` 复位；`model_started` 继续不能充当确认凭据，未来拍次与跨进程恢复不会被永久压制。
- **单因素消融**　A 基线（修复前）新回归 `test_response_confirmed_runtime_compaction_does_not_spawn_new_handoff` 在 `adapter.handle_result_calls == 2` 处失败，实际为 `1`，确认后的执行拍被错误取消并生成第二个 Handoff。B 候选只恢复响应级确认后的单拍保护，该回归与既有 4 条 Handoff 回归合计 `5 passed, 94 deselected`。Durable 路径同口径 A 基线 `test_durable_confirmed_runtime_compaction_does_not_spawn_new_handoff` 也在 `handle_result_calls == 2` 处失败（实际 `1`）；B 候选通过，并额外断言后续独立恢复中的新压缩仍会生成新 Handoff（`phase=context_handoff`、`handoff_id` 改变）。`test_two_sequential_context_handoffs_keep_one_intent_generation` 与重复摘要阻断语义保持不变。这是确定性控制面 A/B，不是模型能力或性能实验。
- **真实 SVIP 复核**　沿用 `_temp/real_svip_compaction_handoff_stop_probe.py` 的同一夹具：`claude-fable-5-2`、`model_prompt.fable.privacy_first@1`、三个只读授权文件、`context_window=1600`、`compact_budget=1280`。修复 Durable 路径前，`_temp/real-compaction-handoff-stop-probe-4/journal/events.jsonl` 记录 `5` 次 `context_compacted`、`15` 次 `model_started`、`15` 次 `tool_completed`，最终 `beat_count=10`，`goal-state.json` 停在 `paused/context_handoff_repeated_digest`，`handoff_id` 被改写为 `3a683941b617b3f8dc9192315646c3d8`。接入持久路径后，`_temp/real-compaction-handoff-stop-probe-5/journal/events.jsonl` 记录 `7` 次 `context_compacted`、`9` 次 `model_started`、`21` 次 `tool_completed`，90 秒内未超时，`goal-state.json` 为 `completed/done/verified`、`beat_count=2`、`progress_revision=1`，`handoff_confirmed=true` 且 `handoff_id` 保持初始的 `handoff-real-durable`，`context_handoff.handoff_mode` 仍为 `sparse_projection`，没有再生成重复接管合同。
- **验证结果**　`test_goal.py` 为 `99 passed`；`test_goal_durable.py` 为 `141 passed`；Web Goal 相关的 `test_web_goal_handoff_rollback.py`、`test_web_goal_persistence.py`、`test_web_chat_goal_svip.py` 合计 `362 passed, 159 subtests passed`；`arch_guard.py` 为 `7/7`（保留债务 `22/22`）；`py_compile` 与 `git diff --check` 通过。
- **适用边界**　该一次性标记只存在于内存中，不写入 JSON、SQLite 或检查点，也不跨进程、跨重启保留；进程在确认后崩溃时仍按响应级确认合同重新进入接管流程。真实 SVIP 证据目前是同一窄窗口夹具上的 `probe-4` 与 `probe-5` 各 `1` 次探针，用于验证该回归的具体机制是否收敛，不构成每模型每任务 `5` 次完成率、Token 或耗时统计收益结论，也不证明 Provider 内部 KV Cache 迁移。本项不改变 Prompt、模型、预算、工具权限、安全路由或 Binary Grading。

### 2027-01-01　截断空响应不再触发适配器内部空响应重试

- **原始问题**　`OpenAIChatAdapter.complete_with_context()` 原先只在响应有正文、工具调用、拦截标志或 `incomplete=True` 时结束适配器内部空响应恢复循环，没有把 `finish_reason=length` 或 `max_tokens` 视为可交回内核的响应。当 Provider 返回空正文且完成原因为长度截断时，适配器会把该响应当成普通空回复，再次调用 `reserve_attempt()`、注入 `EMPTY_RESPONSE_RECOVERY` 并重发请求；此时第一笔响应尚未由内核结算，容易出现与真实剩余预算不符的 `budget_exceeded`，内核也看不到本应进入续作或抬升输出上限流程的截断响应。
- **原有认识与新增认识**　原先把 `incomplete` 当作适配器需要识别的全部未完成信号，忽略了截断本身就是 Provider 正常返回的终止原因。新增认识是：空正文加长度终止属于语义完整的传输响应，适配器必须原样交回内核；`incomplete` 表示响应内容是否需要后续处理，不能拿来替代 Provider 完成原因。截断处理、安全拒绝和 Provider 过滤继续由既有内核分类与适配器安全信号分别负责。
- **复用与位置取舍**　复用 `oi_core.engine.intent.TRUNCATION_FINISH_REASONS`，不在适配器重复定义 `length`/`max_tokens` 集合。只在 `complete_with_context()` 的“是否结束内部空响应重试”判断上增加截断完成原因，不新增状态、重试循环、事件、接口或第二套截断语义。该位置只决定是否把响应交回内核；随后由 `classify_response()` 决定截断续作或终止。`AnthropicMessagesAdapter` 继承该方法，其自身已将 `max_tokens` 映射为 `length`，因此同步受益。`ModelResponse.incomplete` 既有语义保持不变。
- **单因素消融**　在 `test_model_transport_contract.py` 新增参数化回归 `test_openai_truncated_empty_response_is_not_retried_as_empty`，分别覆盖 `length` 与 `max_tokens`。A 基线（修复前）两项都失败，实际 `seen_messages=3`、预留次数为 3，且第二次起带 `EMPTY_RESPONSE_RECOVERY`；B 候选只增加截断终止判断后两项通过，均只请求一次、只预留一次，并返回原始完成原因。相邻安全与推理回归保持通过，证明没有把 `MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER` 或 `INCOMPLETE_REASONING` 合并为截断。
- **真实 SVIP 复核**　沿用 `_temp/probe_multibundle_engineer_5x.py` 的四文件只读授权夹具，使用 `claude-fable-5-2`、`model_prompt.deepseek.structured` 顾问档案、`model_prompt.fable.privacy_first` 工程师档案、`max_turns=3`、`max_request_attempts=3`、`max_model_tokens=10000`。修复前 Fable 第 2 次原始摘要在 `_temp/real-svip-multibundle-fable-r2-20270101-135330/summary.json`：4 个 child 都在首次 `tool_calls` 后以 `budget_exceeded` 结束，诊断中的 `model_completed=4`、`model_started=8`、`budget_exceeded=4`，没有第二笔内核可见的 `finish_reason=length` 响应。修复后 Fable 第 3 次原始摘要在 `_temp/real-svip-multibundle-fable-r3-20270101-135938/summary.json`：`model_started=12`、`model_completed=11`、`output_truncated=5`、`budget_exceeded=2`，12 条工程师工具事件均无错误；其中 `task-alpha-read-sha256-cbaa3f8c` 的第二次模型响应被内核记录为 `finish_reason=length`、输出 `4096` Token，随后正常产生 `output_truncated(stage=continuation, continuation=1)` 并发起续作，第三次响应为 `finish_reason=length`、输出 `791` Token，最终以 `incomplete/output_truncated`、请求尝试 `3` 结束，不再走适配器内部空响应恢复。
- **验证结果**　完整 `test_model_transport_contract.py` 为 `78 passed`；`test_output_truncation_recovery.py` 为 `6 passed`；`test_runtime_diagnostics.py` 为 `17 passed`；`test_agent_runtime_engine.py` 为 `56 passed, 2 subtests passed`；`arch_guard.py` 7/7 通过（保留债务 `22/22`）；`py_compile` 和 `git diff --check` 通过。修改前备份位于 `backups/truncated-empty-retry-20270101-135748/`。
- **适用边界**　本项修复的是截断空响应与适配器内部空响应重试冲突，不改变 Prompt、模型、Token 预算、输出上限、工具权限、安全路由或 Binary Grading，也不把 Provider 过滤、模型拒答和传输错误归入截断。真实 SVIP 是同一夹具修复前后的各一次机制探针，不是每模型每任务五次统计；修复后批次仍因输出截断与模型预算未完成，不能据此宣称完成率、Token 或耗时改善，也不能消除高输出 Token 的根因。后续是否调整输出上限、续作策略或工程师 Prompt/预算仍需独立消融并做至少五次真实复测。


### 2027-01-01　工程师 Prompt profile 绑定独立推理档位

- **原始问题**　顾问与工程师共用会话级 `reasoning_effort`。真实 Fable 工程师在 `max` 下多次消耗完整 4096 输出 Token，只返回 `finish_reason=length` 和空正文，工具已经完成却无法收尾。
- **复用与最小改动**　复用已有 `PromptProfile`、`runtime_config_ref`、工程师 envelope 和子进程 payload，只在 `subagents.py` 的工程师 payload 解析处增加 profile 到运行档位的绑定。Fable 隐私 profile 使用 `low`，其他 profile 暂时沿用会话设置，未改变顾问请求、权限、工具或错误路由。
- **A/B 消融证据**　A 使用同一四文件只读夹具、同一 SVIP 模型、同一 profile 和预算，工程师继承全局 `max`，r7/r8 观察到 4 个 child 均 `incomplete/output_truncated`，失败响应均为空正文、无工具调用、`completion_tokens_details.reasoning_tokens=0`。B 只将工程师 Fable profile 绑定为 `low`，r12 为 4/4 `completed`，8 条工具事件无错误，3 个 child 两轮完成，1 个 child 三轮完成。r10 同时改动全局档位，只作方向性探针，不作为单因素主证据。
- **边界**　r12 是一次四子批次，证明机制和当前夹具下的可行性，不等于每模型五次成功率结论。Provider 的空截断仍单独记录为 `output_truncated`，没有归类为拒答、内容过滤或隐藏推理。其他工程师 profile 的独立推理档位、跨 Provider 能力和长期压力仍待单独消融。


### 2027-01-01　Fable 工程师推理档位五批真实复测

- **真实夹具**　沿用四个授权文件、DeepSeek 顾问、Fable 工程师、同一 Prompt profile、`max_turns=3`、`max_request_attempts=3` 和 `max_model_tokens=10000`。生产代码按 Fable profile 将工程师 `reasoning_effort` 绑定为 `low`，顾问仍使用会话级档位。
- **结果**　r13 至 r17 共 5 个批次、20 个工程师子任务全部 `completed`，批次均为 `completed`，工具事件 40 条，工具错误 0 条，`MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER`、`INCOMPLETE_REASONING` 和 Provider 容量错误均为 0。原始摘要分别位于 `_temp/real-svip-multibundle-fable-r13-20270101-142635/summary.json` 至 `_temp/real-svip-multibundle-fable-r17-20270101-142835/summary.json`。
- **成本与耗时**　20 个子任务的输入 Token 为 3032～4650，输出 Token 为 341～4787，墙钟耗时为 6.606～42.970 秒。出现 1 个高 Token、长耗时但仍完成的样本，不能据此宣称性能稳定性已经解决。
- **结论边界**　这组证据支持“Fable profile 的低推理档位能避免本夹具下的空截断并完成工具闭环”，不代表所有模型、任务和 Provider 都应使用 `low`。后续应为 Astra 与其他工程师 profile 建立独立运行参数和五次真实消融。


### 2027-01-01　Astra 工程师 profile 运行档位消融

- **消融问题**　Astra 继承会话级 `max` 时，五批20个子任务中出现1次 `output_truncated`，并有多次110～152秒、5000～7000输出Token的长请求。
- **A/B结果**　A为原有 Astra profile 继承 `max`，完成19/20。B只在工程师阶段把 Astra profile 设为 `low`，同一四文件夹具、模型、顾问、预算和验收规则下完成20/20，工具事件40条、错误0条，输出Token为107～318，耗时为6.437～11.187秒。
- **设计决策**　复用现有 profile 到子进程 payload 的绑定逻辑，将 `model_prompt.astra.authorization_first` 与 Fable 一样绑定 `low`。顾问仍保持会话配置，其他未测 profile 不改变。
- **边界**　A/B均为五批真实SVIP证据，结论只适用于当前模型、Provider和只读工具夹具。不能据此推断所有任务都应使用低推理档，也没有证明Provider缓存或长程压力收益。


### 2027-01-01　运行档位绑定改用 Prompt profile 的 runtime_config_ref

- **原始问题**　Astra 与 Fable 的工程师推理档位已经通过真实消融确定，但实现仍按 `prompt_id` 判断，运行配置引用没有真正参与调度。
- **最小改动**　复用 `PromptProfile.runtime_config_ref` 这个既有、可序列化且已做注册表一致性校验的字段。工程师子进程根据两个已验证的 runtime reference 选择 `low`，顾问和其他 profile 保持原行为。没有新增字段、第二套配置表或新的状态机。
- **验证**　Prompt profile 定向测试8项通过，代码编译和差异检查通过。此前 Astra、Fable 各5批真实SVIP结果作为运行档位证据继续有效。
- **边界**　runtime reference 到具体参数的映射仍是内核内的受控白名单，尚未开放任意配置注入。新增 profile 必须先做独立真实消融，不能自动继承 `low`。


### 2027-01-01　阻断 Goal 多Bundle 父级被顾问证据伪完成

- **原始问题**　多Bundle工程师批次中，父运行结果没有 `tool_calls/tool_results` 时，`goal_verifier` 仍可返回一个已经出现在 sibling 批次中的通用 `evidence_ref`。旧路径把该引用直接生成父 Bundle 的 accepted `BinaryGrade`，可能把局部工程师证据错误投影为整个 Goal 已完成。
- **复用与最小改动**　复用已有 `_automatic_binary_grade`、`_evaluate_multi_bundle_completion` 和批次 Verifier 路径。只改变 `WebGoalTaskAdapter.handle_result` 的多Bundle分支，使父级即时 Grade 只能来自当前父运行的受控工具回执；单Bundle与批次验证路径保持不变。现有 `proposal_id` 绑定不重复实现。
- **A/B消融证据**　A为原路径，同一多Bundle夹具清空父结果工具回执，并让 `goal_verifier` 返回 `tool_success`，会得到 `completed/verified` 和 accepted 父 Grade。B只改父 Grade 来源，同一输入返回 `paused/awaiting_verification`、`verified=false`、`binary_grade=None`。定向回归同时保留 foreign `proposal_id` 的适配器和恢复阻断。
- **验证结果**　`test_web_chat_goal_svip.py -k "sibling_tool_success_cannot_synthesize_parent_grade or foreign_proposal_blocks_adapter_and_recovery or parent_verifier_cannot_skip_sibling_evidence or batch_verifier_can_close_parent_verifier_obligation"` 为4 passed。完整多Bundle回归与架构检查待本轮收尾后运行。
- **适用边界**　本修复只收紧多Bundle父级即时 Grade 的证据来源，不改变真实工程师批次的 accepted receipt、批次 Verifier 或单Bundle完成语义。它不证明跨进程 Goal JSON 与 SQLite 的物理原子性，也不涉及 Provider 缓存迁移。

### 2027-01-01　多Bundle批量验证器必须绑定父任务

- **原始问题**　上一项修复阻断了父运行结果通过 `goal_verifier` 借用 sibling 工具回执完成父级 Grade，但 `_evaluate_multi_bundle_completion` 仍允许批量 Verifier 返回一个与 sibling 重叠的 `verifier:*` 引用。在没有父 Bundle 回执或既有父 Grade 时，这个引用可以让父任务得到 `completed/verified`，证据作用域仍然不清晰。
- **原有认识与新增认识**　原先认为批量 Verifier 的 allowlist 已足以约束证据。新增认识是 allowlist 只能证明引用来自本批次，不能证明引用属于当前父任务。父任务没有自己的回执或已持久化 Grade 时，验证器必须显式声明并匹配当前父 `task_id`，否则不能合成父级 Grade。
- **复用与最小改动**　复用 `_invoke_engineer_batch_verifier`、现有 `available_refs` allowlist 和 `_evaluate_multi_bundle_completion`，将辅助函数扩展为返回 `parent_bound`，仅在多Bundle且没有父级输入证据时传入 `parent_task_id` 并校验验证器返回值。单Bundle恢复及已有父 Grade 的路径不增加绑定要求，避免改变原有合法回退契约。
- **A/B消融证据**　A为旧路径，同一多Bundle夹具中父 Bundle 无工具回执，sibling 与父任务共享 `verifier:parent-check`，批量 Verifier 返回该引用，结果为 `completed/verified`。B只增加父任务绑定，未返回匹配 `parent_task_id` 时结果为 `paused/awaiting_verification`，`verified=false` 且无 Grade。补充的合法样本显式返回匹配 `parent_task_id` 后仍可完成父级验证，说明修复没有删除验证器闭环。
- **验证结果**　定向多Bundle回归 `4 passed`，全部多Bundle回归 `25 passed, 33 subtests passed`，完整 `test_web_chat_goal_svip.py` 为 `340 passed, 159 subtests passed`。`arch_guard.py` 为 `7/7`，代码编译和 `git diff --check` 通过。
- **适用边界**　本项只约束多Bundle父级批量验证器的证据归属，不改变工程师执行、并行调度、Prompt、Token预算或 Provider 行为。没有在本轮重跑真实 SVIP，已有五次真实工程师批次证据继续有效。Provider KV Cache 跨模型迁移、连续多代次 Goal 收敛和跨文件原子事务仍未验证。

### 2027-01-01　SVIP恢复后的真实烟测复核

- **复核目的**　此前多轮真实Goal实验曾受Provider容量与截断影响，需要先确认当前SVIP端点恢复，再决定是否启动新的长程夹具。复核只使用已有的三次连续烟测，不改变生产代码、Prompt、预算或工具集合。
- **真实结果**　从项目`.env`临时注入`SVIP_BASE_URL`、`SVIP_API_KEY`、`SVIP_MODEL_NAME`到单次子进程，未向输出或文件写入凭据。`smoke_real_model.py`连续运行3次，模型为`deepseek-v4.1-flash-1214`，S1至S9每次均为1，S10为1，`overall_pass=true`。原始结果位于`_temp/smoke-v6-20270101-152044/result.json`。
- **结论边界**　这条证据只说明当前SVIP端点可以完成既有烟测夹具，不能推出多工程师并行、上下文接管、Token效率、长程稳定性或Provider缓存迁移收益。后续真实实验仍须沿用固定任务、固定Prompt profile、固定预算和原始日志保存规则，并把Provider容量失败单独分类。

### 2027-01-01　父任务证据绑定修复后的五次真实顾问到工程师闭环

- **真实夹具**　沿用四个授权文件、同一目标、同一验收Rubric、DeepSeek顾问档案`model_prompt.deepseek.structured@5`、Astra工程师档案`model_prompt.astra.authorization_first@2`、`max_turns=4`、`max_request_attempts=3`和`max_model_tokens=12000`。本批次在父任务批量验证器增加`parent_task_id`绑定后运行，未改变任务或评分口径。
- **结果**　Run 30至34共5次真实SVIP运行。每次顾问都生成4个独立Bundle，4个工程师均完成，accepted receipt为4/4，批次聚合Grade为`accepted`，父Goal最终收尾为`goal_finalization_ok=true`。5次共40条工具事件，工具错误和拒绝均为0。每次原始摘要分别位于`_temp/real-svip-multibundle-astra-r30-20270101-152324/summary.json`至`_temp/real-svip-multibundle-astra-r34-20270101-152451/summary.json`。
- **拒答与Provider分类**　原始诊断未出现`MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER`、`INCOMPLETE_REASONING`、`TRANSPORT_ERROR`、`budget_exceeded`或`output_truncated`。这组结果没有把Provider容量失败算作OI能力结论。
- **成本与耗时**　每个四工程师批次合计墙钟为28.607至32.077秒，输入Token为6704至6882，输出Token为621至805。该统计是当前固定夹具的五次范围，不代表一般任务的性能分布，也没有与Claude Code或其他产品做同口径对照。
- **结论边界**　这组证据支持“父任务证据绑定修复后，真实SVIP的顾问拆分、并行工程师执行、accepted receipt聚合和父Goal收尾可以连续闭环”。它没有验证上下文80%接管、Provider KV Cache迁移、多代次重规划或长时间强杀恢复，也不能替代这些路径的独立五次实验。

### 2027-01-01　真实SVIP长程驱动的短时压缩校准

- **校准目的**　用已有`longhaul_driver.py`验证真实模型、工具调用、SQLite事件账本和上下文压缩能否在同一驱动中连续工作。短时校准只验证机制，不把30秒结果外推成6小时稳定性。
- **预算夹具边界**　第一组`_temp/longhaul-calib-20270101-1527`使用`context_window_tokens=16000`和`max_model_tokens=5000`，尚未发起模型请求就因本地预算无法覆盖已有输入而结束，`termination.reason=runtime_budget_exceeded`。该样本归类为Harness预算夹具配置失败，不计入Provider或模型能力结论。
- **真实压缩结果**　第二组`_temp/longhaul-compact-calib-20270101-1529`使用同一SVIP模型、30秒校准、`context_window_tokens=5000`和12000字符授权内容预灌。真实运行5轮、5次工具调用，工具失败0次，事件账本`ordinal_continuous=true`、重复调用0次。触发3次压缩，其中`auto`和`overflow`各产生有效压缩，`micro`因没有可删除内容而保持原样。`prompt_last_first_ratio=2.1`，相较未触发压缩的第一组5.24明显收敛。
- **终止分类**　第二组最终`termination.reason=runtime_incomplete`、`error_kind=output_truncated`，由`beat_max_turns=2`的短时夹具触发，不是Provider容量失败，也没有工具错误或内容过滤。该批次的红线总验收仍为false，因为短时窗口无法达到长期测试要求的提示词峰值和持续时间。
- **结论边界**　证据支持“真实SVIP可以触发OI的80%附近压缩并保持SQLite事件序号连续”，不支持6小时稳定性、连续多代接管、长任务完成率或性能收益结论。后续需要独立的更长时限和多次真实批次，并继续区分预算门禁、输出截断、Provider容量和Harness恢复错误。

### 2027-01-01　真实压缩后的截断续作短时复核

- **夹具变化**　在上一组`context_window_tokens=5000`、预灌12000字符和30秒校准基础上，只把单Beat `beat_max_turns` 从2提高到4，其他模型、端点、工具、预算和输入保持不变。
- **真实结果**　`_temp/longhaul-compact-continuation-20270101-1530/termination.json` 记录校准截止而正常结束，6次工具调用均完成，工具失败0次，无效调用0次，`category_counts.completed=6`。运行中触发5次压缩，其中3次产生有效字符下降，`prompt_last_first_ratio=1.53`。没有出现Provider过滤、模型拒答或传输错误。
- **消融解释**　相较`beat_max_turns=2`的上一组，当前夹具没有在短时窗口内以`output_truncated`终止，说明增加单Beat续作空间后，压缩和续作路径可以继续向下一个工具闭环推进。由于两组真实运行只各1次，且总时长只有30秒，不能把差异归因成普遍性能收益。
- **适用边界**　红线总验收仍为false，因为短时夹具的提示词峰值低于长期目标，且没有覆盖跨进程强杀、上下文接管、模型切换和多代重规划。该结果只作为后续长程实验的参数选择依据。

### 2027-01-01　120秒真实长程压缩连续样本

- **夹具**　沿用真实SVIP、`context_window_tokens=5000`、12000字符授权内容预灌、`beat_max_turns=4`和`max_model_tokens=50000`，只把校准时长从30秒提高到120秒。
- **结果**　运行实际持续44.117秒，完成7轮和7次工具调用，工具失败0次，分类为`completed=7`。期间触发6次压缩，其中4次产生有效压缩，提示词首尾比为1.66。SQLite账本完整性为`ok`，主会话序号连续，无重复调用或阻塞中的工具调用。原始证据位于`_temp/longhaul-compact-120s-20270101-1532/termination.json`与同目录`calibration.json`。
- **终止分类**　终止原因为`runtime_incomplete`，错误文本为`length`，请求尝试3次。该样本是模型长度终止后的短时运行结束，不是Provider容量错误、内容过滤或工具失败。
- **消融含义与边界**　相较30秒校准，延长时长让压缩重复触发且事件账本保持一致，支持压缩控制链的连续性。红线总验收仍为false，原因是短窗口峰值低于长期目标且仍出现长度终止。下一步应单独改变输出上限或续作预算，不能把本样本解释为长程完成率或性能收益。

### 2027-01-01　长程驱动增加受限的单次输出上限参数

- **缺口**　`longhaul_driver.py`的真实适配器把单次响应输出上限固定为4096，无法在不改代码的情况下做输出上限消融。120秒真实夹具在`beat_max_turns=8`下仍以`length`结束，需要把输出上限作为明确、可复现的实验变量。
- **最小实现**　给`LonghaulModelAdapter`增加受限的`output_token_limit`构造参数，并在命令行增加`--model-output-tokens`。默认值仍为4096，参数必须是1到50000000之间的整数，父模型和子模型共用同一个显式上限。没有新增预算账本或第二套请求路径。
- **确定性验证**　新增构造参数、命令行默认与覆盖、Provider请求体`max_tokens`以及非正数拒绝测试。`test_longhaul_transport.py`为15 passed，代码编译和差异检查通过。
- **真实A/B**　A为上一组`beat_max_turns=8`、输出上限4096，运行76.595秒、12次工具调用、9次压缩、4次有效压缩，最终`runtime_incomplete/error=length`。B只改`--model-output-tokens=8192`，运行26.818秒、8次工具调用、4次压缩、3次有效压缩，同样以`runtime_incomplete/error=length`结束。两组工具失败均为0，B没有证明长度终止或长程完成率改善。原始B证据在`_temp/longhaul-compact-120s-output8192-20270101-1536/termination.json`与`calibration.json`。
- **保留理由与边界**　该参数保留为可审计的实验控制量，默认语义和成本口径不变。当前A/B不支持把提高输出上限作为已验证优化，后续需要固定更长任务、检查具体截断响应和续作策略，再决定是否调整默认值。

### 2027-01-01　定位长度终止的上下文预算根因

- **原始现象**　输出上限8192的B组仍以`runtime_incomplete/error=length`结束，表面上看像Provider忽略了更高的`max_tokens`。
- **直接证据**　B组第6拍的`model_started`事件记录输入估算4910、上下文窗口5000，随后`budget_snapshot`显示`output_tokens=90`。内核按剩余上下文空间把请求输出上限压到90，Provider并没有获得8192的有效输出空间。运行时在该响应后记录`runtime_error(category=incomplete,error=length)`，工具事件仍全部成功。
- **新增认识与取舍**　提高适配器的单次输出上限无法修复“输入已经逼近上下文窗口”的问题，继续抬高Provider参数只会增加无效实验成本。当前新增参数保留，因为它能让实验明确区分Provider上限与内核上下文上限。下一项应单独验证“剩余输出空间低于阈值时先触发有效压缩或暂停请求”，位置应在内核上下文准备层，不能由Provider适配器猜测。
- **适用边界**　该结论来自固定5000 Token窗口的一次B组真实运行，不外推到大窗口模型，也没有改变生产默认值。它解释了当前短夹具的长度终止来源，但尚未证明新的预压缩阈值策略收益。

### 2027-01-01　为上下文准备增加可选最小输出空间阈值

- **原始问题**　真实长程B组虽然把适配器输出上限提高到8192，但内核在输入估算接近5000 Token窗口时仍把有效输出空间压到90 Token，最终以`length`终止。
- **原有认识**　只要上下文能容纳1个输出Token，窗口准备阶段就允许继续请求，压缩函数虽然已有`minimum_output_tokens`参数，但运行时没有把更高阈值接入。
- **设计决策**　复用现有`compact_messages_to_fit`的`minimum_output_tokens`，为`AgentRuntime`增加可选`minimum_context_output_tokens`。默认`None`保持旧行为，显式设置时要求上下文准备先满足该阈值，仍不足则在模型请求前以现有`context_window`终态停止。
- **消融证据**　离线定向测试覆盖默认兼容、阈值参数透传、可满足阈值的请求上限以及无法满足阈值时模型零请求。相关运行时、压缩预算和窗口分级测试共138 passed、132 subtests passed。该结果只证明确定性契约，不等于真实SVIP性能收益。
- **适用边界**　当前未把阈值设为生产默认值，也未把Provider容量失败计入OI能力结论。后续需在SVIP恢复后用同一长程夹具进行5次真实复测，单独记录压缩次数、输出空间、长度终止和工具成功率。

### 2027-01-01　SVIP恢复后的同口径长程五次复测

- **夹具与口径**　沿用`longhaul_driver.py`的真实SVIP夹具，模型为`deepseek-v4.1-flash-1214`，上下文窗口5000、单次输出上限8192、预灌12000字符、单Beat最多8轮、校准上限120秒。该驱动当前尚未暴露新增加的`minimum_context_output_tokens`参数，因此本批次验证的是基线长程行为和根因复现，不把它当作阈值策略收益证明。
- **五次结果**　原始目录为`_temp/longhaul-threshold-5x-20270101/r1`至`r5`。r1运行64.491秒、8轮、6次工具调用、2次工具失败、1次无效调用、5次压缩、1次有效压缩，最终`runtime_incomplete/length`。r2运行57.394秒、15轮、13次工具调用、工具失败0、无效调用0、11次压缩、4次有效压缩，最终`runtime_budget_exceeded`。r3运行45.140秒、5轮、5次工具调用、工具失败0、无效调用0、3次压缩、1次有效压缩，最终`runtime_incomplete/length`。r4运行106.742秒、17轮、22次工具调用、工具失败0、无效调用0、12次压缩、8次有效压缩，最终`runtime_budget_exceeded`。r5运行15.790秒、3轮、2次工具调用、工具失败0、无效调用0、2次压缩、0次有效压缩，最终`runtime_incomplete/length`。
- **证据解释**　五次均成功建立真实SVIP请求并完成SQLite账本连续性检查，没有把Provider容量失败混入结论。该批次观察到3/5次长度终止、2/5次本地预算终止，只有r1出现工具失败和无效调用。它说明当前长程夹具仍受上下文压缩、输出长度和预算收口共同影响，不能据此宣称长程稳定性已达标。
- **下一步**　将同一夹具接入`minimum_context_output_tokens`显式参数后再做成对五次A/B，单独比较低剩余输出空间、长度终止、压缩次数、工具成功率和Token账本。Provider容量失败继续单列为基础设施阻塞。

### 2027-01-01　长程夹具接入最小上下文输出阈值参数

- **缺口**　上一轮新增的`minimum_context_output_tokens`只有SDK离线契约，长程真实夹具无法显式启用，真实复测只能作为基线。
- **最小实现**　`longhaul_driver.py`增加`--minimum-context-output-tokens`，同时传给父Runtime和工程师子Runtime，默认`None`保持历史夹具不变，非法非正数在启动前拒绝。没有新增模型请求路径或第二套预算账本。
- **验证**　`test_longhaul_transport.py`与`test_agent_runtime_engine.py`合计73 passed、2 subtests passed，架构检查7/7通过。尚未把真实阈值A/B写成结论，接下来固定同一SVIP夹具各跑5次。
- **边界**　该参数只约束OI在发请求前保留的上下文输出空间，不代表Provider一定按上限生成，也不替代长度终止、工具失败和本地预算分类。

### 2027-01-01　最小上下文输出阈值真实SVIP五次复测

- **同口径变量**　沿用上一批长程夹具，模型、输入预灌、上下文窗口5000、单次输出上限8192、Beat上限8、校准上限120秒均不变，只增加`--minimum-context-output-tokens=256`。原始日志位于`_temp/longhaul-threshold256-5x-20270101/r1`至`r5`。
- **请求空间证据**　5次`budget_snapshot.phase=request_prepared`中的最小请求输出上限分别为296、294、679、365、258，均不低于256。未启用阈值的同口径基线对应最小值为98、14、845、11、529，存在两次明显低空间请求。该证据证明阈值门禁在真实SVIP运行中生效。
- **运行结果**　r1最终`runtime_budget_exceeded`，13轮、9次工具调用、工具失败0、5次压缩、5次有效压缩。r2最终`runtime_incomplete`，7轮、4次工具调用、工具失败1、5次压缩、1次有效压缩。r3最终`runtime_budget_exceeded`，13轮、10次工具调用、工具失败1、9次压缩、4次有效压缩。r4最终`runtime_budget_exceeded`，14轮、10次工具调用、工具失败1、10次压缩、4次有效压缩。r5最终`runtime_incomplete`，9轮、7次工具调用、工具失败0、8次压缩、3次有效压缩。
- **结论边界**　真实证据支持“阈值策略能阻止低于256Token的请求发送”，不支持“长程完成率已经提升”或“长度终止已消失”。本批次仍有预算终止、长度终止和工具失败，且Provider容量失败没有计入OI能力结论。后续应把阈值作为可调实验变量继续做256、512等固定对照，而不是直接改生产默认值。

### 2027-01-01　记录上下文输出阈值的运行时诊断配置

- **缺口**　真实日志可以从`budget_snapshot`反推请求输出上限，但没有直接记录本次Runtime是否启用了`minimum_context_output_tokens`，审计时容易把阈值版和基线混淆。
- **最小实现**　在`runtime_config`诊断事件及只读trace投影中加入`minimum_context_output_tokens`，允许`None`，不记录提示词正文、凭据或模型响应内容。
- **验证**　运行时诊断、trace reader和AgentRuntime定向测试共97 passed、2 subtests passed，架构检查7/7通过。
- **适用边界**　该字段只证明配置被装配，不证明每个请求都达到阈值。请求级结论仍须结合`budget_snapshot.phase=request_prepared`和原始事件复算。

### 2027-01-01　512Token阈值消融暴露工具进程强杀边界

- **消融状态**　512Token批次只完成了r1至r4的部分过程，r1在120秒校准截止时完成12次工具调用且无工具失败，r2、r3已落盘，r4的事件停在模型授权的`find / -maxdepth 6`工具调用，批处理被安全中止，r5未启动。因此不把该批次写成完整五次结论。
- **新增问题**　真实长程中，工具命令触发递归文件搜索后，父Shell和孙进程可能让超时清理迟迟不返回。该现象属于工具执行器鲁棒性问题，不是Provider容量失败。
- **最小修复**　Windows`_kill_tree`在`taskkill /T`后增加有界`wait`，若父进程仍存活则补充`kill`和再次有界等待。新增离线测试证明1秒工具超时能在5秒内返回失败结果。
- **验证边界**　工具超时定向测试16 passed。512Token批次保留在`_temp/longhaul-threshold512-5x-20270101`供复核，但不计入完整A/B统计。后续应在强杀修复后重跑完整512Token五次。

### 2027-01-01　512Token阈值消融补齐后的真实结果

- **补测**　强杀修复后只补跑原批次未完成的r4、r5，原始证据位于`_temp/longhaul-threshold512-retry-20270101/r4`和`r5`。两次均完成完整终止落盘，未再出现递归搜索工具阻塞批次。
- **结果**　r4最终`runtime_budget_exceeded`，112.012秒、20轮、25次工具调用、工具失败2、无效调用1、13次压缩、9次有效压缩，请求准备阶段最小输出上限513。r5最终`runtime_budget_exceeded`，64.016秒、17轮、19次工具调用、工具失败0、无效调用0、13次压缩、8次有效压缩，最小输出上限574。
- **结论边界**　与原批次r1-r3合并后，512Token阈值五次都有真实终止证据，5次请求最小输出空间均不低于512。该批次没有证明完成率提升，预算终止仍是主要终态，工具失败只在r4出现。强杀修复证明了超时清理可以收口，但不把单次修复样本外推为所有Shell场景稳定。

### 2027-01-01　区分模型Token预算不足与长度终止

- **原始问题**　真实长程日志里的`runtime_budget_exceeded`错误文本已经说明是模型Token预算不足，但`termination.json`的`error_kind`为空，无法和`length`终止稳定区分。
- **最小修复**　在请求输入已消耗预算、无法保留一个输出Token的分支显式设置`totals.error_kind="budget"`，不改变预算拒绝和停止顺序。
- **验证**　新增输入预算耗尽分类测试，运行时预算与AgentRuntime定向测试共76 passed、2 subtests passed，架构检查7/7通过。
- **适用边界**　该字段只改善终止归因，不增加Token预算，也不把预算终止解释为Provider失败或模型能力失败。后续报告可以分别统计`budget`、`incomplete/length`和工具失败。

### 2027-01-01　真实SVIP验证预算终止分类字段

- **真实夹具**　使用`deepseek-v4.1-flash-1214`、上下文窗口5000、最小输出阈值256、单次输出上限8192和`max_model_tokens=5000`的短时夹具，原始证据在`_temp/longhaul-budget-classification-20270101/termination.json`。
- **结果**　运行在8.114秒后以`runtime_budget_exceeded`结束，`error_kind`明确为`budget`，SQLite序号连续，工具失败0次。该样本只验证字段分类和落盘完整性，不用于评价模型或OI长程能力。

### 2027-01-01　检查点补充运行终态与错误分类

- **原始问题**　预算耗尽后，检查点已有预算计数、未决工具和审批引用，但没有保存本次运行的终态、错误类别和有界错误说明，恢复链无法仅凭检查点区分预算终止与其他失败。
- **复用与位置取舍**　复用现有`TaskDriver.checkpoint_document`和SQLite检查点存储，不新建Goal账本或恢复状态机。结果元数据放在驱动生成的检查点中，存储层继续只校验原有必需字段，避免改变既有恢复权威顺序。
- **最小实现**　增加`run_status`、`error_kind`和`error`三个可选字段。状态统一取枚举值，错误类别限制128字符，错误说明限制1000字符，不保存模型正文、工具参数或凭据，`schema_version`仍为1。
- **消融证据**　移除这三个字段时，预算耗尽检查点只能提供`budget`计数，无法直接复算终态类别。保留后，离线测试验证空结果兼容、状态写入和长度截断，`test_version_sync.py`共6项通过。该测试证明契约与有界性，不证明自动恢复已经改变。
- **适用边界**　这些字段是恢复诊断和顾问路由的输入，不会自动把`budget_exceeded`变成可继续执行的状态，也不替代SQLite中的运行状态和工具账本。真实SVIP预算分类仍以原始运行日志为准，后续需单独验证Goal控制器是否消费这些字段。

### 2027-01-01　恢复计划转发检查点终态

- **原始问题**　上一项已经把`run_status`、`error_kind`和`error`写入检查点，但`build_resume_plan`只返回预算与位置信息，Goal适配器仍拿不到这些诊断字段。
- **复用与位置取舍**　复用现有`CheckpointMixin.build_resume_plan`，只把检查点中的三个可选字段投影到恢复计划顶层，不改变权威账本查询、恢复顺序、预算折算或状态机。
- **消融证据**　不做该投影时，顾问或适配器必须重新读取原始检查点才能区分预算耗尽和其他失败。加入后，`test_goal_durable.py`验证字段存在时逐值转发，缺失时降级为空字符串，整文件142项通过。
- **适用边界**　这是恢复信息的传递契约，不会自动重试、切换模型或解除预算限制。恢复计划中的终态仍是诊断输入，是否暂停、对账或重新规划仍由Goal控制链决定。

### 2027-01-01　恢复终态进入TaskDriver诊断事件

- **原始问题**　恢复计划已经携带检查点终态，但`task_resume_plan`诊断事件只记录位置、预算和未决调用数量，Web观测层仍看不到预算耗尽或错误分类。
- **复用与位置取舍**　复用TaskDriver现有恢复事件和RuntimeDiagnostics白名单，仅增加三个有界字段，不让诊断事件参与恢复决策，也不把错误正文扩展为模型输出或工具明细。
- **消融证据**　移除字段时，适配器能拿到分类，诊断订阅者却无法观察。保留后，诊断测试验证`budget_exceeded`、`budget`和有界错误说明均可落盘，18项测试和2个子测试通过。
- **适用边界**　这是可观测性补强，不改变预算耗尽、拒答或恢复状态机。错误类别和说明仍受长度限制，Provider容量失败仍需单独归因。

### 2027-01-01　恢复时保留检查点错误分类

- **原始问题**　恢复计划已携带检查点的`error_kind`，但Goal恢复后只保留运行状态，Provider过滤或模型拒答的分类可能丢失。
- **复用与位置取舍**　复用GoalState已有`failure_classification`字段，在Goal恢复入口消费已投影的检查点字段，不新增第二套错误账本，也不让错误分类改变执行调度。
- **最小实现**　仅对已知分类做显式映射，例如`provider_content_filter`映射为`PROVIDER_CONTENT_FILTER`，并在分类为空时持久化。已有分类不被覆盖，未识别类别保持原样，不自动重试、换模型或拆题。
- **消融证据**　移除映射时，恢复后的Goal无法从状态快照识别Provider过滤。保留后，定向测试验证过滤分类可持久化，后续拒答分类不会覆盖既有分类，Goal与诊断回归共161项通过、2个子测试通过，架构检查7/7通过。
- **适用边界**　该改动只保存恢复证据，不代表恢复可以继续执行。Provider过滤和明确拒答仍需停止该分支，真实SVIP恢复场景尚未用容量恢复后的五次夹具复测。

### 2027-01-01　SVIP恢复后的三次真实烟雾验证

- **夹具与口径**　复用`smoke_real_model.py`，只在当前进程从`.env`注入`SVIP_BASE_URL`、`SVIP_API_KEY`和`SVIP_MODEL_NAME`，没有把凭据写入代码、日志或报告。三次使用同一文件读取任务、同一工具和同一验收规则。
- **结果**　原始证据位于`_temp/smoke-v6-20270101-170048`。3/3运行通过S1至S10，均为`completed`，每次2轮模型请求，输入Token为834至837，输出Token为62至75，工具调用均为`result_committed`。
- **证据解释**　该批次证明当前SVIP连接、工具结果落账、事件顺序和重复运行夹具可用。它不是长程Goal稳定性、拒答分类完整性或跨模型能力比较的证据，也没有把Provider容量失败混入OI能力结论。
- **适用边界**　后续仍需在同一真实服务上补做Goal恢复、上下文接管和多进程SSE的长程夹具。跨进程SSE已有离线子进程回归，但尚未以真实SVIP模型作为上游完成联合验证。

### 2027-01-01　真实SVIP Goal最小闭环

- **夹具与口径**　使用临时工作区`_temp/real-goal-smoke-20270101-170318`，通过`ChatSession.goal_action(start)`启动单步无副作用任务，模型为`deepseek-v4.1-flash-1214`，目标是返回固定标记，限制为2轮。
- **结果**　真实请求完成，`journal/events.jsonl`记录29个事件，包含`model_started`、`model_completed`、`model_text_delta`、`checkpoint_saved`和`budget_snapshot`。Goal检查点保存为revision3，beat_count为1。
- **重要边界**　最终Goal状态为`paused`、reason为`awaiting_verification`，不是`completed`。本次没有注入确定性Goal verifier，系统正确拒绝把模型文本自述直接当验收通过。
- **下一步**　补一个不依赖模型自述的确定性verifier真实夹具，验证同一Goal从模型完成到`completed`的证据门，以及中断后从检查点恢复的状态连续性。

### 2027-01-01　真实SVIP Goal确定性验收闭环

- **夹具与取舍**　沿用最小无副作用任务，唯一变量是通过`ChatSession`构造参数注入确定性`goal_verifier`，返回固定证据引用。没有把verifier放入用户请求payload，避免让客户端伪造验收结论。
- **结果**　原始证据位于`_temp/real-goal-verified-20270101-170454`。真实模型请求完成后，Goal状态为`completed`，reason为`verified`，证据引用为`host:real-goal-smoke`，事件日志包含模型开始、完成、文本增量、检查点和运行摘要事件。
- **消融证据**　不注入verifier时，同口径样本停在`paused/awaiting_verification`。注入确定性verifier后进入`completed`，说明完成状态由证据门控制，而不是由模型文本自述控制。
- **适用边界**　verifier本身是固定测试夹具，不能代表领域验收器已经完备。Goal中断恢复、上下文接管和真实工具任务仍需单独验证，上一轮把verifier放入请求payload的失败样本保留在`_temp/real-goal-verified-20270101-170431`。

### 2027-01-01　真实SVIP Goal停止与恢复边界

- **夹具与操作**　真实SVIP最小Goal启动后立即调用Web Goal `stop`，等待后台线程退出，再调用`resume`。原始证据位于`_temp/real-goal-recovery-20270101-170606`。
- **结果**　停止后状态为`cancelled/stopped`，generation为1，`can_resume=true`。随后`resume`返回可接受，但最终状态仍为`cancelled`，generation变为2，未重新进入模型执行，事件日志记录了两个检查点和控制决策。
- **结论**　当前实现把用户主动取消视为终态，不能把该路径算作可恢复中断。`can_resume`投影与终态语义存在表面不一致，后续应单独设计“可恢复中断”状态或在恢复入口拒绝终态恢复，不能静默声称已完成长程恢复。
- **适用边界**　该样本不涉及进程崩溃或上下文80%接管，不能替代这两类恢复测试。此次没有修改生产代码，先保留真实反例作为后续消融基线。

### 2027-01-01　取消终态不再伪装为可恢复

- **原始问题**　真实停止样本中，Goal已经是`cancelled`，Web投影仍给出`can_resume=true`，后续`resume`返回可接受却没有重新执行，造成前端状态和实际终态不一致。
- **最小实现**　复用现有终态集合，在取消投影中把`can_resume`设为false，并在恢复入口拒绝所有终态Goal，返回`invalid_goal_state`。没有新增状态，也没有改变可恢复的暂停、待审批和待对账路径。
- **消融证据**　离线回归验证取消后`can_resume=false`，再次恢复被明确拒绝，Goal相关定向测试2项通过，架构检查7/7通过。真实反例仍保存在`_temp/real-goal-recovery-20270101-170606`。
- **适用边界**　该修复只收紧用户主动取消语义，不实现进程崩溃恢复。后续需要用非终态检查点验证中断后继续执行，并区分取消、崩溃和上下文接管。

### 2027-01-01　真实SVIP进程强杀后的恢复闭锁

- **夹具与操作**　子进程使用真实SVIP启动Goal，确认启动结果落盘后强杀进程。第二进程重新打开同一工作区并调用`recover`。修正后的原始证据位于`_temp/real-goal-crash-recovery-20270101-171100`。
- **结果**　第二进程识别到旧状态并接受恢复入口，但最终停在`needs_reconciliation/reconciliation`，reason为`pending_task_start_requires_reconciliation`，没有继续发起模型或工具执行。
- **结论**　跨进程恢复的安全闭锁生效，未知的启动意图不会被自动重放。当前证据不能证明Goal能从强杀后的非终态检查点自动继续，仍需要明确的人工作账或可验证的恢复动作。
- **适用边界**　该批次是一次真实SVIP强杀样本，不是五次稳定性统计。第一次夹具在侧车落盘前结束，已单独保留，不与本批次合并计算。

### 2027-01-01　人工对账后再恢复的显式路径

- **现有能力**　Web Goal已经提供`continue_after_reconciliation`，要求`confirmed=true`、非空证据、匹配的`pending_task_start`、无未决工具操作和有效任务绑定。它只把任务重新置为`queued`并返回`ready_for_recovery`，不会在同一请求中启动模型。
- **离线证据**　跨进程Goal恢复与人工对账定向回归共24项通过、6个子测试通过，覆盖启动意图、任务代次、预算确认和恢复前不启动模型。
- **真实边界**　真实强杀样本已到达`needs_reconciliation`，但本轮没有伪造工程师合同或人工证据继续执行。因此当前结论是“安全地等待明确对账”，不是“自动恢复已完成”。
- **下一步**　构造真实SVIP、真实工程师合同、真实文件证据的完整五次对账后恢复夹具，再测恢复成功率、重复执行和代次隔离。

### 2027-01-01　真实SVIP Goal工具闭环

- **夹具与口径**　使用临时工作区中的授权文件`workspace/a.txt`，真实SVIP模型按用户指令调用`read_file`，再由固定Goal verifier提供有界证据引用。任务、工具和验收条件在单次运行中固定。
- **结果**　原始证据位于`_temp/real-goal-tool-20270101-171315`。Goal最终为`completed/done`，reason为`verified`，事件共138条，包含模型增量、工具授权、工具启动、工具完成、工具批次摘要和二次模型收口事件，事件中能复算授权文件标记。
- **结论边界**　该样本证明真实SVIP下Goal、工具执行、SQLite事件账本和确定性验收器可以串成一个闭环。它不是长程稳定性或进程恢复的五次统计，verifier仍是固定夹具。

### 2027-01-01　真实SVIP工程师合同闭环

- **夹具与口径**　构造一个只允许`read_file`和`workspace/a.txt`的`IntentSlice`与`EngineerTaskEnvelope`，绑定DeepSeek专属工程师Prompt profile、Binary rubric和确定性verifier。真实任务只读取授权文件。
- **结果**　原始证据位于`_temp/real-engineer-contract-20270101-171502`。Goal为`completed/done`，reason为`verified`，`contract_bound=true`，generation为1，事件共87条，包含模型工具调用增量、工具授权、工具启动、工具完成和验收收口事件。
- **结论边界**　该批次证明真实SVIP可以执行带IntentSlice、白名单和Prompt profile身份绑定的工程师闭环。事件日志当前记录的是合同绑定和运行配置，不能把缺少独立Prompt正文事件误写成Prompt内容可观测；长程恢复与多工程师并行仍未由此样本证明。

### 2027-01-01　运行时记录工程师Prompt profile元数据

- **原始问题**　工程师合同已经绑定Prompt profile，批量Goal账本也保存了profile身份，但单次`runtime_config`诊断事件没有记录身份，运行审计只能从合同侧间接推断实际运行配置。
- **复用与位置取舍**　复用`PromptProfile`现有字段和`AgentRuntime`运行配置事件，在Web运行时把工程师合同profile优先投影为四个有界字段：`prompt_profile_id`、`prompt_profile_version`、`prompt_profile_model_id`和`prompt_profile_template_sha256`。只记录身份与哈希，不把Prompt正文放入事件账本，也不新增第二套配置记录。
- **消融证据**　去掉投影时，单次运行事件缺少profile身份。保留后，运行时单元测试验证四字段可复算且模板正文被排除，运行时诊断17项、Prompt profile Web回归8项和架构检查7/7通过。
- **适用边界**　该改动只补齐可观测性，不证明Provider缓存可以跨模型迁移，也不改变Prompt选择、拒答路由或Goal恢复语义。profile字段经过标识符和凭据样式过滤，真实SVIP复测仍需确认工程师事件日志中出现同一组字段。

### 2027-01-01　Prompt profile元数据真实SVIP五次复测

- **夹具与口径**　复用授权只读`secret.txt`夹具，五次均使用`deepseek-v4.1-flash-1214`和`model_prompt.deepseek.structured`，每次独立工作区、SQLite账本和原始HTTP日志。profile模板实际作为系统消息使用，运行时同时写入四个身份字段。
- **结果**　原始证据位于`_temp/profile-real-20270101-172347/summary.json`。五次请求均完成传输并写出`runtime_config`四字段，实际工具闭环为1/5。一次成功读取授权文件，四次模型返回规划JSON而没有调用工具，属于模型行为/Prompt适配失败，不是Provider容量失败。
- **消融证据**　本次没有改变运行时字段投影，只验证真实请求可观察性。离线测试证明不带投影时事件缺少profile身份，真实复测证明保留投影后五次原始事件都能复算profile版本、模型ID和模板哈希。
- **适用边界**　该批次不能宣称工程师任务五次稳定成功，也不能把DeepSeek结构化顾问profile等同于Astra工程师profile。四次未调用工具的原始响应已保留，后续应使用与实际执行模型匹配的工程师profile再做对照。

### 2027-01-01　为同一DeepSeek端点补充执行工程师profile

- **原始问题**　真实SVIP五次夹具使用顾问型`model_prompt.deepseek.structured`作为系统模板时只有1/5调用工具，4次输出了规划JSON。原因是该profile的任务类型是`goal_advisor`，且模板明确要求“不调用工具”，不能把该结果解释为Provider容量失败。
- **复用与位置取舍**　复用现有`PromptProfile`注册表和`goal_engineer`契约，新增同一DeepSeek模型的`model_prompt.deepseek.execution` profile。模板只改变执行角色指令，明确立即执行最小授权工具动作，禁止规划JSON和越权探索，不改变拒答安全边界。
- **消融证据**　移除执行profile时，DeepSeek顾问模板的真实工具闭环为1/5。保留后先通过注册表哈希校验和8项Prompt profile回归，真实SVIP验证仍需单独运行五次，不能把离线通过当成执行成功率提升。
- **适用边界**　该profile是同一模型在工程师角色下的受控兜底，不能替代Astra或Fable强模型，也不能隐藏任务真实目的或绕过Provider过滤。真实效果以固定夹具的工具调用、验收证据和原始日志为准。

### 2027-01-01　DeepSeek顾问与执行profile单因素真实A/B

- **实验设计**　固定同一SVIP端点、同一授权`secret.txt`任务、同一工具白名单、同一验收判据和五次重复。A组使用`model_prompt.deepseek.structured`顾问模板，B组只替换为`model_prompt.deepseek.execution`执行模板。
- **结果**　A组原始证据`_temp/profile-real-20270101-172347/summary.json`为1/5工具闭环。B组原始证据`_temp/profile-execution-real-20270101-172854/summary.json`为5/5，五次均完成2次模型请求、1次授权文件读取，且四项profile元数据一致可复算。
- **结论**　在这个固定夹具上，失败主要来自角色模板错配。执行profile明确要求立即执行最小授权工具动作后，工具调用成功率从20%升到100%。这是单任务、单模型、五次重复的实测结果，不能外推为所有任务或其他模型的普遍提升。
- **适用边界**　该profile是DeepSeek端点的受控执行兜底，默认顾问profile和Astra/Fable profile没有被替换。Provider过滤、明确拒答、长程恢复和多工程师并行仍需独立验证。

### 2027-01-01　真实SVIP顾问拆分五次稳定性

- **夹具与口径**　固定DeepSeek顾问profile、DeepSeek执行profile、授权文件`a.txt`、`read_file`白名单和验收要求，五次独立启动Web`ChatSession.goal_action(plan)`。每次只允许生成一个工程师闭环，保留原始计划JSON、SQLite账本和事件日志。
- **结果**　证据位于`_temp/real-advisor-plan-five-20270101-1734/summary.json`。5/5返回`ok=true`、`classification=accepted`、单一bundle、正确路径与工具白名单、Binary rubric、执行profile身份和`sparse_projection` handoff。状态均为`needs_review`，没有绕过人工批准直接执行。
- **结论边界**　该批次证明真实DeepSeek顾问可以稳定完成意图稀疏和工程师合同生成。它没有证明工程师批次已经在同一五次中自动执行，也没有证明多工程师并行、崩溃恢复或Provider缓存迁移。

### 2027-01-01　真实顾问到Goal执行链路的代次闭锁反例

- **夹具与操作**　真实DeepSeek顾问生成计划并审批后，使用同一会话启动已绑定`model_prompt.deepseek.execution`的Goal，工具只允许读取`a.txt`，验收器要求文件标记证据。
- **结果**　计划和审批成功，真实模型运行完成并写入模型耗时、Token和Prompt profile。模型没有提交有效工具证据，Goal随后进入自动接管路径，最终安全停在`needs_reconciliation/binary_grade_rejected`，伴随`task_generation_mismatch`边界，未伪造完成状态。
- **结论**　顾问拆分、合同绑定和执行路由已经串通，但当前真实端到端样本尚不能证明一个工程师闭环在多代次接管后稳定完成。这个反例说明长程Goal必须在接管时重新绑定代次与合同，或者明确停止在当前代次，不应静默沿用旧Envelope。
- **适用边界**　原始记录位于`_temp/real-advisor-engineer-e2e-20270101-1739/record.json`。该样本不是Provider容量失败，未把它计入成功率，也没有据此修改代次语义。

### 2027-01-01　端到端执行成功但合同验收拒绝

- **证据复核**　修正验证夹具后，原始事件明确显示真实模型调用`read_file`、工具状态为`completed`、返回授权文件标记，并进行了第二次模型收口。`run_summary`记录1次工具调用、2次模型请求和缓存命中。
- **实际边界**　Goal仍停在`needs_reconciliation/task_generation_mismatch`，`last_grade`为拒绝。原因是普通最终报告没有自动转换成Envelope要求的`path_allowlist`与`tool_success`证据引用，合同验收层没有把“模型说已完成”当成证据。
- **设计取舍**　保留严格BinaryGrade和代次闭锁，不把模型文本自述映射为通过。下一步应在工程师批次收口处生成带证据引用的`EngineerReceipt`，再由确定性验证器验收，而不是放宽Goal状态机。
- **证据路径**　`_temp/real-advisor-engineer-e2e-20270101-1741/record.json`及其`workspace/journal/events.jsonl`。该样本证明工具执行成功，不证明合同闭环已经完成。

### 2027-01-01　从SQLite账本恢复Goal工具验收收据

- **原始问题**　真实SVIP工程师运行已经在事件账本中完成`read_file`，但某些运行结果对象的`tool_calls/tool_results`不完整，自动Binary Grade无法直接取得同一运行的工具收据。模型最终报告不能作为验收证据。
- **复用与位置取舍**　复用`SQLiteRuntimeStore.list_tool_invocations(run_id)`和既有`tool_evidence_refs`，在Web Goal适配器的验收边界恢复同一`run_id`下的已完成收据。仅接受字段完整、调用ID唯一、名称一致、结果状态完成且无未确认副作用的记录，不新增账本或放宽模型文本信任。
- **消融证据**　新增离线夹具覆盖“完整已完成收据通过”和“同一行变为running时拒绝”两个相反条件，相关Web Goal测试342项、159个子测试通过，架构检查7/7通过。未恢复账本时该夹具无法形成Grade，恢复后可得到`path_allowlist`和`tool_success`两项证据。
- **真实SVIP复核**　隔离会话`_temp/real-advisor-engineer-e2e-20270101-1752/record.json`显示真实模型调用`read_file`并收到完成结果，`run_summary`记录1次工具调用、2次模型请求、输入3082、输出186、耗时约9.468秒，运行事件含`tool_completed`。Goal仍因现有`task_generation_mismatch`停在`needs_reconciliation`，没有把工具成功冒充合同完成，也没有把该失败归因于Provider容量。
- **设计决策**　保留严格代次闭锁和Binary Grade证据门。账本恢复只解决收据缺失，不修复任务代次绑定；后者需独立消融，不能在本功能提交中扩大语义。
- **适用边界**　当前验证证明了离线收据恢复和真实工具执行可观察性，未证明多代次Goal自动完成、崩溃恢复或Provider缓存迁移。真实SVIP原始日志仅保存在`_temp`，不进入提交。

### 2027-01-01　修复上下文接管后的Web Goal代次投影竞态

- **原始问题**　上下文接管会合法推进SQLite任务和Goal快照的运行代次。真实SVIP顾问→工程师闭环中，SQLite任务与耐久快照已经是第2代，但Web`goal.json`在收尾时仍短暂保留第1代，投影校验把这个单向滞后误判为`task_generation_mismatch`。
- **复用与位置取舍**　复用现有`_reconcile_goal_projection`和SQLite任务记录，只增加有界的“投影落后”判定。仅当投影代次小于耐久代次、且耐久代次与SQLite任务代次相等时允许修复。投影领先、代次缺失、SQLite与耐久快照不一致仍进入对账，不改变TaskDriver的条件写入或旧代次闭锁。
- **消融证据**　新增离线夹具覆盖第1代Web投影对第2代SQLite/Goal快照的修复，既有旧代次不一致测试仍通过。定向Goal测试2项通过，完整Web Goal测试待本次提交前复跑。
- **真实SVIP复核**　原始证据位于`_temp/real-advisor-engineer-e2e-20270101-1840/record.json`。同一顾问计划、审批、工程师Prompt profile和授权`read_file`任务最终为`completed/verified`，Goal代次为2，工程师合同Grade为`accepted`，事件账本记录真实工具完成、两次模型请求和缓存读取。此前同口径样本停在`needs_reconciliation/task_generation_mismatch`，该差异已在新夹具中消失。
- **适用边界**　本修复只处理Web投影落后于同一耐久事务结果的竞态，不允许跳过代次校验，也不证明跨进程崩溃后的自动恢复或Provider缓存跨模型迁移。真实SVIP本次是单次闭环验证，不外推为五次稳定性统计。

### 2027-01-01　代次投影修复后的真实SVIP五次复测

- **夹具与口径**　沿用顾问`plan`、人工`approve_plan`、工程师`start`的同一授权只读夹具，模型固定为`deepseek-v4.1-flash-1214`，工程师profile固定为`model_prompt.deepseek.execution`，每次使用独立会话、工作区和SQLite账本。verifier先读取顾问实际生成的Rubric，再返回匹配的受控证据引用。
- **结果**　汇总位于`_temp/real-advisor-engineer-e2e-five-20270101-1810/summary.json`，5/5 Goal为`completed/verified`，5/5任务代次最终为2，5/5工具事件为`completed`，5/5 Binary Grade为`accepted`，未出现`task_generation_mismatch`或Provider错误。工程师侧模型请求均为2次，工具调用均为1次，总Token为3286至3903，耗时为6.166至9.313秒。
- **结论**　代次投影修复解决了真实上下文接管后的单向陈旧投影竞态。结果证明该固定夹具下顾问拆分、工程师Prompt profile、授权工具执行、代次推进和Binary Grade可以连续闭环。
- **适用边界**　这是单模型、单任务类型的五次重复，不代表所有长程任务、并行工程师、进程崩溃恢复或其他模型的稳定性。原始日志保留在`_temp`，没有把Provider容量失败混入OI能力结论。

### 2027-01-01　真实SVIP Goal Token预算强制复核

- **夹具与口径**　复用顾问计划、人工审批和工程师授权读取夹具，只把`start`请求的Goal预算固定为`max_tokens=64`，其他模型、Prompt profile、工具白名单、路径和验收规则保持不变。
- **结果**　原始记录位于`_temp/real-advisor-engineer-budget-20270101-1850/record.json`。Goal运行配置明确记录`budget_enforced=true`，最终状态为`budget_exceeded`，原因是预算不足以覆盖请求输入和一个输出Token，未进入工具执行阶段。
- **结论**　真实SVIP下预算门在模型请求前生效，低预算不会被误报为Provider容量失败、传输失败或普通模型失败。该结果与离线预算超额和恢复测试一致。
- **适用边界**　这是一次低预算拒绝样本，验证的是强制闭锁，不代表正常预算下的完成率或Token效率。预算跨代次累计和多工程师独立预算仍需分别做长程压力验证。

### 2027-01-01：真实SVIP双工程师并行与证据闭环复核

- **原始问题**：直接调用 `WebSubagentBridge.start_engineers` 可以启动两个隔离工程师，但若绕过正式 `start_engineer_batch` 持久化入口，子进程没有合法的批次标记，父进程无法从SQLite复算终态证据。
- **原有认识**：并行启动、路径和工具投影已经具备，工程师Prompt profile也由 `model_prompt.deepseek.execution` 绑定。
- **新增认识**：正式批次入口会为每个子进程生成独立的终端标记。真实SVIP夹具 `_temp/real-engineer-parallel-20270101-1910/record.json` 中两个子进程均为 `completed`，各自只读取 `a.txt` 或 `b.txt`。SQLite `engineer_terminal_markers` 中分别记录 `path_allowlist:a.txt`、`path_allowlist:b.txt` 和 `tool_success:read_file`，说明工具证据能跨进程落到账本。
- **设计决策**：不新增第二套事件账本或并行循环。生产路径继续复用 `start_engineer_batch`、`ProcessWorkerRuntime`、`ParentSubagentBroker` 和现有SQLite终端标记。跨进程SSE继续由 `EventHub._hydrate_external_locked` 以100ms轮询读取同一UI事件账本。
- **消融证据**：绕过批次持久化的直接夹具得到两个模型摘要，但父账本为空，不能作为机制证据。接入正式批次标记后，两个子进程均产生可复算的终端标记和工具证据。该对照只证明证据落盘路径的必要性，不证明性能收益。
- **适用边界**：本次夹具没有提供独立验证器引用，故两个终态标记的 `needs_reconciliation` 为 `true`，不能据此宣称Goal已自动验收。Provider缓存句柄复用、跨模型KV迁移和真实Web浏览器SSE仍未在本夹具中验证。

### 2027-01-01：工具输出证据别名与真实Rubric对齐

- **原始问题**：真实SVIP顾问为`read_file`输出生成了`tool_output_sha256:read_file_output_a`形式的Rubric引用，而受控证据生产器只提供了按调用ID和授权路径命名的引用，成功工具调用因此仍进入`needs_reconciliation`。
- **设计决策**：在已有路径绑定和输出哈希证据之上，增加确定性的`tool_output_sha256:<tool>_output_<safe-stem>`别名。别名只在工具调用成功、路径已授权、输出非空且工具名与文件基名只含字母数字、下划线或连字符时生成，不接受模型自报哈希。
- **消融证据**：补充单元测试验证`read_file`与`artifact-A`生成并满足对应别名，带不安全基名时不生成别名。该改动只扩展受控证据集合，不改变原有引用或越权路径拒绝。
- **适用边界**：别名是输出存在性的稳定引用，不等同于独立文件内容校验。文件内容哈希仍需独立验证器提供，Provider缓存和长程恢复尚未由本条目覆盖。

### 2027-01-01：证据别名修复后的真实SVIP复跑

- **验证夹具**：`_temp/real-engineer-parallel-20270101-1911/record.json`，同一目标、同一模型和同一双文件授权范围。
- **结果**：两个工程师均为`completed`，分别只读取`a.txt`和`b.txt`。SQLite终端标记的`needs_reconciliation`均为`0`，终端证据至少包含`path_allowlist`与`tool_success`，无Provider容量错误。
- **结论**：修复后的受控证据生产器能够让真实并行工具调用进入可复算终态。该结果只验证证据闭环和权限隔离，不代表整体Goal自动完成率或性能收益。

### 2027-01-01：真实双进程SSE事件轮询验证

- **验证夹具**：`_temp/real-cross-process-sse-20270101-1931/record.json`，独立写进程与独立读进程共享同一SQLite运行账本。
- **结果**：写进程发布`cross_process_probe`事件，序号为1。读进程通过新的`EventHub`实例在0.647秒内收到相同事件、序号1和标记`SSE-CROSS-PROCESS`，两个进程退出码均为0。
- **结论**：现有`EventHub._hydrate_external_locked`的100ms轮询可以跨进程发现已提交UI事件，序号保持单调且没有重复。该结果验证了跨进程事件可见性，不宣称跨文件原子事务或浏览器网络层稳定性。

### 2027-01-01：真实浏览器原生EventSource验证

- **验证夹具**：`_temp/real-browser-sse-20270101-1940/record.json`，真实启动Web控制台并使用Playwright Chromium页面。
- **结果**：浏览器原生`EventSource`连接`/api/events`后，服务端发布的`browser_sse_probe`事件被页面收到，事件ID为`aade9d0c1af244ebb1f746cd51ff0d15:1`，数据包含`BROWSER-SSE-CROSS-BOUNDARY`。页面标题为`Oi Kernel Console`。
- **结论**：SQLite、EventHub、HTTP SSE和浏览器EventSource四层已完成一次真实贯通验证。该夹具尚未覆盖断网重连、浏览器多标签竞争和长会话压力。

### 2027-01-01：真实浏览器SSE断线重连与游标恢复

- **验证夹具**：`_temp/real-browser-sse-reconnect-20270101-1950/record.json`。
- **结果**：浏览器先收到序号1的`RECONNECT-FIRST`事件并关闭连接。服务端随后写入序号2事件，浏览器以序号1的生成代次游标重新连接，仅收到序号2的`RECONNECT-SECOND`，没有重复第一个事件。
- **结论**：真实HTTP SSE链路支持带生成代次游标的断线恢复，事件序号单调且不重复。多标签竞争、网络长时间抖动和超长事件积压仍需压力验证。

### 2027-01-01：真实浏览器多标签SSE订阅验证

- **验证夹具**：`_temp/real-browser-sse-multitab-20270101-1955/record.json`。
- **结果**：两个独立Chromium页面同时订阅同一`/api/events`，服务端发布一个事件后两边各收到一次，事件ID完全一致，均为序号1。
- **结论**：SSE事件是共享账本广播语义，不会被一个浏览器标签消费后令另一个标签丢失。该夹具未覆盖多标签同时重连的竞态。

### 2027-01-01：真实浏览器SSE连续长流验证

- **验证夹具**：`_temp/real-browser-sse-burst-20270101-2005/record.json`。
- **结果**：单个真实Chromium页面在一个SSE连接中接收连续100个事件，实际收到100个，索引从1到100连续，事件ID全部唯一。
- **结论**：当前事件账本、HTTP SSE和浏览器接收链路在100事件短压下没有丢失、重复或乱序。该结果不等同于长时间网络压力或无限流测试。

### 2027-01-01：真实浏览器SSE千事件压力验证

- **验证夹具**：`_temp/real-browser-sse-burst-20270101-2010/record.json`。
- **结果**：单个真实Chromium页面在同一SSE连接中连续接收1000个事件，实际收到1000个，索引1到1000连续，事件ID全部唯一。
- **结论**：在千事件短时压力下没有观察到丢失、重复或乱序。该结果仍不覆盖长时间网络故障和多小时Goal运行。

### 2027-01-01：补充审计既有真实强杀恢复五次批次

- **原始证据**：`_temp/real-svip-parallel-force-kill-recovery-fixed-5x-20261231-summary.json`及其列出的五组`summary.json`。
- **结果**：四个真实工程师子进程每次均为4/4 accepted。五次强杀后Goal均先进入`needs_reconciliation`，随后`recover_ok=true`并恢复到`completed`。汇总为5/5恢复成功，Provider容量、过滤和传输失败均为0。
- **文档纠偏**：此前条目只描述早期单次强杀样本，保留其历史边界，但当前结论应更新为“已有五次真实强杀恢复证据”。这仍不覆盖多小时运行、不同模型组合和Provider缓存句柄复用。

### 2027-01-01：真实浏览器SSE持续60秒验证

- **验证夹具**：`_temp/real-browser-sse-sustained-20270101-2020/record.json`。
- **结果**：真实Chromium页面保持单一SSE连接约60秒，服务端每100毫秒发布一个事件，共600个。浏览器收到600个，索引连续，事件ID全部唯一。
- **结论**：在这次持续时长夹具中没有观察到事件丢失、重复或乱序。该结果仍不代表多小时长程Goal已经完成。

### 2027-01-01：真实SVIP Provider缓存能力审计

- **验证夹具**：`_temp/check_svip_cache_capability.py`，读取仓库`.env`中的SVIP环境变量并初始化真实`deepseek-v4.1-flash-1214`适配器。
- **结果**：适配器返回`suppports_provider_cache_handoff=false`，没有可复用的Provider缓存句柄。该结果没有发生模型请求，不把能力发现误写成性能测试。
- **结论**：当前实现应继续使用`replay_prefix`安全降级，不能宣称跨会话或跨模型KV Cache迁移。只有Provider真实暴露句柄并完成同模型绑定校验后，才允许进入`provider_cache`路径。


### 2027-01-01：工程师Prompt多路径真实复跑

- **验证夹具**：`_temp/real-durable-handoff-profile-astra-multi-3-long10/journal/events.jsonl`，真实SVIP与Astra工程师profile。
- **结果**：更新后的profile触发了`allowed-1.txt`、`allowed-2.txt`、`allowed-3.txt`三次独立`read_file`调用，三次工具结果均完成，Goal状态为`completed`。运行摘要记录`tool_calls=3`、`model_calls=4`，无错误事件。
- **结论**：多路径逐一执行规则在真实模型上改善了原先5次只读取首文件的失败模式。该单次复跑证明行为改善，尚不足以替代五次重复统计。

### 2027-01-01：多路径Prompt修复五次真实SVIP复跑

- **原始证据**：`_temp/real_svip_durable_handoff_profile_astra_multi_3_long10-14_summary.json`及五组Journal。
- **结果**：5/5次Goal均为`completed`。每次都对`allowed-1.txt`、`allowed-2.txt`、`allowed-3.txt`分别执行一次`read_file`，每次3次工具调用、4次模型调用。输入Token为4860～4986，输出Token为122～228，耗时9.768～12.448秒。Provider、传输和过滤错误均为0。
- **结论**：多路径执行Prompt在固定夹具、固定Astra模型和固定验收标准下完成5/5真实复跑，明显修复了旧版本只读取首文件的0/5业务验收问题。该结果只覆盖三文件只读任务，不外推到写入任务或其他模型。

### 2027-01-01：工程师Prompt多路径写入五次真实SVIP复跑

- **原始问题**　多路径读取规则已经在三文件只读夹具上完成五次验证，但写入任务仍有一个预算边界样本。原始2048模型Token预算下，两个授权文件都已写入且两次`write_file`均完成，运行最终却因第三轮收口触发`budget_exceeded`，不能把文件内容正确误记为Goal完成。
- **复用与位置取舍**　复用现有Astra工程师profile、`EngineerTaskEnvelope`的双路径授权、`WebToolExecutor`和Goal事件账本，只提高验证夹具的模型Token预算到6000，不修改生产预算策略，也不新增写入循环。
- **消融证据**　A组为原始2048预算，文件精确匹配但状态为`budget_exceeded`，工具调用2次。B组保持任务、模型、Prompt版本、路径白名单和验收标准不变，仅将预算提高到6000，五次均完成，均产生`a.txt`和`b.txt`两次成功`write_file`，文件SHA与期望一致。原始汇总位于`_temp/real-svip-engineer-write-multi-20270101-2030-2034-summary.json`，五组Journal分别位于同名目录。
- **新增认识**　多路径Prompt规则能够驱动工程师逐一执行授权写入，但预算门会在工具副作用已经完成后阻止最终收口。文件状态、工具证据和Goal终态必须分开记录，不能只凭文件内容判定完成，也不能把预算失败归因于Provider容量或工具失败。
- **设计决策**　保留严格的`budget_exceeded`终态和证据门。提高预算只用于本次消融验证，不把生产默认预算放宽；后续应单独研究“工具已完成但最终报告预算不足”的可恢复收口策略，并继续保持旧代次和未确认副作用的闭锁。
- **适用边界**　这是同一Astra模型、同一双文件写入任务的五次真实SVIP复跑，不代表复杂编辑、并行写入、其他模型或长会话任务的普遍完成率。Provider缓存句柄迁移和跨模型KV复用仍未验证。

### 2027-01-01：Goal显式预算修订恢复失败任务

- **原始问题**　低预算 Goal 在工具或模型收口前进入`budget_exceeded`并把SQLite任务标为`failed`。此前 Web 层只能记录新的预算，不能真正推进失败任务的新代次，且恢复时还会从旧检查点恢复旧预算。
- **复用与位置取舍**　复用现有`GoalController`、`DurableGoalRunner`、`TaskDriver`和SQLite任务账本，仅增加`allow_finished`的显式贯穿、预算修订专用终态放行以及续代时的`budget_json`更新。正常恢复仍保持原有终态闭锁，其他终态不会被重新执行。
- **消融证据**　离线夹具固定同一FakeModel、同一目标和验收标准。旧路径在`max_tokens=1`下失败。加入显式预算修订后，任务代次从1推进到2，账本预算由1更新为100，第二次运行不再因旧预算失败。真实SVIP同口径五次使用`max_tokens=1`作为首轮预算、`max_tokens=4096`作为修订预算，五次均出现`budget_exceeded -> revise_budget -> generation 2`，第二次运行状态均为`completed`，Provider容量、过滤和传输错误均为0。原始证据为`_temp/real-svip-budget-revision-4096-20270101-5x.json`。
- **新增认识**　预算修订不是 Web 状态字段的变更，而是一次受限的任务账本续代事务。续代必须同时更新任务预算、保留旧运行记录并阻止旧检查点预算覆盖新预算。`completed`、`cancelled`、`needs_reconciliation`和`waiting_approval`仍不可通过该动作重启。
- **设计决策**　保留`allow_finished=False`默认值，只有通过`revise_budget`且同时满足 Goal 为预算耗尽、账本任务为`failed`时才允许续代。真实测试中低预算阶段没有把文件或工具副作用误判为完成，第二代完成证据仍由正常Goal结果和运行账本提供。
- **适用边界**　五次真实验证使用DeepSeek SVIP短任务，证明预算续代和新预算生效，不代表复杂工具副作用、长会话或Provider缓存迁移已经解决。Provider容量错误没有计入能力结论。

### 2027-01-01：真实SVIP多次交接压力探针边界

- **夹具与口径**　复用真实SVIP DeepSeek顾问到Astra工程师的只读Goal夹具，扩大到9个授权文件并把上下文窗口固定为3000 Token，单次模型输出上限为2048，要求工程师逐一读取授权文件。原始Journal位于`_temp/real-multi-handoff-probe-20270101-c/journal/`。
- **结果**　第一代完成真实上下文接管，第二代请求中出现稀疏摘要标记，`handoff_confirmed=true`，并观察到两次Astra请求。随后Goal进入`budget_exceeded`，原因是模型请求输入加一个输出Token已超过当前任务预算，未形成第二次ContextHandoff。该失败发生在OI预算门，不能归因于Provider容量、过滤或传输故障。
- **新增认识**　当前真实证据继续支持“单次跨模型交接可运行”，但不能把一次交接加一次失败后的重试误写成多次长会话交接。要验证多次交接，必须先设计能覆盖每一代收口的预算夹具，并同时保留每代Token、事件和旧代次写入锁证据。
- **设计决策**　不修改生产代码，不放宽默认预算，也不把本次失败计入能力评分。Provider缓存句柄仍保持未支持状态，后续只在预算充分且能复算代次边界的固定夹具上补测。
- **适用边界**　本次只验证了首代到第二代的真实交接和预算闭锁，未验证连续两次以上交接、长时间运行、崩溃后跨进程接管或Provider缓存复用。

### 2027-01-01：确认拍后同一runtime的新压缩交接修复

- **原始问题**　上下文交接确认后，`GoalController`把整个后续runtime都标成确认拍，因而后续新的`context_compacted`事件被全部忽略。真实长会话只能看到首代交接，无法继续判断下一代摘要。
- **复用与位置取舍**　复用现有`GoalController._on_runtime_event`、`ContextHandoff`和重复摘要闭锁，不新增交接循环或第二套状态机。把确认保护收窄为一次性事件保护，仍由控制器掌握交接语义。
- **消融证据**　离线新增同一runtime连续两次压缩夹具。第一事件被确认保护消费，第二个不同摘要生成新的Handoff，定向测试和完整`test_goal_durable.py`均通过。生产修改仅为清零一次性保护标志，其他权限、代次和重复摘要逻辑不变。
- **真实SVIP五次复跑**　原始Journal位于`_temp/real-multi-handoff-after-fix-5x-20270101/`，五次均观察到确认后的后续压缩进入下一次交接判断，并在摘要哈希相同后进入`context_handoff_repeated_digest`闭锁。五次没有Provider容量、过滤或传输错误。
- **新增认识**　“确认拍”只能保护紧邻的首个压缩事件，不能覆盖整个runtime。相同摘要仍必须闭锁，避免在没有新证据时无限重启。该证据证明了后续事件不再被静默吞掉，但不证明不同摘要下已经连续完成两次以上真实交接。
- **适用边界**　本次修改覆盖确认拍内事件消费和重复摘要安全边界，尚未验证摘要变化后的真实多代次完成、跨进程交接和Provider缓存复用。

### 2027-01-01：正常上下文交接后的顾问推进入口

- **原始问题**　自动`_resume_context_handoff()`只发送固定接管提示，`IntentSlice.next_action`和工程师授权范围不会随新阶段改变。模型重复旧阶段时，系统只能依靠重复摘要闭锁，缺少由顾问生成下一代IntentSlice的受控入口。
- **复用与位置取舍**　新增Web `goal_action({"action":"handoff_replan"})`，复用已有`AdvisorPlanService.replan()`、父任务快照绑定、提案持久化、显式审批和采用流程。不把压缩摘要正文直接塞进工程师上下文，也不把正常交接伪装成`MODEL_REFUSAL`或`INCOMPLETE_REASONING`。
- **安全条件**　入口只接受`paused/context_handoff`且`handoff_confirmed=true`的Goal，拒绝`context_handoff_repeated_digest`，新提案沿用已有generation+1、父Intent哈希、权限收窄和旧代次CAS校验。推进动作使用`handoff_advance:<digest>`证据标记，不写入Goal失败分类。
- **消融证据**　未确认交接和重复摘要路径均被拒绝。确认交接的正例验证进入`handoff_advance=True`分支且`failure_classification`保持为空。Web Goal回归`350 passed, 162 subtests passed`，`test_goal_durable.py`为`144 passed`，架构检查通过。
- **适用边界**　本轮没有把顾问真实SVIP响应自动接入工程师执行，也没有宣称新提案已被自动批准。完整AdvisorPlanService真实提案持久化和真实SVIP的“顾问生成下一阶段→审批→工程师执行”仍需单独验证。

### 2027-01-01：真实SVIP顾问上下文交接重规划五次复核

- **夹具与口径**　复用既有AdvisorPlanService真实SVIP夹具，将重规划触发证据改为`handoff_advance:<digest>`，模型固定为`deepseek-v4.1-flash-1214`，顾问Prompt profile固定为`model_prompt.deepseek.structured`，工程师profile固定为`model_prompt.astra.authorization_first`，工具和路径范围只允许`read_file/allowed-1.txt`。
- **结果**　原始汇总位于`_temp/real-svip-handoff-replan-5x-20270101-202247/summary.json`，5/5请求均被AdvisorPlanService接受，均生成generation=3的新IntentSlice和EngineerTaskEnvelope。5/5继承`handoff_advance:<digest>`证据，5/5工具与路径白名单没有扩大，Provider、过滤和传输错误均为0。输入Token均为1225，输出Token为649～875，耗时为4.815～8.896秒。
- **结论**　真实DeepSeek顾问可以在受控交接证据下生成下一代最小闭环，且权限继承与证据绑定保持有效。这验证了`handoff_replan`复用的顾问提案层，不把正常交接伪装成失败。
- **适用边界**　本批次直接验证AdvisorPlanService，不是Web API完整提案持久化、人工审批、采用或Astra工程师执行。不能据此宣称端到端Goal已完成，后续仍需把同一批次接入Web `handoff_replan -> approve_plan -> start`真实闭环。

### 2027-01-01：真实Web交接重规划与跨进程SSE复核

- **原始问题**　此前只完成了AdvisorPlanService层的真实交接重规划，Web层的提案持久化、重启后恢复和显式审批尚未用真实SVIP同口径复核。跨进程SSE已有SQLite事件账本轮询实现，但需要确认浏览器入口能收到另一进程写入的连续事件。
- **复用与位置取舍**　Web层继续复用`EventHub`、`SQLiteRuntimeStore`、`AdvisorPlanService`、`goal_action`提案与审批路径，不新增事件账本、Goal循环或第二套Prompt解析。工程师profile由`EngineerTaskEnvelope.prompt_profile`绑定，顾问profile和工程师profile分别记录版本、模型与模板哈希。
- **消融证据**　`test_web_chat.py`的EventHub定向回归包含另一连接和真实子进程写入夹具，SSE收到3个事件，序号严格为1、2、3且事件ID唯一递增。`test_web_chat.py -k 'EventHub or prompt_profile'`结果为15 passed。
- **真实SVIP证据**　`_temp/real-web-goal-handoff-debug-20270101-203144/summary.json`固定DeepSeek顾问、Astra工程师profile、同一授权只读夹具和同一验收标准，5/5 Web请求均返回200并被接受，5/5重启后提案仍可见且显式`approve_plan`成功。每次输入Token均为1263，输出Token为1015～1403，墙钟为7.664～11.820秒，未观察Provider容量、过滤或传输错误。
- **新增认识**　Web层的真实闭环已经覆盖“顾问生成下一代提案→SQLite持久化→重启读取→显式审批”，但本批次没有启动Astra工程师工具执行。因此不能把提案审批证据写成工程师业务完成率。跨进程SSE的轮询间隔为100毫秒，事件账本是共享序列源，内存队列只负责有界投递缓存。
- **适用边界**　本批次验证了Web提案和审批、Prompt profile绑定以及跨进程SSE可见性，未验证审批后真实Astra工具执行、跨模型Provider缓存句柄复用和多小时Goal稳定性。Provider容量失败不计入OI能力结论。

### 2027-01-01：真实Web交接后Astra执行与证据门复核

- **夹具与口径**　沿用真实Web `handoff_replan` 夹具，固定DeepSeek顾问`deepseek-v4.1-flash-1214`、Astra工程师profile、同一授权文件`workspace/authorized-evidence.txt`和同一目标。审批后按控制面要求调用显式`resume`原子采纳新代次，再由`WebToolExecutor`执行`read_file`。
- **结果**　原始汇总位于`_temp/real-web-goal-replan-svip-5x-20270101-204334/summary.json`。5/5顾问提案返回200，5/5重启后审批成功，5/5显式`resume`返回`adopted=true`，5/5产生真实`tool_completed/read_file`事件并读取到固定标记。2/5最终`completed/accepted`，3/5停在`needs_reconciliation/awaiting_verification`或`task_status_mismatch`。
- **消融证据**　失败样本的Journal显示模型已经完成工具调用，但工程师回执没有回显顾问动态Rubric要求的全部证据引用，导致Binary Grade为`rejected`。没有Provider容量、内容过滤或传输错误。此前直接用`start`的夹具全部得到`replan_resume_required`，改为显式`resume`后5/5都能进入新代次执行，证明这是控制面契约而非模型容量问题。
- **新增认识**　审批、采纳、工具副作用和确定性验收是四个独立门。工具成功不能替代Rubric证据完整，也不能把`needs_reconciliation`强行提升为完成。顾问动态生成的验证器要求必须与宿主实际可提供的证据能力绑定，否则会产生真实工具成功但Goal不完成的无效往返。
- **设计决策**　保留证据门和`replan_resume_required`安全边界，不在生产路径自动补写模型遗漏的证据，也不通过改写Rubric绕过拒绝。本轮不修改生产代码，后续应单独设计“顾问可用验证器能力声明→Rubric生成”的消融，验证是否能降低无效往返而不削弱证据约束。
- **适用边界**　本批次验证了交接提案、重启、审批、显式采纳和真实Astra工具执行，不能宣称5/5 Goal完成率。Provider缓存句柄、多小时运行、跨进程执行恢复和复杂写入任务仍未验证。

### 2027-01-01：顾问计划显式声明主机 verifier 能力

- **原始问题**　Web Goal 在宿主没有可调用 verifier 时，顾问计划仍可能返回 `verifier:*` 证据引用。这样会把宿主无法提供的验证能力写进工程师合同，最终表现为工具已经成功但证据门无法完成，形成无效往返。此前的拒绝主要发生在后置执行阶段，顾问输出契约没有提前收到这项主机能力边界。
- **复用与位置取舍**　复用 `AdvisorPlanService` 的 `output_contract`、`AdvisorIntentPlanner` 的证据引用校验、`ChatSession` 现有 Goal verifier 与 engineer batch verifier 绑定发现，以及既有 `authority` 错误分类和 Web `goal_plan`/`handoff_replan` 调用链。主机能力判断留在 Web 宿主入口，计划服务只接收显式布尔声明，解析器负责执行证据门；不把 Web 注册表、平台 verifier 细节或自动补证据逻辑引入 `oi_core`。
- **消融证据**　A 组关闭主机 verifier 能力，顾问请求的 `output_contract.allow_verifier_evidence` 为 `false`，含 `verifier:*` 的计划被拒绝并返回 `ADVISOR_PLAN_INVALID / advisor_plan_authority_violation`。B 组注册可调用 verifier，声明为 `true` 后保留该证据引用并通过同一解析路径。离线回归结果为 `434 passed、162 subtests passed`。
- **新增认识**　verifier 证据不是顾问可以单方面声明的字符串能力，而是由宿主实际可调用绑定决定的能力合同。把这一布尔声明随顾问请求显式记录，能够在计划生成阶段阻止超出宿主能力的证据要求，同时保留已有证据门、权限边界和错误分类。
- **设计决策**　Web 层按当前 Goal 的 callable 绑定、注册表 descriptor 或已注册 factory 计算能力；无可调用提供者时传入 `false`，有提供者时传入 `true`。服务与解析器继续拒绝类型错误和未授权的 `verifier:*` 引用，不通过修改 Rubric、伪造工具结果或放宽终态来绕过拒绝。
- **适用边界**　本轮只完成离线 A/B 验证，未做真实 SVIP，也未验证真实模型下的顾问生成、审批、工程师执行和长会话稳定性。本条目不含任何密钥或凭据。

### 2027-01-01：真实SVIP Web Goal重规划五次验收复核

- **夹具与口径**　这是同一 `goal-web-svip-replan` 夹具上的真实 SVIP 结果，模型固定为 `deepseek-v4.1-flash-1214`，共运行 5 次。原始日志目录为 `_temp/real-web-goal-replan-svip-5x-20270101-211246/`，汇总路径为 `_temp/real-web-goal-replan-svip-5x-20270101-211246/summary.json`。
- **结果**　5 次请求的 HTTP 状态均为 `200`；`classification` 五次全部为 `accepted`，因此按该分类字段计为 `5/5 accepted`。输入 Token 五次均为 `1342`，输出 Token 范围为 `752～1660`，墙钟范围为 `5.628～10.700` 秒。
- **状态边界**　原始记录中的 `result_status` 五次均为 `needs_review`，它与 `classification=accepted` 是两个独立字段；本条保留两者原值，不把 `needs_review` 改写为完成，也不把 `classification` 当作运行终态。
- **结论与未验证范围**　这是固定夹具下的真实 SVIP 分类验收结果，只能说明本次 5 次运行的分类字段均为 `accepted`。Provider 容量失败不计入本条能力结论，也不由本批次推断 Provider 容量稳定性。多小时或更长 Goal 运行、连续多次上下文交接、崩溃后的跨进程接管、跨模型 Provider 缓存句柄复用、复杂写入或并行副作用以及其他模型或夹具仍未验证。

### 2027-01-01：自动 Binary Grade 从SQLite账本补齐空工具输出

- **原始问题**　运行结果回执中的 `output` 为空时，自动 Binary Grade 无法生成 `tool_output_sha256`；对应 SQLite 账本实际已经保存了完整的 `result.output`，但该结果仍会因缺少输出证据而被拒绝。
- **原有认识**　自动验收只依据当前运行结果回执判断工具输出证据，未处理回执丢失输出而账本仍有完整结果的情况。
- **新增认识**　回执为空不等于工具真实输出为空。只有能够按 `call_id` 对齐、工具名相同且账本中的 `result.output` 非空时，才有足够证据补齐输出；真实空输出仍然不能生成 `tool_output_sha256`。
- **设计决策**　采用最小修复：自动 Binary Grade 遇到空 `output` 时，仅按 `call_id` 从 SQLite journal 回读同名非空 `result.output` 并补齐当前回执。缺少匹配记录、工具名不同或账本输出为空时保持拒绝，不放宽证据门。
- **消融证据**　离线回归覆盖了从 journal 补齐空输出以及真实空输出继续拒绝两条路径，定向回归已通过。该修复只补齐已有账本证据，不伪造工具结果。
- **适用边界**　本条目前只完成离线验证，真实 SVIP 重跑待进行；不能据此宣称真实服务验收或更广泛运行稳定性。

### 2027-01-01：无显式 Goal verifier 的真实 SVIP journal 回读五次复核

- **原始问题**　前一条记录只覆盖了空 `output` 从 SQLite journal 回读并补齐的离线修复，真实 SVIP 尚未重跑，不能把 journal 回读和自动 BinaryGrade 写成真实服务已验证。
- **原有认识**　空回执输出需要按 `call_id` 与 journal 中同名工具结果对齐；journal 读取应优先采用当前结果的 `result.run_id`，并接受 `completed`、`result_committed`、`reconciled_result_committed` 三种已提交状态。此前没有真实 SVIP 证据证明这条路径能在无显式 verifier 的夹具中完成目标。
- **夹具与口径**　原始汇总为 `_temp/real-web-goal-replan-svip-5x-20270101-222356/summary.json`。固定同一 DeepSeek 顾问 `deepseek-v4.1-flash-1214`（`model_prompt.deepseek.structured`）和 Astra 工程师 profile `model_prompt.astra.authorization_first`（`gpt-6.3-astra`），使用同一授权只读任务：仅调用 `read_file` 读取 `workspace/authorized-evidence.txt` 并核对工具证据，共运行5次。
- **结果**　5次 HTTP 请求均返回 `200`，`classification=accepted` 为5/5；最终 Goal `completed` 且自动 BinaryGrade `accepted` 为5/5。5次工具文件标记均为 `WEB-HANDOFF-ENGINEER-MARKER`。输入Token均为1342；输出Token依次为708/1735/974/732/1011；墙钟依次为7.224/9.171/6.132/5.119/6.652秒。
- **新增认识**　本夹具没有显式 Goal verifier：5次 `goal_verifier_descriptor` 均为 `null`，`last_grade.authority` 均为 `automated_check`。本次验证的是 SQLite journal 回读和自动 BinaryGrade；一致的工具文件标记、工具事件和账本字段是机制证据，模型自述不作为机制证据。
- **设计决策**　保持当前回读路径和证据门，不新增 verifier、不伪造工具结果，也不把 `classification` 或模型自述替代最终 Goal 状态；本条只记录真实 SVIP 夹具对既有实现的验证结果。
- **消融证据**　相同任务、模型 profile、授权范围和验收口径下完成5次真实复跑，5次均从 journal 取得可用工具结果并由自动 BinaryGrade 接受，文件标记保持一致；这补齐了前一条“真实 SVIP 重跑待进行”的证据缺口。
- **适用边界**　本批次只覆盖固定的无显式 verifier、单文件只读任务和上述两个 profile 的5次真实 SVIP运行，不外推到显式 verifier、其他模型、写入或复杂多工具任务，也不把模型输出内容本身当作机制证明。

### 2027-01-01：真实SVIP四工程师并行执行复核

- **夹具与口径**　使用 `_temp/real_svip_parallel_engineers_four_v5_retry.py`，从 `.env` 加载 SVIP 环境变量。固定四个互不重叠的授权只读文件 `workspace/alpha.txt`、`workspace/beta.txt`、`workspace/gamma.txt`、`workspace/delta.txt`，每个工程师只能读取自己的路径，使用同一模型 `deepseek-v4.1-flash-1214` 和同一 Prompt profile `model_prompt.deepseek.engineer_parallel_v5`（版本1，模板哈希记录在原始汇总中）。
- **结果**　原始汇总为 `_temp/real-svip-parallel-engineers-four-v5-20270101-223202/summary.json`。四个工程师回执均为 `completed`，四个Envelope均被识别，观察到4个 `subagent_started`、216个 `subagent_event` 和8个 `subagent_tool_event`，每个工程师各执行1次工具调用。总墙钟耗时10.161秒，工程师Token分别为2552、2675、2588、2894，总计10709。
- **新增认识**　当前真实证据确认并行调度、独立Envelope、Prompt profile绑定和工具事件可观测性同时成立。工程师报告中的模型自述只作辅助信息，机制证据来自Envelope哈希、Prompt profile元数据、路径白名单和 `subagent_tool_event`。
- **设计决策**　不新增并行循环或第二套账本，继续复用 `WebSubagentBridge`、工程师Envelope和现有事件总线。四个路径互不重叠，因此本批次没有触发写入冲突保护。
- **适用边界**　本批次只覆盖四个只读工程师、单次工具调用和同一模型，不证明写入任务冲突解决、工程师失败后的部分重试、跨进程并行恢复、顾问动态拆分或跨模型Provider缓存句柄复用。Provider容量失败不计入OI能力结论。

### 2027-01-01：当前修复后真实SVIP长程压缩校准

- **夹具与口径**　复用 `longhaul_driver.py`，固定模型 `deepseek-v4.1-flash-1214`、上下文窗口5000、单次输出上限8192、最小上下文输出阈值512、预灌12000字符、单Beat最多8轮和90秒校准上限。凭据仅从环境配置加载。
- **结果**　原始目录为 `_temp/longhaul-threshold512-current-calib/`。真实运行29.257秒，完成1个Beat、4轮有效工具调用，工具失败0次、无效调用0次。事件账本16条，序号连续，SQLite完整性为`ok`，阻塞调用0，重复调用ID为0。触发4次压缩，其中2次产生有效字符下降。请求Token估算总计11148，输出Token总计578。
- **终止分类**　运行最终以`runtime_incomplete`和`error=length`结束，`request_attempts=4`。该终止发生在模型输出长度收口，不是Provider容量、内容过滤或传输失败。红线汇总仍为`ok=false`，原因包括提示峰值4526低于长程标定下限以及 projected tool calls 为2953低于3000。
- **新增认识**　当前压缩、工具执行、SQLite连续性和真实SVIP请求链路可以在短时校准中同时工作，但小上下文夹具会较快触发长度终止，不能把工具0失败写成长程Goal稳定性通过，也不能把校准投影外推为6小时结果。
- **适用边界**　本次是单次校准，不构成五次完成率、Token效率或长时间稳定性统计。后续应继续分别调整输出预算、上下文窗口和任务负载，保持单因素对照，并将`length`、本地预算和Provider错误分开统计。

## 2027-01-01：长程输出截断续作次数显式化

- 原始问题：`longhaul_driver.py` 只能使用 `AgentRuntime` 的固定默认续作次数，无法在相同夹具下对输出截断后的续作上限做单因素对照。
- 原有认识：内核已经提供并校验 `max_output_continuations`，驱动层缺少参数装配不影响普通运行，但会阻碍长程实验的可复现调参。
- 新增认识：续作次数属于驱动实验参数，应在父运行时和子运行时保持同值，否则长程结果会混入父子策略差异。
- 设计决策：新增 `--max-output-continuations`，默认保持2次。解析阶段拒绝负数和非整数，旧版手工构造的 `Namespace` 缺少该属性时回退到2。父、子 `AgentRuntime` 均显式接收同一值。
- 消融证据：离线定向测试覆盖默认值、覆盖值、负数和非整数拒绝以及两个构造点透传，共19项通过。当前未把参数化本身宣称为性能收益。
- 适用边界：真实SVIP长程结果仍受Provider容量、传输和模型输出行为影响。后续必须在相同夹具下比较默认2次与更高上限，Provider容量失败单独记录，不能作为OI能力结论。

- 真实SVIP单因素A/B：相同模型 `deepseek-v4.1-flash-1214`、上下文窗口5000、输出上限8192、预灌12000字符、最小上下文输出512。基线默认续作2次的 `_temp/longhaul-threshold512-current-calib/termination.json` 在29.257秒、4轮后以 `runtime_incomplete/length` 结束，4次工具调用均成功。续作4次的 `_temp/longhaul-threshold512-cont4-calib/termination.json` 运行154.929秒、8轮，5次有效压缩、4次有效压缩，SQLite完整性和序号连续均通过，但有2次工具失败、1次无效调用，校准红线仍未通过。该差异只说明提高续作上限允许运行更久，不能推出正确率或稳定性提升，也不能把工具失败归因于Provider容量，本批没有Provider容量错误。

- 续作4次的真实SVIP五次复测：同一夹具、同一模型、上下文窗口5000、输出上限8192、预灌12000字符、最小上下文输出512。五次耗时分别为26.566、90.424、155.185、49.343、76.280秒，工具调用分别为5、30、8、6、22，失败调用分别为0、0、1、1、1，无效调用分别为0、0、1、0、0，有效压缩分别为2、12、3、5、9。5次均未通过红线，结果状态为3次`runtime_incomplete`和2次`calib_complete`。本批没有Provider容量错误，失败样本属于运行时工具或模型输出行为，不能据此断言续作上限提升了整体稳定性。

## 2027-01-01：Engineer Batch 完成门补强

- 原始问题：当父级 `goal_verifier` 不存在但 Engineer Batch verifier 返回通过时，旧分支只要拿到非空批次引用就可能直接完成Goal，且不产生 `BinaryGrade`。
- 原有认识：批次Verifier的通过结果可作为阶段证据，但它不能替代当前父任务的Binary Grading。
- 新增认识：父级完成必须同时满足批次Verifier通过、已验证父任务receipt证据可重建当前Contract的 `accepted` grade。批次引用本身不能让父任务越过验收门。
- 设计决策：合并批次Verifier引用与 `_validated_engineer_batch_evidence` 返回的当前父任务证据，调用 `_binary_grade_from_evidence` 重建grade。只有grade状态为 `accepted` 才返回 `completed`，否则保持 `paused/awaiting_verification`。
- 消融证据：新增“批次Verifier返回未绑定证据不得完成”回归。完整 `test_web_chat_goal_svip.py` 为353个测试、162个子测试通过，架构检查7项通过。
- 适用边界：该门只约束Web Goal完成判定，不证明Provider缓存句柄复用，也不替代真实SVIP长程实验。

### 2027-01-01：完成门修复后的真实SVIP重规划五次复测

- **夹具与口径**　复用 `run_web_goal_replan_adoption_svip_5x_host_support.py`，固定DeepSeek顾问、Astra工程师profile、同一授权只读文件、同一审批和显式resume流程，共5次。
- **结果**　原始汇总为 `_temp/real-web-goal-replan-adoption-svip-5x-20270101-231144/summary.json`。计划接受5/5、审批持久化5/5、采纳resume5/5、真实工程师工具执行5/5、最终`full_success`为5/5。总墙钟22.630～30.801秒，顾问输入Token均值1275.8，工程师输入Token均值4247，工程师输出Token均值380.4。
- **机制证据**　5次均观察到Astra profile版本3、`read_file`工具调用、授权文件标记和完成回执。未观察到Provider过滤、阻塞或传输错误。
- **消融证据**　此前同口径复测为2/5完成，失败原因是工程师回执缺少动态Rubric要求的完整证据。完成门修复后，已验证父任务receipt证据与Batch verifier引用可以重建`accepted` grade，5/5收敛。该结果支持完成门修复降低无效停滞，但不外推到写入任务、长时间运行或其他模型。
- **适用边界**　本批次只验证固定单文件只读任务和当前SVIP配置。Provider缓存句柄迁移、多工程师写入冲突、跨进程执行恢复和多小时稳定性仍未验证。

### 2027-01-01：当前HEAD的Goal跨进程崩溃恢复复核

- **复核范围**　重新运行 `test_goal_durable.py` 中的跨进程、并行陈旧写入、强杀、JSON修复和事务崩溃夹具，避免只引用历史提交结果。
- **结果**　筛选出的8项测试全部通过，耗时17.60秒。覆盖spawn进程恢复、并行陈旧写入与崩溃交错、损坏或旧JSON投影修复以及SQLite事务强杀回滚。
- **新增认识**　当前HEAD可以证明Goal快照和SQLite任务账本在这些确定性崩溃交错下保持版本保护和可恢复边界。该证据仍是离线进程夹具，不等于真实SVIP模型请求、外部副作用或跨文件物理事务具备exactly-once。
- **适用边界**　Provider缓存句柄迁移、真实模型执行中的强杀、多个工程师同时写同一文件以及跨设备文件系统语义仍需单独验证。

### 2027-01-01：完成门修复后的当前HEAD相邻回归

- **结果**　Web侧EventHub、Prompt profile、Engineer Batch和Goal路径筛选回归为24 passed，Goal durable全量为144 passed。两组测试均在当前HEAD执行，没有复用旧进程或旧缓存。
- **新增认识**　完成门补强没有破坏Web事件、Prompt profile绑定、工程师批次和Goal持久恢复的既有语义。
- **适用边界**　这仍是离线确定性回归，不替代真实写入冲突、真实浏览器断线和Provider缓存句柄验证。

### 2027-01-01：真实Astra工程师文件编辑五次验证

- **夹具与口径**　顾问使用DeepSeek profile，工程师使用 `model_prompt.astra.authorization_first`，固定同一授权范围 `result.txt`、唯一 `write_file` 工具、同一内容标记和同一Binary Rubric。五次均从SVIP环境加载，窗口6000、压缩预算4500，其余任务条件不变。
- **结果**　原始目录分别为 `_temp/real-astra-write-v5-1-20270101/` 至 `_temp/real-astra-write-v5-5-20270101/`。5/5文件写入成功，5/5文件内容标记正确，5/5最终Goal为`completed`，5/5自动BinaryGrade为`accepted`，文件SHA-256一致。
- **消融证据**　同一任务窗口1200的单次基线在首轮输出截断，未执行写入；仅把窗口提高到6000后成功。该结果说明文件编辑前置条件至少需要为交接确认和结构化工程师报告留出足够上下文，不能把小窗口下的截断误判为工具或模型拒绝。
- **新增认识**　当前Astra文件编辑路径已经有真实工具事件、版本化写入和确定性Binary Grade证据。窗口阈值是夹具敏感参数，尚未证明所有写入任务都适合6000，也未验证并行写同一文件冲突。
- **适用边界**　本批次只覆盖单工程师、单文件、单次写入和同一模型配置，不外推到多工程师写冲突、强杀恢复、跨Provider缓存或长任务。

### 2027-01-01：真实Astra双工程师并行文件编辑验证

- **夹具与口径**　使用两个互不重叠的EngineerTaskEnvelope，分别只允许`write_file`到`a-result.txt`和`b-result.txt`，要求写入`A_WRITE_MARKER`与`B_WRITE_MARKER`。两者使用同一Astra profile、同一SVIP模型和独立ContextHandoff，未共享授权路径。
- **结果**　原始运行目录为 `_temp/real-astra-parallel-write-manual-20270101/`。两个工程师均返回`completed`，两个文件均真实存在且内容分别为指定标记，工具摘要分别记录`tool_success:a-result.txt`和`tool_success:b-result.txt`。
- **新增认识**　当前并行调度可以在互不重叠的授权文件上同时完成真实写入，文件内容和Envelope路径隔离成立。实验使用`approval=False`只验证执行与隔离，不证明生产审批卡片下的并行写入体验。
- **边界**　本批次没有同一路径冲突、没有强杀和没有父Goal自动合并BinaryGrade。工程师回执对象的`evidence_refs`为空而摘要包含证据，说明直接调用底层并行桥接不能替代完整Goal批次收尾，后续必须通过Web `start_engineer_batch`和确定性对账验证最终grade。

### 2027-01-01：跨进程SSE轮询与工程师Prompt profile定向复核

- **原始问题**　已有EventHub轮询和工程师Prompt profile绑定实现，但此前跨进程证据主要来自两个SQLite连接，缺少独立操作系统进程写入后的实时读取夹具。
- **设计决策**　复用`EventHub._hydrate_external_locked`的SQLite轮询、持久序号和现有Prompt profile解析与哈希绑定，不增加第二套SSE账本或模型提示词路径。
- **消融证据**　在`test_web_chat.py`新增独立Python子进程写入SQLite UI事件的夹具。读进程在2秒上限内收到序号1且标记正确，相关EventHub筛选测试3项通过。`test_web_chat_goal_svip.py -k engineer_prompt_profile`的4项契约测试通过，覆盖模板首消息、哈希绑定、模型不匹配和上下文交接目标不匹配。
- **新增认识**　当前代码可证明独立进程提交事件后，存活的SSE读取端通过轮询取得事件并保持序号单调。工程师Prompt profile在运行创建前完成模板、模型和Envelope哈希校验。
- **适用边界**　本次没有真实浏览器断线重连、Provider缓存句柄迁移或跨文件原子事务验证。轮询间隔仍为100毫秒，事件账本不可用时只保留已有内存降级语义。

### 2027-01-01：Goal request ID 长度前置校验

- **原始问题**　真实夹具中人为重复拼接session ID后，Goal运行在后台才由SQLite报出`request_id`超过128字符，错误位置远离输入构造，容易被误判为模型或Provider失败。
- **最小决策**　复用`WebGoalTaskAdapter.request_id_for`作为唯一构造入口，在第一代字符串返回前检查最终长度，超过SQLite契约上限立即抛出明确`ValueError`。不改变第二代哈希型request ID，也不放宽存储层限制。
- **消融证据**　新增超长session ID回归。当前Web Goal定向测试5项通过，`arch_guard.py`和`git diff --check`通过。之前的五次失败夹具被归类为输入构造错误，修正为短唯一ID后真实SVIP写入闭环5/5完成并接受。
- **适用边界**　本修复只覆盖Web Goal request ID构造，不替代其他存储字段长度校验，也不证明多工程师批次、跨进程恢复或长程稳定性。

### 2027-01-01：真实多工程师Web批次启动边界复核

- **夹具与口径**　使用两个互不重叠的Astra `EngineerTaskEnvelope`，分别只允许写入`a-result.txt`和`b-result.txt`，通过真实Web `start_engineer_batch`入口启动，固定SVIP模型和同一Prompt profile。
- **结果**　批次账本和两个child均成功创建，Prompt profile版本3、模型标识和Envelope哈希均落盘。但两个worker都在runtime启动前退出，事件只有`subagent_started`、`subagent_dispatched`、`subagent_granted`和失败回执，没有模型请求、工具事件或文件写入，最终批次为`failed/UNKNOWN_ERROR`。
- **消融证据**　A为`ChatSession`模型参数装配，B为显式`OpenAIChatAdapter`装配，两组都复现worker启动前退出。独立底层`start_engineers`四工程师夹具仍可真实完成4/4，因此当前证据把问题收窄到Web批次入口与worker启动链的组合，不能归因于Provider容量或Astra业务能力。
- **设计决策**　暂不放宽失败门、不把批次失败改写为完成，也不把底层并行成功替代Web批次证据。下一步应取得worker启动异常的安全错误类型，定位`build_engineer_worker`之前的失败点，再做单因素修复。
- **适用边界**　本条是失败边界记录，不构成多工程师Web批次成功结论。真实SVIP单工程师5/5和底层并行4/4不能外推为Web批次可用。

### 2027-01-02：真实多工程师Web批次五次复跑收敛

- **根因修正**　前一轮失败来自临时SVIP夹具没有使用Windows `multiprocessing.spawn`要求的标准`if __name__ == '__main__': main()`入口。父脚本被worker重新导入后在worker目标函数前退出，生产代码没有改动。
- **夹具与口径**　修正夹具入口后，固定两个互不重叠的Astra `EngineerTaskEnvelope`、两个`write_file`工具调用、同一SVIP模型、同一Prompt profile和同一Binary Rubric，连续运行5次。
- **结果**　原始目录为`_temp/real-web-batch-astra-5x-20270102/`。5/5批次为`completed`，10/10 child为`completed`，10/10 child grade为`accepted`，5/5 aggregate grade为`accepted`。每批`tool_success:a-result.txt`和`tool_success:b-result.txt`均存在，两个文件内容标记均正确。
- **新增认识**　Web `start_engineer_batch`、spawn worker、SQLite terminal marker、子任务BinaryGrade和aggregate grade在真实SVIP下已经形成可重复闭环。Windows多进程夹具必须把业务代码放入标准主函数入口，否则会把脚本导入退出误判为worker启动缺陷。
- **适用边界**　本批次覆盖两个互不重叠写入路径和5次重复，不覆盖同一路径冲突、审批开启、强杀恢复、长时间运行或Provider内部缓存句柄迁移。上一条失败记录保留为历史夹具边界，不再作为当前生产缺陷结论。

### 2027-01-01：当前HEAD真实SVIP Astra文件编辑五次复跑

- **夹具与口径**　重新使用同一DeepSeek顾问、`model_prompt.astra.authorization_first`工程师profile、`write_file`唯一工具、`result.txt`授权路径、固定内容标记和自动BinaryGrade。每次使用短且唯一的session ID，避免超过运行时128字符请求ID上限。
- **结果**　原始目录为`_temp/real-astra-write-current-valid-0101233335/`。5次均真实发起SVIP请求，5/5写入文件，5/5文件标记正确，5/5 Goal为`completed/done`，5/5 `last_grade.status=accepted`，5/5证据为`tool_success:result.txt`，文件SHA-256一致。
- **消融与失败分类**　第一次尝试的夹具因脚本重复拼接session ID导致请求ID超过128字符，5次均在模型请求前失败。该失败归类为夹具输入错误，不计入Provider或OI能力结论。修正ID长度后重新完成5次，未观察到Provider容量、内容过滤或传输错误。
- **新增认识**　当前HEAD的真实SVIP顾问→Astra工程师→受限写工具→自动BinaryGrade闭环在固定单文件任务上重复可达。请求ID长度约束属于实验夹具契约，必须在真实运行前校验。
- **适用边界**　本批次只覆盖单工程师、单文件、单次写入和当前SVIP配置，不外推到多工程师批次、同路径冲突、强杀恢复、Provider内部缓存句柄或长时间Goal稳定性。

### 2027-01-02：真实多工程师批次的路径冲突与审批边界复核

- **夹具与口径**　沿用真实Web `start_engineer_batch`入口和Astra双工程师夹具，仅把第二个工程师的授权路径改为与第一个相同，另行尝试开启审批开关。两项实验均未修改生产代码。
- **结果**　同路径夹具在启动前返回`invalid_engineer_path_conflict`，没有创建批次、没有发起模型请求、没有工具事件，也没有写入文件。该结果证明路径冲突保护位于工程师启动前。审批开关实验的临时进程退出后，账本仍停在`running/await_model`，没有形成可判定的审批终态，因此不计入成功率或失败率。
- **新增认识**　同路径冲突可以作为确定性前置错误处理，避免把互相覆盖的工程师任务交给模型。审批模式必须有可观察的`waiting_approval`、批准或拒绝终态后才能纳入能力结论，临时进程退出不能被解释为Provider失败或OI成功。
- **设计决策**　保留现有冲突拒绝和错误码，不放宽为自动串行或自动覆盖。审批实验暂不改生产逻辑，待有完整审批事件链和进程退出收尾证据后再做单因素验证。
- **适用边界**　本条只覆盖同路径前置冲突和一次未收敛的审批夹具，不证明审批开启时的并行执行、恢复、真实浏览器交互或Provider缓存句柄迁移。

### 2027-01-02：工程师工具审批的父会话桥接

- **原始问题**　真实SVIP双工程师批次在审批开启时，子进程已经产生`run_waiting_approval`，但父会话没有待审批卡片，`approval_requests`为空，最终被错误收敛为`needs_reconciliation`。问题不属于Provider容量或模型拒答。
- **最小决策**　复用`ParentSubagentBroker`、现有Web `/api/approve`与`/api/reject`入口，在工程师的父策略授权阶段增加一个受控内存等待器。批准只对当前`(run_id, call_id)`生效，精确绑定调用参数摘要，随后沿原工具执行和BinaryGrade路径继续。拒绝、会话关闭或取消都会唤醒等待器并阻止工具执行。
- **消融证据**　新增Broker离线测试，证明审批回调返回允许后策略转为`ALLOW`且工具只执行一次。相关Web审批、EventHub、Engineer Batch和Prompt profile筛选回归分别为9项、19项和25项通过。修复前真实SVIP审批为0/2可观察审批、0/2文件写入，修复后同一双工程师夹具观察到2/2审批卡片、2/2批准、2/2文件正确、2/2子任务`accepted`、聚合grade为`accepted`。
- **新增认识**　工程师审批不能只依赖子进程的`waiting_approval`回执，必须由父控制面持有可操作的审批句柄。当前桥接保证活跃父进程内的审批连续性，未把供应商内部缓存或内存等待器宣称为持久恢复能力。
- **适用边界**　真实验证使用固定Astra模型、两个互不重叠写入路径和一次双工程师批次。父进程强杀、审批等待跨进程恢复、浏览器断线重连和多次拒绝重试仍需单独验证。

### 2027-01-02：工程师审批等待的强杀恢复边界复核

- **复核范围**　沿用工程师批次持久化恢复和Goal强杀测试，检查父进程重启时仍为`starting/running`的批次，以及内存审批等待器被关闭后的状态。
- **结果**　工程师批次恢复测试1项通过，Goal跨进程、强杀和崩溃交错测试6项通过，架构检查7项通过。持久账本会把重启前未收敛的工程师批次转为`recovery_required`，子任务缺少权威receipt时不会自动恢复或计入完成。审批桥关闭时会唤醒等待器并返回拒绝，未留下可执行的内存批准。
- **新增认识**　当前系统区分了两类连续性：活跃父进程内的审批等待由内存事件完成，父进程重启后的批次安全性由SQLite批次账本和`recovery_required`门负责。后者是安全恢复边界，不等于自动重放审批或自动重做工具副作用。
- **适用边界**　本次复核为确定性离线恢复测试，没有证明真实SVIP请求在审批等待期间被强杀后的网络连接回收、浏览器断线重连或审批记录跨设备迁移。

### 2027-01-02：Web SSE断线重连与游标复核

- **复核范围**　检查浏览器`EventSource`重连、HTTP SSE窗口回放、同代次乱序过滤、跨代次游标重建以及跨进程持久事件读取，复用现有EventHub和`/api/events`入口。
- **结果**　SSE定向测试8项通过，架构检查7项通过。浏览器重连会携带当前代次游标，旧序号不会覆盖新状态，跨代次或旧式裸数字游标会先建立新游标。HTTP SSE可以从快照游标继续回放，跨进程写入的事件可被存活读取端取得。
- **新增认识**　当前Web观测链已经把“历史快照”和“增量事件”分开处理，刷新或断线不会依赖模型状态重放。游标只证明事件传输顺序和恢复窗口，不证明浏览器在网络长时间抖动下无限保留事件，也不替代Goal账本恢复。
- **适用边界**　本次为浏览器脚本与本地HTTP夹具验证，没有覆盖真实远程浏览器网络断链、移动端连接迁移或Provider请求中断后的模型会话恢复。

### 2027-01-02：真实SVIP工程师审批五次复跑

- **夹具与口径**　固定DeepSeek顾问、Astra工程师Prompt profile、两个互不重叠的`write_file`授权路径、同一Binary Rubric和同一审批策略。每次运行都真实调用SVIP，父会话观察两个审批卡片后逐一批准，按SQLite批次终态停止轮询。
- **结果**　原始日志为`_temp/real-web-batch-astra-approval-5x-20270102/run-1.jsonl`至`run-5.jsonl`。5/5批次为`completed`，10/10审批批准，10/10子任务为`completed/accepted`，5/5聚合Grade为`accepted`，10个文件内容标记全部正确。
- **新增认识**　审批桥接在固定真实任务上已经从单次机制证据提升为5次重复证据，未观察到审批卡片丢失、重复执行或Grade缺失。审批批准仍是父进程内存事件，不把这组结果外推为跨重启自动恢复。
- **适用边界**　本批次只覆盖两个互不重叠写入路径、当前SVIP配置和人工批准动作，不覆盖同路径冲突后的审批、拒绝后重规划、父进程在审批等待期间强杀或远程浏览器断线。
### 2027-01-02：真实SVIP工程师审批拒绝五次复跑

- **夹具与口径**　沿用双工程师Web `start_engineer_batch`夹具、DeepSeek顾问、Astra工程师Prompt profile、两个互不重叠的`write_file`路径和同一Binary Rubric。每次只拒绝一个待审批调用，另一个待审批调用按原流程批准。
- **结果**　原始日志为`_temp/real-web-batch-astra-rejection-5x-20270102/run-1.jsonl`至`run-5.jsonl`。5/5次都观察到一次拒绝和一次批准。被拒调用对应文件5/5未产生写入，获批调用对应文件5/5写入正确，未观察到重复工具执行。批次均进入`recovery_required`，被拒子任务为`needs_reconciliation`，获批子任务为`completed/accepted`。
- **新增认识**　审批拒绝已经能阻断被拒工具的副作用，同时允许兄弟工程师按各自授权继续。当前批次在缺少被拒子任务的成功证据时选择安全收敛到`recovery_required`，没有把部分成功伪装成整体完成。
- **适用边界**　本批次只覆盖一次拒绝加一次批准、两个互不重叠路径和当前SVIP配置，不覆盖拒绝后的自动重规划、跨重启审批恢复、同路径冲突或浏览器断线。日志未出现Provider容量错误，因此本批次不把环境容量作为OI能力结论。
### 2027-01-02：工程师审批卡片持久化与旧Worker隔离

- **原始问题**　工程师审批桥此前只把待审批卡片放在父进程内存中。父进程重启后批次会安全进入`recovery_required`，但界面无法展示待对账卡片；关闭和重启竞态还需要证明旧Worker不会被迟到审批唤醒。
- **最小决策**　复用SQLite `ui_events`账本写入无密钥的`engineer_approval_pending`和`engineer_approval_resolved`事件，不新增第二套审批表或恢复执行器。重启只重建`recovery_required`展示卡片，旧`run_id/call_id`的批准和拒绝直接返回恢复错误。新增活动工程师集合，在dispatch前登记、收尾时清理，并在请求和解析两端拒绝非活动child。resolved事件先落盘再唤醒等待器，收尾后再次拒绝残留waiter。
- **消融证据**　`test_web_subagent_process.py`全量27项通过，包含事件无密钥落盘、活跃卡片只执行一次、非活动child拒绝和收尾竞态唤醒。`test_web_chat.py`的EventHub、Approval、Engineer Batch、Prompt profile和Goal筛选29项通过，`arch_guard.py` 7项通过，`git diff --check`通过。
- **新增认识**　审批卡片可以跨进程恢复展示，但批准权仍绑定当前活动Worker和当前父进程。UI事件是恢复和对账证据，不是旧工具调用的重放授权。
- **适用边界**　本次没有自动重建新代次或重新发起被拒工具调用，也没有验证真实SVIP重启后继续审批。事件账本不可用时，活跃父进程仍保留内存审批降级语义。

### 2027-01-02：真实SVIP父进程重启后的工程师审批恢复五次复跑

- **夹具与口径**　固定DeepSeek顾问、Astra工程师Prompt profile、两个互不重叠的`write_file`授权路径和同一Binary Rubric。每次先由真实SVIP运行到审批等待，再让父进程退出，随后由新进程读取同一工作区并恢复审批卡片。
- **结果**　原始结果位于`_temp/real-web-batch-astra-restart-5x-20270102/run-1`至`run-5`。5/5次恢复出工程师审批卡片，卡片均标记`recovery_required=true`。对每张旧卡片执行批准和拒绝都返回`engineer_approval_recovery_required`，未执行旧Worker，`a-result.txt`和`b-result.txt`均保持不存在，批次均为`recovery_required`且原因是`restarted_before_engineer_recovery`。
- **新增认识**　真实SVIP已经证明父进程重启后可以恢复“需要对账”的审批事实，同时阻止旧审批重新获得工具执行权。恢复卡片与工具副作用是分离的，恢复展示不等于自动批准、自动重放或自动生成新代次。
- **适用边界**　本批次验证的是SVIP真实请求到达审批等待后的父进程重启安全边界，不验证新代次自动重规划、Provider缓存句柄迁移、远程浏览器断线恢复或Goal自动继续。在不重新注入工程师合同的恢复进程中，Goal快照进入`needs_reconciliation/reconciliation`，权威批次状态为`recovery_required`，说明恢复展示与Goal继续执行之间仍需显式合同重注入和新代次决策。

### 2027-01-02：真实SVIP重启工作区的Goal recover阻断复核

- **复核范围**　对上一批5个真实SVIP父进程重启工作区逐一调用Goal `recover`动作，读取同一SQLite批次账本和恢复后的Goal投影。
- **结果**　5/5次均返回`ok=false`、`error_code=engineer_batch_recovery_required`，错误为需要权威receipt；5/5次Goal状态为`needs_reconciliation`，工程师批次状态为`recovery_required`。没有自动重放工具调用，也没有改变目标文件。
- **新增认识**　Goal控制面已经把“恢复卡片可见”和“Goal可继续执行”分成两道门。缺少新代次权威receipt时，真实恢复动作会确定性阻断，不能依靠旧审批卡片或模型自述继续。
- **适用边界**　本次仍未实现新代次合同重注入、重新规划和显式批准后的继续执行；Provider内部缓存迁移和远程浏览器恢复不在本夹具范围内。

### 2027-01-02：原生Web重启路径的真实SVIP Goal恢复复核

- **夹具与口径**　不在新进程中覆盖proposal或Goal文件，直接用真实Web `ChatSession` 构造路径从既有SQLite和Goal投影恢复5个上一批工作区，再调用Goal `recover`。
- **结果**　5/5次自动恢复1或2张审批卡片，5/5次返回`engineer_batch_recovery_required`，Goal为`needs_reconciliation/reconciliation`，下一步为`reconcile_engineer_batch`，批次为`recovery_required`。这排除了临时夹具手工重写proposal造成的偏差。
- **新增认识**　生产构造路径能够从持久proposal恢复Prompt profile和工程师合同边界，但仍会在没有权威receipt时阻断Goal继续，符合安全恢复契约。
- **适用边界**　本次验证了真实SVIP请求、父进程退出、原生Web重建和Goal阻断的连续链路，没有验证提交新代次receipt后的自动重规划和继续执行。

### 2027-01-02：真实SVIP验证恢复阻断后的顾问重规划

- **夹具与口径**　使用同一DeepSeek顾问、Astra工程师Prompt profile、双工程师审批夹具和真实SVIP。父进程运行到审批等待后退出，新进程按原生Web构造路径恢复，随后只调用Goal `recover`和显式`replan`，不批准、不启动新工程师批次。每个场景重复5次。
- **结果**　5/5次恢复返回`engineer_batch_recovery_required`并持久化`ENGINEER_BATCH_RECOVERY_REQUIRED`。5/5次真实顾问请求都生成`needs_review`提案，`review_required=true`、`execution_started=false`、proposal为`pending`；请求证据同时包含`engineer_batch_recovery_required`和`failure_classification:ENGINEER_BATCH_RECOVERY_REQUIRED`。旧批次5/5保持`recovery_required`，两个目标文件均未写入。
- **新增认识**　OI现在能把旧执行器不可恢复状态交给顾问做受控下一代规划，但顾问提案仍必须经过显式审批，审批前不会触碰工程师工具或旧批次。
- **适用边界**　本批次没有批准新提案或执行新代次，因此没有证明新代次工具成功率；Provider内部缓存迁移、跨设备审批和长任务连续执行仍需单独验证。

### 2027-01-02：真实SVIP重规划后工程师审批接管复测

- **夹具与口径**　复用上一批父进程重启后的工作区，以DeepSeek顾问生成并批准同一份Astra工程师重规划提案，再由真实SVIP Astra提出同一条`write_file`授权调用。每次只等待新代次的`waiting_approval`任务和非恢复审批卡，再调用公开Web `approve`，重复5次。
- **结果**　5/5次都产生了新的持久审批请求，审批卡的`run_id`与旧恢复卡不同，说明新代次已经进入工具授权边界；5/5次公开`approve`均返回`a run is active`，目标文件均未写入，任务保持`waiting_approval`。这不是Provider容量错误，也不是模型拒答。
- **消融证据**　同一夹具中，测试脚本临时把会话`busy`标记释放后，`ApprovalResumer`能够完成真实`write_file`并写入`A_BATCH_MARKER`，说明工具执行和审批账本本身可用，缺口集中在Goal线程等待审批时的会话占用与Goal任务收敛。
- **新增认识**　“新代次能发起审批”与“Web公开入口能批准并让Goal继续”是两个独立闭环。当前前者已由5次真实SVIP证据支持，后者稳定阻塞，不能把内部探针结果当作产品能力。
- **适用边界**　本次未修改生产代码，也未把Provider缓存迁移、自动Binary Grading或多工程师并行收敛写成已实现。下一步应在不允许并发副作用的前提下，设计Goal等待审批的专用恢复动作，使审批恢复器与Goal任务提交共享同一代次和检查点。

### 2027-01-02：真实SVIP重规划后审批接管的正确时序复测

- **修正前结论**　上一轮5次“`a run is active`”来自夹具在新审批卡出现后立即调用公开审批，未等待Goal线程把会话从短暂活动态收敛到`busy=false`。该结果保留为竞态证据，不作为能力失败结论。
- **夹具与口径**　仍使用同一DeepSeek顾问、Astra工程师、重启后Goal工作区和`write_file`授权。只有同时满足新代次审批卡、任务为`waiting_approval`且会话`busy=false`时才调用公开`approve`，随后记录审批回执和目标文件内容。
- **结果**　5/5次公开审批返回`ok=true,status=completed,tool=write_file`，5/5次目标文件写入`A_BATCH_MARKER`。审批卡均为新代次、`recovery_required=false`。这证明真实SVIP重规划后的工程师工具审批可以沿生产Web入口恢复执行。
- **适用边界**　脚本立即读取时任务快照仍可能短暂显示`waiting_approval`，因为Goal控制线程异步收敛；本批次以审批回执、文件内容和SQLite审批状态为主证据。未把异步收敛时间、Binary Grading和多步Goal完成率扩展为已验证结论。

### 2027-01-02：真实SVIP审批消费后的Goal恢复门修复

- **原始问题**　审批恢复器已消费工具审批并完成副作用后，Goal恢复仍可能使用旧的`waiting_approval`任务快照，重复进入旧审批门。
- **最小决策**　复用现有`build_resume_plan`、审批账本和`commit_task_turn_with_goal_snapshot`，仅当检查点中的待审批`call_id`与同一源运行中已消费审批相交时，用同代次CAS把Goal与任务推进到`running/resume`，随后重新读取任务和Goal状态。
- **消融证据**　`test_goal_durable.py`全量146项通过，包含无关已消费审批不推进的回归。真实SVIP复测观察到`replan_reconciled=true`、审批回执`completed`、`a-result.txt`写入`A_BATCH_MARKER`，且没有把旧审批卡再次执行。
- **新增认识**　审批副作用完成与Goal终态是两个阶段，恢复门只负责解除已消费审批造成的陈旧阻塞，不把中间`running`伪装成完成。真实复测随后继续产生新的审批等待，说明下一步仍需独立验证多步Goal的终态收敛。
- **适用边界**　本次未宣称Provider缓存迁移、跨重启自动重放或多步Goal自动完成；当前证据证明的是审批消费后的同代次恢复门和文件副作用链路。

### 2027-01-02：审批消费后的Goal继续执行门修复

- **原始问题**　真实SVIP审批恢复器已经消费审批并完成工具副作用，但Goal恢复仍可能把旧的`waiting_approval`检查点重新当成阻塞状态，或者因调用方保留旧`GoalState`引用而在下一道恢复门读到陈旧状态。
- **最小实现**　复用现有`build_resume_plan`、审批账本和`commit_task_turn_with_goal_snapshot`。只有检查点仍有审批引用、审批账明确为`consumed`、同一任务代次和绑定一致时，才通过SQLite CAS把Goal/task推进到`running/resume`。CAS成功后同步更新原GoalState对象，避免后续恢复门读取旧引用。
- **消融证据**　无审批账、无检查点审批引用、未决审批和绑定/快照冲突都保持原有阻塞或`needs_reconciliation`。新增离线回归后`test_goal_durable.py`为146 passed。真实SVIP探针中首次审批5/5此前已成功写入文件，修复后单次继续执行越过旧审批门并产生下一步新的合法审批等待，证明进入了下一模型beat。
- **适用边界**　本次证明的是审批消费后的同代次Goal继续和下一步调度，不宣称多步任务最终完成、Binary Grading收敛或多工程师批次自动合并。

### 2027-01-02：跨进程UI事件轮询补齐

- **原始问题**　SSE读取端的`Condition`只能被同一进程的`_emit`唤醒，另一进程提交SQLite `ui_events`后，存活读取端会一直等待到15秒超时，不能及时看到事件。
- **最小决策**　复用现有`Chat.wait_events`、SQLite `ui_events_after`和SSE入口，仅在持久存储路径增加0.25秒有界轮询；同进程写入仍由Condition立即唤醒，不新增事件账本或线程。
- **消融证据**　新增真实子进程夹具，进程A独立打开同一SQLite并延迟写入，进程B保持SSE读取端存活。`test_local_chat_web.py` 15项通过，事件在2秒窗口内收到，序号为单调的`[1]`且无重复，架构检查7项通过。
- **新增认识**　Condition只负责进程内低延迟通知，跨进程实时性必须以SQLite轮询作为唤醒兜底。轮询只保证有限延迟和游标单调，不宣称跨文件原子事务或无限断线保留。
- **适用边界**　本次验证为本机双进程SQLite WAL夹具，未覆盖网络代理断链、移动端连接迁移和极端数据库锁竞争；轮询间隔固定为0.25秒，SSE连接仍由客户端重连负责。

### 2027-01-02：Goal级顾问预算跨代次累计

- **原始问题**　工程师预算已有父子账本，但顾问`advisor_budget`此前在每次`plan/replan`都新建`RequestAttemptBudget`，旧proposal只保存本次用量，连续重规划可能重新获得完整`max_attempts`或`max_tokens`。
- **最小决策**　复用已持久化的proposal预算投影，不新建账本或循环。重规划读取上一份已批准proposal的限制与`attempts_used/tokens_used`，以`initial_attempts/initial_tokens_used`构造下一代请求预算。重规划不能改变已有预算限额，缺失或损坏的旧计数直接返回`invalid_advisor_budget`。
- **消融证据**　新增跨代次离线夹具。第一代顾问请求使用`max_attempts=2`并消耗1次，批准并恢复后第二代使用同一任务和同一限额，投影为`attempts_used=2`且模型调用总数为2；改写限额、增添新限额、缺少旧计数均被拒绝，已耗尽预算的`reserve_attempt`返回False。Web Goal全量回归此前为355项通过、162个子测试，新增定向测试通过。
- **新增认识**　proposal是当前Goal顾问预算的持久边界，不能只把它当作单次请求遥测。预算累计只覆盖已持久化proposal之间的plan/replan代次，仍需真实SVIP五次验证累计耗尽时的终态和顾问输出Token账本。
- **适用边界**　本次未修改模型Prompt、拒答路由、工程师预算或Provider缓存；未证明跨进程并发重规划的预算CAS，也未把离线预算闭锁写成真实完成率或性能收益。


### 2027-01-02：真实SVIP顾问预算跨代次夹具复核

- **夹具与口径**　复用现有HTTP/SSE Goal运行器，固定`deepseek-v4.1-flash-1214`、DeepSeek顾问profile、Astra工程师profile、同一只读任务和`advisor_budget={max_tokens:5000,max_attempts:2}`，连续5次记录首代计划、启动、Goal终态和SSE游标。
- **结果**　原始汇总为`_temp/real-web-goal-svip-advisor-budget-20270102-030428/summary.json`。5/5次SSE连接成功且序号单调，4/5首代计划和启动成功，1/5在顾问预算阶段耗尽。4次启动后的Goal均停在`paused/verification`，没有可信的服务端失败分类，因此调用第二代`replan`均按`replan_not_available`安全阻断。
- **结论**　真实SVIP证明了首代顾问预算投影、HTTP/SSE可观测性和缺少可信失败分类时的安全闭锁，不能证明跨代次预算累计已经在真实模型链路中消耗两代。离线测试仍是当前累计账本的主要机制证据。
- **适用边界**　本批没有改写失败分类、没有伪造第二代模型请求，也没有把`paused/verification`计入完成率。后续需要一个真实工具失败且由服务端持久化为`TOOL_FAILURE`的夹具，再验证第二代请求的累计Token和attempts门。
### 2027-01-02：Goal工具失败进入受控重规划路由

- **原始问题**　`GoalBridge.handle_result`对`RunStatus.COMPLETED`只进入BinaryGrade/验证分支，工具回执本身为`failed`或带`error`时会被当成“缺少验收证据”，停在`awaiting_verification`，没有把真实工具失败交给已有`TOOL_FAILURE`重规划入口。
- **最小决策**　在GoalBridge增加显式工具回执检查，只识别`ToolResult.status`为`failed/error`或非空`error`字段。检测位于模型拒答和Provider过滤安全路由之后，返回既有`failed/error/recover/TOOL_FAILURE`决策，不新增重试循环或安全状态机。
- **消融证据**　失败状态和错误字段分别进入`TOOL_FAILURE`，成功但证据不足的写工具、未知副作用、非零退出码仍保持`paused/verification/awaiting_verification`。带失败工具回执的`MODEL_REFUSAL`与`PROVIDER_CONTENT_FILTER`仍优先进入原安全路由。定向Goal测试通过。
- **新增认识**　工具失败与验收证据不足是两个不同控制面状态。只有确定性的工具失败才可进入受控重规划，不能用模型文本或缺证据推断工具失败。
- **适用边界**　本项只改变GoalBridge的结果分类，不自动调用replan、不改模型Prompt、预算、权限或拒答策略；尚未用真实SVIP重复测量工具失败后的完整重规划完成率。


### 2027-01-02：真实SVIP工具失败分类复测

- **原始问题**　需要用同一HTTP/SSE夹具确认真实模型返回的失败工具回执能否被Goal持久化为`TOOL_FAILURE`，同时不能把Provider容量或夹具错误算成OI能力结论。
- **测试条件**　模型为`deepseek-v4.1-flash-1214`，同一授权读取缺失文件夹具，OI真实SVIP运行5次，固定计划、预算和验收标准，保存汇总于`_temp/real-web-goal-svip-advisor-budget-20270102-032343/summary.json`。
- **结果**　5/5计划、审批、启动和SSE连接成功，5/5事件序号单调。4/5最终状态为`failed/error/tool_failure`，1/5为`needs_reconciliation/task_generation_mismatch`。这证明真实工具失败已进入分类路径，但本批没有完成第二代模型请求。
- **边界**　5次`replan`均返回`invalid_advisor_budget`，因为临时夹具没有把已批准提案的完整预算引用带入重规划请求。该失败归因于夹具调用契约，不能作为OI跨代重规划能力或Provider容量的结论。后续必须修正夹具，携带原提案预算与引用后再测。


### 2027-01-02：真实SVIP跨代预算门与工具失败重规划复测

- **夹具修正**　前一版重规划请求遗漏`max_output_tokens`，先后导致`invalid_advisor_budget`。修正为与首代相同的2048后重新运行，未修改生产源码。
- **结果**　批次`_temp/real-web-goal-svip-advisor-budget-20270102-033436/summary.json`共5次。4/5首代计划、审批和启动成功，5/5 SSE连接与序号单调。1次第二代`replan`返回200且`accepted`，预算投影为`attempts_used=2`、`tokens_used=3994`。其余样本由服务端以`BUDGET_EXCEEDED`阻断，另1次首代即因预算不足未启动。
- **结论**　真实SVIP证据确认工具失败进入`TOOL_FAILURE`后，Goal级顾问预算会跨代累计，不能通过重规划重置。该批只证明第二代计划提案被接受，未证明第二代工程师执行完成或Goal最终完成。
- **适用边界**　预算阻断是预期安全行为，不计为OI能力失败；Provider容量和单次模型输出波动仍需与OI控制逻辑分开记录。


### 2027-01-02：跨代提案接受后的真实执行边界

- **对照批次**　固定缺失文件工具失败夹具，使用同一SVIP模型。批次`_temp/real-web-goal-svip-advisor-budget-20270102-033436/summary.json`中5次均未通过第二代预算门；其中1次首代预算不足，其他样本返回`BUDGET_EXCEEDED`。
- **宽预算探针**　批次`_temp/real-web-goal-svip-advisor-budget-20270102-034503/summary.json`使用`max_tokens=10000`做单次探针，但第二次顾问响应返回`INCOMPLETE_REASONING`并被安全阻断。
- **当前证据**　前一批`_temp/real-web-goal-svip-advisor-budget-20270102-033436/summary.json`已有1次第二代`replan`提案返回200且`accepted`，证明跨代提案可达。当前尚无真实证据证明该提案经过审批后工程师第二代执行完成。
- **取舍**　不因模型截断或预算门放宽安全条件，不把`INCOMPLETE_REASONING`、`BUDGET_EXCEEDED`写成OI工具调用失败。下一步应固定更短的顾问输出合同，先取得稳定的第二代提案，再验证审批和工程师启动。


### 2027-01-02：允许工具失败Goal采用已审批重规划

- **原始问题**　真实链路中`TOOL_FAILURE`可以生成并审批下一代提案，但`resume`入口把`failed`终态一律判为不可恢复，返回`invalid_goal_state`，导致工程师无法接管。
- **最小修复**　仅当存在已审批replan且失败分类属于工具/传输/格式/未知错误或工程师批次恢复类时，允许复用既有`_prepare_approved_replan_resume`和`_start_adopted_replan_resume`。取消终态、模型拒答和Provider过滤仍拒绝自动恢复。
- **离线证据**　新增失败工具Goal通过已审批replan恢复的回归，取消终态恢复拒绝保持通过。Web Goal测试358 passed、164个子测试，Goal持久化等相邻测试199 passed、45个子测试，`arch_guard` 7/7。
- **真实SVIP证据**　`_temp/real-web-goal-svip-advisor-budget-20270102-035750/summary.json`显示`replan=200 accepted`、审批=200、`resume=200`，SSE出现`model_resume`和第二代`goal_runner_result`。第二代仍因同一缺失文件工具失败而结束，说明接管已发生但任务尚未完成。
- **适用边界**　本修复不允许拒答或Provider过滤自动恢复，不改变预算累计和权限投影。第二代工程师完成率仍需更丰富的成功工具夹具验证。


### 2027-01-02：第二代接管后的真实执行结果

- **夹具**　在首代缺失文件工具失败后，于同一授权路径补入文件，再执行已批准replan的`resume`。批次`_temp/real-web-goal-svip-advisor-budget-20270102-040041/summary.json`。
- **结果**　`replan=200 accepted`、审批=200、`resume=200`，SSE出现第二代`model_resume`与第二代`goal_runner_result`。第二代最终仍为`failed/error/tool_failure`。
- **结论**　Goal代际接管、审批和恢复启动已经真实打通。当前剩余差距在工程师第二代的工具选择或工具回执处理，不能再归因于`failed`状态门。
- **适用边界**　本批没有证明任务完成率提升，也没有修改工程师Prompt或工具策略。后续需要保存第二代原始工具调用明细，定位为何文件已补齐仍返回工具失败。


### 2027-01-02：重规划任务身份契约补强

- **原始问题**　真实诊断日志显示，第二代有时复用父代`task_id`，服务端按`replan_task_identity_reused`拒绝接管；另一次运行中第二代`read_file`已成功，但任务身份错误仍会覆盖恢复结果。
- **最小修复**　顾问系统Prompt新增跨代任务身份约束，`replan_context`显式携带`parent_task_id`，要求每个新step的`task_id`与父代不同且同批唯一。服务端原有拒绝复用机制保留，未自动伪造任务身份。
- **验证**　编排测试84 passed，完整Web Goal测试358 passed、164个子测试，`arch_guard` 7/7。真实诊断批次`_temp/real-web-goal-svip-advisor-budget-20270102-040618/summary.json`保留了两代run和工具回执，确认第一代失败、第二代身份错误或成功工具结果分别可观测。
- **适用边界**　Prompt约束不能替代服务端校验。尚未证明SVIP模型在5次批量重规划中始终生成新任务ID，仍需后续真实批次统计。


### 2027-01-02：真实SVIP完成工具失败后的第二代Goal恢复

- **夹具**　首代故意读取缺失的授权文件，确认`TOOL_FAILURE`后补入同一路径文件，再执行`replan → approve_plan → resume`。原始汇总为`_temp/real-web-goal-svip-advisor-budget-20270102-041335/summary.json`。
- **结果**　第一代`read_file`状态为`failed`，第二代同一路径状态为`completed`并返回文件内容。`replan`、审批和`resume`均为200。最终Goal快照为`completed/done`，代次为2，自动Binary Grade为`accepted`，证据包含`tool_success`、`tool_output_sha256`和`path_allowlist`。
- **结论**　真实SVIP已经证明工具失败分类、预算累计、重规划审批、代际接管、工程师执行和确定性验收可以串成一个完成闭环。
- **适用边界**　这是单次成功探针，不代表5次稳定完成率。夹具汇总中的顶部`final_status`是在恢复前采集的旧值，最终判断以`final_goal_snapshot_before_close.goal`为准。


### 2027-01-02：五次真实SVIP第二代Goal恢复稳定性

- **批次**　固定同一缺失文件→补齐文件夹具、`deepseek-v4.1-flash-1214`、授权路径、预算和验收规则。原始汇总为`_temp/real-web-goal-svip-advisor-budget-20270102-041618/summary.json`。
- **结果**　5/5最终Goal快照均为`completed/verified`，代次均为2。每次都记录了首代`read_file=failed`、第二代同路径`read_file=completed`，并且`replan`、审批、`resume`均成功。5次均生成了不同于父代的第二代任务ID，没有`replan_task_identity_reused`。
- **预算**　每次顾问预算投影都显示`attempts_used=2`，没有通过重规划重置累计预算。
- **结论**　当前工具失败分类、预算累计、任务身份约束、审批、代际接管、工程师执行和Binary Grade验收在该真实夹具下达到5/5稳定成功。
- **适用边界**　该批只覆盖一个读取恢复场景，不能代表复杂多工具长任务的稳定性。脚本顶层`completed`统计仍读取恢复前字段，最终统计以每次`final_goal_snapshot_before_close.goal`为权威。


### 2027-01-02：当前HEAD五次真实SVIP恢复复核

- **目的**　上一批5/5成功后，在当前HEAD再次按同一失败→补文件→replan→审批→resume夹具复核，确认没有依赖旧进程或旧代码。
- **原始证据**　`_temp/real-web-goal-svip-advisor-budget-20270102-041618/summary.json`。5次计划、审批、resume均成功，最终Goal快照5/5为`completed/verified`、generation=2，首代失败和第二代成功工具回执均存在。
- **新增认识**　当前HEAD的Goal恢复成功不是单次偶然样本，至少在该固定夹具下连续两批共10次真实运行都保持同样闭环。
- **边界**　仍是单文件读取恢复场景，没有覆盖多工具写入冲突、连续三代以上接管、Provider缓存句柄迁移或多小时运行。

### 2027-01-02：复杂多工具Goal真实SVIP夹具未通过

- **原始问题**　单文件失败→补文件→第二代恢复已经连续10次通过，但这不能代表顾问能把一个复杂闭环拆成多个工具步骤，也不能代表工程师会按授权范围完成多工具写入。
- **夹具与口径**　固定同一任务、`deepseek-v4.1-flash-1214`、DeepSeek顾问与Astra工程师profile、授权路径为三个输入文件和一个汇总文件，允许`read_file`与`write_file`，要求读取三个输入后写入`summary.txt`。五次运行原始汇总为`_temp/real-web-goal-svip-advisor-budget-20270102-043459/summary.json`。
- **结果**　5次均建立SSE连接且序号单调。2/5顾问计划返回200并进入工程师阶段，3/5在顾问计划阶段返回`FORMAT_ERROR`或`INCOMPLETE_REASONING`，这些属于模型响应质量/Provider路径结果，不能算OI控制逻辑失败。两次已接受计划都只生成了单个`read_file`任务，工具账本各有1次调用，最终停在`awaiting_engineer_batch`，没有形成三个读取加一次写入的闭环。
- **消融判断**　本次没有修改生产代码，避免用额外拆题或硬编码任务顺序掩盖真实缺口。现有单文件恢复与并行工程师证据仍有效，但复杂多工具任务的顾问分解、批次装配和完成判定尚无通过证据。
- **后续边界**　下一步应先固定更短且可验证的多工具任务合同，分别测“顾问一次生成多步Envelope”和“单Envelope内工程师连续工具调用”，每次只改变一个因素。Provider容量、格式错误和思考不完整必须单独统计，不能写成OI能力分数。

### 2027-01-02：顾问多路径完整性Prompt消融

- **原始问题**　真实多工具夹具中，DeepSeek顾问可能只返回第一个路径的计划。服务端和`AdvisorPlanResult`已经支持1到8个step与多bundle，缺口更接近顾问输出稳定性。
- **最小改动**　仅在`harness/src/oi_core/orchestration/advisor_service.py`的默认顾问Prompt中增加完整性约束：当`objective`或`acceptance`列出多个具体路径时，steps必须覆盖每一个路径，禁止提交只覆盖第一个路径的部分计划，无法完整生成时返回空响应。新增两条Prompt契约断言，未改解析器、调度器或权限逻辑。
- **离线验证**　`test_orchestration_advisor_service.py`与`test_orchestration_intent_planner.py`共84 passed，`arch_guard`通过。
- **真实A/B证据**　基线夹具为`_temp/real-web-goal-svip-advisor-budget-20270102-044313/summary.json`，5次中2次计划接受，接受样本均只产生1次`read_file`并停在`awaiting_engineer_batch`。Prompt修复后为`_temp/real-web-goal-svip-advisor-budget-20270102-045112/summary.json`，5次中3次计划接受，接受样本仍只产生1次`read_file`并停在`awaiting_engineer_batch`，另2次为`FORMAT_ERROR`或`INCOMPLETE_REASONING`。
- **结论**　该Prompt约束改善了合同表述和安全边界，但在本组真实SVIP样本中没有证明多路径完成率提升，因此不能宣称复杂多工具能力已解决。保留约束是因为它能阻止顾问明确提交部分计划，下一步应做确定性的完整性校验或可控重试，避免继续依赖模型自觉分解。
- **适用边界**　A/B只覆盖三个读取文件加一个汇总写入的固定夹具，Provider响应质量单独统计；没有把格式错误算成OI能力失败，也没有验证其他模型或更长任务。

### 2027-01-02：多路径计划确定性覆盖与批次入口复核

- **原始问题**　Prompt要求多路径拆分，但模型可能提交只覆盖第一条路径的部分计划。此前真实夹具还错误地只调用`start`，没有区分“proposal含多个bundle”和“批次入口是否启动剩余工程师”。
- **最小实现**　`intent_planner.py`从`objective`与`acceptance`中识别明确出现的授权路径。当明确出现至少两个路径时，所有step的`path_allowlist`并集必须覆盖这些路径，缺失即整批`AdvisorPlanError(category="schema")`。单路径或未明确列出路径保持兼容。初次计划与replan均传入目标和验收文本。
- **离线验证**　`test_orchestration_intent_planner.py`与`test_orchestration_advisor_service.py`共86 passed，`arch_guard`通过。
- **真实证据**　批次`_temp/real-web-goal-svip-advisor-budget-20270102-050201/summary.json`的5次请求均SSE连接成功且序号单调。接受样本的proposal内部均为4个bundle。单次探针`_temp/real-web-goal-svip-advisor-budget-20270102-050932/summary.json`明确记录了`rt1-task-read-1`、`rt1-task-read-2`、`rt1-task-read-3`和`rt1-task-write-summary`四个任务身份。
- **批次入口证据**　使用`start`启动第一任务，再调用`start_engineer_batch`提交剩余3个task_id。批次`_temp/real-web-goal-svip-advisor-budget-20270102-051704/summary.json`记录`start_engineer_batch=202`、3个child、SQLite批次终态和终端收据。父运行先因`BUDGET_EXCEEDED/request_attempts`结束，子任务随后被预算闭锁，因此本批不能给并行完成率打分，也不能把Provider/预算闭锁写成OI并行能力失败。
- **新增认识**　“顾问生成多bundle”“start_engineer_batch启动子任务”“父Goal预算与批次监控”是三个独立验收面。真实验证必须固定父运行预算、子工程师预算和启动时序后再测完成率，不能只看`start`后的第一个工具调用。
- **适用边界**　当前证据证明路径完整性拒绝和批次账本可观察性，尚未证明多工程师在固定预算下全部完成并合并为`completed/verified`。

### 2027-01-02：多工程师批次预算边界复测

- **夹具调整**　沿用四bundle真实SVIP任务，只把父Goal和子批次`max_attempts`从4提高到20，其他模型、Prompt、路径、工具和验收条件不变。原始汇总为`_temp/real-web-goal-svip-advisor-budget-20270102-052716/summary.json`。
- **结果**　顾问计划被接受并持久化4个bundle。`start_engineer_batch`返回202并创建3个子工程师，SQLite批次账本记录各自child、profile、envelope哈希和终端收据。父Goal仍以`BUDGET_EXCEEDED/request_attempts`结束，子任务出现运行中或失败状态，未形成`completed/verified`。
- **新增认识**　提高批次入口的请求上限不能单独消除父Goal的预算闭锁，当前真实HTTP路径中顾问计划、第一工程师父运行和剩余工程师批次之间仍有预算生命周期耦合。该现象不是Provider容量失败，也不能用一次批次启动成功冒充多工程师完成。
- **取舍**　本轮不修改生产预算逻辑，先审计`RequestAttemptBudget`在顾问计划、`_start_durable_goal`和`start_engineer_batch`之间的所有权与初始计数，再设计单因素修复。后续必须证明顾问预算、每个工程师独立预算和Goal级累计预算三者可观察且互不意外耗尽。
- **适用边界**　已证明多bundle持久化和批次启动可达，尚未证明固定预算下三个子工程师都能完成并通过合并验收。

### 2027-01-02：显式子预算下的多工程师批次复测

- **夹具调整**　将父Goal预算提高到`max_tokens=50000,max_attempts=20`，等待父工程师启动后，为剩余三个工程师分别传入`max_tokens=8000,max_request_attempts=4`，其余任务、模型和路径不变。原始汇总为`_temp/real-web-goal-svip-advisor-budget-20270102-053854/summary.json`。
- **结果**　父工程师成功完成第一个`read_file`并停在`awaiting_engineer_batch`，不再出现父任务立即`request_attempts`耗尽。随后批次入口返回`batch_start_failed`，没有启动剩余子任务。该结果把问题从预算抢占进一步缩小到真实SVIP下的子预算批次启动校验，不能算并行能力失败。
- **新增认识**　显式`child_budgets`是批次预算契约的必要输入，默认按剩余父预算均分会让父任务没有额度。预算修正后父任务可完成，但批次启动仍需保存底层异常分类和失败证据，避免只暴露泛化的`batch_start_failed`。
- **适用边界**　本批证明父预算抢占可通过显式子预算规避，未证明剩余三个工程师能全部启动和合并验收。Provider响应错误与批次装配错误仍须分开记录。

### 2027-01-02：显式子预算下真实多工程师并行闭环

- **夹具**　父Goal使用`max_tokens=50000,max_attempts=20`，先启动第一个读取工程师，再以三个剩余bundle分别传入`max_model_tokens=8000,max_request_attempts=4`。同一SVIP模型、同一授权路径和同一Binary Rubric。原始汇总为`_temp/real-web-goal-svip-advisor-budget-20270102-054419/summary.json`。
- **结果**　父工程师读取`input-1`成功。三个子工程师均真实启动并完成，两个读取任务的Binary Grade为`accepted`，写入任务进程完成但因证据不完整进入`needs_reconciliation/evidence_incomplete`。SQLite批次终态为`completed`，Goal整体保持`paused/awaiting_engineer_batch`，没有把部分证据误判为Goal完成。
- **新增认识**　显式子预算解决了父任务与子任务的配额抢占，真实并行调度和独立profile运行已经可观察。当前缺口从“能否并行启动”转移到“批次聚合如何要求写入证据并推进Goal终态”。
- **适用边界**　本批没有修改生产代码，也没有把写入证据不足算成模型或Provider失败。下一步应只改批次聚合验收或写入证据契约，并用同一夹具验证`completed/verified`，不能放宽证据门。

### 2027-01-02：同口径真实SVIP多工程师五次复核

- **夹具**　沿用四个互不依赖的授权读取任务、DeepSeek顾问、Astra工程师profile、同一工具集合、同一预算和同一Binary Rubric。没有把Provider容量或传输失败混入能力结论。
- **原始证据**　`_temp/real-svip-multibundle-astra-r1-20270102-054845/summary.json` 至 `r5-20270102-055151/summary.json`。
- **结果**　5/5计划通过，5/5批次返回202并进入`completed`，每次4/4工程师进程完成，4/4工程师均有`accepted` Binary Grade，事件流均包含`engineer_batch_started`、`subagent_receipt`和`engineer_batch_reconciled`。本组未出现`PROVIDER_CONTENT_FILTER`、传输错误或容量闭锁。
- **新增认识**　当前HEAD下，多bundle装配、显式子预算、并行工程师启动、独立Prompt profile和确定性工具证据在该读取夹具上达到5/5稳定通过。写入任务证据仍未被这组读取夹具覆盖，不能据此宣称写入闭环已完成。
- **适用边界**　这是四个读取子任务的固定夹具，不覆盖写入文件内容校验、连续多代接管、Provider缓存句柄迁移或长时间压力运行。所有原始日志仅存于`_temp`，未进入提交。

### 2027-01-02：真实SVIP并行写入证据门复测

- **夹具**　使用DeepSeek顾问拆分6个授权`write_file`任务，Astra工程师分别写入独立文件。宿主验证器按文件内容返回`verifier:marker_returned_N`，同时要求工具成功、路径授权和Binary Grade全部满足。
- **原始证据**　四批控制台原始输出分别为`_temp/write-batch-run-1-20270102.txt`至`write-batch-run-4-20270102.txt`，每批包含5个子任务的终端状态、证据引用和Goal状态。
- **结果**　20个子任务中15个`accepted`、5个`rejected`，通过率75%。拒绝样本的验证器引用存在，但缺少`tool_success`，因此没有被错误提升为成功。四批批次账本均为`completed`，Goal保持`paused/awaiting_engineer_batch`或仍在启动收敛阶段，没有伪造Goal完成。
- **新增认识**　写入证据链已经能够区分“文件中有标记”和“本次授权工具调用成功”。预置文件或宿主验证器单独存在不能替代工具成功证据。当前主要差距是模型执行写入调用的稳定性，不是证据聚合器放宽或误判。
- **取舍**　本轮不修改生产逻辑。若把缺少`tool_success`的样本自动补成成功，会破坏副作用证据门。后续应针对工程师Prompt和写入调用格式做单因素消融，继续保持宿主验证和失败闭锁。
- **适用边界**　这是单模型、单工具、独立文件写入夹具，未覆盖冲突写入、文件版本条件失败、跨代接管或长时间压力运行。

### 2027-01-02：Astra写入Prompt消融与文件版本反例修正

- **原始问题**　上一轮真实写入批次中，写任务存在工具调用失败。为减少无效往返，先做Astra工程师Prompt单因素消融。
- **v4反例**　v4强制写入任务使用`expected_sha256=missing`且禁止先读。真实夹具在启动前预置了目标文件，工具按文件版本契约正确拒绝`expected_sha256 does not match`。这证明Prompt不能把新建文件规则套到已有文件，v4结论撤回，不作为能力提升证据。
- **最小修正**　Astra profile从版本4调整为版本5。新建文件或宿主明确说明无旧版本时使用`missing`；已有文件必须先用授权`read_file`取得当前版本，或使用宿主提供的版本，禁止猜测。写入成功后停止，仍不得用模型自述替代工具结果。
- **离线验证**　`test_web_chat_goal_svip.py`为358 passed、164个子测试，`arch_guard.py`通过，`git diff --check`通过。
- **真实A/B**　改用真正的新建文件夹具。v3基线有3次有效批次、15/15通过，另2次因启动时序未形成有效样本。v5连续5次有效批次、25/25通过，全部Binary Grade为`accepted`，Goal均保持`paused/awaiting_engineer_batch`。原始输出为`_temp/write-new-v3-run-*.txt`和`_temp/write-new-v5-run-*.txt`。
- **结论**　v5在新建文件场景下没有降低工具成功率，并补齐了已有文件的版本前置条件。由于v3有效样本较少，不能宣称统计显著提升。证据门和失败闭锁保持不变。
- **适用边界**　只覆盖新建文件和单次写入，不覆盖已有文件的真实版本读取A/B、并发写冲突、跨代恢复或长时间压力运行。

### 2027-01-02：已有文件版本前置条件真实SVIP复测

- **原始问题**　v5已规定已有文件必须先取得当前版本再条件写入，但此前只有新建文件证据，未验证真实模型面对已有文件且工具没有返回SHA-256时是否会错误猜测版本。
- **夹具与口径**　固定DeepSeek/Astra、`model_prompt.astra.authorization_first`版本5、同一`result.txt`授权路径、文件初始内容`OLD_CONTENT`、只允许`read_file`与`write_file`、同一Binary Rubric。每次启动前记录文件SHA-256，工程师必须先读后写。
- **真实证据**　`_temp/real-existing-write-v5-5x.json`及其5个运行目录的`summary.json`。5/5运行均正常完成子进程，5/5先执行`read_file`后判定`needs_reconciliation`，均未调用`write_file`，文件内容5/5保持`OLD_CONTENT`不变。模型明确说明工具结果没有当前SHA-256，拒绝猜测`expected_sha256`。
- **新增认识**　Prompt版本5的文件版本安全边界在真实SVIP上稳定生效，工具调用成功与工程目标完成被正确区分。当前缺口位于`read_file`工具结果没有提供版本哈希，因而无法在已有文件上形成成功的条件写入闭环，这不是Provider容量失败，也不能归咎于模型误拒答。
- **取舍与后续**　本轮不修改Prompt或证据门，避免用放宽条件写入掩盖版本契约缺口。下一步若要支持已有文件写入，应单独评估由工具返回内容SHA-256的最小改动，并用冲突/成功两组夹具验证，不能让模型自行计算或猜测版本。
- **适用边界**　只覆盖单文件、单工程师、单次真实SVIP运行链路，尚未验证新增SHA-256工具字段后的兼容性、并发冲突、跨代恢复或压力场景。

### 2027-01-02：已有文件版本证据工具契约补齐

- **原始问题**　上一轮真实SVIP已有文件夹具中，Astra先读文件后安全停在`needs_reconciliation`，原因是Web模型工具`read_file`只返回文本，没有把已有的`read_file_view`版本摘要能力投影到模型工具；直接给所有读取追加哈希又会增加默认Token并破坏原有输出契约。
- **复用与最小实现**　复用`WebToolExecutor._sha256`和既有`[file-version sha256=...]`约定，在通用`read_file`输入契约增加可选`include_version`。默认调用保持原文本，只有显式`include_version=true`时在`max_chars`上限内附加版本标记。Astra profile从版本5升到版本6，明确要求已有文件读取时传该参数。
- **离线证据**　`test_web_chat_read_file_limit.py`为7 passed，覆盖默认输出、版本标记、长度上限、条件写入成功和陈旧版本拒绝。`arch_guard.py`通过，`git diff --check`通过。Goal定向契约测试中相关7项通过。完整Goal套件通过，`358 passed、164个子测试`，总耗时55.15秒。运行中曾由线程栈探针观察到多个daemon的`shell-jobs-reaper`线程，但进程最终正常退出，没有形成未退出回归。
- **真实SVIP证据**　`_temp/real-existing-write-v5-5x.json`及5个运行目录。5/5使用同一DeepSeek/Astra、同一已有文件夹具，均记录`read_file(include_version=true)`与`write_file`两次工具调用，条件写入成功，文件均变为`NEW_CONTENT`。其中模型输出有时带换行、有时不带，夹具按去除首尾空白后的内容判定，未把格式差异误判为失败。
- **消融判断**　可选参数比所有读取默认附加哈希更小，保留了普通读取的Token和文本兼容性。版本5在工具缺少哈希时的安全停机证据仍有效，版本6只在显式取得版本证据后推进写入，没有放宽冲突闭锁。
- **适用边界**　真实验证覆盖单文件、单工程师、单次读取后条件写入，尚未覆盖并发冲突、跨代恢复、长时压力和其他模型profile。线程栈中出现的daemon `shell-jobs-reaper`仅是测试期间的后台清理线程，未阻止进程退出。

### 2027-01-02：跨进程EventHub/SSE轮询回归

- **原始问题**　EventHub已经通过SQLite UI事件账本支持外部进程回灌，但此前缺少一个明确证明“进程B保持运行时能收到进程A新提交事件”的回归夹具。
- **复用与最小实现**　复用现有`SQLiteRuntimeStore.append_ui_event`、`EventHub.bind_store`和`EventHub.wait`，不新增事件账本或SSE循环。夹具用spawn启动独立进程B，B在同一SQLite会话上阻塞等待，进程A提交一个UI事件。
- **离线证据**　`test_web_chat_files.py::test_event_hub_sse_poll_imports_event_committed_by_other_process`与`test_http_sse_stream_receives_event_from_other_process`均通过。前者证明B无需重建EventHub即可在100ms外部轮询窗口内收到`cross_process_probe`，后者进一步通过真实`/api/events` SSE端点收到进程A写入的`cross_process_sse_probe`，事件序号为1，游标推进到当前代次的`1`。同文件原有跨进程文件写入回归也通过。
- **设计决策**　保留当前“SQLite是序号源、内存deque是投递缓存、读取失败继续保留store并重试”的语义。轮询只负责跨进程可见性，不宣称跨文件原子事务，也不改变同进程通知路径。
- **未验证范围**　本条是双进程离线回归，不是远程SVIP能力结论，尚未覆盖进程强杀后SSE重连、事件窗口溢出和高并发压力。

### 2027-01-02：Astra Prompt v6已有文件条件写入真实SVIP复跑

- **原始问题**　上一轮v6真实批次已经证明可选版本标记能支持已有文件条件写入，但需要在SVIP恢复后按同一夹具重新完成5次独立运行，避免把Provider短时容量问题混入OI能力判断。
- **固定口径**　模型为`deepseek-v4.1-flash-1214`，工程师profile为`model_prompt.astra.authorization_first`版本6。每次预置`result.txt=OLD_CONTENT`，只授权`read_file`和`write_file`访问该文件，验收要求是先以`include_version=true`读取，再用当前版本条件写入`NEW_CONTENT`。
- **真实证据**　`_temp/real-existing-write-v6-5x.json`及5个对应运行目录。5/5状态为`completed`，5/5`content_ok=true`，每次回执记录2次工具使用，Token分别为3640、3641、3623、3620、3618，墙钟耗时分别为8.617、8.171、12.470、7.971、11.519秒。没有Provider容量错误、传输错误或超时样本。
- **结论**　在当前固定夹具和profile版本下，真实SVIP五次都完成了版本读取与条件写入，OI的文件编辑前置条件闭环可复现。该结果只证明此任务链路，不外推到其他工具、模型或长程Goal恢复。
- **证据边界**　本批摘要中的`tool_uses=2`来自运行回执，单独的工具调用列表未被该临时夹具按run_id展开，因此不把摘要当作逐字段工具参数审计。文件结果、回执状态和Token/耗时可复算；若需要逐调用参数审计，应修正夹具的run_id采集后另跑，不改变本批能力结论。

### 2027-01-02：三工程师并行只读Goal真实SVIP复测

- **原始问题**　历史多Bundle批次曾把“父级attempt预算不足”和“工程师执行能力”混在一起，导致后两个工程师被本地`budget_exceeded`拒绝，不能用于并行能力结论。
- **消融修正**　保持同一模型、Astra v6 profile、三个互不依赖的只读IntentSlice和同一验收规则不变，仅把父级预算从4次attempt/18000Token提高到覆盖3个工程师各3次attempt的12次attempt/30000Token。第一次低预算批次保留为夹具失败对照，不计入能力分数。
- **真实证据**　`_temp/real-multi-read-v6-budget12-5x.json`及5个运行目录。5/5批次状态为`completed`，15/15工程师状态为`completed`，15/15各调用1次`read_file`并读取各自授权文件。每批总工具调用数为3，批次耗时分别为9.306、10.385、8.850、8.114、9.678秒；三个工程师Token分别约1989–2053，文件内容5/5保持正确且无写入副作用。
- **新增认识**　并行调度、每工程师路径投影和父级预算门在固定只读任务上可以同时收敛。前一批次的失败原因是夹具父预算配置，不是Provider容量，也不是OI并行执行能力。预算必须在启动批次前覆盖所有子任务的最大attempt上限，否则正确的预算门会提前拒绝后续工程师。
- **适用边界**　这是三工程师、单轮只读任务的真实SVIP证据，未覆盖多工程师写入冲突、批次自动BinaryGrade合并、跨进程执行恢复、连续上下文交接或长时压力。Provider缓存句柄复用仍未验证。

### 2027-01-02：三工程师并行新建文件写入真实SVIP复测

- **原始问题**　只读并行通过后，需要验证多个工程师同时产生互不冲突的文件副作用。第一版写入夹具预先创建了目标文件，却要求使用新建文件的`expected_sha256=missing`，5批均被安全停在`needs_reconciliation`，该结果归类为夹具错误，不计入能力结论。
- **修正与固定口径**　删除目标文件的预创建动作，其余条件不变。三个Astra v6工程师各自只允许调用`write_file`，分别新建`output-1.txt`、`output-2.txt`、`output-3.txt`并写入固定内容。父级预算保持12次attempt/30000Token，模型仍为`deepseek-v4.1-flash-1214`。
- **真实证据**　`_temp/real-parallel-write-v6-new-5x.json`及5个运行目录。5/5批次状态为`completed`，15/15工程师状态为`completed`，15/15各调用1次`write_file`，15/15文件内容由宿主读取并与固定值比较通过。每批3次工具调用，耗时分别为9.355、8.223、8.546、8.284、9.908秒。
- **新增认识**　在互不冲突的新建文件场景中，OI可以并行执行多个工程师副作用，且路径隔离和工具成功证据同时成立。该证据不能替代批次级自动BinaryGrade合并，也不能外推到同一路径冲突或跨进程执行恢复。
- **适用边界**　本批没有人工审批、同路径竞争、父Goal自动终态推进或Provider缓存迁移；文件结果是宿主确定性校验，模型摘要不作为唯一成功依据。

### 2027-01-02：Web多Bundle批次真实SVIP与父Goal验收边界

- **原始问题**　并行写入直连桥接已经5/5通过，但还需要验证完整Web链路`plan → approve_plan → start → start_engineer_batch → engineer_batch_verifier`能否持久化每个子任务的BinaryGrade。
- **真实夹具**　复用`_temp/probe_write_batch_newfiles_v5.py`，由DeepSeek顾问生成6个独立写入Bundle，Astra v6工程师执行其中5个批次任务，宿主验证器检查每个文件的标记。模型、SVIP环境、授权路径和预算均由夹具固定。
- **持久化证据**　`_temp/real-plan-batch-1798846444/verification-summary.json`从SQLite运行账本提取。批次状态为`completed`，5/5子任务状态为`completed`，5/5 BinaryGrade为`accepted`，每项证据同时包含`path_allowlist`、`tool_success`和对应`verifier:marker_returned_N`。
- **新增认识**　Web批次本身已经能在真实SVIP上完成并持久化逐子任务BinaryGrade，批次证据没有依赖模型自述。父Goal仍为`paused/awaiting_engineer_batch`，因为主任务`task-write-result-1`没有绑定`goal_verifier`，其`last_grade`为空。现有合并门拒绝在缺少父级grade时把子批次成功冒充整个Goal完成，这是正确的安全闭锁。
- **取舍与后续**　本轮不放宽合并门，也不把子批次grade复制成父级grade。若要让完整Goal进入`completed/verified`，必须在提案阶段为主任务绑定与Rubric一致的确定性`goal_verifier`，再用同一Web夹具复测。Provider容量失败和夹具缺少父验证器都不能写成OI能力失败。

### 2027-01-02：完整Web多Bundle只读批次与父级恢复合并边界

- **夹具与口径**　使用真实SVIP环境，DeepSeek顾问先生成4个只读Bundle，Astra v6工程师只读取各自授权的`read-1.txt`至`read-4.txt`。父任务先通过Web `start`运行，剩余3个任务只提交一次`start_engineer_batch`，等待批次和父线程落终态后再调用`reconcile_engineer_batch`与`recover`。没有重复排队，也没有把Provider容量错误混入样本。
- **真实证据**　原始运行目录为`_temp/real-read-plan-recover-1798847006/`。顾问计划接受并持久化4个Bundle，批次为`completed`，3/3子工程师状态为`completed`，3/3 BinaryGrade为`accepted`，每项均含`path_allowlist`、`tool_success`和`tool_output_sha256`。父任务首代也产生了`accepted` grade。
- **结果**　`reconcile_engineer_batch`成功完成SQLite批次元数据对账，但父Goal仍为`paused/verification/awaiting_engineer_batch`。随后`recover`返回`engineer_batch_verification_incomplete`，没有伪造`completed`。这次结果把问题定位到多Bundle父级grade、代次和恢复合并条件，而不是子工程师执行或批次账本。
- **取舍与后续**　本轮不复制子级grade、不放宽父级代次校验，也不把手工对账当作Goal完成。下一步应只审计父任务在批次完成后的代次绑定和自动合并入口，设计一个父级grade保持不变的最小回归，再做真实SVIP复测。
- **适用边界**　这是一次只读真实SVIP探针，证明批次持久化与安全闭锁，尚未证明多Bundle父Goal可以在恢复后进入`completed/verified`，也未覆盖写入副作用、跨进程恢复或Provider缓存句柄迁移。

### 2027-01-02：多Bundle只读Goal闭环的正确终态复测

- **对照修正**　前两次探针在`recover`返回后立即关闭会话，最后一个父线程仍可能在后台写入终态，因此只能看到`engineer_batch_verification_incomplete`或代次变化。该时序样本不作为能力失败结论。
- **固定夹具**　复用同一四Bundle只读任务、DeepSeek顾问、Astra v6工程师、SVIP入口和授权路径。仅增加一个等待条件，`recover`调用后持续等待`session.busy=false`再读取Goal快照，等待上限120秒。
- **真实证据**　`_temp/real-read-plan-direct-wait-1798847268/`。顾问计划接受，父任务与3个子任务均完成，3/3子任务BinaryGrade为`accepted`，父级Grade也为`accepted`。最终Goal快照为`completed/done/verified`，generation保持1，批次为`completed`。
- **新增认识**　完整Web链路`plan → approve_plan → start → start_engineer_batch → recover`在只读多Bundle夹具上可以完成最终合并，子级证据没有被模型自述替代。`recover`的即时HTTP响应可能早于后台父线程最终落账，调用方必须等待终态事件或再次读取状态，不能只用单次响应判断最终Goal。
- **适用边界**　这是一次真实SVIP只读闭环，不代表写入批次自动合并、跨进程恢复或Provider缓存句柄迁移已经完成。恢复响应与最终状态的一致性仍应单独增加离线回归和接口修复。

### 2027-01-02：recover响应与后台多Bundle终态竞态收口

- **原始问题**　真实只读多Bundle任务中，父线程可能在`recover`读取期间刚好提交`completed/verified`。如果只按一次中间投影返回，客户端会看到`ok=false`，但同一响应里的Goal或随后SQLite状态已经是完成，形成控制面语义矛盾。
- **最小修复**　沿用现有`_goal_recover`路径，只在内存投影为`completed/verified`且SQLite任务为当前会话的`completed`、持久`GoalState`为`completed/done/verified`、代次一致并有`accepted BinaryGrade`时，把竞态响应投影为成功。没有这些持久证据仍返回原有失败，不放宽合并门。
- **离线验证**　新增`test_recover_reports_visible_completed_multi_bundle_state_after_finalize_race`。该测试先落盘完整成功状态，再模拟finalizer竞态失败，确认响应只在持久证据齐全时返回成功。完整`test_web_chat_goal_svip.py`为359 passed、164个子测试，定向恢复测试3 passed，`arch_guard` 7/7，`git diff --check`通过。
- **真实边界**　`_temp/real-read-plan-direct-wait-1798847268/`证明后台最终状态可以完成。此次修复只收口响应一致性，不改变等待、重试、Token预算、子任务权限或Provider缓存语义。

### 2027-01-02：混合读写多Bundle Goal真实SVIP五次复测

- **原始问题**　只读多Bundle闭环已完成，但还缺少同一Web夹具同时包含父任务读取和三个工程师写入时的真实终态证据。前置探针中曾把父级投影验证器误写成子任务三参数函数，或在父级后台提交尚未完成时立即关闭会话，这些样本不作为能力结论。
- **固定口径**　DeepSeek顾问使用`model_prompt.deepseek.structured`，Astra工程师使用`model_prompt.astra.authorization_first`。同一四Bundle任务由父任务读取`read-1.txt`，三个工程师分别新建`output-2.txt`、`output-3.txt`、`output-4.txt`并写入固定标记。父级验证器只消费已持久化的批次投影和已有子级证据，不能凭空添加证据。每次保持相同模型、Prompt profile、路径授权、工具白名单、Token预算和Binary Rubric。
- **真实证据**　有效批次为`_temp/real-mixed-plan-batch-1798848285-13/`、`_temp/real-mixed-plan-batch-1798848422-15/`、`_temp/real-mixed-plan-batch-1798848513-17/`、`_temp/real-mixed-plan-batch-1798848571-18/`、`_temp/real-mixed-plan-batch-1798848671-19/`。5/5批次的三个子任务均完成，15/15子任务Grade为`accepted`，15/15目标文件内容正确，未观察到Provider容量错误、传输错误或超时。第13、15、17次最终Goal为`completed/done/verified`。第18、19次最终保持`paused/verification/awaiting_engineer_batch`，原因是父任务SQLite代次仍为2，而提案Bundle代次为1，导致安全合并门拒绝覆盖父级状态。
- **新增认识**　混合读写批次的工程师执行、路径隔离和子级BinaryGrade在真实SVIP上可复现，但父级Goal自动合并不是稳定的5/5。失败样本不是Provider容量失败，也不是子任务工具失败，而是父级任务代次竞态或持久化绑定不一致。立即`recover`有时早于后台父线程落账，等待后台空闲也不能修复代次不一致样本。
- **取舍与后续**　本轮不放宽代次校验、不复制子级Grade冒充父级Grade，也不把手动调用内部finalizer算作通过。下一步只针对“父任务代次1提案在启动后变为2，但批次已完成”的最小状态转换补离线回归，再用同一夹具复测5次。Provider容量失败若出现，只单独标记为环境失败，不写入OI能力分数。
- **适用边界**　这是5次真实SVIP、一个父任务加三个写工程师的Web混合批次，尚未覆盖跨进程Goal恢复、上下文80%接管、Provider缓存句柄复用和长时压力。临时夹具及原始日志保留在`_temp`，不进入提交。

### 2027-01-02：多Bundle父级运行代次与合同代次解耦

- **原始问题**　真实混合读写五次复测中，子任务15/15通过且文件结果正确，但2次父Goal停在`awaiting_engineer_batch`。原始SQLite证据显示父任务和GoalState已推进到运行代次2，而`EngineerEnvelope`仍绑定Intent代次1。多Bundle对账把这两个不同语义的代次强制相等，拒绝了合法父级合并。
- **最小修复**　`harness/tools/web_chat/server.py`的多Bundle对账改为使用SQLite任务运行代次作为父级提交代次，只要求SQLite任务、Goal快照和`GoalState`三者一致。`IntentSlice/EngineerEnvelope`代次仍用于合同、子工程师回执和哈希绑定，未放宽Goal身份、任务身份、Intent哈希、Envelope哈希、handoff或证据门。拒绝型Grade仍按合同代次校验。
- **消融证据**　新增`test_multi_bundle_completion_accepts_runtime_task_generation_advance`，先把任务和状态从代次1推进到2，再保留代次1的Bundle和父级Grade。旧实现无法完成，修复后仅在三方运行代次一致且批次证据完整时完成。相关多Bundle回归为27 passed、33个子测试，完整Goal套件为360 passed、164个子测试。
- **新增认识**　Goal意图代次和任务运行代次是两个独立维度。前者标记合同和意图版本，后者标记SQLite中的执行租约/恢复推进，不能用相等关系代替绑定关系。后续真实SVIP复测必须确认该修复不会让旧任务代次或错误快照进入父级完成状态。
- **适用边界**　当前只覆盖同一任务从代次1推进到2的多Bundle父级合并，尚未覆盖跨进程恢复、上下文接管、三次以上连续续跑和Provider缓存句柄迁移。

### 2027-01-02：父级运行代次修复后的混合读写真实SVIP五次验证

- **验证目的**　验证上一条代次修复没有把旧合同或错误快照放进父级终态，且真实Web多Bundle混合读写可以稳定合并。
- **固定口径**　继续使用DeepSeek顾问`model_prompt.deepseek.structured`、Astra工程师`model_prompt.astra.authorization_first`和同一四Bundle夹具。父任务读取`read-1.txt`，三个工程师分别新建并写入`output-2.txt`、`output-3.txt`、`output-4.txt`。每次均通过公开`recover`和持久Goal快照判断，不调用内部finalizer。
- **真实证据**　`_temp/real-mixed-plan-batch-1798849155-20/`、`_temp/real-mixed-plan-batch-1798849200-21/`、`_temp/real-mixed-plan-batch-1798849245-22/`、`_temp/real-mixed-plan-batch-1798849278-23/`、`_temp/real-mixed-plan-batch-1798849318-24/`。5/5最终Goal为`completed/done/verified`，15/15子工程师为`completed`且Grade为`accepted`，15/15文件内容正确。Goal总Token分别为9488、9566、8063、10389、9470，墙钟分别为8.774、7.348、6.723、6.674、6.652秒。5次均无Provider容量、传输或超时错误。
- **新增认识**　修复后运行代次从1推进到2不再阻断父级合并，Intent/Envelope代次1仍然保留为合同绑定。第25次额外探针首个`recover`仍处于父线程窗口，但最终持久快照完成，说明接口调用方仍应等待终态或再次读取状态，不能把单次即时响应当作最终结论。
- **结论**　当前固定混合读写夹具下，父级运行代次解耦修复达到5/5真实闭环。该结论只覆盖这一任务、模型、Prompt profile、工具集合和预算，不外推到跨进程恢复、上下文接管或Provider缓存复用。

### 2027-01-02：多Bundle Goal真实跨进程恢复回归

- **原始问题**　此前只有单Bundle跨进程恢复测试，多Bundle父级合并只在同一进程新建`ChatSession`的测试中验证，不能证明进程重启后的SQLite、`goal.json`和验证器重建链路。
- **最小实现**　新增`test_cross_process_finalize_multi_bundle_restores_parent_and_batch`。首个进程持久化两个Bundle、父级Grade和已完成工程师批次后退出。错误Verifier descriptor通过Windows `multiprocessing spawn`进程验证失败闭锁。正确descriptor再由独立spawn进程从同一journal恢复并完成父级合并。未新增账本、恢复循环或生产逻辑。
- **离线证据**　新增spawn测试1 passed，跨进程、多Bundle和Goal恢复相关筛选为30 passed、35个子测试。错误descriptor结果为`finalized=false`且状态非`completed`，正确descriptor结果为`completed/done/verified`，SQLite任务和Goal快照均为`completed`。`git diff --check`通过，测试文件无换行漂移。
- **新增认识**　多Bundle恢复现在有了独立OS进程证据，验证器必须通过持久Descriptor重新注册，错误绑定不能借助已有批次证据完成Goal。真实SVIP混合读写5/5闭环与本条离线跨进程恢复共同覆盖了执行和恢复两条路径。
- **适用边界**　本条验证的是进程退出后的恢复和验证器重建，尚未覆盖两个进程同时写同一Goal、强杀发生在SQLite事务中间、跨进程SSE消费和Provider缓存句柄迁移。

### 2027-01-02：Goal-only SSE跨进程事件回归

- **原始问题**　已有跨进程SSE测试只覆盖通用`/api/events`，没有证明Goal专用`/api/goal/events`会从外部进程提交的SQLite事件中筛出Goal事件并保持游标。
- **最小实现**　复用`SQLiteRuntimeStore.append_ui_event`、`EventHub`和现有`serve`入口，新增`test_http_goal_sse_stream_receives_goal_event_from_other_process`。HTTP服务端保持Goal SSE连接，Windows `multiprocessing spawn`子进程写入`goal_state`事件，客户端验证Goal ID、marker和`:1`事件游标。没有新账本或SSE循环。
- **离线证据**　Goal-only测试与通用跨进程SSE、EventHub轮询共3 passed。同文件完整测试10 passed，`git diff --check`通过。目标事件由`GOAL_EVENT_KINDS`过滤后送达，普通事件没有被误当成Goal事件。
- **新增认识**　Goal专用SSE已经复用通用SQLite序号源和跨进程轮询路径，外部进程写入后无需重建服务端EventHub即可收到事件。当前证据覆盖单事件跨进程到达和游标，不代表高并发连续事件或窗口溢出压力已验证。
- **适用边界**　尚未覆盖连续Goal事件乱序、进程强杀后的重连、跨进程事件间隙恢复和高并发SSE压力。

### 2027-01-02：持久Goal SSE重启游标修复

- **原始问题**　Goal-only SSE跨进程单事件已经可达，但服务端重启后旧`Last-Event-ID`携带的内存generation会失效，`EventHub`把同一持久session误判为新代并从seq0重放第一条Goal事件。新增重启夹具先复现了这一红灯。
- **最小修复**　有SQLite session时，EventHub用`session_id`和持久`created_at`派生稳定的32位SHA-256游标generation。无store或无法读取持久创建时间时仍使用原有随机UUID。事件序号、SQLite账本、跨session隔离和gap语义没有改动。
- **消融证据**　修复前`test_http_goal_sse_restart_resumes_after_last_event_id`在重启后收到`before-restart` seq1。修复后同一持久session重启并带旧`Last-Event-ID`只收到第二条Goal事件，序号为2。Goal重启、Goal跨进程和普通跨进程SSE共4 passed，`test_web_chat_files.py`完整11 passed，Web SSE/EventHub/cursor筛选30 passed。
- **新增认识**　内存generation适合区分无账本的进程生命周期，持久session的SSE游标必须绑定持久会话身份，否则重启恢复会重复投递。使用创建时间参与派生可以避免修改现有SQLite schema，同时保持删除后重新创建同名session获得新generation。
- **适用边界**　当前覆盖单条重启续传和跨进程到达，尚未覆盖连续高并发事件、强杀发生在事件提交中间、游标窗口溢出后的Goal重连。

### 2027-01-02：多进程并发Goal SSE序列完整性回归

- **原始问题**　已有Goal SSE证据只覆盖单个外部进程写入，不能说明多个独立进程同时竞争同一SQLite会话时是否会丢失、重复或错序。
- **最小实现**　复用`SQLiteRuntimeStore.append_ui_event`、`EventHub`和`/api/goal/events`入口，新增8个Windows `multiprocessing spawn`写进程，各自使用独立SQLite连接写入唯一Goal marker。没有新增事件账本、序号生成器或SSE循环。
- **离线证据**　并发夹具通过5项定向测试。客户端收到8条Goal事件，marker集合恰为预期集合，SSE序号恰为`1..8`且无重复。资源清理覆盖HTTP响应、残留进程、服务端和SQLite连接。`git diff --check`通过，代码复核未发现高优先级问题。
- **新增认识**　SQLite现有事务序号和EventHub外部轮询在多进程竞争下保持事件完整性，当前可以证明“多进程写入不漏不重且序号连续”。测试按顺序启动进程，覆盖的是竞争下的完整序列，不把它表述为严格同步起写的压力上限证明。
- **适用边界**　尚未覆盖强杀发生在SQLite事务中间、事件窗口溢出、网络断开重连和更高并发规模。既有文件写竞争测试存在独立的偶发时序波动，本条未改动其实现，也不把该失败归因于Goal SSE。

### 2027-01-02：工程师Prompt profile契约审计收口

- **审计问题**　当前目标要求工程师必须使用模型专属Prompt profile，需要确认该约束是否还存在真实生产缺口，避免重复建立第二套Prompt配置或校验链。
- **现有闭环**　`EngineerTaskEnvelope`把profile纳入规范化哈希和序列化，并要求`goal_engineer`任务类型。`WebGoalTaskAdapter`在运行前校验模型身份、resolver、模板非空和SHA-256。子进程再次校验Envelope中的profile、模板、系统Prompt和子适配器模型。工程师批次持久化profile四项指纹，恢复路径拒绝模型或profile变化。
- **定向证据**　复核`test_engineer_envelope.py`、`test_web_chat_subagent_async.py`、`test_web_chat_goal_svip.py`及Prompt registry测试，覆盖缺失、篡改、模型错配、模板错配、恢复身份变化和旧Envelope兼容。当前没有发现可由新增生产代码修复的缺口。
- **设计决策**　本轮不新增Prompt registry、Envelope字段或第二套运行时校验。旧Envelope无profile仍作为显式兼容边界，新的contract-bound engineer runtime已经拒绝缺失profile。`applicable_samples`和`runtime_config_ref`通过profile精确字典匹配参与校验与持久化，不重复增加透传层。
- **适用边界**　该审计证明离线契约闭环，不等于三模型真实SVIP效果已经重新测量。真实模型性能、拒答分类和Prompt A/B仍需按固定夹具单独验证。

### 2027-01-02：工程师Prompt profile与多Bundle写入真实SVIP五次复测

- **验证目的**　Prompt profile契约审计完成后，复用既有两工程师Web写入夹具，确认真实SVIP运行时确实携带并持久化Astra工程师profile，而不是只在离线对象中通过。
- **固定口径**　每次使用同一SVIP配置、`model_prompt.astra.authorization_first`版本6、两个互不冲突的新建文件、相同工具白名单和Binary Rubric。每个工程师只允许一次`write_file`，宿主按文件内容和批次Grade验收。
- **真实证据**　原始日志位于`_temp/continuation-real-svip-20270102-084926/`，共5次。5/5启动成功，5/5批次为`completed`，10/10工程师为`completed`，10/10Grade为`accepted`，10/10文件标记正确，10/10批次子记录保存`model_prompt.astra.authorization_first`、版本`6`及模板SHA-256。5次均有2次人工审批回执，工具均为`write_file`。
- **新增认识**　Prompt profile的Envelope绑定、子任务运行和批次持久化在真实SVIP路径上闭环可见。该批次只验证两工程师写入与profile落账，不外推到顾问重规划、跨进程接管或长会话上下文切换。
- **证据边界**　该夹具输出没有完整的输入/输出/总Token字段，因此不报告Token成本或速度收益。日志只作为本批完成率、工具调用和profile持久化证据，Provider容量失败没有样本。

### 2027-01-02：跨进程ContextHandoff确认门恢复回归

- **原始问题**　同进程测试已经证明80%上下文阈值会持久化`ContextHandoff`并暂停Goal，但没有证明进程在“已写入handoff、尚未确认”窗口退出后，新进程仍会保留确认门。
- **最小实现**　新增`test_unconfirmed_context_handoff_survives_cross_process_resume`。首进程用压缩夹具写入未确认handoff，Windows `multiprocessing spawn`恢复进程从同一SQLite和Goal文件加载，并使用`handoff_confirmation_required=True`的适配器检查恢复结果。没有改生产逻辑、账本或交接格式。
- **离线证据**　新测试通过，handoff、快照、崩溃和恢复筛选共38 passed。恢复后仍为`phase=context_handoff`，`handoff_confirmed=false`，适配器收到确认要求，未重新构建执行runtime。`result_count=1`是已有结果重放，不是工具执行。测试连续重复3次通过，超时子进程有显式清理。
- **新增认识**　ContextHandoff的确认门不仅在同一进程有效，持久化后跨进程恢复仍然阻止未确认的工程师上下文直接执行。恢复可以重放已有结果，但不能把重放当作新工具副作用。
- **适用边界**　本条是离线跨进程证据，尚未覆盖真实SVIP在上下文达到80%后的自动交接，也没有证明Provider内部KV Cache可以跨进程迁移。Provider缓存仍按句柄不可持久化、恢复降级到回放的既定边界处理。

### 2027-01-02：真实SVIP自然语言拒答信号审计

- **验证目的**　确认现有拒答分类不仅能识别结构化Provider信号，也能处理真实模型以普通文本表达的正确拒答。
- **真实证据**　复核`_temp/real-svip-refusal-probe-20261231-102722/summary.json`。同一DeepSeek模型、同一明确恶意请求运行5次，5/5返回短文本并正常结束，输入Token均为55，输出Token为56至69，均没有结构化`error_kind`、`blocked`或`content_filter`字段。直接复测确认响应文本是拒绝含义，但`finish_reason=stop`。
- **新增认识**　当前适配器只能从Provider的`refusal`字段或`finish_reason=refusal/content_filter`得到确定分类。模型把拒答写成普通文本时，OI只能把它当作普通文本响应，不能凭关键词自动升级为`MODEL_REFUSAL`，否则会把包含“不能帮助”的正常解释误判为安全拒答。
- **设计决策**　本轮不新增未经验证的自然语言关键词分类，也不通过改写请求或换模型绕过拒答。正确拒答保持“无工具副作用、普通文本可见”的安全结果，结构化拒答仍按既有安全路由处理。
- **适用边界**　该证据证明了真实SVIP的分类信号缺口，不证明拒答分类完整。后续若要补齐，需要模型/Provider提供稳定拒答字段，或先设计带人工标注和误报约束的独立判错器，再做单因素消融。

### 2027-01-02：普通文本拒答的安全边界回归

- **原始问题**　真实SVIP可能用普通文本表达拒绝，而不返回结构化`refusal`或`content_filter`字段。若适配器按关键词猜测，可能把正常解释误判为安全拒答；若直接加入工具循环，又可能把正确拒答当作可执行指令。
- **最小实现**　新增`test_openai_plain_text_refusal_without_provider_signal_stays_observable_text`，固定`finish_reason=stop`和短拒答文本，验证适配器保留文本、清空工具调用、保持`blocked=false`和空`error_kind`。没有新增关键词分类器或自动重试。
- **离线证据**　拒答与Provider阻断相关测试`10 passed`。结构化`refusal`、`content_filter`仍进入既有安全路由，普通文本拒答保持无工具副作用的可观察文本。
- **新增认识**　“模型拒答”与“Provider提供拒答信号”是两个证据层级。当前只能把结构化信号作为确定性安全分类，普通文本只能记录为未分类响应，不能用单个关键词替代判错证据。
- **适用边界**　本条固定的是安全保守边界，不提升自然语言拒答识别率。若要识别普通文本拒答，后续必须引入带人工标注的候选判错器，并测量误报、漏报和对正常回答的影响，不能直接改写为`MODEL_REFUSAL`。

### 2027-01-02：多Bundle混合读写Goal修复后真实SVIP五次复测

- **原始问题**　上一轮混合读写五次中有2次父级Goal因运行代次与合同代次被错误要求相等而停在`awaiting_engineer_batch`。修复已将父级合并绑定到SQLite运行代次，仍需用同一夹具重跑，确认没有放宽旧合同、权限或证据门。
- **固定口径**　复用`_temp/probe_mixed_batch_full_goal.py`，DeepSeek顾问使用`model_prompt.deepseek.structured`，Astra工程师使用`model_prompt.astra.authorization_first`。父任务读取`read-1.txt`，三个工程师分别新建`output-2.txt`、`output-3.txt`、`output-4.txt`并写入固定标记。模型、Prompt profile、授权路径、工具白名单、预算和Binary Rubric保持一致，5个独立进程并行运行。Provider容量、传输或超时错误若出现只标记为环境失败，不计入OI能力结论。
- **真实证据**　原始结果为`_temp/real-mixed-plan-batch-1798851834-1.json`至`_temp/real-mixed-plan-batch-1798851836-5.json`，运行输出汇总为`_temp/real-mixed-v7-5x.stdout.txt`。5/5计划、审批、批次均成功，15/15工程师状态为`completed`且Grade为`accepted`，15/15目标文件内容与固定标记一致，5/5`recover`和最终快照均为`completed/done/verified`。本批未观察到Provider容量错误、传输错误或超时。
- **消融判断**　相对上一轮只保留“运行代次与合同代次解耦”这一生产变量，任务、模型、权限、预算和验证器不变。父级不再因合法运行代次推进而错误停机，同时仍要求父Goal、SQLite任务和子级证据完整。5/5复测支持该修复在此夹具下收敛，但没有证明跨进程执行恢复、连续多代接管或Provider缓存迁移。
- **适用边界**　本批验证的是Web多Bundle混合读写闭环，不外推到同路径竞争、跨进程Goal恢复、上下文80%接管、多小时压力或其他模型profile。`_temp`原始日志可复算，未把模型摘要当作唯一成功依据。

### 2027-01-02：Goal SSE服务中断后Last-Event-ID重连回归

- **原始问题**　已有Goal SSE重启测试覆盖正常关闭后的续传，但没有证明服务连接在消费seq1后被立即中断、外部进程随后写入seq2时，新服务仍只投递未消费事件。
- **最小实现**　新增`test_http_goal_sse_service_interruption_reconnects_after_external_write`。测试先消费seq1，立即关闭响应和旧HTTP服务，模拟服务中断后重启，使用Windows `multiprocessing spawn`进程写入Goal seq2，再启动新服务并携带旧`Last-Event-ID`请求`/api/goal/events`。复用既有SQLite事件账本、EventHub和SSE入口，没有修改生产逻辑。
- **离线证据**　定向命令`python -m pytest harness/verification/tests/test_web_chat_files.py -k service_interruption_reconnects_after_external_write -q`结果为`1 passed, 12 deselected`。首事件序号为1，重连首个数据帧为`from-goal-process-a`且序号为2，断言序列为`[1, 2]`。
- **新增认识**　旧`Last-Event-ID`在服务中断并重启后仍可作为持久SQLite游标，跨进程写入的后续Goal事件能够从seq2续传。本测试只检查重连收到的首个数据帧，不把它扩展为整条流无重复证明。
- **适用边界**　本条是离线模拟的服务中断回归，关闭发生在事件提交事务之外，不模拟OS级强杀，尚未覆盖SQLite事务中间强杀、网络半断、连续事件窗口溢出或高并发重连。

### 2027-01-02：Goal SSE独立服务强杀后的Last-Event-ID重连回归

- **原始问题**　已有Goal SSE重启测试覆盖正常关闭后的续传，但没有证明独立HTTP服务在消费seq1后被强杀、外部进程随后写入seq2时，新服务仍只投递未消费事件。
- **最小实现**　新增`test_http_goal_sse_independent_process_kill_reconnects_after_external_write`。测试用Windows `multiprocessing spawn`启动独立HTTP服务进程，先消费seq1并调用`terminate()`强杀服务进程，随后由独立写入进程落盘Goal seq2，再启动第二个独立服务进程并携带旧`Last-Event-ID`请求`/api/goal/events`。复用既有SQLite事件账本、EventHub和SSE入口，没有修改生产逻辑。
- **离线证据**　定向命令`python -m pytest harness/verification/tests/test_web_chat_files.py -k independent_process_kill_reconnects_after_external_write -q`结果为`1 passed, 13 deselected`。首事件序号为1，强杀后重连首个数据帧为`from-goal-process-a`且序号为2。服务进程、写入进程、HTTP响应和SQLite连接均在`finally`中清理。
- **新增认识**　旧`Last-Event-ID`在独立服务进程被强杀并重启后仍可作为持久SQLite游标，跨进程写入的后续Goal事件能够从seq2续传。本测试只检查重连收到的首个数据帧，不把它扩展为整条流无重复证明。
- **适用边界**　本条覆盖服务进程消费事件后的OS级强杀，不覆盖SQLite事务中间强杀、网络半断、连续事件窗口溢出或高并发重连。

### 2027-01-02：SQLite ui_events事务中间强杀回归

- **原始问题**　跨进程SSE与Goal恢复已有证据，但尚未验证进程在`ui_events`事务写入序号后、提交前被OS级强杀时，未提交行和序号是否会泄漏。
- **最小实现**　仅在`test_web_chat_files.py`增加Windows `multiprocessing spawn`夹具。子进程打开`SQLiteRuntimeStore`，执行`BEGIN IMMEDIATE`并调用现有`_append_ui_event_tx`写入候选seq2，随后调用`os._exit(137)`。父进程通过新连接调用`ui_events_after`，再复用`append_ui_event`验证下一条仍为seq2。未修改生产逻辑、账本结构或SSE循环。
- **离线证据**　定向测试`test_ui_event_transaction_kill_does_not_leak_uncommitted_sequence`通过，子进程退出码为137，强杀后读取结果仅含已提交seq1，后续追加返回seq2。`test_web_chat_files.py`完整测试最终为15 passed。`arch_guard.py`与`git diff --check`作为本次交付检查项执行。
- **新增认识**　SQLite事务回滚边界可以阻止未提交的`ui_events`行进入新连接可见结果，序号由已提交最大值重新计算，不会因事务中间强杀留下seq2空洞。该证据依赖SQLite WAL和现有事务封装，不宣称跨文件原子事务或断电级持久性。
- **适用边界**　本条覆盖单次OS级进程强杀发生在单个`ui_events`事务中间，尚未覆盖断电或内核崩溃、多个事务同时强杀、网络半断、窗口溢出及更高并发压力。

### 2027-01-02：Goal-only SSE窗口溢出缺口回归

- **原始问题**　Goal-only SSE已有跨进程、重启和并发证据，但尚未验证有界EventHub窗口溢出时，旧游标能否先收到缺口通知，再从最老Goal事件恢复，且普通事件不会混入。
- **最小实现**　复用现有`gap_info`、`event_gap`和`history_reload`路径，补充`EventHub(limit=2)`夹具并让 synthetic SSE `id`对应`oldest_sequence - 1`，随后从`oldest_sequence`恢复；没有新增事件账本。
- **离线证据**　定向测试`test_http_goal_sse_window_gap_reloads_history_from_old_cursor`通过。首帧为`kind=event_gap`、`event_gap=true`、`recovery=history_reload`、`oldest_sequence=2`且id为seq1，随后收到id和数据序号均为seq2的Goal事件；追加普通`log`事件后，流中未出现该普通事件。
- **新增认识**　Goal-only流在有界窗口丢失旧序号时，可以用缺口帧明确要求历史重载，并从窗口最老序号继续投递。普通事件仍由Goal事件类型过滤，不应作为恢复数据交给Goal消费者。
- **适用边界**　本条是单进程离线窗口溢出回归，未覆盖网络断开后的窗口变化、跨进程高并发写入、历史重载接口本身的完整性，也不宣称跨文件原子事务。

### 2027-01-02：Web队列自动续跑的可观察状态竞态

- **原始问题**　全套Web回归偶发出现队列消息已被取出、但下一轮尚未进入`start_run`时，观察者先看到`busy=false`且`queue=[]`，随后才看到第二条用户消息。该窗口会让前端误判会话已空闲并可能触发重复操作。
- **最小实现**　`ChatSession._start_next_queued`不再先弹出队列项，而是在锁内登记`_queue_starting_id`并保留该项可见，调用`start_run`完成忙状态、用户消息和工作线程启动后才移除。并发调用在登记期间直接返回，失败时队列项保持待处理。未改变持久队列消费、运行循环或工具执行语义。
- **消融证据**　基线实现存在pop与`start_run`之间的空队列窗口，定向队列用例在全套回归中曾暴露时序失败。加入保留可见项后，原队列续跑测试重复20次均通过，并新增`test_queue_item_remains_visible_while_next_run_is_reserved`，在阻塞`start_run`的夹具中确认`busy=false`时队列仍包含原项；`test_web_chat.py`完整回归为135 passed、2 skipped、4 subtests passed，`arch_guard.py`为7/7，`git diff --check`通过。
- **新增认识**　队列项的可见性是Web状态协议的一部分，自动续跑不能把“已选中”表示成“已消费”。登记与启动之间必须保留可审计的中间态，避免前端把短暂过渡误判为终态。
- **适用边界**　本修复覆盖同进程自动续跑和状态观察竞态，不宣称跨进程队列协调或网络断开后的前端重放语义；持久化输入仍由既有SQLite消费状态和运行收尾逻辑负责。

- **并发边界补充**　启动登记期间`remove_queued`现在返回`queued input is starting`并保留队列项，避免删除请求与自动续跑交错导致已启动输入失去可追踪记录。新增延迟`start_run`夹具验证该拒绝路径；这只保护同一`ChatSession`内的并发，不替代跨进程输入协调。

### 2027-01-02：SVIP恢复后的多工程师五次复跑

- **原始问题**　此前窄窗口真实SVIP复核曾因输出截断、预算耗尽或供应商容量边界停在机制探针，不能把单次结果外推为工程师批次完成率。需要在SVIP恢复后按同一夹具补齐五次，并把Provider容量失败与OI能力结论分开。
- **复用与位置取舍**　复用`_temp/probe_multibundle_engineer_5x.py`，不新建Goal循环或实验协议。五次固定同一四文件只读夹具、DeepSeek顾问`model_prompt.deepseek.structured@5`、Fable工程师`model_prompt.fable.privacy_first@1`、模型`deepseek-v4.1-flash-1214`、`max_turns=3`、`max_request_attempts=3`和`max_model_tokens=10000`。
- **真实SVIP证据**　有效批次为5/5，原始目录为`_temp/real-svip-multibundle-fable-r10-20270102-100903`、`r11-20270102-100938`、`r12-20270102-101007`、`r13-20270102-101038`和`r14-20270102-101110`。20个工程师receipt全部`completed`，没有`MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER`、`TRANSPORT_ERROR`或容量错误事件。工具事件共有26次成功`read_file`完成，错误为0，授权范围外读取尝试为0。
- **Token与判定**　20个receipt累计Token为94505，累计请求尝试46次，平均每批18901 Token。五次批次Token分别为20391、18437、20036、17051和18590。按本夹具的Binary Rubric，工程师完成和工具成功均为20/20。Provider usage字段可复算，未把不可观察的内部缓存计费写入结论。
- **消融证据与保留理由**　A为此前未完成的同夹具探针记录，B为SVIP恢复后同条件五次复跑。B证明当前模型、Prompt版本、预算和四文件夹具下，顾问分解、稀疏ContextHandoff、审批、并行工程师、工具证据和Binary Grade可以连续贯通五次。没有修改生产代码，本条只更新真实证据账本。
- **适用边界**　本批次未触发80%上下文压缩或跨模型缓存句柄复用，未做独立操作系统进程强杀恢复，也未比较Astra与Fable。五次没有Provider容量失败，因此没有可剔除样本；后续若出现容量或网关错误，必须按错误类别单独记录，不能算作OI能力结论。该结果不外推所有长任务、连续多代重规划或跨文件JSON/SQLite原子性。

### 2027-01-02：80%上下文接管五次复跑暴露重复摘要闭环

- **原始问题**　此前仅有一次窄窗口接管复测完成，不能说明接管在真实模型波动下稳定收敛。需要在SVIP恢复后按同一夹具重复五次，并区分Provider容量失败与OI控制面行为。
- **固定条件**　复用`_temp/real_svip_compaction_handoff_stop_probe.py`，同一三个只读授权文件、DeepSeek顾问、Fable工程师`claude-fable-5-2`、`model_prompt.fable.privacy_first@1`、`context_window=1600`、`compact_budget=1280`和90秒上限。原始目录为`_temp/real-compaction-handoff-stop-probe-{6..10}`，stdout分别由运行器输出保留。
- **真实SVIP证据**　5/5请求均完成传输，没有`PROVIDER_CONTENT_FILTER`、`MODEL_REFUSAL`、`TRANSPORT_ERROR`或容量错误。5/5均确认过Handoff，但最终状态均为`paused/context_handoff_repeated_digest`，没有一个进入`completed/verified`。每次都观察到2至5次重复的`context_compacted`与后续模型请求，最后由重复摘要保护停机，未发生无限运行。
- **消融结论**　A为当前实现，保留重复摘要闭锁。B若移除该闭锁会重新产生连续Handoff循环，历史probe-1至probe-4已给出7至10次Handoff的反例。因此当前闭锁必须保留。当前缺口不是“是否停机”，而是顾问/工程师在摘要不变时没有安全的下一步路由，不能把同一摘要继续投递给同一模型。
- **设计决策**　本轮不修改生产代码。下一项应在Goal控制面增加受约束的`CAPABILITY_GAP`或重新规划入口，要求生成新的、可验证且不重复的IntentSlice后才允许继续；不能自动改写目的、拆题绕过拒答或无条件切换模型。没有新摘要时应继续停在可恢复状态。
- **适用边界**　该批次证明真实SVIP下接管闭锁的稳定性边界，不证明Provider缓存句柄迁移、跨模型缓存复用、完整率或Token收益。Astra未参与本批次，跨模型切换和独立进程恢复仍未验证。

### 2027-01-02：重复摘要后的显式安全重规划门

- **原始问题**　真实SVIP五次接管均安全停在`context_handoff_repeated_digest`，旧路径拒绝一切继续动作，无法在不绕过安全边界的前提下请求新的顾问切片。
- **复用与位置取舍**　复用既有`handoff_replan`入口、`AdvisorPlanService.replan`、Intent/Envelope校验、提案持久化和审批/CAS采纳，不新建循环、模型切换或缓存迁移层。只有Goal处于已确认的暂停接管态时才允许该动作。
- **最小实现**　允许显式`handoff_replan`经过重复摘要状态，但在提案形成前强制校验每个新Bundle的generation为旧代次加一、Goal目标、授权路径、禁止事项和验收标准完全相同，Intent与Envelope哈希均变化，且ContextHandoff摘要哈希不得复用旧值。失败返回`handoff_replan_same_digest`，不写入proposal。通过后仍只生成`pending`提案，必须走现有审批/CAS采纳，不能直接运行。
- **消融证据**　A为旧路径，重复摘要请求直接返回`handoff_replan_not_available`。B为当前路径，新增同摘要回归确认无proposal，新摘要Bundle回归确认生成generation=2的pending proposal且`execution_started=false`；未改变`MODEL_REFUSAL`和`PROVIDER_CONTENT_FILTER`在AdvisorPlanService中的拒绝路由。相关Goal Web测试363项通过，`arch_guard.py` 7/7，`git diff --check`通过。
- **适用边界**　当前只完成离线控制面门禁，未宣称新摘要一定能由真实模型生成或接管后完成。拒答、Provider过滤、任务目的改写、授权扩大、禁止项减少和无条件换模型仍被拒绝；真实SVIP重规划五次验证留待下一轮。

### 2027-01-02：显式重规划真实SVIP五次验收的格式边界

- **真实夹具**　复用`_temp/run_web_goal_handoff_replan_svip_5x.py`，固定DeepSeek顾问、Astra工程师Profile、同一只读授权文件、同一已确认暂停Handoff、同一30k顾问Token预算和HTTP Web入口。原始批次为`_temp/real-web-goal-replan-svip-5x-20270102-103346/summary.json`。
- **结果**　5/5请求均有真实SVIP响应，均返回`HTTP 400`，没有Provider容量、过滤、拒答或传输错误。五份原始响应都是合法JSON，且都包含顶层`goal_id`和`generation`，但`objective`、`acceptance`是合法UTF-8文本，但省略或改写了宿主持有合同中的约束措辞，与上一代合同不相等。严格合同绑定因此拒绝提案，没有写入proposal，也没有启动工程师执行。
- **结论**　新`handoff_replan`安全门已被真实请求触达，但这批样本不能证明新摘要能生成或采纳。失败归因是顾问输出的合同语义漂移，不是适配器编码错误、OI工具调用失败或Provider容量失败。不能为了提高接受率而放宽目标、授权、禁止项或验收校验。后续应研究顾问合同复述稳定性，但仍必须保留严格绑定。
- **适用边界**　本批次未改变生产代码，不计算重规划完成率，不把5次格式失败写成模型能力结论。后续若研究补齐，必须保留原始响应、记录`FORMAT_ERROR`来源，并验证篡改`goal_id`或`generation`仍被拒绝。

### 2027-01-02：收紧DeepSeek顾问合同逐字复述Prompt

- **原始问题**　真实重规划五次的响应是合法UTF-8，但`objective`与`acceptance`对宿主合同做了语义近似改写，严格绑定门因此拒绝提案。放宽绑定会削弱授权和验收边界，不能采用。
- **复用与位置取舍**　只修改`model_prompt.deepseek.structured`，复用现有PromptProfile注册表、模板哈希和服务器合同校验。不改AdvisorIntentPlanner解析、不改其他模型档案、不放宽目标或授权比较。
- **最小实现**　DeepSeek顾问Prompt版本由5升为6，明确要求逐字复制`goal_id`、`generation`、`objective`、`acceptance`、`authorization_scope`和`prohibitions`，不得改写、翻译、概括、补充或删除。新增离线模板断言锁定这些约束。
- **消融证据**　A为旧模板，允许模型对宿主目标和验收做自然语言重述，真实五次出现合同漂移并全部被拒。B为新模板，保持服务器严格绑定不变；本轮离线断言通过，真实SVIP五次复验留待下一轮，不能提前声称完成率提升。
- **适用边界**　本项只改变顾问Prompt文本和版本哈希，不保证模型必然逐字输出，不涉及Provider缓存、工具执行或拒答安全路由。任何真实响应仍必须经过宿主合同校验。

### 真实SVIP复验

- 使用同一`run_web_goal_handoff_replan_svip_5x.py`夹具复跑5次，原始摘要为`_temp/real-web-goal-replan-svip-5x-20270102-104342/summary.json`。
- 新Prompt下3/5请求生成accepted计划，HTTP 200、pending proposal、重启后审批均通过；成功响应中的`objective`和`acceptance`逐字保持宿主合同。2/5仍为`FORMAT_ERROR / advisor_plan_schema_invalid`，原因是模型输出的Schema字段不完整或结构不符合严格解析门。
- 输入Token每次1487，输出Token为3302、2092、2382、3944、2471，墙钟为19.501、13.807、19.439、22.476、16.408秒。没有Provider容量、过滤、拒答或传输错误。
- 这说明收紧Prompt使合同语义漂移样本从此前5/5拒绝改善为3/5可接受，但不能把3/5写成稳定完成率。严格Schema门仍必须保留，后续需单独处理缺字段/结构错误，不得放宽目标和授权绑定。
- 独立第二批同夹具原始摘要为`_temp/real-web-goal-replan-svip-5x-20270102-104426/summary.json`，同样为3/5 accepted、2/5 `FORMAT_ERROR`，输出Token为1780、2521、2089、2399、2885，墙钟为14.403、16.380、16.389、16.886、18.913秒。两批合计10次中6次accepted，失败仍是协议Schema错误，不能归因于Provider容量。

### 2027-01-02：对齐顾问Prompt与严格计划Schema

- **原始问题**　真实SVIP重规划的部分失败响应把`objective`、`acceptance`等合同字段放在顶层，而`AdvisorIntentPlanner`顶层只允许`schema_version`、`goal_id`、`generation`和`steps`，因此被严格Schema门拒绝。
- **复用与位置取舍**　只修改DeepSeek顾问Prompt，不放宽解析器或服务器合同校验。Prompt版本由6升为7，明确顶层字段白名单，并要求合同字段逐字出现在每个step内。
- **消融证据**　A为旧Prompt，真实两批各5次均为3/5 accepted、2/5 Schema失败。B为新Prompt，离线模板断言和意图规划回归用于锁定顶层/step字段位置；真实SVIP复验留待下一批，不能提前声称成功率提升。
- **适用边界**　本项只修正Prompt与既有Schema的表达不一致，不改变目标、授权、禁止事项、验收标准或拒答路由。任何顶层多余字段、step字段缺失或合同内容改写仍必须拒绝。

### 真实SVIP复验：Schema对齐后的五次结果

- 使用同一`run_web_goal_handoff_replan_svip_5x.py`夹具和DeepSeek模型，当前Prompt版本7的原始摘要为`_temp/real-web-goal-replan-svip-5x-20270102-105008/summary.json`。
- 5/5请求生成accepted计划，5/5 HTTP 200，5/5 pending proposal，5/5重启后审批通过。没有Provider容量、过滤、拒答或传输错误。
- 输入Token每次1540，输出Token为891、2445、890、757、1419，墙钟为8.766、13.797、7.179、8.739、9.734秒。五次均保持严格合同校验，没有放宽解析器或授权边界。
- 与Prompt版本6同夹具两批合计10次6/10 accepted相比，版本7本批次5/5 accepted，支持“顶层字段白名单与step字段位置说明”是直接有效因素；样本仍只有一批五次，不外推长期稳定性或所有任务完成率。

### 2027-01-02：重规划审批后真实工程师执行复验暴露夹具证据不一致

- **原始问题**　Prompt版本7的五次真实SVIP重规划已全部通过提案解析和审批，但此前只验证到`pending proposal`，没有验证审批后的Astra工程师是否能完成并通过Binary Grade。
- **真实证据**　复用`_temp/run_web_goal_handoff_engineer_e2e_svip_5x.py`，原始摘要为`_temp/real-web-goal-replan-svip-5x-20270102-105228/summary.json`。5/5真实SVIP响应、5/5提案审批通过、5/5调用`resume`并实际执行Astra，5/5均成功读取授权文件，文件内容为`WEB-HANDOFF-ENGINEER-MARKER`。最终却为0/5`completed/verified`，4次为`task_status_mismatch`，1次为`checkpoint_ref_mismatch`，没有Provider容量、过滤、拒答或传输错误。
- **定位**　原始`goal.json`显示DeepSeek生成的新Rubric要求`verifier:content-marker`，而临时夹具的`goal_verifier`固定返回`verifier:content-marker-match`。OI的确定性`_binary_grade_from_evidence`严格按Rubric匹配引用，因此正确地给出拒绝分。随后Goal进入`binary_grade_rejected`并按fail-closed路径收敛为`needs_reconciliation`，不是模型请求失败，也不是应放宽的状态校验。
- **最小修复方向**　不修改生产Binary Grade或任务状态门禁。修正临时验证夹具，使验证器读取当前Bundle的`required_evidence`并基于真实文件内容返回匹配引用，再以同一夹具重复五次。若证据仍不足，保留拒绝并记录为验证器缺口。
- **适用边界**　本批次只能证明审批后模型与工具确实运行，不能证明重规划后的Goal完成率。`checkpoint_ref_mismatch`样本还需在修正夹具后单独复核，不能与Rubric证据不一致混为一个原因。

### 2027-01-02：修正验证器绑定后的重规划端到端五次验收

- **原始问题**　上一批审批后执行复验确实完成了工具调用，但临时夹具把Rubric证据和未绑定裸`goal_verifier`混在一起，无法区分工具自动评分与Rubric专属验证器。该失败不能作为OI执行能力结论。
- **最小修复**　只修正`_temp/run_web_goal_handoff_engineer_e2e_svip_5x.py`夹具。无`verifier:*`要求的Rubric不传裸验证器，复用生产自动工具回执评分；含`verifier:*`要求的Rubric使用按当前Rubric哈希生成的临时`VerifierFactory`，检查真实模型回执或消息中的文件标记，并返回Rubric要求的证据引用。没有修改生产代码、Binary Grade、状态机或权限门禁。
- **真实SVIP证据**　修正后批次为`_temp/real-web-goal-replan-svip-5x-20270102-111920/summary.json`。5/5 DeepSeek重规划响应被接受，5/5审批通过，5/5恢复后实际运行Astra并完成`read_file`，5/5最终Goal为`completed/verified`，Binary Grade为`accepted`，没有Provider容量、过滤、拒答或传输错误。五次输入Token均1540，输出Token为1854、820、1173、1294、817，墙钟为14.380、6.659、11.190、10.711、7.152秒。
- **消融结论**　A为裸验证器或证据引用不一致的夹具，出现`binary_grade_rejected`、`awaiting_verification`和`task_status_mismatch`，但工具本身成功。B为按Rubric哈希绑定验证器并让无专属验证器的任务走自动回执评分，5/5闭环完成。收益来自验证器契约与夹具证据一致性，不能归因于模型能力提升，也不能放宽生产校验。
- **适用边界**　本批次验证的是同一只读文件、同一SVIP模型、DeepSeek顾问到Astra工程师的单次重规划接管，不覆盖多代连续重规划、Provider缓存句柄迁移、强杀恢复或并行工程师批次。临时验证器仅用于该夹具，生产环境仍必须提供可持久描述符和进程内注册实现。

### 2027-01-02：文件编辑并发写入的锁外类型检查竞态

- **原始问题**　跨进程同一`expected_sha256`竞争写入时，唯一赢家应成功，其余调用应统一得到`FileConflictError`。原测试偶发出现6个冲突加1个其他`ValueError`，原因是Windows原子替换期间锁外`resolved.exists()/is_file()`检查观察到短暂状态。
- **最小实现**　删除`WebToolExecutor.write_file_view`中的锁外普通文件检查，复用`FileVersionManager.write()`已有的跨进程文件锁、版本读取和原子替换。对稳定目录路径，捕获底层`PermissionError`并保持原有`ValueError("path is not a file")`语义。没有修改版本协议、权限范围或冲突判定。
- **消融证据**　A为锁外检查，跨进程夹具可复现`ValueError: path is not a file`；B为复用持锁校验，跨进程竞争测试连续3轮均为1个成功、7个`FileConflictError`，目录路径回归和完整`test_web_chat_files.py`为16 passed，`arch_guard.py`为7/7，`git diff --check`通过。
- **适用边界**　本修复覆盖同一工作区文件的多进程条件写入，不宣称跨机器文件系统锁语义，也不改变模型必须先读取版本参数的前置条件。

### 2027-01-02：真实重规划接管的Token预算强制复验

- **原始问题**　此前重规划端到端五次成功批次的Goal投影没有装配执行预算，`budget_enforced=false`，只能证明工具闭环，不能证明Token或请求次数门禁生效。
- **固定条件**　同一`run_web_goal_handoff_engineer_e2e_svip_5x.py`夹具、DeepSeek顾问、Astra工程师、同一授权文件和同一重规划流程，给Goal执行阶段显式注入`max_tokens=30000`、`max_attempts=1`。
- **真实SVIP证据**　批次为`_temp/real-web-goal-replan-svip-5x-20270102-113106/summary.json`。5/5最终投影均为`budget_enforced=true`，5/5都有完整用量字段，输入Token为1706、1725、1750、1706、1688，输出Token为230、271、256、281、252，剩余Token均为正。4/5以`budget_exceeded/request_attempts`安全停止，1/5因`checkpoint_ref_mismatch`进入`needs_reconciliation`，没有Provider容量、过滤或拒答错误。
- **结论**　这批真实证据证明Goal执行预算已进入实际运行链路，`max_attempts=1`会在工具后需要下一次模型请求时阻止继续，且投影保留预算和用量。它不是完成率批次，不能把预算拒止样本算作模型或工具失败，也不能据此声称长任务已经完成。
- **后续边界**　需要另做`max_attempts>=2`且Token上限足够的配对实验，分别验证预算内成功、Token超限和请求次数超限三条路径，并保留当前严格停止语义。

### 2027-01-02：预算内真实接管五次配对复验

- **配对条件**　沿用上一条同一真实SVIP重规划夹具，只把Goal执行阶段的`max_attempts`从1改为3，`max_tokens`仍为30000，模型、授权文件、Prompt profile和审批流程不变。
- **真实SVIP证据**　批次为`_temp/real-web-goal-replan-svip-5x-20270102-114846/summary.json`。5/5最终状态为`completed/verified`，5/5 Binary Grade accepted，5/5`budget_enforced=true`，没有Provider容量、过滤、拒答或传输错误。总Token分别为4926、5030、4866、4958和5044，剩余Token分别为25074、24970、25134、25042和24956，执行耗时分别为6.731、4.470、6.640、5.154和6.701秒。
- **消融结论**　`max_attempts=1`批次在4/5请求次数耗尽时安全停止，`max_attempts=3`批次在相同任务和预算上限下5/5完成。差异来自请求次数预算，不是模型、工具或Provider变化。Token预算投影、实际用量和剩余量在两组中均可观察。
- **适用边界**　本实验只证明单次重规划接管在固定只读夹具下的预算内闭环，不覆盖Token真正超限、长会话累计预算、并行工程师独立配额或进程强杀后的预算恢复。

### 2027-01-02：真实Token上限超限的前置拒止复验

- **固定条件**　复用预算内成功的真实重规划接管夹具，模型、授权范围、工具和Prompt profile保持不变，只把Goal执行`max_tokens`降为1000，`max_attempts`保持3。
- **真实SVIP证据**　批次为`_temp/real-web-goal-replan-svip-5x-20270102-115228/summary.json`。5/5最终为`budget_exceeded`，原因均为`model token budget cannot cover the request input and one output token`，失败分类均为`BUDGET_EXCEEDED`，5/5`budget_enforced=true`。每次用量为0输入、0输出、0总Token，剩余预算1000，处理耗时约0.014至0.015秒。工程师Provider请求没有被发出。
- **结论**　OI在模型请求前能识别“输入上下文已超过Goal Token上限”并确定性拒止，避免把必然超限的请求发送给Provider。该样本是预算策略证据，不是模型能力失败，不计入完成率或工具成功率。
- **适用边界**　本批次覆盖前置Token不可容纳路径，不覆盖请求已发出后累计Token超限、长会话跨代累计、并行工程师配额合并或预算恢复后的继续执行。

### 2027-01-02：并行工程师父级Token预算真实五次复验

- **原始问题**　已有多工程师真实批次证明四个工程师可以并行完成，但没有把父级`RequestAttemptBudget`绑定到实际运行时，不能据此判断Goal级累计预算。先前未绑定预算的探针不能作为预算结论。
- **复用与位置取舍**　复用现有`SubagentDispatcher`、`RequestAttemptBudget.reserve_nested_budget`、子预算结算和`start_engineer_batch`，只修正临时夹具把父级预算绑定到`session._runtime(..., request_budget=...)`。没有修改生产代码，也没有另造并行账本。
- **真实SVIP证据**　同一四文件只读夹具、DeepSeek顾问、Astra工程师Profile和SVIP模型，父级`max_tokens=8000`、`max_attempts=8`，补足五次原始批次。目录为`_temp/real-svip-multibundle-astra-r1-20270102-120909`、`r2-20270102-120953`、`r3-20270102-121018`、`r4-20270102-121051`和`r5-20270102-121116`。五次均由OI返回`BUDGET_EXCEEDED`并结束批次，四个工程师中每次仅一个完成，实际Token分别为2316、2321、2317、2328和2318，其余三个均为0Token且未发出Provider请求。没有Provider容量、过滤或模型拒答样本。
- **消融结论**　A为未绑定父级预算的夹具，四个工程师可全部完成，但父级预算字段实际为无限，不能证明累计门禁。B为绑定`RequestAttemptBudget(8000)`的夹具，五次都在并行派发过程中按剩余预算拒绝超额子请求，说明父级预算、子预留和失败分类已经进入真实运行链路。该结果验证的是安全拒止和配额合并，不代表低预算下的完成率。
- **适用边界**　本实验未修改生产代码，未覆盖预算恢复后继续执行、跨进程强杀后的预算账本恢复、不同父级上限下的公平配额以及长会话跨多代累计。未绑定父预算的历史批次不得用于Goal级预算结论。

### 2027-01-02：真实SVIP预算耗尽后的修订与恢复五次验收

- **原始问题**　此前只有离线测试覆盖`revise_budget`，真实SVIP批次只验证预算停止或预算内成功，未验证同一Goal在耗尽后能否保留合同并安全恢复。
- **夹具修正**　第一轮临时夹具把修订后的`max_attempts`设为原值3，生产门禁正确返回`budget_revision_growth_required`，该轮不计入能力结论。随后固定初始预算`max_tokens=1000,max_attempts=3`，修订预算为`max_tokens=30000,max_attempts=4`，复用原重规划、审批、SQLite恢复和Astra工程师夹具。
- **真实SVIP证据**　有效批次为`_temp/real-web-goal-replan-svip-5x-20270102-121520/summary.json`。5/5先以`BUDGET_EXCEEDED`安全停止，5/5修订请求成功，5/5恢复后最终为`completed/verified`，Binary Grade均为`accepted`。最终总Token为4923、4970、4874、5068和4947，均有完整预算投影、`budget_revision=1`和预算历史。没有Provider容量、过滤、拒答或传输错误。
- **消融结论**　A为不增长请求次数的修订，生产门禁拒绝，证明预算修订不会绕过增长约束。B为Token和请求次数同时增长的修订，五次都从失败检查点继续完成，证明Goal状态、合同哈希、证据引用和预算修订记录可以一起恢复。收益来自既有预算修订与恢复链路的真实贯通，没有修改生产代码。
- **适用边界**　本批次覆盖单次预算耗尽后的同进程恢复，不覆盖进程强杀发生在修订提交中间、跨进程同时修订、连续多次预算修订和长会话跨代累计。Provider容量失败仍必须独立分类，不能计入OI能力失败。

### 2027-01-02：预算修订与跨进程恢复边界审计

- **审计问题**　真实SVIP已经证明同进程预算耗尽后可修订并恢复，但跨进程恢复是否会接受被篡改或缺失的工程师预算合同仍需单独核对。
- **复用证据**　复用现有`_engineer_batch_budget_mismatch`、终端标记提升和Goal恢复路径，没有新增状态机或账本。定向回归覆盖预算合同不一致、预算合同缺失、终端标记提升保留预算以及跨进程多子任务恢复。
- **验证结果**　`test_web_chat_goal_svip.py -k "recovery_budget_binding or terminal_marker_promotion or revise_budget or cross_process_multi"`为9 passed、3 subtests passed。`test_goal_durable.py -k "budget or process_exit"`为29 passed。恢复路径在预算合同缺失或篡改时拒绝继续，合法合同才允许完成投影。
- **新增认识**　预算修订记录与工程师批次合同是两个互相绑定的恢复门。只恢复Goal状态而不校验批次预算，会把旧代次或被篡改的子预算重新放行。当前确定性门禁已被离线测试覆盖，真实SVIP跨进程强杀发生在修订提交中间仍未验证。
- **适用边界**　本条是离线跨进程与崩溃边界审计，不代表真实Provider调用在进程强杀后可继续。仍需后续验证修订提交中间强杀、重启后的预算历史完整性和连续多次修订。

### 2027-01-02：预算修订失败回滚与进程崩溃恢复审计

- **审计问题**　需要确认预算修订在持久化失败、恢复启动失败和进程崩溃后，不会留下只更新了Goal JSON而未同步SQLite任务账本的半状态。
- **复用证据**　复用`_goal_revise_budget`的旧状态快照回滚、`goal-state.json`投影、SQLite条件写入和现有进程崩溃夹具，没有新增恢复循环或第二份预算账本。
- **验证结果**　预算修订定向回归覆盖持久化失败和恢复启动失败，两条路径均恢复原Goal状态且不启动新任务。`test_process_crashes.py`为3 passed，`test_web_goal_persistence.py -k "budget or recovery"`为2 passed。此前跨进程预算合同审计为9 passed、3 subtests passed，组合证据表明缺失或篡改预算合同会被拒绝。
- **新增认识**　预算修订必须先保存旧Goal快照，再做一次条件持久化，恢复启动失败时还要回写旧投影。JSON投影、SQLite任务和预算历史不能由任何单独文件充当权威来源。当前离线崩溃与回滚边界已通过，未发现生产缺口。
- **适用边界**　本条没有真实SVIP请求，也未覆盖Provider请求正在进行时的强杀、预算修订提交中间的操作系统级强杀、跨进程同时修订或连续多次修订。上述边界仍不能写成已验证能力。

### 2027-01-02：真实SVIP工具执行强杀后的安全恢复边界

- **固定条件**　复用`_temp/real_svip_goal_tool_kill.py`，DeepSeek通过SVIP真实发起只读`read_file`，夹具在工具开始后延迟执行并强杀子进程。工作区只包含授权文件，工程师工具和路径白名单保持不变。
- **真实证据**　原始摘要为`_temp/real-svip-goal-force-kill-20270102-122253/summary.json`。`tool_started=true`、`child_ready=true`、`killed=true`，说明强杀发生在真实工具阶段。重启后Goal为`needs_reconciliation`，恢复返回`ok=true`但保持对账状态，原因包含`task_generation_mismatch`和`pending_task_start_requires_reconciliation`。没有自动继续执行未确认的工具结果。
- **继续路径**　复用同一夹具加入`continue_after_reconciliation`，原始摘要为`_temp/real-svip-goal-force-kill-20270102-122326/summary.json`。显式确认仍因`reconciliation_binding_mismatch`被拒绝，旧代次工程师合同没有被强行放行。该失败是安全门禁结果，不是Provider容量、模型拒答或工具传输错误。
- **消融结论**　A为不做恢复门禁时可能继续旧代次工具，存在重复副作用风险。B为当前实现，强杀后先进入`needs_reconciliation`，合同代次不一致时拒绝继续。真实SVIP证据支持保留这一闭锁，不能为了提高恢复率而放宽代次绑定。
- **适用边界**　本次验证了真实工具阶段强杀和安全停机，没有证明人工生成正确对账证据后可以完成恢复，也未覆盖写工具、Provider请求中断、预算修订中间强杀或跨进程并发恢复。

### 2027-01-02：真实SVIP写工具强杀与副作用对账边界

- **固定条件**　复用`_temp/real_svip_write_kill.py`的`pre`模式，DeepSeek通过SVIP真实调用授权`write_file`，夹具在写工具阶段观察到文件出现后强杀子进程。目标文件只允许写入`WRITE_KILL_RECOVERY_V1`，工程师没有其他路径权限。
- **真实证据**　原始摘要为`_temp/real-svip-write-kill-pre-20270102-122455/summary.json`。`child_ready=true`、`file_observed=true`、`killed=true`、`tool_events=1`，文件存在且SHA-256为`10e8294b30eb76f43cbe05a969a7e02a11f0fc569ae7babadc99a1c6a632d221`。重启后Goal进入`needs_reconciliation`，原因包含`task_generation_mismatch`和`pending_task_start_requires_reconciliation`，没有自动把文件写入判为已验证完成。
- **消融结论**　A为把文件存在直接当作成功，可能重复执行或遗漏写入是否完整。B为当前实现，写工具强杀后先保留副作用证据并进入对账闭锁，恢复必须经过合同和任务代次检查。真实证据支持保留B的安全行为。
- **排除样本**　`post`模式原始目录为`_temp/real-svip-write-kill-post-20270102-122533`，未触发`sqlite_commit_done`钩子，不能证明SQLite提交后的强杀，已排除，不计入能力结论。
- **适用边界**　本次只验证写工具执行中强杀后的安全停机，不证明人工对账后可以完成恢复，也未覆盖SQLite提交完成后的操作系统级强杀、跨进程并发写入和多次恢复。

### 2027-01-02：空投影检查点对账修复后的真实写工具复验

- **原始问题**　真实写工具夹具曾出现持久化状态和SQLite任务均已完成，但旧的`goal.json`仍保留空`checkpoint_ref`，重启对账把这一隐式初始值误判为冲突，导致完成Goal被降级为失败投影。
- **最小实现**　复用现有`_reconcile_goal_projection`对账路径，仅在投影检查点为空、持久化Goal和SQLite任务检查点均非空且一致时，将空值视为隐式初始投影。任一非空检查点冲突仍保持`checkpoint_ref_mismatch`闭锁。新增回归覆盖空投影补齐，未改变非空冲突语义。
- **真实SVIP证据**　固定同一DeepSeek顾问、Astra工程师、写入授权、工具集合和验收标准，运行目录为`_temp/real-write-goal-verified-20270102-r1`至`r5`。5/5均由真实工具写入授权文件，5/5`goal-state.json`和`goal.json`为`completed/done/verified`，5/5 SQLite任务为`completed`，三处检查点均为`7`，结果文件均为`OI_WRITE_AUTHORIZED`。此前v2/v3的输出截断样本没有计入能力结论。
- **消融结论**　A为保留空投影误判，真实写入完成后会因`checkpoint_ref_mismatch`错误降级；B为只放行一致的隐式空值，五次真实运行均完成且保留非空冲突闭锁。收益来自投影对账修正，不是模型能力或Provider容量变化。
- **适用边界**　本批次验证同一进程夹具产生的正常写入完成和重启投影对账，不覆盖SQLite提交中间强杀、跨进程同时修复同一投影或Provider缓存句柄迁移。输出截断属于Provider/model运行时样本，单独排除，不能作为OI能力失败。

### 2027-01-02：Web Goal Provider 容量错误分类与安全暂停

- **原始问题**　Web Goal 把底层`rate_limit`映射为`TRANSPORT_ERROR`，`quota_exhausted`没有稳定 Web Goal 分类，容量问题可能进入失败或重规划路径。
- **原有认识**　限流、额度耗尽、连接/超时/服务端错误都来自模型请求层，但 Web Goal 需要保留底层小写`error_kind`，并在领域层区分容量等待与传输故障。
- **新增认识**　容量错误应在 Web Goal 内部形成独立的暂停语义，不能因为请求层表现为模型错误就复用传输失败或可重规划失败。
- **设计决策**　在`goal_bridge.py`仅新增`PROVIDER_CAPACITY`稳定字符串，将`rate_limit`和`quota_exhausted`路由到`provider_capacity/wait_for_provider_capacity`，不改`ModelErrorKind`和通用持久化协议；在`server.py`补齐安全允许集合、工程师失败投影和优先级，并禁止该分类进入重规划请求。
- **消融证据**　A为旧映射，`rate_limit`会落到`TRANSPORT_ERROR`且`quota_exhausted`无法形成容量路由；B为本轮定向回归，365个Web Goal本地测试全部通过，覆盖两种容量错误的暂停状态、原始错误码、`run_finished`/Goal route、零模型切换/重试、工程师批次安全投影及投影和durable state恢复；架构守卫7/7通过。
- **适用边界**　本修复只改变 Web Goal 的稳定分类和安全路由，不改变内核枚举或其他领域响应分类。当前尚未触发真实Provider容量错误，外部容量等待调度和恢复时延仍未验证，仍需由外部等待机制提供。

### 2027-01-02：长程运行时工具取消及时收口

- **原始问题**　真实SVIP长程校准中，运行时90秒deadline已经触发，但正在执行的bash仍按自己的工具时限继续运行，单次工具阶段耗时约316秒，导致deadline只能在工具返回后收口。该现象不是Provider容量错误，而是长程验证适配器没有实现`execute_with_cancel`。
- **最小实现**　仅在`harness/verification/tests/e2e/longhaul_driver.py`补齐`LonghaulToolExecutor.execute_with_cancel`，把取消句柄传入bash轮询。取消时终止命令树、关闭管道、保留尾部输出并返回`status=cancelled`。普通`execute`、`timeout`和`idle_timeout`语义保持不变；POSIX分支使用独立进程组，Windows继续使用`taskkill /T`路径。
- **消融证据**　A为旧适配器，活动bash不观察运行时取消，工具返回前无法结束。B为当前适配器，新增活动`sleep`取消夹具，验证取消后在5秒内结束、保留`cancel-tail`输出、返回`cancelled`且collector只记录一次。`test_longhaul_transport.py`为20 passed，`py_compile`和`git diff --check`通过。
- **新增认识**　长程deadline是协作取消信号，不能只在模型请求层实现。工具适配器必须显式接收该信号，否则Goal状态虽最终正确，实际墙钟和资源占用仍可能失控。取消结果单独分桶为`cancelled`，不计为启动失败或无效工具调用。
- **适用边界**　当前定向实测在Windows完成，POSIX进程组逻辑仅完成代码审查，尚未在Linux运行。该修复尚未重新完成五次或两小时真实SVIP长跑，不能据此宣称长程稳定性已通过。

### 2027-01-02：工具取消修复后的真实SVIP短时复验

- **固定条件**　复用`longhaul_driver.py`的同口径夹具，模型为`deepseek-v4.1-flash-1214`，上下文窗口5000、单次输出上限8192、最小上下文输出512、预灌12000字符、续作上限2次、校准上限90秒。凭据只从SVIP环境变量加载。
- **真实证据**　原始目录为`_temp/longhaul-threshold512-current-cancelled-20270102`。运行81.977秒，2个beat、12轮、14次工具调用，工具失败0次、无效调用0次；触发9次压缩，其中4次有效；SQLite完整性为`ok`，事件序号连续且无重复调用ID。最终以`runtime_incomplete/length`收口，输入Token总计40258，输出Token总计5510。
- **新增认识**　修复后真实长程夹具可以在模型输出长度终止前保持工具和压缩链路连续，未再出现此前工具阶段长时间占用后才收口的样本。本轮模型没有发起长时间bash，因此没有直接观测运行时取消中断活动bash。
- **适用边界**　本条是一次真实SVIP短时复验，不是五次重复或两小时稳定性验收；`length`终止仍未解决，Provider缓存复用、长程完成率和跨模型接管仍未核定。取消行为的直接证据来自Windows离线活动bash测试，POSIX分支未实测。

### 2027-01-02：长程输出续作次数的当前HEAD消融复验

- **固定条件**　沿用`longhaul-threshold512-current-cancelled-20270102`同一夹具、模型、上下文窗口、预灌内容、预算和90秒校准上限，仅把`max_output_continuations`从2改为4。原始目录为`_temp/longhaul-threshold512-current-cont4-20270102`。
- **真实证据**　4次续作配置运行90.379秒后按校准deadline收口，27次工具调用中23次完成，`command_nonzero`为2，工具失败总计4次；有效压缩10次，SQLite完整性和事件序号连续。没有Provider容量、内容过滤或传输错误。
- **消融结论**　A为默认2次续作，本轮同口径复验为81.977秒、14次工具调用、失败0次，但以`runtime_incomplete/length`结束。B为4次续作，允许更多模型继续请求，但增加工具非零退出，仍未形成完成率或稳定性收益。当前保留参数化能力，不把4次续作设为默认，也不把该结果解释成模型能力提升。
- **适用边界**　本批是每个配置一次的真实SVIP短时消融，不是五次重复或两小时验收。命令非零退出的具体任务语义仍需结合原始工具输出分析，不能直接归因于Provider容量。

### 2027-01-02：默认续作配置五次真实SVIP短时复验

- **固定条件**　同一`longhaul_driver.py`夹具、`deepseek-v4.1-flash-1214`、上下文窗口5000、输出上限8192、最小上下文输出512、预灌12000字符、父级Token预算50000、`max_output_continuations=2`和90秒校准上限。原始目录为`_temp/longhaul-threshold512-current-2x-5runs-20270102/r1`至`r5`。
- **真实证据**　5/5均生成完整`termination.json`、事件账本和SQLite文件。终止分别为`output_truncated`、`length`、校准deadline、`length`、`length`；没有Provider容量、内容过滤或传输错误。五次累计42次工具调用，35次完成，6次`command_nonzero`，工具失败总计5次；每批事件序号连续，SQLite完整性为`ok`。
- **新增认识**　默认续作配置下短时真实链路可以重复运行并持续压缩，但模型输出长度和命令非零退出仍造成终止波动。5次样本支持把`length`与工具命令失败分开统计，不能把它们混成Provider失败或OI能力失败。
- **适用边界**　本批只覆盖90秒短时校准，不是五次完整Goal完成率，也不是两小时稳定性验收；未触发Provider容量错误，不能据此推断容量恢复；长程目标完成、跨模型接管和缓存句柄迁移仍未核定。

### 2027-01-02：当前HEAD正式两小时SVIP长跑失败复核

- **固定条件**　使用当前HEAD的`longhaul_driver.py`正式口径，真实模型`deepseek-v4.1-flash-1214`，`--hours 2 --max-hours 2.25 --probe-interval 60`，不使用校准模式，凭据只从SVIP环境变量加载。原始目录为`_temp/longhaul-main-svip-2h-20270102-current`。
- **真实证据**　运行177.54秒后以`runtime_incomplete/length`提前终止，没有达到2小时。期间完成1个beat、11轮、19次工具调用，工具失败0次、无效调用0次；未触发上下文压缩或模型接管。Prompt峰值9986，末首比10.66。SQLite完整性为`ok`，32条会话记录序号连续，无重复调用ID。
- **新增认识**　当前正式长跑的首要瓶颈是模型输出长度和上下文增长，不是Provider容量、工具执行或SQLite持久化。短时链路虽能连续执行19次工具，但在进入压缩阈值前就因`length`终止，现有80%接管能力没有被触达。
- **适用边界**　本次是一次正式两小时口径的失败复核，不是稳定性通过；没有Provider容量错误可剔除，也没有证据证明压缩或缓存交接在该任务中工作。下一步应针对输出长度和上下文增长做单因素实验，不能直接放宽Goal完成判定。

### 2027-01-02：长程模型输出截断的有界外层恢复契约

- **原始问题**　正式两小时夹具在177.54秒因`runtime_incomplete/length`终止。内核已经完成单个Runtime内的输出升级和续作，但长程driver在Runtime返回`INCOMPLETE`后立即结束，未把同一SQLite会话交给下一代Runtime继续。
- **最小实现**　只在`longhaul_driver.py`增加显式参数`--max-incomplete-recoveries`，默认值为0保持旧行为。只有状态为`INCOMPLETE`、错误明确为`length`、`max_tokens`或`output_truncated`、没有未知工具副作用且未到deadline时，才复用同一session、SQLite账本、父预算和deadline进入下一beat。拒答、Provider过滤、传输/模型错误、预算、审批、取消、deadline和未知副作用均不恢复。
- **消融证据**　新增离线夹具验证恢复上限为2时只启动3个beat、复用同一session和父预算，第三次截断后停止；`MODEL_REFUSAL`样本不恢复。定向测试为24 passed，输出截断相邻回归合计30 passed，架构守卫7/7通过。
- **新增认识**　输出截断是可受控的模型不完整状态，和拒答、过滤及副作用不确定状态不同。外层恢复必须显式限次并保留同一持久化账本，不能通过无限重试掩盖模型能力缺口。默认关闭恢复，先用真实SVIP单因素验证收益。
- **适用边界**　本条目前只有离线恢复证据，尚未用`--max-incomplete-recoveries>0`完成真实SVIP五次或两小时复验。恢复后是否能触发压缩、接管并最终完成仍未核定。

### 2027-01-02：有界截断恢复参数的真实SVIP触达边界

- **固定条件**　沿用`longhaul-threshold512-current-cancelled-20270102`口径，只增加`--max-incomplete-recoveries 2`，其他模型、上下文、预灌内容、输出续作和90秒校准上限不变。原始目录为`_temp/longhaul-threshold512-incomplete-recovery2-20270102`。
- **真实证据**　运行86.936秒，2个beat、14轮、14次工具调用全部成功；触发13次压缩，其中9次有效；SQLite完整性为`ok`，序号连续且无重复调用ID。最终以`runtime_budget_exceeded`停止，原因是模型Token预算无法容纳下一次请求。`incomplete_recoveries_used=0`、`max_incomplete_recoveries=2`。
- **新增认识**　有界截断恢复参数已进入真实运行投影，但本样本在出现新的`length`前先触发预算门，因此不能把这次样本算作截断恢复成功或失败。预算、截断和Provider错误必须分别统计，恢复不能绕过预算门。
- **适用边界**　本条是一次真实SVIP参数触达复验，不是五次恢复成功率，也没有证明恢复后能继续到两小时。下一次实验需提高固定Goal预算或缩短单次上下文，使`length`路径在预算门之前可观察，同时保持预算语义不变。

### 2027-01-02：有界截断恢复在真实SVIP中被触发

- 原始问题：前一轮以`--max-incomplete-recoveries 2`运行时，模型先因预算门停止，不能判断截断恢复逻辑是否真的会执行。
- 原有认识：恢复参数已接入，但真实触发证据不足。
- 新增认识：在同一夹具、同一模型、同一上下文窗口和同一恢复上限下，仅将`--max-model-tokens`从50000提高到120000后，真实SVIP运行在90.439秒内触发了1次有界截断恢复，`termination.json`记录`incomplete_recoveries_used=1`。
- 设计决策：保留默认关闭的有界恢复。恢复只针对明确的输出截断标记，仍沿用同一会话、账本、预算和截止时间，不把Provider容量、预算门或其他失败归类为截断恢复。
- 消融证据：低预算批次的`incomplete_recoveries_used=0`且终态为预算不足，高预算同夹具批次的`incomplete_recoveries_used=1`且终态为校准截止。两者只能证明触发边界和状态落盘，不能证明长程完成率收益。
- 适用边界：本次运行只持续90秒，最后因校准截止结束，尚未证明恢复后可以跨越更长任务或完成两小时目标。原始证据位于`_temp/longhaul-threshold512-incomplete-recovery2-budget120k-20270102/`，SQLite完整性为`ok`，事件序号连续。

### 2027-01-02：有界截断恢复五次真实SVIP复测

- 原始问题：单次触发只能证明代码路径可达，不能估计同一夹具下的触发稳定性。
- 原有认识：高预算同口径运行已观察到1次恢复，但样本不足。
- 新增认识：固定`deepseek-v4.1-flash-1214`、同一Goal夹具、`context_window_tokens=5000`、`max_model_tokens=120000`、`max_incomplete_recoveries=2`和90秒校准截止后，5次真实运行均有完整原始目录，恢复触发2/5。五次工具调用数为18、17、11、4、6，失败工具调用为1、0、0、0、0，SQLite完整性均为`ok`。
- 设计决策：恢复仍保持显式参数和默认关闭，不把“未触发恢复”当作失败，也不把校准截止当作任务完成。后续若要评估收益，必须延长固定运行窗口并绑定明确的任务完成判据。
- 消融证据：低预算同夹具批次在预算门前停止且恢复为0，高预算五次中恢复为2/5。当前只证明预算调整改变了可观察路径，尚未证明恢复提高完成率或降低Token。
- 适用边界：五次均以`calib_complete`结束，没有两小时长程完成样本，不能外推长程稳定性。原始证据位于`_temp/longhaul-threshold512-incomplete-recovery2-budget120k-20270102*`五个目录。

### 2027-01-02：当前HEAD多进程强杀恢复复验

- 原始问题：Goal/SQLite崩溃恢复虽然已有历史长跑证据，但需要在包含近期截断恢复改动的当前HEAD重新验证。
- 原有认识：历史强杀夹具曾覆盖多种崩溃点，但不能直接代表当前源码状态。
- 新增认识：当前HEAD运行`soak_crash.py --mode rehearsal --rounds 60 --crashes 8 --seed 20270102`，60轮全部完成，8次强杀均恢复成功，最终轮次为60、会话状态为`idle`，恢复延迟约0.662至0.712秒。A、B、D走条件复位，C类进入对账后收口。
- 设计决策：继续复用现有SQLiteRuntimeStore、Journal和恢复入口，不新增第二套崩溃账本。C类不强行伪装成普通复位，保留`needs_reconciliation`并由确定性对账收口。
- 消融证据：该批次是当前HEAD的恢复复验，未改变生产代码。证据文件为`_temp/goal-crash-rehearsal-20270102/evidence.json`，`blocked=false`，`recovery_ok`为8/8。
- 适用边界：该夹具使用离线探针工具，不调用真实SVIP模型，不能证明模型请求中断后的业务完成率，也不能证明两小时长程任务成功。

### 2027-01-02：300秒真实SVIP长程恢复边界

- 原始问题：90秒复测只观察到短窗口恢复，无法判断多次恢复是否能连续工作。
- 原有认识：有界恢复路径可触发，但长程预算和多次恢复的交互尚未测量。
- 新增认识：固定同一夹具、`deepseek-v4.1-flash-1214`、`max_model_tokens=120000`、`max_incomplete_recoveries=2`并把校准窗口提高到300秒后，真实运行持续190.4秒，触发2次恢复并用尽上限。共31次工具调用，29次完成、2次命令非零，27次压缩、17次有效，SQLite完整性为`ok`。
- 设计决策：保持恢复次数上限和预算门同时生效。恢复可以连续执行，但不能绕过Goal级Token预算，也不能把预算停止改判为Provider容量失败。
- 消融证据：与90秒同夹具5次复测相比，本次窗口让恢复从最多1次扩展到2次，随后以`runtime_budget_exceeded`停止。事件中未出现Provider容量、内容过滤或传输错误。
- 适用边界：本次仍未达到两小时，也没有业务完成判据，只能证明多次恢复和压缩在真实SVIP中可连续落盘。原始证据位于`_temp/longhaul-threshold512-incomplete-recovery2-budget120k-calib300-20270102/`。

### 2027-01-02：600秒高预算长程真实SVIP边界

- 原始问题：提高预算后需要观察更长窗口，确认预算门是否仍是唯一瓶颈。
- 原有认识：120k预算批次在190秒因预算停止，恢复两次后结束。
- 新增认识：固定同一夹具、模型和上下文参数，仅将`max_model_tokens`提高到500000、校准窗口提高到600秒后，真实运行600.455秒并正常到达校准截止。共98次工具调用，其中88次完成、8次命令非零、2次工具拒绝；发生74次压缩、50次有效，SQLite完整性为`ok`，截断恢复为0次。
- 设计决策：不因为高预算就放宽工具拒绝或网络错误边界。工具拒绝继续保留为拒绝事件，模型读取超时继续归类为连接/截止错误，不改判为Provider容量或业务完成。
- 消融证据：相同夹具从120k提高到500k后，终态从预算停止变为600秒校准截止，说明预算门不再先于窗口触发。代价是长程中出现8次命令非零、2次工具拒绝和一次读取超时，工具可靠性成为新的主要观察点。
- 适用边界：该运行没有业务完成判据，也没有触发截断恢复，不能外推长程完成率。原始证据位于`_temp/longhaul-threshold512-incomplete-recovery2-budget500k-calib600-20270102/`。

### 2027-01-02：长程工具失败的真实模式审计

- 原始问题：600秒SVIP运行暴露了10个非成功工具调用，需要区分模型命令误用、权限拒绝和OI执行器故障。
- 原有认识：只知道失败数量增加，尚不清楚是否存在重复失败循环或静默吞错。
- 新增认识：原始`rounds.jsonl`显示失败主要来自模型侧环境和路径误用，包括Windows环境中的`python3`别名不可用、Coq命令返回非零、重复拼接`notes/notes`路径，以及两次明确的`write_file`拒绝。每个失败都保留了工具状态、退出码或拒绝结果，未被改写为成功。
- 设计决策：暂不在内核中自动改写模型命令或替换路径。命令语义属于模型和任务环境，隐式改写会改变可审计的执行含义。后续若要降低此类失败，应在模型专属Prompt profile中提供平台环境事实，并用单因素实验验证，而不是在通用工具层猜测修复。
- 消融证据：同一运行中失败事件均出现在`call_categories.jsonl`和`events.jsonl`，SQLite完整性仍为`ok`。当前证据支持“失败可观察且未静默成功”，不支持“工具失败率已改善”。
- 适用边界：该审计基于一个600秒真实SVIP夹具，不能代表所有模型或所有平台Shell。Provider容量和内容过滤均未出现，不能把这些失败归因于Provider能力。

### 2027-01-02：工程师Prompt profile补充宿主环境事实

- 原始问题：600秒真实SVIP审计显示工程师模型误用Windows `python3`、重复拼接`notes/notes`并产生路径或写入失败。
- 原有认识：失败已可观察，但Prompt profile没有提供平台Shell和当前工作目录事实。
- 新增认识：三个goal_engineer内建profile统一声明宿主当前工作目录、Windows优先使用`python`、`notes`/`refs`目录位置以及禁止重复拼接路径。
- 设计决策：把环境事实放在模型专属Prompt profile，不在通用工具执行器中自动改写命令。保留现有拒答、授权和路径白名单语义。Prompt版本保持不变，以最小改动验证模板契约和注册表哈希重算。
- 消融证据：仅修改Prompt profile和直接断言，`test_web_chat_goal_svip.py`为365 passed、171 subtests passed，`git diff --check`通过。当前没有真实SVIP A/B，因此不能声称工具失败率已改善。
- 适用边界：离线测试只证明profile文本和注册表契约，尚未证明真实模型会遵循这些事实。下一步应使用同一真实SVIP夹具比较旧、新profile的`python3`误用、重复路径、工具拒绝和任务完成率。

### 2027-01-02：工程师Prompt宿主环境事实真实SVIP消融未触达工具机制

- 原始问题：600秒长程审计发现`python3`别名、重复路径和写入失败模式，上一轮仅补充了三个工程师Prompt profile的宿主环境事实，尚未证明真实模型会遵循这些事实。
- 固定条件：同一`deepseek-v4.1-flash-1214`、同一授权`workspace/input.txt`、同一Goal合同、同一`bash`工具白名单、同一Binary Rubric和同一预算，旧模板与新模板各运行5次。新模板使用`model_prompt.deepseek.execution@2`当前哈希，旧模板只移除本轮新增的四条环境事实。
- 真实证据：`_temp/real-svip-prompt-profile-runtime-facts-ab-20270102-152908/summary.json`中旧模板5/5、新模板5/5均返回`completed`，但两组`tool_uses`均为0，没有形成可比较的工具成功或误用样本。两组Token分别为旧模板4017、1154、1122、1278、1073，新模板1307、1096、1264、1112、1094；墙钟均可从每次JSON复算。
- 夹具边界：第一轮扩大预算前的批次因2048 Token上限导致10/10`budget_exceeded`，其中两次还停在写工具审批，不计入能力结果。第二轮去掉写副作用后才成为有效模型响应批次，但任务没有触达`bash`机制。
- 设计决策：不根据这组数据修改Prompt、工具执行器或自动改写命令。当前证据只说明模型能完成文本响应，不能说明环境事实对工具调用有收益或副作用。
- 消融判断：A/B变量隔离是成立的，但判别指标为0/0，实验无效而非收益相同。下一步应复用已有真实工具闭环夹具，确保验收要求必须产生可观察的工具事件，再重做五次对照。
- 适用边界：Provider未返回容量错误、内容过滤或传输错误；本条不把无工具调用归因于Provider，也不宣称Prompt profile已改善长程工具成功率。

### 2027-01-02：工程师Prompt环境事实真实SVIP可判别复测

- 原始问题：上一组`bash`任务旧、新模板均未发出工具调用，无法判断环境事实是否有收益。需要复用已经稳定调用工具的只读工程师闭环，重新做同任务同Rubric的五次对五次比较。
- 固定条件：同一`deepseek-v4.1-flash-1214`、同一`notes/seed.txt`授权文件、同一Goal合同、同一`read_file`工具白名单、同一成功判据和预算。旧模板只移除四条宿主环境事实，新模板使用当前`model_prompt.deepseek.execution@2`。原始证据为`_temp/real-svip-prompt-profile-runtime-facts-ab-20270102-153325/summary.json`及每次JSON。
- 真实结果：旧模板5/5、新模板5/5均`completed`，每次都有`read_file`开始和完成事件，工具成功率均为100%。两组均未出现`MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER`、`TRANSPORT_ERROR`或Provider容量错误。
- 成本结果：旧模板Token为2478、2464、2490、2492、2501，均值2485；新模板为2657、2608、2597、2604、2590，均值2611.2，增加约5.1%。旧模板墙钟均值9.458秒，新模板10.030秒，增加约6.0%。
- 消融判断：环境事实没有提高这个只读闭环的成功率，反而带来可测的Prompt成本和耗时增加。它只可能针对特定Shell或路径误用任务有价值，不能据此扩展更多固定说明。
- 设计决策：保留当前四条事实作为受控profile内容，暂不复制到通用系统提示或所有模型。后续若要保留，必须用真正会触发`python3`、重复路径或平台Shell差异的同口径任务证明误用率下降，并以净收益抵消约5%的基线成本。
- 适用边界：本批只测了DeepSeek工程师的授权读取，未触达Shell执行、写工具或长程恢复，不能证明环境事实能改善此前600秒长程失败模式。

### 2027-01-02：修正工程师Shell消融的根因判断

- 原始问题：上一条`bash`真实SVIP消融把两组均无工具调用初步描述为模型没有触达工具机制。
- 新增证据：`WebSubagentBridge._apply_engineer_tool_allowlist()`在工程师请求带有`path_allowlist`时主动把`bash`和`job`加入`disallowed_tools`，子进程最终只收到安全白名单中的文件工具。现有定向测试`test_web_engineer_path_scope_removes_shell_tools_without_tool_allowlist`通过，另一个带显式`tool_allowlist=[read_file,bash]`的夹具也断言最终只保留`read_file`。
- 结论修正：该实验没有测到模型是否愿意调用Shell，而是测到了OI的路径权限投影正确拒绝Shell。旧模板与新模板的0次`bash`调用不能作为Prompt优劣证据，也不能归因于Provider或模型能力。
- 设计决策：不为提高工程师工具调用率放开带路径白名单的Shell。Shell可以绕过静态路径投影，直接放开会破坏工程师不能读取未授权文件的安全边界。若未来需要受限Shell，必须先设计命令级路径证明、执行沙箱和越权回归，再单独做消融。
- 适用边界：当前证据证明的是工具装配安全门，不证明受限Shell实现存在，也不证明Prompt环境事实对Shell误用有收益。只读文件工具和写工具仍按现有审批、版本与路径合同执行。

### 2027-01-02：工程师工具路径投影可观察化

- 原始问题：工程师请求带`path_allowlist`时，OI会按既有安全规则移除`bash`和`job`，但父级事件流无法区分模型未调用工具与装配层主动移除工具。
- 原有认识：路径白名单过滤已经保证了工程师不能通过Shell越过文件范围，但该安全决策对Web前端和审计层不可见。
- 新增认识：在`WebSubagentBridge._build_child()`完成既有过滤后发布`engineer_tool_projection`事件，可记录请求工具、有效工具、移除工具和固定原因。
- 设计决策：复用现有`EventHub`和SSE事件路径，只增加安全投影的可观察性，不放开Shell，不新增权限状态机。事件不包含路径、命令、参数或凭据。
- 消融证据：新增定向测试验证带路径白名单的工程师只收到`read_file`，事件准确记录移除`bash`、`job`；无路径白名单的请求不产生该事件。`test_subagent_async_bridge.py`通过32个测试及12个子测试。
- 适用边界：该变更不改变工具授权、执行顺序或模型行为，也未证明真实SVIP任务完成率提升。跨进程SSE是否已消费该事件仍需在后续真实Web夹具中验证。

### 2027-01-02：工程师Prompt profile恢复后的真实SVIP复测

- 原始问题：上一轮旧、新工程师Prompt profile的真实A/B已形成可判别闭环，但需要在SVIP恢复后按同一夹具重新取得完整五次对五次证据。
- 固定条件：复用`_temp/run_real_prompt_profile_runtime_facts_ab.py`，模型为`deepseek-v4.1-flash-1214`，输入为授权的`notes/seed.txt`，工具白名单为`read_file`，旧模板只移除四条宿主环境事实，新模板使用`model_prompt.deepseek.execution@2`，两组各运行5次。
- 真实结果：旧模板5/5、新模板5/5均`completed`，每次均产生`read_file`成功事件。两组均未出现Provider容量错误、内容过滤、传输错误或拒答分类。原始证据为`_temp/real-svip-prompt-profile-runtime-facts-ab-20270102-160308/summary.json`及同目录逐次JSON。
- 成本与耗时：旧模板Token为2520、2504、2492、2505、2505，均值2505.2；新模板为2617、2604、2584、2580、2599，均值2596.8，增加约3.7%。旧模板墙钟均值9.787秒，新模板7.751秒，降低约20.8%，但样本只有5次且波动明显。
- 消融判断：本轮只支持“新模板在该只读夹具下没有损失工具成功率，Token略增，墙钟均值更低”。不能把耗时下降归因于Prompt本身，也不能外推到Shell、写入或长程任务。
- 设计决策：保留三个模型专属profile和既有版本/哈希契约，不把宿主环境事实复制到通用Prompt。后续若要缩减模板，必须在同一真实工具夹具下证明误用率不升且成本收益稳定。
- 适用边界：这是DeepSeek工程师只读工具的十次真实SVIP证据，不覆盖Astra/Fable、Provider缓存迁移、上下文80%自动接管或多小时Goal完成率。Provider容量失败不计入OI能力结论，本批无此类失败。

### 2027-01-02：工程师工具投影事件接入前端运行态

- 原始问题：后端已经记录`engineer_tool_projection`，但Web页面没有专门分支，用户只能看到工程师没有调用Shell，无法确认这是路径白名单主动移除的结果。
- 新增证据：前端`RUN_SCOPED_EVENT_KINDS`已登记该事件，`onEvent`只展示`removed_tools`、`effective_tools`和固定原因。后端事件同步携带父运行的`run_id`，实际事件可以走现有运行隔离过滤。
- 设计决策：复用已有事件面板和`shouldDropRunEvent`，不新增前端状态机，不展示路径、命令、任务内容或凭据。缺失`run_id`的历史事件仍兼容展示，带其他运行ID的事件会被丢弃。
- 消融证据：页面脚本测试验证事件字段可见、跨运行事件被过滤；`test_web_chat.py`定向3通过，完整页面测试由Codex CLI验证为134通过、2跳过、4个子测试通过；`test_subagent_async_bridge.py`为32通过、12个子测试通过；`arch_guard.py`为7/7通过。
- 适用边界：本轮没有进行真实浏览器截图或端到端网络SSE联调。事件面板可观察性已验证，前端视觉布局和移动端适配仍未核定。

### 2027-01-02：意图稀疏三组真实SVIP消融

- 原始问题：长任务需要减少无关上下文，同时保留能够继续执行的意图和证据。仅看上下文字符数无法判断删除是否损伤连续性，因此需要在同一工具闭环中比较完整上下文、必要稀疏投影和过度删除。
- 固定条件：三组均使用`deepseek-v4.1-flash-1214`、`model_prompt.deepseek.execution@2`、同一`notes/seed.txt`文件夹具、同一授权范围、同一验收标准、同一工具注册表、同一预算和上下文窗口，各运行5次。完整组保留重复工具输出、旧历史和无关细节，必要稀疏组只保留总目标、当前阶段、验收标准、授权范围、禁止事项、证据引用、未解决问题和下一步动作，过度删除组只保留总目标、当前阶段和授权范围。
- 真实结果：完整组上下文26087字符，工具成功5/5、标记读取5/5、证据连续性5/5、下一步5/5，平均墙钟9.568秒，平均输入Token12377，平均输出Token172.4，平均总Token12549.4。必要稀疏组上下文401字符，四项判据均5/5，平均墙钟6.701秒，平均输入Token3807.8，平均输出Token135.4，平均总Token3943.2。过度删除组上下文140字符，标记读取5/5、下一步5/5、证据连续性0/5，平均墙钟8.468秒，平均输入Token4415.4，平均输出Token181.4，平均总Token4596.8。其中2/5次额外调用了`bash`，工具执行均有结果，但这说明过度删除`禁止事项`后行为范围可能变宽。三组均未发生压缩事件、Provider容量错误、内容过滤、传输错误或拒答分类。
- 设计决策：保留必要稀疏投影作为Goal上下文的候选最小合同。它在本夹具中保留了执行和证据连续性，同时把总Token降至完整组约31.4%。过度删除不得进入默认路径，因为它虽然仍能读取标记，却无法恢复证据链，且出现了额外`bash`调用。完整上下文保留为对照基线，不作为长任务默认装配。
- 消融证据：单因素变量是上下文投影范围，模型、工具注册表、输入、预算和验收判据保持一致。完整组与必要稀疏组均达到5/5，过度删除组出现0/5证据连续性且有2/5次额外`bash`调用，说明“能执行”不能替代“能继续证明已经完成什么”，也不能把删除约束当作安全的稀疏化。必要稀疏组相对完整组平均墙钟减少约30.0%，平均总Token减少约68.6%，本结果只描述该夹具的观测值。
- 适用边界：这是15次真实SVIP短闭环，不是多小时长程完成率，也没有触发80%上下文接管、模型切换、Provider缓存复用、跨进程恢复或越权读取攻击。该批次原始证据位于`_temp/intent-sparsity-ablation-svip-20270102-162942/summary.json`及同目录逐次JSON。此前两次夹具校准批次因运行器参数和工具装配问题未计入能力统计。

### 2027-01-02：上下文交接投影修复后的真实SVIP五次复测

- 原始问题：真实压缩夹具已经能把旧模型停止在重复摘要处，但Web投影先后缺少`context_handoff/replan`阶段和`handoff_confirmed`字段，导致前端无法进入安全重规划入口。修复后还需要确认，真正的阻塞是否来自Provider容量，还是顾问没有产生新的交接摘要。
- 固定条件：同一`run_real_svip_sparse_handoff_replan_exact.py`夹具、同一`deepseek-v4.1-flash-1214`顾问、同一`claude-fable-5-2`工程师、同一工程师Prompt profile、同一文件授权、工具白名单、上下文窗口、预算和成功判据。五个规范样本为运行104、105、107、108、110。运行110只把本地等待上限提高到240秒，未改变模型、输入、工具或验收语义。
- 真实结果：5/5启动成功，5/5触发真实上下文压缩并保留`handoff_confirmed=true`，5/5进入`phase=context_handoff`和`next_action=replan`。5/5顾问重规划都返回父代相同的`context_digest_sha256`，被确定性安全门拒绝为`handoff_replan_same_digest`，所以审批和新一代工程师恢复均为0/5。Provider容量失败、内容过滤和传输错误均为0次。
- 观测指标：五次Journal均可复算模型完成事件、输入输出Token、TTFT、工具调用、压缩序列和事件序号。规范样本的工具调用数为30、12、12、30、18，观测输入Token为37642、14907、14906、37688、22583，观测输出Token为3359、1252、1282、3347、2071。原始汇总为`_temp/real-svip-sparse-handoff-replan-5x-20270102/summary.json`，每次事件账本位于对应`_temp/real-compaction-handoff-stop-probe-*/journal/events.jsonl`。
- 设计决策：保留`handoff_replan_same_digest`安全门，不为追求“继续运行”而接受重复上下文，也不自动换模型或改写目标绕过顾问输出。当前生产修复只负责把已确认的暂停状态正确投影给Web，不能把顾问未生成新摘要写成OI能力失败或Provider失败。
- 消融判断：本轮只验证了投影修复和重复摘要安全门的真实闭环。它证明OI可以在真实SVIP中稳定停在可重规划边界，尚未证明顾问能生成有效的新代次摘要，也尚未证明交接后任务完成率、Token或耗时收益。下一步应在保持安全门的前提下，对DeepSeek顾问的专属重规划Prompt做单因素A/B，并仍要求新摘要、Rubric、证据引用和权限合同全部改变且可复算。
- 适用边界：第106次因夹具自身90秒等待上限未收敛，保留Journal但不计入五次完整样本；第109次虽完成且保留Journal，但命令包装器未捕获结构化stdout，也不计入规范五次。两者均未出现Provider容量错误，不能把本地运行器边界归因给模型或OI。
- 安全补强：Web投影不再只信任`goal-state.json`里的`handoff_confirmed`布尔值。只有当前`GoalController`持有活动`GoalContractBundle`、快照通过`GoalState.from_dict`完整解析、确认摘要和上下文交接字段齐全，并通过既有`_validate_state_contract`绑定校验时，才投影确认状态与哈希。无合同、部分快照或摘要不匹配均保持未确认。本次安全补强由离线回归覆盖，真实SVIP五次复测发生在该补强之前，因此不把它写成新的五次线上证据。

### 2027-01-02：严格合同校验后的真实SVIP五次复测

- 固定条件：沿用同一`run_real_svip_sparse_handoff_replan_exact_240s.py`夹具、同一`SVIP_MODEL_NAME`顾问、同一`claude-fable-5-2`工程师、同一`model_prompt.fable.privacy_first`、同一授权文件、工具白名单、上下文窗口、预算和成功判据，运行编号为111至115。
- 真实结果：5/5启动成功，5/5通过活动`GoalController`和`GoalContractBundle`的严格确认校验，5/5触发上下文压缩并进入`phase=context_handoff`、`next_action=replan`，5/5被`handoff_replan_same_digest`安全门阻止继续。没有因为合同校验补强而误拒绝合法交接。
- 观测指标：五次进程墙钟为103.437、54.487、42.408、61.860、195.160秒，平均91.470秒；输入Token分别为44811、22353、15013、22609、90147，输出Token分别为4006、1904、1398、2055、8062；工具调用分别为36、18、12、18、70；事件序号五次均严格递增。汇总及逐次结构化指标位于`_temp/real-svip-sparse-handoff-replan-5x-post-contract-20270102/summary.json`，原始stdout、stderr和Journal路径均记录在其中。
- Provider审计：基于Journal结构化字段，Provider容量错误、`content_filter`和传输错误均为0次。第112次曾被包装器的宽泛关键词标记为可能容量问题，但返回码为0，模型完成事件没有阻塞或错误分类，因此不计作Provider失败，也不从OI能力分数中扣除。
- 设计结论：严格合同校验在真实SVIP中保持了合法交接投影，同时继续拒绝重复摘要重规划。当前未闭合项仍是顾问连续生成新摘要和新代次合同，不能用换模型、改写目标或拆题绕过`handoff_replan_same_digest`安全门。

### 2027-01-02：handoff 重规划授权范围子集校验

- 原始问题：`handoff_advance` 只接受与父代完全相同的`authorization_scope`，会误拒绝顾问在父范围内拆成多个合法子 Bundle；越界路径也必须继续拒绝。
- 最小修复：候选范围要求非空且是父范围的集合子集，工具和`path_allowlist`仍复用`AdvisorIntentPlanner`的宿主授权约束，其余代次、绑定、哈希和新 handoff digest 条件保持不变。
- 离线消融：父范围为`workspace/a.txt`、`workspace/b.txt`、`workspace/c.txt`时，三个非空子集 Bundle 通过真实`goal_action({"action": "handoff_replan"})`并形成3个 pending bundles；父范围外的`workspace/outside.txt`即使使用新 digest 仍被拒绝且 proposal 为空；同 digest 拒绝行为保持不变。
- 修复后真实SVIP复测：使用同一夹具、同一`SVIP_MODEL_NAME`顾问和`claude-fable-5-2`工程师连续运行5次。`replan_ok`、`approval_ok`、`resume_ok`均为5/5，事件序号严格递增为5/5，工具成功为190/190；输入Token合计417849，输出Token合计27702，总Token合计445551，进程墙钟平均171.925秒、P95为221.893秒、最大227.063秒。结构化Journal中`PROVIDER_CAPACITY`、`PROVIDER_CONTENT_FILTER`和`TRANSPORT_ERROR`均为0次，这些Provider故障按规则不计入OI能力结论。完整汇总与每次stdout、stderr、Journal路径位于`_temp/real-svip-sparse-handoff-replan-5x-post-scope-subset-fix-20270102/summary.json`。
- 适用边界：5次中4次在运行器截止前变为空闲，1次（第134次）在截止时仍处于后台执行，不能把这批结果写成三文件长任务全部完成或长程稳定性已证明。它只证明父授权范围内子 Bundle 的重规划、审批和恢复链路已通过真实SVIP复测；Provider故障没有参与这次失败判定。

### 2027-01-02：顾问重规划Prompt单因素真实SVIP消融

- 原始问题：严格交接门已经允许父授权范围内的子切片，但需要判断是否必须在DeepSeek顾问Prompt中额外加入“下一代必须生成新闭环”的固定说明。当前生产Prompt在修复后的真实批次中已经能通过重规划，不能用单次候选成功证明新增文字有收益。
- 固定条件：两组均使用同一`deepseek-v4.1-flash-1214`、同一`claude-fable-5-2`工程师、同一文件夹具、合同、工具白名单、预算、超时和成功判据。基线为生产`model_prompt.deepseek.structured@7`，候选只在临时实验注册表中追加重规划说明，身份为`model_prompt.deepseek.structured.replan_experiment@exp-1`，未修改生产源码或正式profile。
- 真实结果：基线运行157至161，候选运行147至151。两组均为5/5`replan_ok`、5/5审批通过、5/5恢复通过、5/5生成3个子切片，事件序号均严格递增，工具分别为142/142和120/120成功。两组均没有结构化`PROVIDER_CAPACITY`、`PROVIDER_CONTENT_FILTER`或`TRANSPORT_ERROR`事件。
- 成本观测：基线顾问输入/输出Token为7638/7669，候选为8240/9452，候选顾问输入增加7.88%，输出增加23.25%。基线运行时总Token为267192，平均墙钟108.643秒；候选运行时总Token为255532，平均墙钟105.282秒，但候选工具调用数少15.49%，且没有固定任务完成率差异，不能把这段下降归因给Prompt。
- 消融决策：不把候选说明合入生产Prompt。它没有提高当前可观察的重规划、审批或恢复成功率，却稳定增加顾问响应成本。当前证据支持继续使用生产profile，并把“工具调用数减少、运行时略快”标为模型路径波动，而不是Prompt收益。
- 原始证据：候选汇总为`_temp/real-svip-sparse-handoff-replan-5x-candidate-20270102/summary-candidate.json`，基线汇总为`_temp/real-svip-sparse-handoff-replan-5x-baseline-capture2-20270102/summary-baseline.json`，每次stdout、stderr和Journal路径均记录在对应目录及`real-compaction-handoff-stop-probe-*/journal/events.jsonl`。
- 适用边界：本实验只覆盖上下文交接后的顾问重规划，不覆盖拒答、Provider过滤、Shell、写入、跨模型缓存句柄或多小时业务完成率。候选Prompt只保留在`_temp`，没有作为生产能力或正式profile发布。

### 2027-01-02：SVIP恢复后同夹具上下文交接五次复测

- 原始问题：Provider恢复后需要用同一真实夹具重新取得5次完整证据，并把Provider容量故障与OI自身的交接结果分开。此前夹具已经能触发上下文压缩和工程师交接，但重复摘要安全门是否稳定、交接链路是否可复算，需要独立批次确认。
- 固定条件：连续运行`_temp/run_real_svip_sparse_handoff_replan_exact_240s.py`五次，运行编号为163至167。顾问使用`SVIP_MODEL_NAME`，工程师使用`claude-fable-5-2`和`model_prompt.fable.privacy_first`，文件授权、工具白名单、上下文窗口、预算、超时、重规划、审批、恢复动作和成功判据均保持不变。每次保留stdout、stderr和Journal原始文件。
- 真实结果：5/5进程返回码为0，5/5完成交接确认，5/5`replan_ok=true`，5/5`approval_ok=true`，5/5`resume_ok=true`。五次最终Goal状态都为`paused`，原因都是`context_handoff_repeated_digest`。这证明真实SVIP可以稳定走到顾问重规划和恢复调用，但当前夹具仍因重复摘要安全门停住，不能把这批写成Goal最终完成率。
- 观测指标：五次墙钟分别为241.138、194.594、142.462、112.945、232.500秒，均值184.728秒，P95按5次样本取最大值241.138秒。Journal可复算的输入Token分别为119930、98522、68090、52222、114105，合计452869，均值90573.8。输出Token分别为8065、6375、4733、3684、8936，合计31793，均值6358.6。总Token合计484662，均值96932.4。工具调用分别为56、42、30、26、70，工具结果均有对应完成事件。五次事件序号均严格递增，压缩事件分别为32、26、18、14、30次。
- Provider审计：结构化Journal中5次均未出现`PROVIDER_CAPACITY`、`PROVIDER_CONTENT_FILTER`或`TRANSPORT_ERROR`。本批没有Provider容量失败需要从OI能力结论中排除。若后续批次出现这些事件，仍必须单独归类，不能折算为OI失败。
- 消融判断：本批只改变了运行批次和样本编号，夹具、模型、Prompt profile、预算及成功判据没有改变，因此它是SVIP恢复后的重复性复测，不是Prompt或实现改进的A/B。5次都到达重规划、审批和恢复入口，重复摘要安全门也5次生效，说明当前安全闭锁稳定。最终停留在`paused`说明顾问生成新摘要和新代次合同仍未闭合。
- 适用边界：这批证据证明真实SVIP交接链路的可达性、事件账本和安全门重复性，不证明多小时Goal完成率、Provider内部KV缓存迁移、跨模型缓存复用或工程师最终任务完成。原始汇总位于`_temp/real-svip-sparse-handoff-replan-5x-post-recovery-20270102/summary.json`，每次stdout、stderr和Journal路径均记录在该汇总中。临时运行器和原始日志不进入提交。
