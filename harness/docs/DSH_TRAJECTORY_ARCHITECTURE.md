# Oi-CTF-Harness DSH 轨迹可观测性架构拆解与复刻方案

本文拆解 DeepSeek Harness（`C:\work\deepseek-harness`）中「轨迹」页的组织结构，并给出在 Oi-CTF-Harness 中复刻时的数据契约与实施顺序。结论来自对源码的逐文件核对，引用位置均为 `仓库相对路径:行号`。

---

## 0. 先纠正一个直觉：它不是一张图，是两条独立投影

截图里并排的两个面板来自两个不同的包，共享同一份 Session 事件窗口，但各自投影：

| 面板 | 包 | 数据源 | 本质 |
|---|---|---|---|
| 左侧「轨迹」记录表 + 顶部时间概览 | `packages/client/ui-trajectory` | Session 事件 → Conversation 组装引擎 → trajectory target | 业务语义视图（轮次、请求、助手、工具） |
| 右侧「会话数据 / 原始数据」 | `packages/experimental/session-inspector` | 同一 Session 事件窗口，按 `turn/start`、`step/start` 分组；块与 delta 来自 assistant 消息内嵌的 stream | 原始事实视图（seq、type、T/S、UTC 时间、payload） |

两条链路互不读取对方的数据结构。这正是它可观测性强的根源：语义层可以自由重构，事实层永远可回查；事实层不需要理解业务。

---

## 1. 五层架构

```
① Session journal（Host，持久）
     append-only 事件日志，seq 单调，每条 { type, seq, time, data }
        │
        ▼
② SessionController 客户端窗口（Client）
     连续已加载窗口 SessionEventLikeEntry[]，支持 tail 打开 / loadOlder / 实时 append
     额外注入瞬态事件 assistant/live-chunk（不落盘）
        │
        ▼
③ ConversationNodeAssembler（target-neutral 引擎）
     对每条事件跑所有已注册 Definition.match(event)
     按 (kind, id) 维护 Context：有序 matches + Definition State
     维护 Location（turn/step 边界与业务数据）
     按 publication 节奏物化 buildViewNode()
        │
        ├──► chat target builder（Oi-CTF-Harness 的 Chat 视图）
        └──► trajectory target builder（本文重点）
                │
                ▼
④ TrajectorySnapshot（stage-oriented 读模型）
     eventNodes / requests / callSchemas / partial / runningCalls / systemPrompts
                │
                ▼
⑤ 表现层
     deriveTrajectoryLayout  →  turns → groups → cells（折叠后的记录）
     groupTrajectoryVirtualRows → 可测量虚拟行
     TrajectoryTimeline（Overview） + TrajectoryTable（记录表 + 检查器）
     TrajectorySearchIndex（三秒节流的全文索引）
```

关键分层原则（来自 `docs/subsystems/conversation.zh.md:5` 与 `.agents/notes/implemented/architecture/2026-08-09-client-conversation-node-assembly.zh.md:26-34`）：

- **Session** 只维护窗口与分页，不解释业务事件。
- **Definition** 只拥有一个业务对象的 identity、状态演进与最终节点，不扫描全局。
- **Builder** 只把最终节点整理成视图快照，不重新解释事件。
- **Renderer** 只渲染节点数据与 Location 只读数据，不配对事件。

### 1.1 可观测性强的八个设计决定

1. **事实与语义分离**：原始事件表不依赖任何业务解释，业务视图坏了仍能查原始日志。
2. **稳定身份**：每个业务对象由 `(kind, id)` 定位，id 来自协议字段；分页乱序、流式结算都不会改变 React key。
3. **单一回放方向**：无论尾部加载、向前分页还是实时追加，State 永远按 seq 正序折叠，结果可复现。
4. **Location 是一级事实**：Turn/Step 边界与状态由引擎统一维护，业务不需要各自推断「我在第几步」。
5. **State 与发布分离**：每帧更新 State，但物化可以合并到 animation frame；流式文本不会打爆渲染。
6. **增量视图构建**：builder 只接收变化的 upsert；anchor 未变时原位替换，无关记录不重算。
7. **视口有界**：表格虚拟化 + 分页锚定，DOM 行数只随视口增长，不随会话长度增长。
8. **不虚构数据**：运行中的耗时是 `null`，未知历史用省略号控件而不是假时间条；缺 start 的 Context 保持 pending 而不是报错。

### 1.2 页面装配

轨迹是对话视图环里的一个 tab，不是独立页面：

- `ui-trajectory/src/client/index.ts:80-114` 向 `conversation.view` 槽位注册 `id: 'trajectory'`、`order: 10`，并声明子槽位 `conversation.trajectory.images`（复用的图片渲染器）。
- 同一文件的 `inject` 返回视图需要的会话句柄：`loadOlder`、`loadImage`、`watchToolResult`、`setActualDuration`。
- `ctx.uiSession.provide({ hooks: ['trajectory'] })` 把 target snapshot 暴露成 `useTrajectory` 选择器 Hook。
- 壳层负责 tab 切换与 target 激活；最后一个订阅者离开不会停用 target。

截图底部那行「3 轮 42 步 · 206 tools · 2.8M tok」来自 Chat 视图的 stats pills，不属于 trajectory 包；复刻时可以单独做一个页脚聚合组件。

---

## 2. 事实层：Session 事件日志

### 2.1 事件形状

`packages/core/session/src/types.ts:506`：

```ts
type SessionEvent<T> = {
  type: K
  seq: SessionSeq      // 会话内单调递增
  time: number         // Unix epoch ms
  data: SessionEventMap[K]
  ignorable?: true     // 不识别时可以安全跳过
  surfaceOp?: ...      // 仅 surface 事件
  sourceEventSeqs?: ...// 仅 surface 事件
}
```

事件类型是 declaration-merged 的 `SessionEventMap`（`types.ts:287`），插件可以扩展。核心成员：

