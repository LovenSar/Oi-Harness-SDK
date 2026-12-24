# 附录B　工具清单

查工具时，先确认当前运行从哪儿获得规格。通用注册表有9项，`sources` 快照模式有2项。两张表对应不同装配方式，不能相加得出某次会话有11个可用工具。领域适配器还可以提供自己的规格和执行器。

## B.1 通用注册表

以下各行按 [`TOOL_SPECS` 的登记顺序](../../harness/src/oi_core/tools/_core.py#L317)列出。表内能力取自规格。若入口配置了按工具名覆盖的能力映射，要进一步查[实际策略](../../harness/src/oi_core/policy/_core.py#L135)。效果列的 `unknown` 是规格默认值，不能据此认定动作没有副作用。

| 工具与输入契约 | 用途 | 主要输入 | 声明能力 | 效果 |
|---|---|---|---|---|
| [`bash`](../../harness/src/oi_core/tools/_core.py#L146) | 运行单条命令 | 必填 `command`，可选 `timeout`、`label`、`description` | `shell.exec` | `unknown` |
| [`bash_batch`](../../harness/src/oi_core/tools/_core.py#L113) | 批量运行命令 | 必填 `commands`，可选 `timeout`、`max_parallel` | `shell.exec` | `unknown` |
| [`read_file`](../../harness/src/oi_core/tools/_core.py#L160) | 读取一个文件 | 必填 `path`，可选 `max_chars` | `filesystem.read` | `read` |
| [`read_files`](../../harness/src/oi_core/tools/_core.py#L133) | 一次请求多个文件 | 必填 `paths`，可选 `max_chars` | `filesystem.read` | `read` |
| [`write_file`](../../harness/src/oi_core/tools/_core.py#L166) | 按预期的原文件状态写入 | 必填 `path`、`content`、`expected_sha256` | `filesystem.write` | `write` |
| [`browser`](../../harness/src/oi_core/tools/_core.py#L215) | 浏览器操作 | `action` 决定还需提供哪些字段，见下表 | `browser.control`、`network.outbound` | `unknown` |
| [`oob`](../../harness/src/oi_core/tools/_core.py#L234) | 带外通道查询接口 | 可选 `action`，具体含义由执行器定义 | `network.oob` | `read` |
| [`mcp`](../../harness/src/oi_core/tools/_core.py#L239) | 请求已注册的 MCP 工具 | 必填 `name`，可选 `arguments` | `mcp.invoke` | `unknown` |
| [`send_message`](../../harness/src/oi_core/tools/_core.py#L247) | 向指定接收方发送消息 | 必填 `to`、`text`，可选 `kind` | `mailbox.send` | `write` |

### 浏览器操作的关联字段

[`BROWSER_FIELDS`](../../harness/src/oi_core/tools/_core.py#L352) 给出每项操作需要的文本字段。[`_check_browser_action`](../../harness/src/oi_core/tools/_core.py#L559) 在省略 `action` 时按 `navigate` 校验，所以仍需要提供 `url`。

| `action` | 关联字段 |
|---|---|
| `navigate` | `url` |
| `text` | 无 |
| `click` | `selector` |
| `fill` | `selector`、`value` |
| `eval` | `script` |

### 同样叫“批量”，限制在哪一层

- `read_files` 的参数可以包含1至20个路径。这里的 `max_chars` 按单个文件计，取值为1至100000的整数。单文件 `read_file` 有独立的[历史输入兼容处理](../../harness/src/oi_core/tools/_core.py#L89)。
- `bash_batch` 一次接受1至8条命令，`max_parallel` 可取1至8。它约束一次工具内部的工作。运行时的 [`max_parallel_tools`](../../harness/src/oi_core/engine/runtime.py#L462) 则限制一组工具调用的并行度。
- [工具规格](../../harness/src/oi_core/tools/_core.py#L269)还有独立的 `max_output_chars`。通用表里两项批量工具各为16000字符，其他七项沿用8000字符。超长结果的处理见 [`_bound_tool_output`](../../harness/src/oi_core/engine/tools.py#L620)。发出读取请求的长度与模型最终看到的长度可能不同。

若要核对模型实际收到哪些字段说明，参看[参数投影与运行时边界测试](../../harness/verification/tests/test_tool_call_validation.py#L609)。同一文件还提供[九个工具的最小合法输入](../../harness/verification/tests/test_tool_call_validation.py#L591)。这些测试只验证输入，不能当作工具已经在某个环境执行成功的证据。

## B.2 授权文本快照

传入 `sources` 后，[运行时构造器](../../harness/src/oi_core/engine/runtime.py#L550)使用 [`evidence.SPECS`](../../harness/src/oi_core/evidence.py#L52) 和 `SourceReview`。两项工具均要求 `filesystem.read`，声明只读、允许并行、效果为读取、可安全重试。

| 工具与执行位置 | 必填参数 | 可选参数 | 结果的读法 |
|---|---|---|---|
| [`search_source`](../../harness/src/oi_core/evidence.py#L120) | `query` | `path`、`page` | 多个字面词用竖线分隔，忽略大小写，每页20条。命中行只保留预览 |
| [`read_lines`](../../harness/src/oi_core/evidence.py#L135) | `path`、`start`、`end` | `repeat` | 行号从1开始，包含两端。检查续读提示、已展示行及长行截断标记 |

以 `config.py` 第一行的 `MAX_RETRIES = 3` 为例，知道行号就可以直接请求读取。若只知道变量名，先用搜索定位，再取对应行。搜到变量名还不足以建立[可引用的读取记录](../../harness/src/oi_core/evidence.py#L245)。

## B.3 从工具名查到本次能否执行

| 遇到的问题 | 先查哪里 |
|---|---|
| 同一工具有不同叫法 | [主名和别名解析](../../harness/src/oi_core/tools/_core.py#L711)优先查主名，再按注册顺序查别名 |
| 规格存在，模型没有看到 | 入口传给模型的规格，以及采用延迟发现时的[已公开集合](../../harness/src/oi_core/tools/_core.py#L806) |
| 参数齐全，调用仍被拒绝 | [工具预检](../../harness/src/oi_core/engine/tools.py#L159)与[能力策略](../../harness/src/oi_core/policy/_core.py#L135)。通用路径未传策略时，运行时[默认能力集合为空](../../harness/src/oi_core/engine/runtime.py#L775) |
| 已获准，仍未实际执行 | 同批是否有[等待审批的调用](../../harness/src/oi_core/engine/tools.py#L721)，以及执行前是否被取消、钩子阻止或授权复查拦下 |

继续阅读 [第3章　工具调用与批量执行](../第一部分-基础篇/03-工具调用与批量执行.md) 或 [第4章　权限检查与审批](../第一部分-基础篇/04-权限检查与审批.md)。

[附录A　源码导航地图](A-源码导航地图.md) · [返回目录](../README.md) · [附录C　运行参数速查表](C-运行参数速查表.md)
