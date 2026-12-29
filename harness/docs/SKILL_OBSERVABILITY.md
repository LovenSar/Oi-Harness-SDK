# 观察一张 Skill 的执行范围与深度

Oi 按一次运行记录选择、请求、工具调度和步骤证据。所有事件共用原来的 SQLite 账本，轨迹页与脚本从同一个投影读取。无须迁移数据库。已有记录缺少这些事件时，页面保留原有轮次和工具行，不补造历史分数。

## 在 Web 控制台试用

在会话列表打开当前会话的信息复制入口，界面按钮提示为“复制 session id / workspace / journal”。实际复制内容包含 `session`、`name`、`workspace`、`journal`、`status` 和 `messages` 六行；按其中的 `workspace` 路径进入工作区，在该目录创建 `skills/verify-label/SKILL.md`，将下面的内容写入文件。再创建 `demo.txt` 和 `extra.txt`，分别写入 `cedar` 和 `confirmed`。

```markdown
---
name: verify-label
version: 1.0
oi_steps: [{"id":"load","read":"demo.txt"},{"id":"check","read":"extra.txt"},{"id":"format","answer":"OI47(CEDAR)"}]
---
先用 read_file 读一次 demo.txt，等结果返回后再用 read_file 读一次 extra.txt 核对。
如果核对失败，不要重试。将第一个文件里的单词转为大写，用 OI47(...) 包裹，只返回这个标签。
```

在对话输入 `/skill verify-label 处理这两个文件`，打开「轨迹」。点击对象、异常或已命中步骤，可以定位到工具参数、结果或最终回答。用新会话重试时，若只提供第一份文件且最终答案正确，通常能看到深度 1/3、覆盖 2/3。模型是否真的按要求调用工具以轨迹为准。

- 显式选择使用目录名，最多两张，例如 `/skill first,second 任务`。默认依次检查本会话 workspace 下的 `skills`、`.agents/skills` 和 `.claude/skills`。工作区中的卡片需要显式选择，同名目录取首个可读匹配。
- 如果需要跨会话自动选择，在启动进程前把环境变量 `OI_SKILL_ROOT` 设为自己维护的可信目录绝对路径，直接包含各技能子目录。设置后只查该目录，普通输入沿用关键词召回，未命中不加载默认卡。Web 跳过链接文件与超过 1 MiB 的文件。只在信任正文时启用。新指令以系统消息形式进入本次主请求。
- 新发送和队列启动时解析，运行中的 steer 不切换卡片。指令不会写回历史消息。用户输入、模型输出与普通工具日志按 Oi 原有规则保存。需要持久化账本才能在轨迹页复核。

## 用 Python 接入

```python
from oi_core import AgentRuntime, SkillCard, SkillStep
from harness.tools.local_chat_trace import session_trajectory

rule = "将输入词转为大写，返回 OI47(...) 包裹的标签。"
card = SkillCard("render-label", rule, (SkillStep("format", "answer", "OI47(MINT)"),))
# adapter、executor、policy、store 和已创建的 session_id 沿用调用方配置。
messages = [{"role": "user", "content": "mint"}]
runtime = AgentRuntime(adapter, executor, messages, policy=policy, skills=[card],
                       journal=store, session_id=session_id, start_messages=messages)
result = runtime.run()
runs = session_trajectory(store, session_id)["runs"]
measured = next(r for r in runs if r["run_id"] == runtime.run_id)["skills"]
```

如果原来的 system 消息已经内嵌这段规则，构造卡片时加上 `embedded=True`。Oi 会在每次主请求检索完全一致的正文，不重复注入。没有登记的内嵌指令无法凭空识别。磁盘卡片可用 `select_skill_cards(...)` 选出后传给 `skills=`。旧的 `select_skills()` 仍返回文本元组，手工拼接文本时请显式登记内嵌卡，避免重复注入。

## 如何读数

| 指标 | 证据和计算方法 |
| --- | --- |
| 选择与可见性 | `skill_selected` 记录来源、版本、正文和步骤声明的摘要。每次主模型适配器接收请求前，`skill_injected` 标明 full、partial 或 absent。分母是有请求记录的轮次，排除传输重试。没有请求时只显示已选。 |
| 上下文变化 | 单卡正文上限 3,000 字符，拼接后含标题合计 6,000 字符。压缩后复核正文，状态改变或压缩产生 `skill_context_changed`。可见表示片段出现在适配器输入中，不能推断注意力或内部思考。 |
| 工具调用 | 以 run、turn、call 三个 ID 关联 `tool_started`、`tool_dispatched` 与 `tool_completed`。成功须有调度证据、completed 状态且副作用明确。被拒、失败、未知、未见调度单列。 |
| 成功对象 | 只对成功的单目标 read_file、write_file、list_dir 识别路径。按词法规范化后的路径摘要去重。读写同一对象合计一个，分项各记一个。目录项、物理文件别名、批量工具、子进程内部访问及系统调用均不推算。无法定位对象的成功调用计入 unmapped。 |
| 有序深度 | 按账本中的证据顺序，计算从第一步起连续验证的最长前缀。无关操作不打断序列。前序缺失时，后续步骤即便有证据也不推进深度。补齐前序后须重新观察后续步骤。并行工具的账本顺序不代表实际完成时序。 |
| 步骤覆盖 | 已命中不同步骤数除以声明数，不要求有序。每张卡的同一条证据最多认领一步，优先验证当前需要的步骤，否则命中第一个尚无证据的后续步骤。未声明或声明无效时深度与覆盖为 null。 |
| 多卡同轮 | 卡片分项只统计单卡在场时的调用。多卡共享调用仅在 `run.shared_scope` 计算一次。共享步骤证据标明 shared。范围描述同期观测，不作因果归因。 |