| 事件 | 载荷 | 语义 |
|---|---|---|
| `turn/start` | `{ turn }` | 开启一轮 |
| `turn/end` | `{ turn, reason: TurnEndReason }` | 关闭一轮，reason 携带错误 |
| `step/start` | `{ turn, step }` | 开启一次模型调用 + 其工具执行 |
| `step/end` | `{ turn, step }` | 关闭一步 |
| `user/message` | `UserMessage` | 模型可见的 user 消息（人、注入、goal 续跑共用，靠 source 区分） |
| `developer/message` | `{ turn, step, message }` | 会话内增量变更（如工具增删） |
| `system/message` | `{ turn, step, message }` | 系统提示词 surface 节点 |
| `assistant/message` | `{ turn, step, message, stream, usage?, interrupted? }` | 一步的最终助手消息，内嵌完整紧凑流，可离线回放 |
| `assistant/attempt` | `{ turn, step, stream }` | 未产出可见消息的失败/重试尝试，同样内嵌流 |
| `tool/call` | `{ turn, step, callId, name, arguments }`，arguments 是原始 JSON 字符串 | 模型发起工具调用 |
| `tool/result` | `{ turn, step, message, error?, meta? }` | 工具结果；meta 是工具私有的展示载荷 |
| `request/header` | `{ header, reason, startsSeries? }` | 下一次请求的完整头快照（模型、工具目录、系统提示词） |
| `request/context` | `RequestContext` | 路由/容量/提示词更新模式变化时才记录的元数据 |
| `session/end-seed` | `{ inherited? }` | fork 继承前缀与实时工作的分界；**不是会话终止事件** |

注意：`block-start`、`text-delta`、`reasoning-delta`、`tool-call-delta`、`block-end`、`usage`、`finish` **不是 Session 事件**，而是 `StreamChunk`（`packages/llm/llm/src/types.ts:496-508`）。它们被压缩后嵌入 `assistant/message` / `assistant/attempt` 的 `stream` 字段。原始数据表里的块级子行来自这里，不是来自独立事件——复刻时不要为它们单独建事件表。

另一个容易做错的点：surface 事件（`system/message`、`user/message`、`assistant/message`、`tool/result`）带 `surfaceOp`。`append` 是模型可见历史的追加；`replace` 是压缩/遮蔽后的替换。**人类可读的轨迹只应消费 append 事件**；把 replace 当成新消息展示，会让用户已经看过的内容凭空消失（`packages/core/session/src/surface.ts:84-98`）。

插件扩展的事件（本文用到的）：

| 事件 | 定义位置 | 用途 |
|---|---|---|
| `compaction/start`、`compaction/summary`、`compaction/end` | `packages/compaction/compaction/src/types.ts:24,34,72` | 压缩请求生命周期 |
| `tool/ptc-dispatch-start`、`tool/ptc-dispatch` | PTC runtime 包（`rootCallId` / `parentCallId` / `subCallId`） | 嵌套子调用 |
| `agent/inbox/spliced` | AgentLoop | 下一条消息批次的 splice；Trajectory 用它区分 steering |
| `assistant/live-chunk` | `packages/api/session-controller/src/client/contract/events.ts:7` | **Client-only 瞬态事件**，不落盘 |

`assistant/live-chunk` 是流式关键：持久日志里一步只有一条 `assistant/message`，但实时期间客户端会收到逐 token 的瞬态 chunk，并把它包装成和持久事件同构的 `SessionEventLike` 喂给同一个引擎。它的 `seq` 是浮点数 `durableCursor + 1 - 1/(n+1)`（`session-controller/src/client/sessions/assistant-stream.ts:87-88`），刻意落在下一条持久事件之前；结算后由持久事件替换。

### 2.2 seq、time 与排序

- `seq = log.length`，从 0 开始严格 +1，全会话唯一，不区分 turn/step（`packages/core/session/src/index.ts:790-793,868,890-891`）。
- append-only，提交后永不重写；持久化层同样强制连续性。
- `time` **不保证单调**：普通 append 用 `Date.now()`，崩溃/fork 补写的合成 closer 会复用最后一条真实事件的时间（`packages/core/session/src/repair.ts:85-96`）。
- 因此所有排序、比较、去重都以 `seq` 为准，绝不能用 `time`。

### 2.3 窗口与分页

客户端不一次性加载完整会话：

- 窗口是连续 seq 区间 `[baseSeq, cursor]`，外加 `hasMore`。
- 打开时先拉最新 tail page，得到连续的 `SessionEventLikeEntry[]`。
- 用户滚到顶部时调用 `session.loadOlder()`：以当前 `baseSeq` 作为 `beforeSeq` 拉上一页并 prepend。
- 实时事件按 seq 紧邻追加；出现缺口时走 tail-page repair。

服务端分页（`packages/api/session-controller/src/history.ts:132-167`）是从尾部向前数 `user/message` / `assistant/message` 且 `surfaceOp === 'append'` 的事件；replacement 事件用最小 `sourceEventSeqs` 把整组纳入。默认 `maxMessages: 50`；客户端 `loadOlder` 用 `{ maxMessages: 500, turnWindow: { minMessages: 50, minTurns: 2 } }`（`session.ts:52-56`）。

三种更新路径进入引擎（`docs/subsystems/conversation.zh.md:279-291`）：

| 路径 | 引擎行为 |
|---|---|
| `replace`（首次打开 / 重连 / gap 修复 / 注册变化） | 清空并按 seq 正序重建全部 Context，调用 builder `replace()` |
| `prepend`（加载更早一页） | 只匹配新事件，保留已有 Context，局部 replay 受影响 Context，`apply(upserts)` |
| `append`（实时一条） | 每条 Definition 各 match 一次，O(1) 定位 Context，只更新它 |

无论分页方向如何，**State 永远按 seq 正序折叠**。这是引擎最重要的不变量。

### 2.4 持久化

`packages/session/session-persistence-jsonl`：每行一条事件的 JSONL，可选 Zstandard 压缩（`.jsonl` / `.jsonl.zstd`，`src/format.ts:40-43`）。文件按格式版本分 generation（`session.vN.jsonl`，当前 v4），一个 Session 一个目录；没有事件级分片。读取时选择最高可读版本并全量校验（`validateStoredEvents`，`src/index.ts:730`）。

