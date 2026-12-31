# Oi Kernel Web Console

一个直接驱动 `oi_core.engine.AgentRuntime` 的 Web 调试台。没有前端构建步骤，
只依赖 Python 标准库。

## Skill 轨迹

用 `/skill 目录名 任务` 加载本会话的技能，在「轨迹」中核对可见轮次、工具请求与成功对象、有序深度和覆盖率。步骤、对象与工具异常都能跳转到本轮证据。配置与示例见 [Skill 可观测性](../../docs/SKILL_OBSERVABILITY.md)。

### 量化字段与前端边界

轨迹页从 `GET /api/trajectory?node=...` 的同一份投影读取 Skill 指标。当前已显示或可复核的字段如下：

| 页面内容 | 字段 | 口径 | 状态 |
| --- | --- | --- | --- |
| Skill 步骤总数 | `runs[].skills[].total` | 有效 `oi_steps` 的数量 | 已实现 |
| 已覆盖步骤 | `runs[].skills[].covered` | 有证据命中的不同步骤数 | 已实现 |
| 覆盖率 | `coverage = covered / total` | 无有效声明时显示空值 | 已实现 |
| 有序深度 | `depth`、`depth_ratio` | 第一条开始连续命中的最长前缀及其比例 | 已实现 |
| 步骤证据 | `steps[].sequence/turn_id/call_id` | 回到原始事件或工具回执 | 已实现 |