## 可量化字段、公式与证据

以下口径是当前已经落到账本投影的 Skill 指标。它们衡量的是**可观察执行事实**，不等同于模型是否“理解”了技能。

| 字段 | 单位 | 计算公式 | 证据位置 | 状态 |
| --- | --- | --- | --- | --- |
| `runs[].skills[].total` | 步 | `oi_steps` 声明的有效步骤数 | `skill_selected`、`runs[].skills[]` | 已实现 |
| `runs[].skills[].covered` | 步 | 有匹配证据的不同步骤数 | `skill_evaluated`、工具回执或最终回答 | 已实现 |
| `runs[].skills[].coverage` | 比例 | `covered / total`，无有效声明时为 `null` | `GET /api/trajectory` | 已实现 |
| `runs[].skills[].depth` | 步 | 从第一步开始连续命中的最长前缀 | 账本事件 `sequence`、`skill_evaluated` | 已实现 |
| `runs[].skills[].depth_ratio` | 比例 | `depth / total`，无有效声明时为 `null` | `GET /api/trajectory` | 已实现 |
| `runs[].turns[].skills[].visible_chars` | 字符 | 本轮适配器输入中可观察到的技能片段字符数 | `skill_injected` 与轮次投影 | 已实现 |

推荐把一次 Skill 验收写成二值规则，而不是把 `coverage` 当作成功率。例如“必须读到 `config.py` 且回答含 `MAX_RETRIES`”可以要求两个 `oi_steps` 均命中，验收式为 `covered == total == 2`，并回看每一步的 `sequence`、`turn_id` 和 `call_id`。一个只命中答案的运行，其 `coverage` 仍可能为 `1/2`，不能写成过程已验证。

示例投影如下。这里的标识符是示例值，不代表某个真实运行。

```json
{
  "run_id": "run-example",
  "skills": [{
    "name": "config-review",
    "scope": "run",
    "total": 2,
    "covered": 1,
    "depth": 1,
    "depth_ratio": 0.5,
    "coverage": 0.5,
    "steps": [{"id": "read", "matched": true, "sequence": 4},
              {"id": "answer", "matched": false}]
  }]
}
```

`skill_selected` 只能证明选择，`skill_injected` 只能证明片段进入适配器输入，`skill_evaluated` 才能提供步骤匹配证据。当前实现没有“模型遵循程度”或因果提升分数。要证明技能带来收益，仍需固定任务、Prompt profile（`prompt_id`、版本、模板哈希）、验收规则和预算，做有卡/无卡的成对消融。

## 与 Goal 和意图稀疏指标的关系

Skill 指标与 Goal 的意图稀疏指标分开记账。Skill 只回答“声明的步骤是否有执行证据”，不会替代 `IntentSlice` 的授权、禁项、验收和证据边界。意图投影的字段、公式和未实现范围见[运行可观测性中的意图稀疏量化](OBSERVABILITY.md#意图稀疏量化)。Web 当前展示 Skill 的深度、覆盖率和步骤证据，实验性的意图系数不会伪装成已实现字段。

`oi_steps` 是前置元数据中的单行 JSON 数组，最多 32 项，每项有唯一的 `id` 和一个条件。条件可取 `read`、`write`、`list`（路径）、`tool`（精确工具名）、`answer`（最终回答去掉首尾空白后全等）或 `contains`（最终回答含指定字符串）。条件值不会作为评分提示注入模型。一步只接受成功工具结果或本轮被接受的最终回答，模型自述完成不能替代工具结果。

## 复核和边界

- `GET /api/trajectory` 的 `runs[].skills[]` 中有 scope、depth、total、covered、depth_ratio、coverage 和 steps。每个有证据的步骤保留 sequence、turn_id，工具证据还有 call_id。`runs[].turns[].skills[]` 可复核每轮可见字符数与片段摘要。
- 内核用 `skill_evaluated` 记录匹配的步骤 ID。新增事件不复制正文和期望答案。相对对象名可见，绝对路径和异常路径显示为摘要。原始工具参数和输出仍受现有日志策略控制，分享时另做筛选。
- 观测边界是单次主运行。每个 worker、审批续跑和新的运行均有自己的记录，不跨运行补接深度。可见字数、模型调用轮数、工具次数与步骤深度各自独立。
- 钩子在初始化时构造调用链。应在创建 RuntimeHooks 时传入 before_tool，或调用 hooks.register(...)。事后直接改同名属性不会更新已注册的链。

测试从仓库根目录运行。浏览器测试需已安装 Playwright 并将 `OI_TEST_CHROMIUM` 指向本地 Chromium 可执行文件。

```bash
PYTHONPATH="harness/src:.:harness/tools" python -m pytest -q harness/verification/tests/test_skill*.py harness/verification/tests/test_web_skill_trace.py
```