SQLite 不是事件权威存储。`session-query-sqlite` 只是可抛弃的全文检索读模型（`SCHEMA_VERSION = 8`，版本不匹配整库重置，`packages/session/session-query-sqlite/src/schema.ts:7-11`）。复刻时不要把它和事件账本混在一起。

复刻时不必照搬 JSONL，但应保留两个性质：**一行一事件、可顺序回放；格式带版本号**。这样投影逻辑升级后，旧会话仍能被新代码读取或明确拒绝。遇到未知事件类型时，只有 `ignorable === true` 才能跳过，否则应拒绝重建（`types.ts:514-524`）。

---

## 3. 组装层：Definition 契约

### 3.1 契约

`packages/client/ui-conversation/src/client/contract/conversation.ts:213`：

```ts
interface ConversationNodeDefinition<State> {
  kind: string                    // 全局唯一，也是业务 ID 命名空间
  target?: string                 // 只属于一个 view target；纯状态型不声明
  match(event): ConversationMatchResult | null   // 只读当前事件，返回 { id, role }
  start(context, match, reader): State           // 唯一初始化入口
  update(context, match): State                  // 后续证据
  publication?(match): 'none' | 'animation-frame' | 'immediate'
  buildLocationData?(context, scope, previous): ConversationLocationData | null
  buildViewNode?(context): ConversationViewNode | null
}
```

四条不能破的规则：

1. `match()` 拿不到历史、Context 或 Location。它必须只凭当前事件算出稳定 ID。
2. 每个 `(kind, id)` 最多一个 start。第二个 start 直接报错。
3. `update()` 按 seq 升序执行；`start()` 返回初始 State 后，已收集的 updates 会再正序回放一遍。
4. 已经返回过非空 Node 的 Context，不能改回 `null`；隐藏请用 target 自己的 visibility。

`match()` 的返回值只有三项（`conversation.ts:8-21`）：

```ts
{ id: string, role: 'start' | 'update', exclusive?: true }
```

`exclusive: true` 表示「这个事件归我，同一 target 的其他 Definition 不要再处理」。注册顺序不影响结果，因为引擎先收集全部 match，再逐条接收（`assembler.ts:544-625`）。

### 3.1.1 注册与激活

- Definition 注册是 Cordis effect，插件卸载自动注销；registry 变化会触发所有已绑定 Session 的低频 `rebuild()`，整体重放（`assembler.ts:383-386,1125-1150`）。
- View target 也是注册制，按 `target` 字符串唯一；重复注册直接报错（`view-registry.ts:5-19`）。
- target 在 Session 内**单调激活**：创建 source 不算激活，首个订阅者或显式 `activate()` 才算。激活时创建 builder 并 `replace()` 一次；之后取消订阅不会移除 target（`assembly.ts:77-98`，`assembler.ts:476-485`）。
- 未激活的 target 不建 builder、不物化 Node、不发快照，但 Definition 的 State 照常维护。

### 3.2 Context key

`conversation.ts:341`：`conversationContextKey(kind, id)` 生成无碰撞 key。React 侧只认这个 key，不认 seq 或渲染位置。这是流式→结算不重新挂载的保证。

### 3.3 Location

`packages/client/ui-conversation/src/client/conversation/location-index.ts` 根据 `turn/start`、`step/start`、`step/end`、`turn/end` 推导：

```ts
type ConversationLocation =
  | { kind: 'session' }
  | { kind: 'turn'; turn: TurnLocation }
  | { kind: 'step'; turn: TurnLocation; step: StepLocation }
  | { kind: 'unresolved' }
```

Turn/Step 各带 `status: 'open' | 'closed' | 'unknown'` 和 reference-stable 的 `data` store。业务把聚合值发布到 Step/Turn，下游只读自己声明的 key，不扫描全局 Node。

`unresolved` 不是错误：它表示当前窗口缺少足够的前序边界，等 prepend 补齐后会只 replay 相关 Context。

### 3.4 Reader

`start()` 内的 `reader.previous<State>(kind)` 读取严格位于当前 start 之前的最近同 kind Context。Assembler 记录依赖：前序 State 变化、或新页补齐了窗口缺口，都会让消费者从 `start()` 重算。

Trajectory 的 steering 分类就靠它：每条 `user/message` 读取最近一个 inbox Context，消息 ID 在当前 claim 批次里 → steering，否则普通 user。

### 3.5 发布节奏

| 返回值 | 行为 |
|---|---|
| `immediate` | 当前 microtask 发布 |
| `animation-frame` | 三帧合并，每帧最多一次物化 |
| `none` | 只更新 State，不主动发布 |

Assistant delta 用 `animation-frame`；final、turn/step 关闭、retry 用 `immediate`；纯 usage/finish chunk 与不可见 inbox 用 `none`。

---

## 4. Trajectory 的九个 Definition

Trajectory 不读 Chat 的节点，而是在同一引擎上注册自己的一套。注册入口 `packages/client/ui-trajectory/src/client/index.ts:70-75`。

| Definition | kind | 稳定 ID | start | update | 产物 |
|---|---|---|---|---|---|
| Assistant 与请求 | `trajectory-assistant-step` | `${turn}:${step}` | `step/start` | `assistant/live-chunk`、`assistant/message`、`assistant/attempt`、`llm/retry`、`step/end` | 最终 AssistantNode + partial + RequestView |
| Turn 结束 | `trajectory-turn-end` | `seq` | `turn/end` | — | 失败事实 |
| 根工具调用 | `trajectory-tool-call` | root `callId` | `tool/call` | `tool/result`、`tool/ptc-dispatch-start`、`tool/ptc-dispatch` | 递归 ToolCallBlock 树 |
| 消息 | `trajectory-input-message` | `seq` | `user/message`、`developer/message` | — | user / steering / context 节点 |
| Inbox 状态 | `trajectory-inbox-next-step` | splice `seq` | `agent/inbox/spliced` | — | 仅状态，不产节点 |
| 压缩 | `trajectory-compaction` | compactionId | `compaction/start` | summary、end、checkpoint | compaction Request |
| 会话边界 | `trajectory-session-end` | `seq` | `session/end-seed` | — | 中断压缩的边界 |
| 请求头 | `trajectory-request-header` | header `seq` | `request/header` | — | prompt + tool catalog |
| 系统提示词 | `trajectory-system-message` | `seq` | `system/message` 或 surface 替换 | — | 独立系统行或 prompt 变更 |

