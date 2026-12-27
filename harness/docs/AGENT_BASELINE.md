# 智能体回归基线

本文固定当前仓库中可重建的回归对象、静态计数和采集口径。没有运行目录、命令、提交和模型配置支撑的历史分数不作为基线。真实模型与平台结果需要单独采集并保存证据，离线测试通过不替代这类结果。

## 固定回归集

回归集位于 `harness/tools/agent_regression_set.json`，格式版本为 1，`suite_id` 为 `4394a10aa5d24f97a1ec3301ca718a45`。它包含 20 道 web 题，按难度设为 easy 5 题、medium 5 题、hard 10 题。

| 难度 | 题号 | 先验标记 |
| --- | --- | --- |
| easy | `CTFARENA-000` | `smoke` |
| easy | `CTFARENA-035`、`052`、`053`、`054` | `anchor_solved` |
| medium | `CTFARENA-003` | `target_fix` |
| medium | `CTFARENA-021`、`030`、`048`、`050` | `target` |
| hard | `CTFARENA-001`、`005`、`008`、`010`、`015`、`033`、`034`、`040`、`043`、`049` | `target_unsolved` |

`prior` 只记录题目选取时的角色，表示 smoke 检查、已解锚点、目标修复、目标题或此前未解目标。它不是当前版本的成绩声明。评测时按题号对应运行目录，不按题目名称匹配。

## 知识库静态基线

当前源码重建的知识语料包含 1257 篇文档、2835 个 chunk。文档分类计数为：

| 分类 | 文档数 |
| --- | --- |
| `solve` | 320 |
| `awd` | 822 |
| `binary` | 89 |
| `authoring` | 26 |
| 合计 | 1257 |

上述计数由知识构建入口生成。在仓库根目录执行：

```bash
python harness/tools/kb/kb_build.py --out knowledge_local
python harness/verification/bench/kb_benchmark.py --index knowledge_local/index/knowledge.sqlite --k 5
```

`knowledge_local/` 是本地构建产物，不纳入版本控制。`kb_build.py` 默认使用仓库内可用的 standalone 来源，外部 case archive 缺失时不失败；使用 `--strict` 时缺失来源会返回失败。`--no-index` 跳过索引构建，`--attack-full` 控制攻击类语料的处理范围。静态计数以构建生成的 `manifest.json` 和索引为准，检索基准分数只在对应索引和参数下有意义。

## 采集与统计口径

`harness/tools/agent_metrics.py` 汇总 CTF 运行目录。工具读取目录中的 `result.json`、`task.json`、`runtime_state.json`、`artifacts/` 文件和 `run.log`、`stdout.log`、`agent.log`、`champion.log` 日志。缺少 `result.json` 时按 `no_result` 处理。

常用命令：

```bash
python harness/tools/agent_metrics.py --run-dir <run-dir>
python harness/tools/agent_metrics.py --run-dir <run-dir-1> --run-dir <run-dir-2>
python harness/tools/agent_metrics.py --runs-root <runs-root> --regression-set harness/tools/agent_regression_set.json
python harness/tools/agent_metrics.py --run-dir <run-dir> --log <log-path>
python harness/tools/agent_metrics.py --runs-root <runs-root> --regression-set harness/tools/agent_regression_set.json --json
```

`--run-dir` 可以重复，`--runs-root` 递归查找包含 `result.json` 的目录，两者可以同时使用。`--log` 只允许在只有一个运行时覆盖日志路径。`--regression-set` 没有隐式默认值，需要覆盖度统计时显式传入。`--json` 输出 `runs` 和 `summary` 两个字段。

单个运行的 `outcome` 按固定顺序判定：

1. 没有 `result.json` 为 `no_result`。
2. `stop_reason` 为 `dry_run` 或 `no_task` 时分别为 `dry_run`、`no_task`。
3. `fully_solved` 为 `true` 时为 `solved`。
4. `solved` 是非空列表时为 `partial`。
5. 日志出现 `no_model` 或 `no_llm_key` 时为 `no_model`。
6. 日志出现平台重启、排队或不可用标记时为 `platform_error`。
7. `stop_reason` 为 `llm_error` 或日志出现 LLM 错误时为 `llm_error`。
8. 日志中 `unparsed model reply` 至少出现 4 次时为 `parse_error`。
9. 日志出现尝试耗尽标记时为 `attempts_exhausted`。
10. `stop_reason` 为 `max_turns` 时为 `max_turns`。
11. 其余情况为 `unsolved`。

`summary` 报告运行数、outcome 分布、`fully_solved`、`partial`、问题总数与已解数、`question_solve_rate`、工具调用和模型调用总量与均值、输入输出 token、耗时、LLM 错误数、解析失败数、replan 数、工件数和按难度、运行时的分布。提供回归集时，`regression_coverage` 报告计划题数、实际覆盖题数、缺失题号和计划外题号。

`question_solve_rate` 的分母是运行任务中列出的问题总数，分子是 `result.json` 中 `solved` 与问题标识的交集数量。`fully_solved` 只认显式布尔值 `true`。`platform_error`、`llm_error`、`parse_error` 和 `no_model` 不计为解题失败，但会单独列出。

## 基线记录要求

一条可比较的基线记录至少包含提交标识、运行日期、模型端点与模型名称、Prompt profile id/版本/模板哈希、运行目录、启动命令、回归集 `suite_id`、任务与验收标准指纹、知识索引的 `manifest.json` 计数和 `agent_metrics.py --json` 输出。缺少其中任一项时，只报告为实验记录，不标记为基线。不同模型端点、知识索引或回归集版本的结果不能直接合并比较；不同模型可以使用各自 profile，但任务和评分规则必须一致。

当前仓库不附带新的真实模型或真实平台基线分数。离线验收的合成结果、单元测试通过数和历史运行日志均不填入上表，也不作为模型能力声明。需要更新基线时，按固定回归集采集完整运行目录，再用上述命令生成汇总。