Goal 选择器和状态视图还可以看到状态、代次、检查点、下一步动作、验收 rubric、证据引用以及 `ContextHandoff` 的模式、上下文摘要哈希、窗口占比和 Token 字段。意图稀疏报告中的 `projection_field_retention`、`authorization_integrity`、`evidence_integrity`、`context_sparsity_ratio` 和 `intent_coefficient` 目前属于报告层或实验性口径；接口没有返回时，页面必须显示“未接入”，不能用字符数自行推算。完整公式和证据位置见[意图稀疏量化](../../docs/OBSERVABILITY.md#意图稀疏量化)。

## 主控制台：目标与视图

所有观察都在同一个控制台页面完成，独立的进程观察页已经移除。顶栏的目标选择器
列出本会话的进程树（主会话与模型派生的 worker），每项显示状态与运行时长；
点选 worker 后整页切到该目标。目标页顶部是「对话 / 轨迹 / 日志 / 状态」四个
标签，Router 槽位只作为只读分组列在选择器里。

- **对话** 主会话沿用实时消息流、输入框、审批与队列；选中 worker 时展示它
  落盘的消息、工具调用与思考原文（按段截断）。消息只发往主会话，worker 仅供
  观察，运行中的 worker 可在同一行点「停止」。
- **轨迹** 读取 `GET /api/trajectory?node=<节点标识或 child:<child_id>>`，复用
  `tools.local_chat_trace.session_trajectory()` 的 journal 投影，按「运行 →
  Step → 工具行」展示状态、耗时、参数与输出预览。主会话与 worker 共用一套渲染。
- **日志** 主会话统一展示实时日志与运行时事件，可按内容过滤和清空；worker 展示
  其事件账本尾部，每条载荷按 600 字截断，最多 80 条。右端不再另设重复的「事件」面板。
- **状态** 主会话展示完整状态 JSON；worker 展示会话标识、状态、运行时长、
  消息数与时间戳。
- **数据范围** 来自 `GET /api/process-view?node=<节点标识>` 的只读投影：节点树
  含每个 worker 的状态与运行时长；对话取最近 60 条、单条 4000 字；思考单段
  3000 字；工具参数 400 字。页面可见时每 5 秒刷新。
- **指标与用量** 收在状态栏的紧凑图标里，鼠标悬停或键盘聚焦才展开浮层。浮层
  列出平均输出速度、首字延迟 TTFT·P50、输出 Token、工具调用，以及输入 Token、
  缓存读取、请求重试；输出 Token 只出现一次。点左侧实时速度弹出性能趋势
  （速度 / TTFT 切换）。口径：速度取有输出量和有效模型耗时的各轮输出总量除以
  这些轮次的模型总耗时；TTFT 为中位数；缺失项显示「—」，部分缺失时仅统计有效
  记录；缓存读取单列，不与输入重复相加。

## 通用编程评测

仅在隔离的 HarnessBench 题目副本中启用
[文件工具](../../src/adapters/harnessbench/tools.py)。每题创建一个独享的
<code>FixtureTools(work)</code>，同时将 <code>FILE_SPECS</code> 注册到运行时和模型工具表，
并在系统提示中加入 <code>GUIDANCE</code>。普通对话保留原有工具和审批设置。
编程任务直接使用题面给出的路径。

多文件任务可用 <code>fixture_catalog(list_dir_spec, python=True)</code> 同时取得运行时工具表、
模型参数定义和工具使用提示。将 <code>BATCH_FILE_SPECS</code> 中的调用统一分派给
同一个 <code>FixtureTools.execute</code>。仅在有独立解释器时传入 <code>python=True</code>。
批量工具提示要求在输入齐备时合并独立操作，并遵循用户指定的命令顺序。
保存后按请求逐项核对产物，覆盖正常输入及适用的边界输入。

同一会话连续处理多个独立编程项目时，宿主可选用
`fixture_catalog(list_dir_spec, python=True, continuous=True)`，把返回的提示加入本会话的系统消息。
提示要求只复用方法，每次重新核对当前项目的文件。输入和操作明确时可合并处理与检查，
保留指定命令及顺序，遇错立即停止本次合并操作，重新打开产物验证。
此选项默认关闭，未启用隔离 Python 时无效。工具权限、参数和单条回复保护保持不变。
启用隔离 Python 时，适配器建议把互不依赖的目标文件读取与资料检索放在同一条回复中。
等读取完成后再编辑并单独验证。这条建议不授予写入权限，也不强制并行执行。

<code>read_files</code> 接受1至20个相对路径，分别标记内容版本与截断状态。
SDK 对单条回复最多接收12个工具调用，不限制一项任务累计发出多少次调用。
评测运行器可在构建 <code>AgentRuntime</code> 时显式设置
<code>repair_oversized_batches=True</code>。一次回复超量时整批拒绝并记录用量，
仅下次请求携带分批提示。连续超量仍以协议错误结束，预算、取消与审批照常生效。
默认关闭此纠正选项。观察 <code>model_batch_rejected</code> 可核对数量与纠正决策。
先用 <code>read_file</code> 读取小文件。预览不完整时，用 <code>find_text</code>
按行查找，再用 <code>edit_text</code> 替换唯一匹配的原文。文件版本改变后须重新读取。
隔离工具的 `read_file(path, start_line=1, max_chars=7200)` 可从搜索结果的行号开始读取。
行号从1开始，按 LF 计行，保留 CRLF。单次最多返回7200个正文字符。超过末行会失败。
从文件中间开始或未读到末尾都只算预览，不能据此覆盖整个文件。
用 `find_in_files(paths, text)` 在至多20份指定文件中查找同一个区分大小写的单行字面量。
搜索覆盖预览以外的内容，每份文件独立返回版本和行号。遇到分页标记，用
`find_text(path, text, start_line)` 接续。搜索结果只算部分读取，不能单凭搜索覆盖整个文件。
某个文件读取失败时保留其他文件的结果，整次调用记为失败。
编辑旧文件前用 `read_file` 或 `find_text` 读取当前版本，整文件覆盖要求读全。
对应的批量读取同样按文件登记版本。通过 `run_python` 查看内容不会登记版本。
`expected_sha256` 可选，传入正确的摘要也不能代替读取。`missing` 只适用于新建文件。
路径与大小检查通过后，已有文件遇到新建冲突、未读且未传摘要、指定摘要与已读版本冲突、
整文件覆盖前未读全时，无须读取内容就能拒绝写入。未读且提供了摘要时，先流式核对摘要，
不匹配时报告 `version_mismatch`，匹配时仍报告 `read_required`。拒绝写入不会登记已读版本。
通过上述检查后仍会比对实际内容摘要，已读版本过期时报告 `version_mismatch`，即使没有显式传入摘要。
覆盖前还会在打开的文件上复核字节内容与硬链接数。

OI 的 `tool_completed` 事件对已知的前置条件错误追加 `failure_reason`。
文件工具区分 `read_required`、`partial_read`、`already_exists` 和 `version_mismatch`，
隔离解释器区分 `python_form` 和 `python_quoting`。仅在工具名、状态、固定错误消息完全匹配
且明确没有未知副作用时记录原因码。证据不包含原始错误、文件路径、参数或工具输出。
未匹配时省略此字段，原始状态和失败计数保持不变。
涉及多文件取值时，适配器提示模型先查原文，再对照原始行核实交付物，保留数值中的标点。
此提示不强制工具顺序。运行成功、模型自检和独立判题是三项不同的证据。
工具只处理16MiB以内的 UTF-8 题目文件。执行器必须串行化同一副本的修改。

少数重构任务明确要求移除原文件。仅对这类隔离副本，宿主可以在启动前把已授权的相对路径和原始
SHA-256 映射传给 `FixtureTools(work, recyclable=versions, recycler=send_to_bin)`。
回调必须只移入系统回收站，确认后返回布尔值 `True`，不能退回永久删除。只有具备该能力时才向
`fixture_catalog` 传入 `recycle=True`，并将 `recycle_file(path)` 交给同一个实例执行。
默认不注册此工具。禁止把用户工作目录或原始题库当作副本。运行器应保持工作区独占，
在所有对照端提供等效权限，记录实际调用并独立检查产物。无法提供时应注明环境冲突。
工具校验原始文件身份、内容版本和链接状态。回调派发即消耗该文件的授权，结果不明时禁止自动重试。

仅当运行器提供独立的 Python 沙箱时才注册 <code>PYTHON_SPEC</code>，通过
<code>run_python(call, sandbox)</code> 调用该解释器。不可把这个回调绑定到宿主机 Shell。
回调按 POSIX 参数规则解析。工具接受 Python 命令，也能将以 <code>import</code>、
<code>from … import</code>、<code>print()</code>、<code>open()</code>、单个变量赋值、函数定义
以及单变量的多行 <code>for</code> 循环或 <code>with open(...) as f:</code> 代码块开头的源码
作为一个参数交给隔离解释器。后两种写法的首行以冒号结尾，代码体从下一行开始。
首行只用于判断调用形式，语法由隔离解释器检查。其余源码请显式使用 <code>python -c</code> 或脚本文件。
命令的引号或多行输入分隔符未闭合时，在调用解释器前拒绝，允许更正后继续。
解释器启动后抛出的异常仍按副作用未知处理，须先核对。
失败时保留输出首尾，便于查看末尾异常。资源耗尽时可改用小样例验证正确性，
性能结论仍须来自完整基准的独立判题。

同一检查再次失败时，只有中间出现已确认的文件写入，且两次均有非零退出码和非空输出，
新的输出摘要才算进展。相同输出或回到先前错误仍会停止。读取、普通命令成功和写入失败
均不能重置保护。权限拒绝与副作用未知仍走原有停止和核对流程。
同一工具的不同参数拒绝次数只统计 `rejected`。检查已执行且返回 `failed` 时，
仍检查是否重复失败，但不占用参数拒绝次数。

模型适配器按调用标识保留工具结果。未完成或副作用未知时，历史工具消息标记
`is_error=true`。[Anthropic Messages](https://platform.claude.com/docs/en/agents-and-tools/tool-use/handle-tool-calls)
将该标记写入对应的 `tool_result`。Chat Completions 只在发出请求的副本中移除该字段。
旧历史没有标记时保留原状，不能靠工具输出正文推测状态。此标记不会自动重试或改变审批结果。

工具可通过 `ToolResult.model_hint` 显式提供至多500个字符的公开纠错提示。
仅在执行失败或拒绝且副作用已知时，模型适配器才将提示放到结果正文前。
这时若无输出，模型只接收公开提示。
请在工具输出预算中为提示和换行留出空间。未指定提示时，仍优先返回输出，
无输出时才返回错误。隔离 Python 检查失败时提供退出码与固定建议，
原始输出和错误保持独立，重复失败检查仍使用原始输出。提示随工具结果持久化。

自定义工具可用 <code>ToolSpec("convert", ("rows",), array_fields=("rows",))</code>
声明兼容数组参数。新工具可用 <code>ToolInputContract</code> 和 Pydantic v2 类型声明
必填、字段类型、范围、嵌套形状及描述；模型 JSON Schema 与执行前校验从同一类型生成。
旧自定义 <code>ToolSpec</code> 仍可使用 <code>array_fields</code> 走原有宽松校验路径。

批量工具的模型输入使用数组：<code>bash_batch.commands</code> 的元素为命令字符串或命令对象，
<code>read_files.paths</code> 的元素为路径字符串或含 <code>path</code> 的对象。
为旧客户端保留的单字符串、JSON 编码字符串或单对象输入，会在预检前显式归一为数组，
后续授权、钩子复核和执行使用同一份归一参数。HarnessBench 的 <code>start_line</code> 与
<code>max_chars</code> 仍接受最多10位的正整数数字字符串。纯字符串批次保留外层
<code>timeout=0</code> 的旧兼容值；其他外层和对象命令超时范围为1至300秒。文件版本参数缺省与显式
<code>null</code> 保持不同含义。
核心 <code>read_file.max_chars</code> 的旧字符串值仍交给工具层解释，模型 Schema 只公布整数类型。

OpenAI 与 Anthropic 工具参数只有对象可进入执行流程。合法 <code>{}</code>、缺失参数、显式空文本、
不完整 JSON 和解析为数组、null、数字或字符串的输入分别处理；错误输入在授权和钩子前按原
<code>call_id</code> 返回拒绝回执。自定义工具的 <code>_raw</code> 是普通参数名，不作为解析错误标志。

### 可复核的运行证据

[评测事件记录](../../src/adapters/harnessbench/evidence.py)按题、按客户端各创建一份。
先封存题面、初始文件的摘要及模型、批次、客户端和种子，再以该清单的 SHA-256 作为
首条记录的前序摘要。运行器把返回的回执单独保存，用 <code>verify_trace</code> 重新核对。
这能查出记录缺失、乱序和改写。若回执与日志同时被替换，仍需外部可信副本核查。

- Harness 通过 <code>RuntimeHooks.on_event</code> 传递运行时事件。若回调未包含
  <code>run_finished</code>，在退出后从本轮持久化账本补读这条终态事件一次。
  在 `model_completed` 中保留可验证的缓存读取量和最后一次成功 HTTP 请求的指标。
  `attempt_request_bytes` 统计序列化请求体的字节数，`attempt_headers_seconds` 计量该次请求
  从传输层开始到收到响应头的时间，包含服务端处理与网络等待。
  [HTTPX 传输事件](https://www.python-httpx.org/advanced/extensions/)齐全时，
  `attempt_prepare_seconds` 计量开始发送请求头之前的准备和连接时间，
  `attempt_send_seconds` 计量发送请求头及正文的时间，
  `attempt_wait_headers_seconds` 计量正文发完到收到响应头的时间，含网络、排队和上游等待。
  这三段合计等于 `attempt_headers_seconds`，容许微秒舍入差。缺少事件时整组省略。
  最后一段不能用于单独推断模型推理时长或限流。TTFT 以整次模型调用为准，
  可能包含此前的重试退避。分段耗时有重叠，不能相加。只投影数值，不保存请求正文或头字段。
- 使用 [Messages 流式协议](https://platform.claude.com/docs/en/build-with-claude/streaming) 时，
  OI 在 `model_completed` 中另记 `stream_start_ms`，从模型调用开始计至收到 `message_start`。
  `stream_ms` 计至 `message_stop`，可与 SDK 的 `sdk_stream.stream_ms` 对照。
  `first_delta_ms` 和 `stream_ms` 都以 `message_start` 为零点。首个内容增量可为空，
  所以不能用它替代 TTFT。没有增量时省略该项。缺少开始、停止原因或结束，或消息边界重复，
  则 `stream_complete=False` 并省略分段时长。非流式响应没有这些字段。
  仅比较完整的流。计时含客户端处理和传输，不能直接推算服务端生成速度。
- 比较不同客户端的模型消息数时，使用 `audit_trace(...).messages`。其中 `total` 是完整的根消息数，
  `with_tools` 是请求工具的消息数，`multiple_tools` 是其中一次请求多个工具的消息数。
  `reported_turns` 单独保留后端上报的轮数。该值可能随工具调用方式变化，缺失时为 `None`。
  OI 按模型响应之后的工具请求核对，SDK 按结束事件之前的工具请求核对。仅统计正常完成、
  工具回执成对且以无工具消息结束的串行根会话。缺失边界、交错子流、重复标识或不一致时
  `messages` 为 `None`，仍可单独检查原有工具账目。消息数不能用来推断网络重试次数。
  `messages.tool_groups` 按同一条回复请求的工具类别组合统计消息数。类别为 `read`、`write`、
  `list`、`search`、`python` 和 `other`（已知的其他操作）。每组的 `kinds` 去重并排序，
  所有组的 `messages` 之和等于 `with_tools`。无工具时返回空元组，工具名缺失或无法识别时
  仅此统计为 `None`。组合不证明并行执行、操作同一文件或调用成功。原始日志无需新增字段。
- 对完整的 Messages 流，`delta_counts` 分别记录非空正文增量的 `text_chunks`、`text_chars`
  和工具参数增量的 `tool_chunks`、`tool_chars`。字符数按 Unicode 码点计。
  只统计 `text_delta` 与 `input_json_delta`，排除初始块、思考、签名及空增量。
  这些数值描述客户端收到的分片，不能换算成模型 Token。旧记录缺项时保持未知。
  按 [Claude Code Book 第13章](https://github.com/lintsinghua/claude-code-book/blob/main/第四部分-工程实践篇/13-流式架构与性能优化.md)
  讨论的流事件边界，Node 观察器在本地计数，仍只转发首个增量的类型。
  `sdk_observer_ms` 记录 Node 收到开始事件至收到结束事件的间隔。
  `stream_ms` 记录 Python 收到两者的间隔。两者相减可检查转发前后间隔变化，
  不代表单向网络延迟。旧版桥接器和 Python SDK 直连不提供 Node 的计时。
- Claude Code 使用 [Agent SDK 的钩子](https://code.claude.com/docs/en/agent-sdk/hooks)
  和类型化消息。将 <code>sdk_hooks()</code> 交给客户端，逐条调用 <code>on_message</code>。
  钩子只观察，不改变授权。工具计数以消息为准，钩子留作交叉核对。首个内容增量的到达耗时
  单列，不能与模型 TTFT 混用。
- 启用 <code>include_partial_messages=True</code> 后，按父工具调用分别跟踪 SDK 消息流。
  每条流只追加一条 <code>sdk_stream</code> 摘要。<code>first_delta_ms</code> 从
  <code>message_start</code> 起算，<code>stream_ms</code> 只覆盖客户端观察到的流时段。
  [流式协议](https://platform.claude.com/docs/en/build-with-claude/streaming)中用量为累计值，
  每项保留最后一次有效读数，不重复相加。缺少停止原因、被新消息替换或只收到最终结果时，
  已开始的流标为不完整。未收到起始事件时不推算流数，最终判题仍以产物为准。
- 参考 [Claude Code Book](https://github.com/lintsinghua/claude-code-book) 第2、7、8章，
  区分工具结果、上下文压缩和会话终态。记录器只保存允许的元数据与标识摘要，
  不复制对话、推理、参数或工具输出。最终判题、客户端正常退出、证据完整性分别统计。
- 参考第3章的工具状态与第13章的异步结果顺序，使用 <code>audit_trace</code> 按调用标识摘要
  对齐请求、结果与 SDK 钩子。先校验日志，再检查缺失结果、重复请求与钩子覆盖率。
  收到失败结果但没有执行前钩子时，记录为缺少钩子证据，保留失败结果。不得据此断言
  工具已经执行或从未执行。参考第14章的恢复思路，复核时同时保留独立回执、账本与产物摘要。

SDK 的 `ToolAudit.post_failure_hooks` 统计收到的
[失败钩子](https://code.claude.com/docs/en/hooks#posttoolusefailure)次数。对请求和结果各有一条的调用，
`hook_confirmed_results` 要求一个前置钩子和一个与结果一致的后置钩子。
任一后置钩子与结果相反时，`hook_outcome_conflicts` 按调用计一次。缺失钩子不算冲突。
这三个字段在 OI 路径上均为空。工具失败次数仍以结果消息为准。
`paired` 只说明请求和返回一一对应，解读执行状态时应另查钩子覆盖率和冲突数。

`audit_trace(...).outcomes` 按归档的工具结果记录统计 `completed`、`failed`、`rejected`、
`cancelled` 和 `other`。五项之和等于 `results`，原有 `failures` 仍等于失败数加拒绝数。
归档的 `status` 缺失或未知时计入 `other`。SDK 的 `tool_result` 若省略 `is_error`，
仍按现有规则归档为 `completed`。取消单列，不能从结果总数减去失败数来推算成功数。
无法配对时仍可查看记录数，但不能将其当作有效调用数。确认某项操作未启动须另核对执行账本。

### 外部运行时接入

[通用会话接口](../../src/adapters/runtime/thread.mjs) 把一次提交的接收回执与最终结果分开。
宿主按顺序调用 `submit({inputId, text})`，每次分配新的 UUID。可用 `interrupt()` 请求中断，
最终在 `finally` 中等待 `close()`。同一会话只允许一次在途提交。结果缺少对应的会话或输入标识、
观察流出现缺口时，本次接入失效，先核查原会话再决定是否重试。

[Claude 接入](../../src/adapters/runtime/claude.mjs) 提供两种宿主入口，用 Node.js 22 及以上版本。
`openClaude({query, options, onMessage})` 使用官方 SDK 的单个消息读取器。
`await openCherry({createClaudeCodeRuntime, runtimeOptions, options, onMessage})` 由 Cherry
独占 SDK 读取器，订阅实时消息，等待观察队列清空，再从 `lookupInput` 核对输入终态。
两者均由宿主注入工厂和运行配置。`onMessage` 是可信的同步回调，只应保存允许的元数据。
关闭时按先停观察、再释放句柄、最后关闭运行时的顺序执行，未确认关闭会报错。
OI 内核无需安装外部引擎。这里仅接入 Cherry 的 Claude 运行时，不需要启动桌面界面。

接口依据 Cherry Studio 的[公共运行时](https://github.com/CherryHQ/cherry-studio/blob/05c7e045979bbc49d67f3c48918ead6bec76e842/packages/agent-runtime/README.md)
及 [Claude 适配器](https://github.com/CherryHQ/cherry-studio/blob/05c7e045979bbc49d67f3c48918ead6bec76e842/packages/agent-runtime-claude-code/README.md)。
可在仓库根目录运行 `node --test harness/verification/tests/test_runtime_access.mjs` 验证生命周期契约。

### 两端与三端对比

[配对判定](../../src/adapters/harnessbench/comparison.py) 仅比较同批次、同题面和初始文件摘要、
同模型服务地址、同模型标识与预算、同判题和参考校验版本的两次运行。将启动清单、运行摘要、
判题结果和独立校验结果组装为 <code>Trial</code>，通过 <code>Pair.exclusion</code> 查看排除原因。
两边都只有旧摘要时，可单独形成历史组，不得补造事件或混入带回执的重复试验。

三端比较使用 `Trio(oi, cc, cherry)`。两个 Claude 客户端共用同一份 CLI、SDK 和宿主桥接程序，
分别核对 `engine_sha`、`sdk_sha`、`bridge_sha`，另记录 Cherry 的 `runtime_sha`。
连续会话还需相同的初始工作区摘要和题目顺序。用此前逐条核验的启动清单组装
`Trial.preceding`，按顺序放入每条的 `(id, prompt_sha, input_sha)`，首题为空元组。
每端都须有独立核验的回执。组装运行摘要时保留已核对的 `outcome` 和 Cherry 的 `facts`。
检查组装产物时，单独确认 Cherry 的 `archiveWorker.mjs` 位于运行时模块旁。
分别记录退出码、运行时错误、归档重读结果与产物判分。后补的归档不能更改原始关停结论。

每题独立启动时，使用 [`verify_recording`](../../src/adapters/harnessbench/recording.py)。
传入启动清单原始字节、事件路径、独立回执、运行摘要和判分。OI 另传从本次账本读取的
`JournalEnd`，两个 SDK 入口传 `SdkArchive`，包括关闭记录、新进程回读结果与预先固定的读取器摘要。
用返回的 `trial` 组装 `Trio`，用 `audit` 核对工具覆盖。证据冲突时单列该次运行。
判题器、初始文件和最终产物的摘要仍由宿主独立复算。产物通过但终态为待核对时，
`trial.artifact` 为真，`trial.clean` 为假。连续会话按下文的顺序规则另行核对。

新普通编程批次在 SDK 会话关闭后调用 `getSessionMessages()` 回读顶层归档，
再用 `projectArchivedTools(messages, {sessionId, inputSha})` 生成工具回执，
放入 `SdkArchive.recovery.tool_receipt`。回执只包含 `version`、`session_sha`、
`input_sha`、`calls` 和 `sha256`。调用 `verify_recording` 时传入
`require_sdk_tool_receipts=True`。默认值仍为 `False`，历史 SDK 回执继续按旧入口核验。
其中 `inputSha` 是该次顶层 SDK 输入 UUID 的 SHA-256。该归档入口适用于每个新会话仅一次评测输入。
严格核验支持已登记的工具，工具结果所在的顶层消息只包含 `tool_result` 块。

宿主将工具块、流事件、系统事件、钩子和已核对的结果传给 `Evidence.on_sdk_record`。
每个会话创建一个 [`observeSdk(write)`](../../src/adapters/harnessbench/sdk_observer.mjs)，
将 `hooks` 交给 SDK，将 `onMessage` 交给接入层。仅在 `submit` 返回后调用
`onResult(reply)`。原始消息流中的结果不能替代运行时确认。同步的 `write` 将元数据传给
Python 证据记录器，标识符在后者散列，传输中的记录不得直接写盘。
Cherry 另将 `onError` 交给运行时，在 `await access.close()` 之后再读取
`runtimeErrors`，防止遗漏归档阶段的错误。
结果以输入标识的 SHA-256 绑定启动清单。Cherry 还记录投递状态，单有 `accepted` 不能判定完成。
调用 `audit_trace(..., expected_client=side, expected_input=input_digest)` 时传入预期客户端
和输入摘要。OI 的运行账本以运行标识校验，省略 `expected_input`。

连续会话的 [SDK 结果](https://code.claude.com/docs/en/agent-sdk/typescript)提供
`duration_api_ms`，事件里原样记作 `api_ms`。同一进程多次输入时，观察到该值可能持续累加。
若能确认从零开始、同一会话逐个提交且没有并发输入，使用
[`sdk_session_api_deltas_ms`](../../src/adapters/harnessbench/recording.py)
估算每次输入的增量。传入按顺序核验的 `Trio` 列表、`cc` 或 `cherry`、项目顺序 `expected`，
以及每题的 `(启动清单原始字节, 事件路径, Receipt)` 组成的 `recordings` 列表。
函数核对整段成绩、归档、事件链和输入归属。清单或终态冲突时抛出 `ValueError`。
整段未通过、计时缺失、倒退、差分超过当题耗时或所有原值都能解释为单题耗时时返回 `None`。
保持原始分数与耗时，单独报告缺失的计时。各题增量之和应等于会话末值。
增量只用于分析 SDK 计数，跨客户端速度比较仍采用同一计时边界的实测耗时。

分析错题耗时时，可显式传入 `include_failed_grades=True`。此时允许判题明确未通过，
但仍要求每题有有效判定、正常退出、回执与归档一致、没有跨项目改动或后续覆盖。
始终用完整序列计算增量，再按题筛选。先移除错题会把它的用时算进下一题。
该选项不更改成绩。缺证、运行异常、计时歧义以及清单或终态冲突仍按原规则处理。

服务拒绝、额度耗尽或判断条件不完整时保留缺失值。要换模型就各端一起重跑，
单独分组。分别报告产物通过与正常退出且通过。跨次稳定性用
<code>stable_completion</code> 核对预先约定的全部批次，缺轮、重复批次或换题都不可判定。

对连续多题的三端会话，用 `session_completion(stages, side, expected=task_ids)` 逐端判断。
`stages` 是依次组装的 `Trio` 列表，`task_ids` 是预先确定的题序元组。除单题证据外，
每端还要核对原始副本 `start.pristine`、会话标识摘要 `run.session_digest` 和 `run.same_session`。
确认宿主正常关闭并按顺序读回 SDK 归档，或按顺序核对 OI 账本的各次运行后，
才可设置 `run.archive_verified=True`。SDK 每题的 `start.input_id` 应与回执匹配且在会话内唯一。
同时记录改到其他项目的文件数 `run.other_project_edits` 和当题结束时的产物摘要 `run.end_product`。
全程结束后重新读取并判题，将同一算法计算的最终目录摘要传入 `grade.final_product`。
中途更换会话、顺序或构建不符及证据缺失返回 `None`。跨项目改动、覆盖早期产物、
异常退出或判题未通过记为该端 `False`。只在全部任务都满足条件时返回 `True`。

重复长程评测使用 `stable_session_completion(sessions, side, expected=task_ids, batches=batch_ids)`。
每轮提供一个按任务顺序排列的 `Trio` 列表，预先固定批次名和题序。宿主按端对实际构建、
模型协议、指令及工具配置计算 `run.profile_sha`，排除时间戳和批次号。各端的配置可不同，
同一端跨轮必须一致。每轮 SDK 会话标识须独立。OI 的本地会话名可复用，须另传逐题从账本
核对的运行标识摘要 `run.run_digest`。逐轮检查会话完整性，再逐题核对重复试验。
缺一轮、混用配置、复用运行或替换判题器时均返回 `None`。

要检查同一题放在长会话的不同位置时能否完成，使用
`session_order_results(sessions, side, orders=orders, prompts=prompts)`。
运行前按批次顺序登记 `orders`，例如 `{"a": ("x", "y"), "b": ("y", "x")}`。
各批次的题目集合须相同，题目在一轮中不得重复，至少要有两种顺序。宿主使用冻结的题面
和同一份包装模板，按题号和从1开始的位置计算完整请求的 SHA-256，存入 `prompts[(task, position)]`。
不得从运行回执反填预期摘要。每轮仍逐项核对历史、归档和三端输入，跨轮按题号检查初始文件、
判题器、模型和工具配置。返回值按登记顺序列出每题结果，例如 `{"x": (True, False), "y": (True, True)}`。
证据不全返回 `None`。换序后会话历史不同，不能把这些结果当成相同条件下的重复成功率。

## 本机 Router Worker 池只读观察

`GET /api/router/status` 读取本机 `local_chat_router.read_status()` 的只读快照，
按快照实际 `workers` 条目投影槽位，`max_workers` 等于条目数；接口仅在服务绑定回环
地址时开放，不启动或控制 Router。投影只保留状态、角色、题号、intent、安全 ID、
alive/PID、耗时、context tokens 与数值型 `summary.attempts/tool_calls`；原始命令、
地址、聊天文本、路径、异常和未知字段会被省略。无快照、快照不可用或陈旧时返回空的
槽位视图，不合成默认槽位。只有显式启用 `--worker-smoke` 合成夹具时，才固定投影
五个槽位，且 `source` 为 `worker_smoke`。

界面不保留独立页签：顶栏目标选择器展开后，普通 Router 槽位以「Router Worker」
分组列出（状态、题号与耗时），`reserve` 和 `not_started` 槽位不列出；接口返回
404 时整个分组不出现，不留空面板。普通 Router 槽位可选择，选中后以只读模式查看
对话、轨迹、日志与状态。这一组槽位属于 CTF Router，与 `subagent` 派生的 worker
进程不是同一回事。

## 显式本地合成模式

默认不启动 WorkerSmoke。只有显式传入 `--worker-smoke` 才启动五个 OS 子进程；
`--no-worker-smoke` 明确关闭该模式。两种启动入口都可用：

```bash
python harness/tools/cli.py --worker-smoke
python harness/tools/cli.py --no-worker-smoke
python -m harness.tools.web_chat --worker-smoke --port 8767 --workspace _temp/web_chat
python -m harness.tools.web_chat --no-worker-smoke --port 8767 --workspace _temp/web_chat
```

夹具每槽有独立 cwd、PID 和上下文，使用真实 `oi_core` `AgentRuntime`，并通过离线
脚本模型、只读夹具工具和模型循环运行。进度检查回调按指令阶段、可观察进展和重复
观测调度；后台监控只负责唤醒和收集子进程回执。无进展只用于诊断，不由固定刷新节拍
或总超时判为卡死。

该合成运行不启动或调用 CTF Router，不连接 CTF 平台，也不代表真实 CTF 解题。Worker
页通过同一个只读状态接口显示夹具快照，敏感内部运行信息不会经 HTTP 返回。退出或
启动失败时只关闭本次启动的夹具进程；`run_dir` 中的证据保留在临时目录，直到用户
处理。入口会在本机终端打印本次 `run_dir`。

## 一键启动

```bash
python harness/tools/cli.py                 # 检查依赖、启动服务、打开浏览器，Ctrl+C 停止
python harness/tools/cli.py --worker-smoke  # 显式启动本机五进程合成夹具
python harness/tools/cli.py --no-worker-smoke  # 显式关闭合成夹具（默认）
python harness/tools/cli.py --check         # 只做依赖检查
python harness/tools/cli.py --status        # 查看当前端口的实例
python harness/tools/cli.py --stop          # 停止实例并释放端口
```

- 单实例按端口加锁（`_temp/web_chat-<port>.lock`）；再次运行 `python harness/tools/cli.py`
  会先停掉旧实例再启动新实例（`--force` 默认开启），`--no-force` 则拒绝启动；
- 服务跑在启动器进程里，关闭启动器即关闭服务、释放端口、删除锁；
- 依赖检查覆盖 Python 版本、标准库、`oi_core` / `tools.web_chat`、工作区写权限、
  端口占用与模型服务连通性（模型服务不可达只警告，不阻止启动）。

## 直接启动（不经启动器）

```bash
python -m harness.tools.web_chat --port 8767 --workspace _temp/web_chat
# 打开 http://127.0.0.1:8767/
```

## 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `OI_WEB_BASE_URL` | 从 `SVIP_BASE_URL` 读取 | OpenAI 兼容接口地址；实验和接入使用 `SVIP_BASE_URL` |
| `OI_WEB_MODEL` | 从 `SVIP_MODEL_NAME` 读取 | 模型名；实验和接入使用 `SVIP_MODEL_NAME` |
| `OI_WEB_API_KEY` | 从 `SVIP_API_KEY` 读取 | 凭据只从环境变量读取，不写入文件 |
| `OI_WEB_TIMEOUT` | `180` | 单次请求超时（秒）；未设置时回退 `LLM_TIMEOUT` |
| `OI_WEB_RETRIES` | `3` | 请求尝试次数上限；未设置时回退 `LLM_RETRIES` |
| `OI_WEB_REASONING` | `low` | 适配器默认思考强度，可取 `auto/low/medium/high/xhigh/max`；未设置时回退 `LLM_REASONING_EFFORT` |
| `OI_WEB_STREAM` | `1` | 设为 `0` 关闭流式 |

## 流式与统计

- 模型服务返回 `text/event-stream` 时逐 delta 解析 `reasoning_content` 与 `content`，
  前端实时追加到思考块和回答气泡。
- 模型服务不支持流式时自动退回一次完整响应，行为与原来一致。
- 右下角固定浮层显示：实时 `tok/s`（2 秒滑动窗口）、本任务累计估算 token
  （字符数 / 4）、上次运行的真实 `input/output`（模型服务返回的 usage）。

## Goal API 与 SSE

Web控制台提供受限的Goal控制投影，便于页面展示长任务阶段和受控接管。接口不把完整工具输出或凭据放入响应。

- `GET /api/goal` 返回当前会话的Goal安全投影。
- `POST /api/goal` 按 `action` 分派以下受限动作，响应只返回安全投影和受控错误码：
  - 规划与审批：`plan` 生成待审提案但不启动工程师；`replan` 只依据服务端 Goal 失败状态生成下一代待审提案；`approve_plan` 校验会话内提案绑定字段与 `generation` 后绑定合同，仍不启动执行。
  - 执行与批次：`start` 启动 Goal，存在提案时必须带已批准的 `proposal_id`；`start_engineer_batch` 只在已批准提案和活跃父运行下按 `task_ids` 派发工程师；`reconcile_engineer_batch` 只接受 `action` 与 `batch_id`，按当前父运行和子运行快照对账。
  - 工程师安全回执：子运行以 `blocked` 结束时，`SubagentReceipt` 保留 `RunResult.error_kind`；Web桥接层只把已知响应分类投影为受限的 `classification` 与 `error_code`，不输出原始拒答文本。批次对账仅把带有已知安全路由分类的 `blocked` 归一到账本既有的 `failed` 终态并投影父Goal安全暂停；无分类的 `blocked` 仍保持 `needs_reconciliation`，不猜测分类。独立进程只留下 terminal marker 时，子进程只保存白名单分类码，不保存原始错误文本；父进程提升 marker 时按批次全部已绑定子任务重新汇总受限失败分类（已有权威 receipt 的子任务仍参与汇总），写入受限批次 `outcome`，`recover` 在成功投影失败后停在安全暂停而不启动新 runner。旧账本中已失败但缺少 `outcome` 的批次只补写一次受限结果，不重开终态或改写子任务。`waiting_approval`、证据不足和无分类 `blocked` 继续走对账边界。
  - 会话与恢复：`checkpoint` 记录检查点和可选证据引用；`takeover`、`resume` 执行受控接管或恢复；`recover` 走持久恢复路径；`continue_after_reconciliation`（别名 `reconcile_goal`）要求 `confirmed=true` 与非空 `evidence`，只把任务重新入队，后续执行由显式 `recover` 触发。若 Goal 处于无 `pending_task_start` 的预算快照门禁对账态（`budget_snapshot_missing/incomplete/read_failed/commit_failed`、无 `pending_task_commit`、无失败分类），还必须提供 `budget_confirmed=true`，并通过 Goal 合同、任务代次、检查点引用、未知工具操作与工程师批次边界校验；成功后复用 `resume=false` 路径启动执行，不读取不完整预算快照。`rollback_handoff` 只在当前 Handoff 因确认协议失败进入对账态时，恢复上一份已经确认且可持久化回放的 Handoff，不处理 `MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER`、`INCOMPLETE_REASONING` 或 `TRANSPORT_ERROR`；`stop` 请求停止当前 Goal。
  - HTTP 状态：`start`、`start_engineer_batch` 成功返回 `202`，其余成功返回 `200`；`busy`、`replan_in_progress` 返回 `409`，动作参数、提案绑定、权限或状态校验失败返回 `400`。
- `GET /api/goal/events` 只推送Goal状态、检查点、接管、恢复和模型拒答分类事件，沿用普通SSE的游标与断线恢复参数。
- 普通 `GET /api/events` 仍推送完整会话事件。页面需要按事件的 `seq`、generation 和 `run_id` 过滤迟到事件。

Goal安全投影仍由`DurableGoalRunner`、Goal JSON和SQLite账本共同提供。Web `EventHub`会把UI/SSE事件写入现有`ui_events`并在会话重启后恢复最近有界尾部，因此Goal事件具备重启后的持久回放。跨进程接收依赖有界轮询，轮询间隔取 `EventHub._EXTERNAL_POLL_INTERVAL`，当前值为 `0.1` 秒；事件顺序以 SQLite 序号为准，服务端进程内仍是内存条件唤醒。这不等于跨文件 Goal JSON 与 SQLite 的原子提交，也不宣称跨文件事务。

`rollback_handoff` 以 SQLite 中该任务的 Goal 快照为权威输入，先核对 Goal、任务代次、Intent/Envelope 摘要、当前 Handoff 与恢复点绑定，再用 `commit_task_turn_with_goal_snapshot()` 对快照修订号、快照 SHA-256、任务状态和任务代次做精确 CAS。只有 CAS 成功后才刷新 `goal-state.json`、`goal.json` 和会话内安全投影；冲突或写失败不得先用内存或侧车改写状态。恢复只回退 Handoff、确认摘要、`phase`、`next_action`、`checkpoint_ref` 与 `reason`，持续保留计数、证据、Binary Grade、任务绑定和预算配置；最终 Goal 为 `paused`，任务状态回到 `running` 以匹配现有投影映射，`can_resume=true`。该动作不会调用 `_start_durable_goal()`、`recover_session()`、模型或工具，后续执行必须由显式恢复动作触发。JSON 文件始终是 SQLite 提交后的投影，不构成跨文件原子事务。

预算快照门禁（`budget_snapshot_missing`、`budget_snapshot_incomplete`、`budget_snapshot_read_failed`、`budget_snapshot_commit_failed`）进入 `needs_reconciliation` 时，Web 安全投影固定 `can_resume=false`，不得显示为可直接恢复，必须经显式对账或预算确认流程重新武装 Goal。该投影只决定对外可见的可恢复性，不替代运行器内的 fail-closed 预算检查。

宿主若要通过Web控制台装配确定性Goal验证器，可在构造`SessionManager`时显式注入`goal_verifier_factories`、`goal_verifier_registry`、`goal_verifier`、`goal_verifier_descriptor`以及对应的`engineer_batch_verifier*`参数。`SessionManager`会把这些能力原样转发给每个新建的`ChatSession`，并复用其严格校验、Rubric哈希绑定与失败闭锁逻辑。未显式传入注册表时，每个会话各自持有独立的`VerifierRegistry`；只有宿主主动传入同一个注册表实例时才会共享。验证器callable、工厂与注册表只在进程内存在，不写入会话索引、Goal JSON或SQLite快照，进程重启后需由宿主重新注入同一工厂集合。

Provider 返回的 `cache_read_tokens` 只表示上游报告的缓存读取量，不表示 OI 已获得可跨请求复用的 opaque cache handle。只有适配器明确支持并实际收到句柄，且 `provider_cache_binding_sha256` 与当前会话绑定的 Provider 逻辑身份、进程内配置修订、仅内存实例随机标识、规范化端点、协议、模型和适配器类型一致时，ContextHandoff 才允许走 `provider_cache`；否则统一使用 `replay_prefix` 或 `sparse_projection`，不得把缓存读取统计写成 OI 的 KV Cache 复用收益。该绑定不包含密钥，实例随机标识不进入Provider公开投影或配置文件，活跃句柄及其绑定也不会经 `to_dict()` 持久化。

## 会话与工作区

- 左侧栏列出所有会话；「+ 新会话」新建一个并切换过去；双击会话名可重命名。
- 每个会话在 `<workspace>/sessions/<id>/` 下有独立目录：
  - `journal/runtime.db`、`journal/events.jsonl`
  - 该会话里 `bash` / `read_file` / `write_file` 产生的所有文件
- 切换会话时，对话、事件流、工具沙箱一起切换；旧会话的 journal 不受影响。
- 索引在 `<workspace>/sessions/index.json`，重启后恢复。
- 会话项右侧的 ⧉ 按钮复制当前会话信息，按钮提示为“复制 session id / workspace / journal”。
  实际复制内容包含 `session`、`name`、`workspace`、`journal`、`status` 和 `messages` 六行；
  页头会话信息入口点击后复制同一内容，便于把现场发给排查方。

### Git 工作树元数据（只读）

`GET /api/worktree?session_id=<id>` 只读检查当前活动会话目录是否位于 Git 工作树，
并返回分支、HEAD 和已跟踪文件的 dirty 状态。这个端点不会创建 Git worktree、分支，
也不会执行任何 Git 写操作；它不能把普通会话目录变成 Git worktree。

成功响应会附带实际活动会话的 `session_id`，字段如下：

```json
{
  "session_id": "session-1",
  "available": true,
  "mode": "git",
  "branch": "main",
  "head": "0123456789abcdef0123456789abcdef01234567",
  "dirty": false
}
```

`mode` 只有三种值：`git` 表示已读取 Git 元数据，`directory` 表示普通目录（此时
`available=false`、`branch` 和 `head` 为空、`dirty=false`），`unavailable` 表示 Git
命令缺失、超时或元数据读取失败。`unavailable` 可带短 `reason`；未跟踪文件被排除，
不会单独把仓库标记为 dirty。请求的 `session_id` 与当前活动会话不一致时返回 HTTP 409
和 `code=session_mismatch`，响应只包含会话标识，不包含绝对路径。

## 供应商与模型

页头 ⚙ 打开配置面板。首次启动的供应商配置由 `SVIP_BASE_URL`、`SVIP_API_KEY`、`SVIP_MODEL_NAME` 提供，页面不展示或持久化凭据值：

- 左栏：供应商列表，可添加、切换、删除（默认供应商不可删）。
- 添加供应商时可选**API 格式**：
  - `OpenAI 兼容` → `POST /v1/chat/completions`
  - `Anthropic Messages` → `POST /v1/messages`，`tool_use` / `thinking`
    与内核的 `ToolCall` / `reasoning` 自动互转。
    依照 [Messages 用量定义](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)，
    总输入为未缓存输入、缓存读取与缓存写入之和。流式计数按字段取最后一次报告，
    缺少缓存读数时保留未知。TTFT 从请求开始计到首段非空文本、思考内容、工具名或参数增量。
    心跳和消息头不计入首段输出，非流式响应只记录总耗时。
- 右栏：检测连接、同步模型、按 provider 分组搜索。
- 模型行显示能力标签：👁 多模态、🧠 思考、🔧 工具；点击即切换当前模型。
- 切换模型会重新读取 `/v1/models`，同步上下文上限、输出上限、思考档位；
  当前档位不被新模型支持时保留当前值，并在切换结果中返回警告。

### 上下文窗口

默认按当前供应商和完整模型 ID 匹配目录。页头的 `ctx` 是生效窗口，
悬停可查看目录上报值和压缩预算。状态接口的 `context_window_tokens`、
`context_window_source` 和 `compact_budget_tokens` 分别记录这次选择的结果。
缺少有效窗口时，Web 会话回退到32000个token和16000个token的压缩预算。
切换供应商或模型会重新计算这两个值。

直接构造 `AgentRuntime(model, tools, messages)` 时，支持请求估算、上下文调用和
输出上限的适配器会使用已有的模型能力快照，缺失时由适配器的 `discover()` 获取。
已持有快照可传 `model_capabilities`，也可用 `context_window_tokens` 显式指定窗口。
显式窗口优先，未匹配到有效声明的裸 SDK 沿用原先无窗口限制的行为。
运行中切到备用模型时会重新匹配，旧模型的用量估计不会传给新模型。

默认压缩预算跟随生效窗口，自动压缩仍按预算的80%触发。
长会话需要控制输入量时可单独调低 `compact_budget_tokens`。
控制台对应参数为 `--context-window` 和 `--compact-budget`，
只设置压缩预算即可保留自动匹配。预算最多取生效窗口大小。

API Key 只保存在进程内存，`providers.json` 只存 id、名称、地址、当前模型与 `api_format`
（`openai` 或 `anthropic`）；重启后需要重新输入 Key（或通过 `OI_WEB_API_KEY`、`LLM_API_KEY` 提供）。

### `providers.json` 配置契约

`providers.json` 当前使用 `schema_version: 1`。文件的持久化顶层字段只有
`schema_version`、`active` 和 `providers`，其中 `active` 是当前 provider 的
`id`；每个 `providers` 条目只允许保存
`id`、`name`、`base_url`、`model` 和 `api_format`，其中 `api_format` 只能是
`openai` 或 `anthropic`。API Key 及运行时信息（`api_key`、`has_key`、
`api_key_hint`、`models`、`catalog`、`last_test` 等）不会写入文件。

没有 `schema_version` 的旧布局按版本 `0` 兼容读取，并在保存时规范化为当前版本
`1`。未知版本或损坏的 JSON 会安全回退到默认 provider；可识别布局中的无效
provider 条目会被跳过，若没有有效 provider 或 `active` 无效，也回退到默认
provider。这些情况不会触发猜测式或任意迁移，当前有效布局仍按上述白名单保存。

手工变更文件后重启 Web 控制台进程，再在 ⚙ 配置面板使用“检测连接”和“同步模型”
检查结果。重启后 API Key 需要在 Web 面板重新输入，或在启动进程的环境中提供
`OI_WEB_API_KEY` / `LLM_API_KEY`；Key 不应写入配置文件。

示例（占位地址和模型，不含密钥）：

```json
{
  "schema_version": 1,
  "active": "default",
  "providers": [
    {
      "id": "default",
      "name": "Example provider",
      "base_url": "https://api.example.invalid/v1",
      "model": "example-model",
      "api_format": "openai"
    }
  ]
}
```

## 思考强度

输入框右下角、发送键左侧用两个紧凑图标切换思考强度与模型；悬停图标可看到当前值。
思考强度支持 `auto/low/medium/high/xhigh/max`，通过 `POST /api/settings` 写入
适配器，下一轮请求体带 `reasoning_effort`。`auto` 表示不发送该字段。模型图标走
`POST /api/models/select` 切换当前模型。

`python harness/tools/cli.py` 启动时按 `--reasoning`、`OI_WEB_REASONING`、
`LLM_REASONING_EFFORT`、`max` 的顺序取值，并把结果写入当前会话；因此该入口完全未指定
思考强度时使用 `max`。直接运行 `python -m harness.tools.web_chat` 且未传 `--reasoning`
时保留适配器默认 `low`。`cli.py --prompt` 的一次性对话另用内联默认地址
真实实验不得使用本地端点作为默认 backbone。一次性运行也应沿用 `SVIP_*` 配置，并在证据中记录 Prompt profile 版本和哈希。

## 审批

- `python harness/tools/cli.py` 默认**全部允许**（`AllowAllPolicy`），工具直接执行，不弹审批。
- 需要审批时用 `python harness/tools/cli.py --approval` 启动：
  - 读工具（`read_file`、`list_dir`）直接放行。
  - 写/执行工具（`write_file`、`bash`）返回 `REQUIRE_APPROVAL`，运行停在
    `waiting_approval`，页面出现审批卡片。
- 「允许一次」执行这一条调用；「一直允许」把工具名加入会话级白名单，后续
  同类调用直接通过；「拒绝」只记录拒绝，不执行。
- 审批通过后内核只执行被批准的那一条调用，不会重放同批其他调用。

## worker（subagent 派生）

模型可调用 `subagent` 派生拥有独立会话记录的 worker。每个 worker 是一个独立
OS 进程，在控制台顶栏的目标选择器里作为独立节点列出。

```json
{"task": "回答 Python GIL 是什么", "label": "gil", "max_turns": 6}
```

- worker 有自己的消息历史、派生预算和独立 `cancel_event`，不能再派 worker。
- 选择器里每个 child 显示状态与运行时长；点开后本页的对话、轨迹、日志、状态
  都切到该 worker，运行中可单独「停止」。
- 停止是协作式的：子运行会在下一个轮次边界响应，正在进行的模型请求不会被抢占。
- worker 的 token 回冲父预算；attempts 使用子预算自己的配额。

## 轨迹

页首「轨迹」标签读取 `GET /api/trajectory?node=…`，复用
`tools.local_chat_trace.session_trajectory()` 的 journal 投影：按「运行 → Step
（一次模型请求及其工具）→ 工具行」展示状态、耗时、参数与输出预览。页面只渲染
投影，不解析聊天 DOM；运行中耗时未知时显示「—」，不虚构数字。轨迹与聊天共用
同一份事件账本，历史会话也能回看；选中 worker 时切换为该子会话的轨迹。

## 界面与 Markdown

- 深色主题，青色标记输出速度，紫色标记首字延迟和摘要。
- 助手输出按 Markdown 渲染（标题、列表、代码块、表格、引用、链接、行内代码）；
  原始 HTML 会转义，不会执行。
- 代码块右上角可复制；长代码横向滚动，工具输出纵向滚动。
- 会话栏与主区域构成两栏，会话栏分隔条可拖动，宽度记在 localStorage；其右缘有
  折叠按钮，折叠状态也记在 localStorage。
- 页面只保留「对话 / 轨迹 / 日志 / 状态」四个主视图；当前目标只在顶栏选择器中
  显示一次，不再在标签栏右侧重复。
- 聊天只在接近底部时自动跟随；离开底部后出现「回到底部」按钮。

## 队列与 Steer

- 空闲时 Enter 立即发送；运行中 Enter 把消息加入队列，队列没有上限。
- 运行中 Ctrl+Enter 把当前输入作为 Steer 注入下一次模型请求；输入框为空时
  Ctrl+Enter 把最后一条队列消息提升为 Steer。
- 队列条目可以「编辑」（先从队列取出并填回输入框，避免运行结束后被自动发送）
  或删除。
- 队列和 Steer 写入 journal 的 `session_inputs` 表：服务重启后未发送的条目会
  恢复；会话空闲且可继续时队列坞显示「继续」按钮，手动续跑。
- 按钮与会话状态联动：等待审批显示「待审批」，需要恢复显示「需先恢复」，需要
  对账显示「需先对账」；按钮禁用，悬停显示具体原因。重启后挂起的审批卡片也会
  重新加载。
- Steer 消息被消费时写入 journal，历史里作为普通 user 消息出现。

## 会话恢复与对账

- `interrupted` 或僵尸 `running`：页面顶部出现「会话已中断」，点「恢复会话」调用
  `reset_interrupted_session`；成功后会话回到 `idle`，队列的「继续」恢复可用。
- `needs_reconciliation`：顶部出现「需要人工对账」，点「打开对账」列出不确定的
  工具调用；选择「已完成 / 未执行」，填写证据并勾选确认，提交后写入 journal。
  全部对账完成后会话回到 `idle`。
- `waiting_approval`：由聊天里的审批卡片处理，队列按钮显示「待审批」。
- 恢复入口只调用内核已有的安全检查；`prepared`、已执行未提交等阻止状态会被
  拒绝并显示原因，不会静默改状态。

## 会话删除

会话项右侧的 × 会把该会话目录移到 `<workspace>/trash/`，并从 index 移除；
运行中的会话拒绝删除。删除最后一个会话时会自动新建一个。

## Journal

- 启用 `SQLiteRuntimeStore`，默认落在 `<workspace>/journal/`：
  - `runtime.db`：会话、运行、消息、事件、工具调用、审批请求（结构化）。
  - `events.jsonl`：每个 `RuntimeEvent` 一行的结构化镜像，便于 `jq`/`grep`。
- `.gitignore` 已排除 `_temp/web_chat*/`、`harness/tools/web_chat/state/` 与 `*.sqlite3*`。
- 重启服务会加载同一会话的历史消息；`:reset` 通过新建会话实现，旧运行保留可查。

## 工具

| 工具 | 作用 | 审批 |
|---|---|---|
| `bash` | 在工作区执行 shell 命令 | 需要 |
| `read_file` | 读取 UTF-8 文本 | 不需要 |
| `write_file` | 写入 UTF-8 文本（`expected_sha256` 可选） | 需要 |
| `list_dir` | 列目录 | 不需要 |

## 当前限制

1. 单用户、loopback 绑定；支持多会话，但不是生产服务。
2. 审批通过后只执行该条工具，不会自动继续模型对话；再发一条消息即可继续。
3. journal 与 `trash/` 都不自动清理；旧会话会持续累积。
4. 队列/Steer 会持久化，但会话处于 `interrupted` / `needs_reconciliation` 时
   队列暂停，需要先在顶部恢复或对账再续跑。
5. 恢复/对账沿用内核前置条件；`reset_interrupted_session` 拒绝的阻止状态
   （prepared、已执行未提交等）只显示原因，不自动降级处理。