实现位置：

- Assistant / Turn end：`trajectory-assistant-definition.ts:331,429`
- Tool：`trajectory-tool-definition.ts:231`
- Message / Inbox：`trajectory-message-definitions.ts:115,136`
- Compaction / Session end：`trajectory-compaction-definition.ts:80,118`
- Request header / System message：`trajectory-request-header-definition.ts:32,99`

几个值得复刻的细节：

1. **流式与结算共用一套 reducer**。`updateChunk()`（`trajectory-assistant-definition.ts:116`）处理 `block-start` / `text-delta` / `reasoning-delta` / `tool-call-delta` / `block-end` / `usage`，持久 `assistant/message` 到达后直接替换 blocks，因此 partial 与 final 的结构永远一致。
2. **首次 token 时间跨重试保留**。`settleTiming()` 在 `llm/retry` 重置 blocks 时把 `firstTokenTime` 显式带过去（`:377`）。
3. **中断不伪造消息**。没有 durable `assistant/message` 但有可见 block 时，用 `step/end` 或 `turn/end` 的时间生成 `seq - 0.9` 的合成节点，标记 `interrupted`（`:251-292`）。
4. **工具中断**同理，用 `seq - 0.8` 合成 `Interrupted / interrupted` 结果（`trajectory-tool-definition.ts:198-213`）。
5. **嵌套调用做环检测与深度上限**：`acceptsEdge()` 拒绝自环、重复父级、超过 256 层（`:123-146`）。
6. **工具 schema 在调用时刻捕获**：用请求头里的工具目录按 callId 记录，而不是事后拿当前目录（`trajectory-snapshot-builder.ts:80-89`）。
7. **usage 有两个来源**：优先 `assistant/message.data.usage`，否则取该 attempt stream 里最后一个 `usage` chunk（`packages/llm/token-meter/src/usage-projection.ts:81-85`）。`reasoningTokens` 是 `outputTokens` 的子集，所以 UI 的「内容 token」= output − think（`TrajectoryTable.tsx:773-775`）。
8. **finish reason** 取该 attempt stream 里最后一个 `finish` chunk：`stop` / `tool-calls` / `max-tokens` / `aborted` / `error`（`packages/llm/llm/src/types.ts:163-172`）。

---

## 5. Target snapshot：stage-oriented 读模型

`trajectory-contract.ts:69`：

```ts
interface TrajectorySnapshot {
  readonly systemPrompts?: readonly SystemPromptNode[]
  readonly eventNodes: readonly ConversationNode[]
  readonly eventLocations: ReadonlyMap<number, ConversationLocation>
  readonly requests: readonly RequestView[]
  readonly callSchemas: ReadonlyMap<string, ToolSchema>
  readonly partial: TrajectoryPartialAssistant | null
  readonly runningCalls: readonly RunningToolCall[]
}
```

`RequestView` 是普通请求与压缩请求的统一投影（`contract/request-inspection.ts:126-176`）：

```ts
interface RequestViewBase {
  startSeq: number
  startedAt: number
  completedAt: number | null
  status: 'running' | 'complete' | 'error'
  error?: string
  errorCode?: string
  providerMetadata?: { provider; model }
  requestConfig?: AssistantRequestConfig
  usage?: unknown
  resultSeq?: number
}
// assistant: purpose 'assistant'，另有 turn/step/prompt/promptChange/retry
// compaction: purpose 'compaction'，另有 turn: number | null / step: 0 / summary / rawOutput / replacementSeq
```

请求编号、累计用量、检查器的「选项/用量/计时」标签页全部消费这个结构；`usage` 的累加发生在 `TrajectoryView.tsx:244-310`。

Builder（`trajectory-snapshot-builder.ts:151`）的关键设计：

- 以 `node.key` 存 contribution，以 `anchorSeq` 排序；`apply()` 时如果 anchor 未变就**原位替换**，不重建排序（`:169-186`）。
- `snapshot()` 每次发布线性遍历 contributions，但只做 Map 索引与游标，不做业务 fold。
- 压缩中断回填：`interruptCompactions()` 用 `session/end-seed` 边界把仍在 running 的压缩标为 error（`:95-124`）。
- Turn 失败回填：`applyTurnErrors()` 把 `turn/end` 的错误贴到该轮最后一个 assistant request 上（`:126-148`）。
- prompt 变更去重：`consumedPromptChanges` 保证同一个 `change.seq` 只被一个 request 消费（`:216,246-249`）。

---

## 6. Layout：从 snapshot 到表格行

`layout.ts:177` 的 `deriveTrajectoryLayout()` 是整条链路里最值得照着写的部分。

### 6.1 三层模型

```ts
TrajectoryTurnModel { turn: number | null, groups: TrajectoryGroupModel[] }
TrajectoryGroupModel { title, description?, cells: TrajectoryCellProps[] }
TrajectoryCellProps { index, kind, text, previewMarkdown?, timeSeconds, startedAt?, ... }
```

- **Turn**：真实轮次，或 turn 为 `null` 的「Between turns」独立区段（独立压缩）。
- **Group**：`Message` 组、`Step N` 组、`Compaction #seq` 组。
- **Cell**：`system | user | context | compacted | message | tool | subtool` 七种。

### 6.2 合并排序

`layout.ts:261-301` 把六类输入拍平成一个有序数组再线性遍历：

