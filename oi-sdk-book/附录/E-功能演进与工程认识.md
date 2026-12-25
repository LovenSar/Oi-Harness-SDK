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

[附录D　术语表](D-术语表.md) · [返回目录](../README.md)