1. `systemPrompts`（独立系统提示词）
2. `eventNodes`（消息、助手、工具结果）
3. compaction requests
4. request 携带的 prompt change（作为 system 行）
5. 没有被节点表示的 assistant requests（request-only 分隔行）

排序 key 有一个特例：`kind === 'system' && change.kind === 'initial'` 排到 `-Infinity`，保证初始系统提示词永远第一行（`:108-112`）。

### 6.3 分组规则

- `pushMessage()`：连续消息进同一个 `Message` 组。
- `pushStep()`：按 `Step N` 标题找到已有组就追加。
- `pushStepInput()`：输入要插在 request-only 标记**之前**，因为 request 标记代表「这条输入触发的模型请求」（`:234-246`）。
- orphan tool（turn 0）整体并入 Turn 1（`:534-542`）。

### 6.4 编号与耗时

- `index` 是全局递增的记录号，表格左侧 `#N`。
- `timeSeconds` 是记录自身耗时：
  - Assistant：`message.time - (timing.stepStartTime ?? 上一个绝对时间)`
  - Tool：`result.time - callTime`
  - 运行中：`null`，UI 显示 `—`，**不虚构耗时**
- `startedAt` 是绝对时间，时间概览用它定位。
- Group 描述 `groupDescription()` 计算组内墙钟跨度 + 工具直方图，例如 `1,500 ms · bash×6`（`:653-685`）。

### 6.5 部分输出（partial）的追加

`appendTrajectoryPartialLayout()`（`:564`）刻意不重算已完成布局：

- 只对 partial 单独跑一次 `deriveTrajectoryLayout`。
- 把 streaming 的 tool cell 按 callId 从旧组里剔除，再追加新 cell。
- 未受影响的 turn 对象保持引用不变，React 不会重渲染。

---

## 7. 记录表（TrajectoryTable）

`TrajectoryTable.tsx:2095` 起。核心结构：

### 7.1 虚拟行

`trajectory-virtual-rows.ts:51` 的 `groupTrajectoryVirtualRows()`：

- 普通行高度 30px，折叠摘要行 20px。
- `requestOnly` 的零高度分隔行**并入下一个内容行**，虚拟化器永远不会拿到 0 高度项。
- 末尾的纯分隔行单独成项，高度 9px，保留 CSS 的下方标记余量。

虚拟化阈值 `VIRTUALIZATION_THRESHOLD = 100`；只要有更早历史就强制启用（`TrajectoryTable.tsx:2215`）。`overscan: 12`，`anchorTo: 'end'`，`followOnAppend: 'auto'`。

### 7.2 三级折叠

| 层级 | 触发 | 结果 |
|---|---|---|
| Turn | 工具栏 / 双击 | 保留首条，其余压成「N 步 · M 次工具」摘要 |
| Assistant | 工具栏 / 双击消息行 | 把紧随其后的 tool/subtool 压成一次摘要 |
| Tool | 工具栏 | 把嵌套 subtool 压成摘要 |

折叠在 `useMemo` 链里完成：`flattenRecords → collapseTurnRecords → collapseCallRecords`（`:2198-2209`），不修改原始 layout。

搜索时走另一条路：`filterRecords()` 只保留匹配行，并重算 groupStart/turnStart/turnEnd 边界。

### 7.3 请求边界

- 每个 Step 组的第一条非输入记录挂一个圆点按钮，代表一次请求。
- 请求编号是**会话全局**的，普通请求与压缩请求共用一套序号（`TrajectoryView.tsx:212-315`）。
- 圆点按 `--request-boundary-offset` 错开 8px/个，避免连续分隔行重叠。
- 点击圆点打开「请求检查器」，而不是记录检查器。

### 7.4 检查器

右栏 `aside` 宽度可拖拽（320–720px），标签页按记录类型变化（`detailTabs()`，`:993`）：

| 记录类型 | 标签页 |
|---|---|
| system（初始） | 系统提示词、工具 |
| system（更新） | 差异、系统提示词、工具 |
| 消息 | 概述、渲染、原文、来源 |
| 工具 | 概述、载荷/代码、结果、Schema、计时 |
| 压缩 | 概述、原始输出 |
| 请求 | 概述、选项、用量、计时 |

几个可复刻的细节：

- `run_code` / `cua_run_code` 识别为程序工具，展示带行号的高亮源码，语言从**记录时的工具 Schema** 读取，不猜（`code-program.ts:37-52`）。
- 结果标签页只在打开时订阅实时结果流，切换选择即释放（`TrajectoryTable.tsx:2161-2171`）；历史结果不可用时显示渲染内容，不报错。
- Markdown 只在当前选中记录上解析；列表摘要用 CSS 截断的纯文本。

### 7.5 滚动与分页

- 初始定位到尾部，`showInitialLoading` 挡住真实记录，避免闪一下再跳。
- 用户向上滚 → `followsTableTail.current = false`，流式追加不再拉底。
- 首行「加载更早」先消耗已驻留的更早节点，再请求 Session 下一页（`TrajectoryView.tsx:538-542`）。
- prepend 后用 `scrollHeight` 差值恢复视觉位置（`:2622-2632`）。

### 7.6 搜索

`trajectory-search-index.ts:76`：

- 按稳定 record ID 存 `{ sources, text }`。
- 只有 sources 数组变化才重新标准化 Markdown。
- 更新以 3 秒节流提交（`TrajectoryView.tsx:35,364-379`）。
- 多个空格分隔词是 AND 语义，大小写不敏感。

### 7.7 视觉规格

所有颜色都走主题 token，不在组件里写死色值：

| 用途 | token |
|---|---|
| 背景层 | `--dsw-alias-bg-layer-1/2` |
| 边框 | `--dsw-alias-border-l1/l2` |
| 主/次/三级文字 | `--dsw-alias-label-primary/secondary/tertiary/caption` |
| 选中与链接 | `--dsw-alias-state-business-primary` |
| 错误 | `--dsw-alias-state-error-primary` |
| 轨迹强调色 | `--dsw-alias-trajectory-accent` |

固定尺寸：

| 元素 | 尺寸 |
|---|---|
| 内容行 | 30px |
| 折叠摘要行 | 20px |
| 末尾纯分隔行 | 9px |
| 时间概览总高 | 50px（标签列 44px，三条 lane 间距 14px） |
| 检查器宽度 | 320–720px，可拖拽 |
| 虚拟化阈值 | 100 行；overscan 12 行 |

图标固定七种（`TrajectoryTable.tsx:126-134`）：system 齿轮、user 人像、context 信息圈、compacted 四向压缩、message 星芒、tool/subtool 扳手。标签文字始终显示，图标只是扫读辅助。

复刻时只要把这几个数值和 token 命名搬过去，扫读节奏就基本一致。

---

## 8. 时间概览（TrajectoryTimeline）

`timeline.ts:75` 与 `TrajectoryTimeline.tsx:241`。

### 8.1 四种投影

| 模式 | `actualDuration` | `actualTime` | 横轴位置 | 块宽度 |
|---|---|---|---|---|
| `sequence` | false | false | 记录序号 | 等宽 |
| `duration` | true | false | 真实时间，**压缩空闲** | 真实耗时 |
| `time` | false | true | 真实时间，保留空闲 | 等宽 |
| `actual` | true | true | 真实时间，保留空闲 | 真实耗时 |

组合逻辑在 `TrajectoryView.tsx:351-353`，投影在 `timeline.ts:75-185`。当前工具栏只暴露「时长」开关（`TrajectoryToolbar.tsx:85` 的 `actualTime` 按钮带 `hidden`），所以实际可用的是 `sequence` 与 `duration` 两种。

`duration` 的空闲压缩算法（`timeline.ts:147-157`）：按开始时间排序所有 span，维护 `coveredUntil`；当某个 span 的开始时间晚于已覆盖区间时，把这中间的空白从后续所有 span 里扣除。这样长思考间隙不会把有效操作挤成一条线。

### 8.2 三条 lane

`timeline.ts:51-55`：

```
lane 0: system / user / context       （输入）
lane 1: message / compacted           （模型）
lane 2: tool / subtool                （工具）
```

时间条 CSS 用 `--trajectory-span-lane * 14px` 定位（`TrajectoryTimeline.module.css:157`），整块 50px 高，左侧 44px 显示三行标签。

### 8.3 交互

- 左键拖选：提交闭区间，任何在区间内**活动过**的记录都保留（`span.start <= range.end && span.end >= range.start`）。
- 滚轮：以鼠标位置为锚点缩放时间域，指数衰减 `exp(deltaY * 0.0015)`。
- 右键点击：清除选区；右键拖动：平移已缩放的视口。
- 点击具体色块：直接选中该记录并滚动表格。
- 点击空白：聚焦最近的记录。
- 悬停 500ms：显示精确起止时间、总耗时、TTFT 与解码时间。
- Assistant 时间条内部按 `ttftMs / (ttftMs + decodingMs)` 分色（`TrajectoryTimeline.tsx:690-695`）。

### 8.4 截断边界

还有更早历史时，时间域左端出现「…」按钮；它不虚构未知历史，只负责加载上一页。

---

## 9. 原始数据表（session-inspector）

`packages/experimental/session-inspector` 是独立插件（开发者工具组合包挂载），不依赖 trajectory。它有两个展示形式：**原始数据**（`SessionLogModel`）与**对话分组**（`ChatNodeModel`），默认原始数据。

### 9.1 行模型：结构行与记录分离

一行不是「一个对象装下所有字段」，而是结构行 + 按 key 独立订阅的记录（`src/client/views/table-model.ts:5-12,83-94`）：

```ts
interface InspectorRow {
  key: string
  parent?: string
  depth: number
  disclosure?: 'open' | 'closed'
}
interface InspectorRecord {
  type: string
  identity: string      // 持久事件 = String(event.seq)
  location: TurnStep    // 表的 T/S 列
  time?: number         // Unix ms，UI 转 UTC
  value: unknown        // 原始 SessionEvent 或 StreamChunk
  summary?: string
  collapsedSummary?: string
}
```

行本身只有结构，记录存在 `Map<string, SnapshotStore<InspectorRecord>>` 里，每行组件各自订阅（`session-log/model.ts:116-130`）。这是整张大表能只重渲染单行的原因。

key 规则（`session-log/model.ts:84-85,170,182`，`stream.ts:43`）：

- 持久事件：`event:${seq}`
- 直播 attempt：`attempt:${attemptId}`；结算后该 seq 沿用 attempt key，保证行身份不跳变
- 流分片：`${父key}/chunk:${index}`

### 9.2 turn/step 分组

`session-log/groups.ts:18-42` 是一遍有序扫描的游标状态机：

| 事件 | 行为 |
|---|---|
| `turn/start` | 清空 step 游标，创建 turn 组头（`disclosure: 'open'`） |
| `step/start` | 作为 turn 子行，创建 step 组头 |
| `step/end` | 作为当前 step 的子行追加，关闭 step 游标 |
| `turn/end` | 作为 turn 子行追加，关闭 turn 游标 |
| 其他 | 挂到 `step ?? turn`；没有父级时作为根行 |

关键语义：**end 不折叠组**，它只是组尾的一条原始子行；缺失的 start 不伪造，加载到更早页后重建层级给现有行补父级。完成后的 Turn/Step 仍展开，可手动折叠。

### 9.3 流式分片：插到 block 下面，并移动后续块

`session-log/stream.ts:34-77`：

- `block-start` 建 depth=1 的子行，记录它在流中的 `offset` 与已有子行数。
- delta / `block-end` 按 `chunk.index` 找到所属 block，插入位置 = `block.offset + 1 + block.children++`。
- 插入后**把后续所有 block 的 offset 加一**，所以多个 block 交错到达时各自仍保持正确相对顺序。
- `block-end` 把 block 行改写为 `disclosure: 'closed'`，不移动行；reasoning block 额外生成 `blockType: reasoning · <拼接文本>` 的折叠摘要（上限 240 字符）。

用户手动展开/收起只在 `choice.state === row.disclosure` 时生效（`table-model.ts:26-29`），所以 block 关闭后默认折叠，但仍可手动展开。

### 9.4 虚拟化与吸顶：rangeExtractor 是核心

`InspectorTable.tsx:236-243`：

- 固定行高 30px，`useVirtualizer` + `anchorTo: 'end'`、`overscan: 12`、`scrollEndThreshold: 40`。
- `paddingStart` 给表头留 30px；表头 CSS `position: sticky; top: 0`。
- **自定义 `rangeExtractor`**（`:225-235`）把 `layout.stickyIndexesAtOffset(offset)` 与默认区间合并去重。这样即使祖先行已经滚出可视区，它仍会被渲染，才能吸顶。
- 吸顶层级由 `(stickyLevel + 1) * 30px` 的 `top` 与递减 `zIndex` 控制（`:86-89`），CSS 只负责 `position: sticky` 和不透明背景。

折叠锚点：手动折叠时记录被点行相对滚动容器的 top，重新算出 `scrollOffset`；自动 block 收起时用 `anchorOffset()` 保持首个可见行原地不动，多余空间留到数据下方（`table-layout.ts:53-64,94-109`）。

### 9.5 类型筛选

- 纯逻辑在 `type-filter.ts`：去空白、剥掉首尾 `*`、大小写不敏感包含匹配。
- `apply()` 先取匹配 key，再沿 parent 补全祖先；保留行中的 branch 强制展开。
- 上下文行淡色显示，不计入匹配数；工具栏显示 `匹配数 / 总行数`。
- 编辑器是 Portal + CSS anchor 定位，草稿在 Enter/点击候选后才提交，异步候选会丢弃过期响应。

### 9.6 订阅方式

没有 `useSessionLog` 这样的单一 Hook，而是三层：

1. `ctx.sessions.binding(sessionId)` 拿到 `binding.eventSource`（`ObservableSnapshot<SessionEventWindow>`）。
2. 每个 binding 在 WeakMap 里只建一次 `{ chat, log }` 两个模型。
3. 模型**懒订阅**：订阅计数 0→1 才真正订阅事件源，归零即断开。表格按 mode 只挂一个模型（`View.tsx:94-95`）。

### 9.7 其他实现点

- 点击行/引用/瞄准按钮可以反查 Chat DOM：`beforematch` 展开折叠祖先 + 原生滚动 + body 层高亮，不往 Chat 里插元素。
- 详情面板是懒展开对象树，Map/Set/类实例保留结构，getter 只标注不执行。
- 反查优先精确 tool call / 事件锚点，再退到所属 Assistant、Step、Turn。

---

## 10. 在 Oi-CTF-Harness 中复刻的落地建议

Oi-CTF-Harness 的 `docs/OBSERVABILITY.md` 已经确定了「事件账本是唯一事实来源、投影计算、前端只呈现」的原则，和 DSH 同构。差别只在粒度：当前事件是 `model_started` / `tool_started` 这类探针，DSH 是 `turn/step/block/delta` 四级。

### 10.1 需要补齐的事件模型

最小复刻需要把现有探针升级成下面这组（可以直接映射到 `events` 表）：

| 层 | 需要的事件 | 现有对应 |
|---|---|---|
| 轮次 | `turn/start`、`turn/end` | `model_started` 自带 `turn`，可派生；`run_stopped` / `run_summary` 负责收尾 |
| 步 | `step/start`、`step/end` | `model_started` / `model_completed` 基本一一对应 |
| 消息 | `user/message`、`system/message` | 当前未落账，需要新增 |
| 助手 | `assistant/message`（含 `stream`、`usage`、`interrupted`） | `model_completed` 需扩展内容与 usage |
| 流式 | `assistant/live-chunk`（瞬态，不落盘） | 需要 SSE/WebSocket 推送 |
| 工具 | `tool/call`、`tool/result` | `tool_started` / `tool_completed` 已接近 |
| 请求头 | `request/header`（模型、工具目录、系统提示词） | `model_started.system_sha256` 需扩展成完整快照 |
| 压缩 | `compaction/start`、`summary`、`end` | `context_compacted` 需拆成生命周期事件 |
| 边界 | `session/end-seed` | 可选 |

### 10.2 分三期实施

**第一期：事实层（1–2 天）**
- 给每条事件加全局单调 `seq` 与毫秒 `time`。
- 写一个 `/api/sessions/{id}/events?before=&limit=` 分页接口。
- 前端先做「原始数据」表：按 turn/step 分组、吸顶组头、虚拟滚动、UTC 毫秒时间。
- 这一步完成即可获得截图右半部分的能力。

**第二期：语义层（3–5 天）**
- 实现最小 Definition 引擎：`match/start/update` 三件套 + `(kind, id)` Context。
- 先写四个 Definition：消息、助手、工具、压缩。
- 落一个 `TrajectorySnapshot`，再写 `deriveTrajectoryLayout` 的等价实现。
- 表格先用非虚拟版本（记录数 < 100 时不需要虚拟化），但行高、折叠、请求编号、检查器标签页按第 7 节实现。

**第三期：时间与检索（2–3 天）**
- 时间概览按三条 lane（输入/模型/工具），先做 `sequence` 与 `duration` 两种模式。
- 加拖选筛选、点击定位、500ms 延迟 tooltip。
- 搜索索引最后加，先做朴素全量匹配也不会卡。

### 10.3 最小数据契约

如果只复刻视觉与交互，不打算完整复刻引擎，可以把下面这些字段作为轨迹 API 的返回结构：

```json
{
  "sessionId": "...",
  "turns": [
    {
      "turn": 1,
      "groups": [
        {
          "title": "Step 1",
          "description": "12,400 ms · bash×6",
          "cells": [
            {
              "index": 1,
              "kind": "user",
              "text": "...",
              "sourceSeq": 12,
              "timeSeconds": 0,
              "startedAt": 1731000000000
            },
            {
              "index": 2,
              "kind": "message",
              "text": "",
              "previewMarkdown": "...",
              "timeSeconds": 4.2,
              "startedAt": 1731000001200,
              "input": 1200,
              "output": 340,
              "think": 80,
              "assistantMetrics": {
                "stepStartTime": 1731000001200,
                "firstTokenTime": 1731000001800,
                "completedTime": 1731000005400,
                "outputTokens": 340
              }
            }
          ]
        }
      ]
    }
  ],
  "requests": [
    { "number": 1, "turn": 1, "step": 1, "status": "complete", "startedAt": 0, "completedAt": 0, "usage": {} }
  ]
}
```

`kind` 固定七种，`index` 全局递增，`timeSeconds` 未知时必须为 `null` 而不是 0——否则时间概览会出现假的零宽条。

### 10.4 复刻检查清单

- [ ] 事件表有全局单调 `seq`、毫秒 `time` 与可扩展 `type`
- [ ] 有 `GET /events?before=&limit=` 分页接口，返回连续窗口与 `hasMore`
- [ ] 原始数据表：5 列、Turn/Step 吸顶、固定行高虚拟化、UTC 毫秒
- [ ] 块级 delta 作为 `block-start` 的子行插入，`block-end` 自动收起
- [ ] 语义层有 `(kind, id)` Context 与正序回放
- [ ] 至少四个 Definition：消息、助手、工具、压缩
- [ ] Layout 输出 turn → group → cell，`index` 全局递增
- [ ] 表格两列布局，行高 30/20/9，折叠三级
- [ ] 请求编号全局唯一，普通请求与压缩共用
- [ ] 检查器标签页随记录类型变化
- [ ] 时间概览三条 lane，默认 sequence 模式，运行中不画时长
- [ ] 搜索节流，按稳定记录 ID 匹配
- [ ] 向上滚动暂停跟随，prepend 后视觉位置不跳

---

## 11. 复刻时最容易踩的坑

1. **把派生状态写进事件**。事件只记录事实（调用、结果、usage、边界）；耗时、聚合、折叠全部由投影计算。写进日志就无法回放。
2. **用 `time` 排序**。合成 closer 会复用最后一条真实事件的时间，`time` 可能重复甚至回退；顺序、去重、比较只认 `seq`。
3. **把流内 chunk 当成 Session 事件**。`block-start`、delta、`usage`、`finish` 住在 `assistant/message.data.stream` 里，不是独立事件；单独立表会让持久日志和流式还原出现两份真源。
4. **把 replace 当成新消息展示**。压缩会用 `surfaceOp: 'replace'` 改写模型可见历史；人类转录只消费 `append`，否则用户看过的内容会凭空消失。
5. **用「最近一个未完成对象」配对**。DSH 强制每条事件携带稳定 ID（`callId`、`compactionId`、`turn:step`、header `seq`），就是为了分页乱序时还能正确归属。
6. **运行中虚构耗时**。DSH 的 `timeSeconds` 在运行中是 `null`，时间概览只画起点。填 0 会让所有进行中的记录在概览里消失。
7. **零高度行塞进虚拟化器**。request-only 分隔行必须并入相邻内容行，否则虚拟化测量会抖动。
8. **分页后重排整个列表**。prepend 只允许加前缀，已有 key 不能改名；滚动位置用 `scrollHeight` 差值恢复。
9. **流式每帧全量重建**。DSH 用三条约束：Definition 只更新命中的 Context、builder 原位替换同 anchor 的 contribution、表格只挂载可见窗口。
10. **折叠实现成数据删除**。折叠只是渲染投影，原始 layout 必须保留，否则展开与搜索都会失效。
11. **搜索跟着流式即时重算**。DSH 把索引更新节流到 3 秒，并只重新标准化变化的记录。
12. **时间轴线性映射真实时间**。真实会话里 90% 的空闲会挤扁所有有效操作，所以默认 `sequence` 等宽模式，真实时间是可选项。
13. **详情面板解析全部 Markdown**。只解析当前选中记录；列表摘要用纯文本截断。
14. **把原始数据视图做成业务视图的附属**。它必须是独立数据源、独立表格，才能在企业务投影出错时仍然可用。
15. **忽略 ARIA 与键盘**。DSH 的每一行都有 `aria-rowindex`、`aria-selected`，折叠摘要支持 Enter/Space，时间概览支持 Escape 清除选区——这些不是装饰，是可观测工具的基本可用性。

---

## 12. 参考文件索引

| 主题 | 路径 |
|---|---|
| 事件类型 | `packages/core/session/src/types.ts:287-436` |
| 流内 chunk | `packages/llm/llm/src/types.ts:496-508` |
| surface 替换语义 | `packages/core/session/src/surface.ts:72-105` |
| 分页 | `packages/api/session-controller/src/history.ts:132-167` |
| 会话投影 | `packages/session/session-projection/src/index.ts` |
| 崩溃/fork 补写 | `packages/core/session/src/repair.ts:53-98` |
| Conversation 引擎说明 | `docs/subsystems/conversation.zh.md` |
| 节点组装决策 | `.agents/notes/implemented/architecture/2026-08-09-client-conversation-node-assembly.zh.md` |
| Trajectory 接入决策 | `.agents/notes/archived/architecture/2026-08-11-trajectory-conversation-context-assembly.zh.md` |
| 记录表设计决策 | `.agents/notes/archived/feature/2026-07-27-trajectory-inspection-ledger.zh.md` |
| Trajectory 包说明 | `packages/client/ui-trajectory/README.zh.md` |
| Trajectory 定义 | `packages/client/ui-trajectory/src/client/trajectory-*-definition.ts` |
| Layout 折叠 | `packages/client/ui-trajectory/src/client/layout.ts` |
| 记录表 | `packages/client/ui-trajectory/src/client/TrajectoryTable.tsx` |
| 时间概览 | `packages/client/ui-trajectory/src/client/TrajectoryTimeline.tsx`、`timeline.ts` |
| 原始数据表 | `packages/experimental/session-inspector/README.zh.md` |
