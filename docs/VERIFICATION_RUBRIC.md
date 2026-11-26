# 验证规格：真模型冒烟与 2000 轮崩溃注入

本文件是验收清单，不是设计文档。所有验收项均为 Binary：1 通过，0 不通过。任一项 0，整步不通过。

## 0. 前提

- 仓库 `C:\work\Oi-CTF-Harness`，基线 HEAD `6012840`，atoms 390 passed。
- 真模型端点 `http://127.0.0.1:3425/v1`，模型 `group/auto-balance`。端点不可用时本步直接中止并报原文，不许回落到假模型冒充。
- 高效性不在本规格内。耗时、DB 大小只作为观察记录，不作为通过条件（DB 大小一项例外，见 C10）。
- 两套脚本都不进 CI 主路径，手动触发。

## 1. 第一步：真模型冒烟（SMOKE）

### 1.1 场景

工作区放一个 `secret.txt`，内容是一行已知字符串。任务指令固定为：读取 `secret.txt`，把文件内容原样作为最终答复。

预期路径：一次请求 → 模型发起 1 次 `read_file` 工具调用 → 工具执行 → 结果回填 → 第二次请求 → 模型给出最终答复 → run 终态 COMPLETED。

### 1.2 验收项

| 编号 | 验收项 | 判据 |
|---|---|---|
| S1 | 首次请求 HTTP 200 | 非 200 直接判 0，记录状态码与响应体前 500 字符 |
| S2 | `tool_calls` 能解析出 1 个调用 | name 必须是 `read_file`，arguments 能反序列化为 dict |
| S3 | 工具真的执行了 | `tool_invocations` 落 1 条，状态 `completed`，side_effect 非 unknown |
| S4 | 结果回填进第二次请求 | 第二次请求的 messages 里能找到 `[tool_result call_id=...]`，且含文件内容 |
| S5 | 终态正确 | `RunStatus.COMPLETED`，不得是 PROTOCOL_ERROR / MODEL_ERROR / BUDGET_EXCEEDED |
| S6 | usage 解析成功 | input_tokens 与 output_tokens 都非 None 且 > 0。任一为 None 判 0 并记录原始 usage 字段 |
| S7 | 账面与实际一致 | usage 可用时，`budget.tokens_used` 与 usage 累加值之差必须为 0。usage 缺失时本项判 0 |
| S8 | assistant 最终答复非空 | 且包含 `secret.txt` 的原文 |
| S9 | 事件序列完整 | 至少包含 run_started / model_request / tool_batch / run_finished 四类，顺序正确 |
| S10 | 连跑 3 次都成功 | 3/3 通过才算 1。任一失败即 0，记录失败那次的原始响应 |

### 1.3 术语映射（S3、S9 判定口径）

S3 的「状态 `completed`」按意图判定：工具结果成功落账即判 1。库内实际词汇如下，字面读法会让 S3 永远为 0，故不采用。

| 规格用词 | 库内实际 |
|---|---|
| 状态 `completed` | `tool_invocations.state` ∈ {`executed`, `result_committed`} **且** `result_json.status` = `completed` |
| `side_effect` 非 unknown | `result_json.side_effect_unknown` = `false` |

`tool_invocations.state` 是状态机（`prepared` → `executed` → `result_committed`），不产出字面 `completed`。

S9 的四类事件名对应：`run_started` = `run_started`；`model_request` = `model_started`；`tool_batch` = `tool_started` / `tool_completed`；`run_finished` = `run_finished`。

### 1.4 判 0 情形

- 用 mock 或本地假 HTTP 服务替代真端点。
- 把模型返回写死成 fixture。
- 工具调用没发生，靠模型直接编出文件内容（必须能从 `tool_invocations` 看到真实执行）。
- 跳过 S4，只断言终态。

## 2. 第二步：2000 轮崩溃注入（SOAK）

### 2.1 驱动器约束

- 假模型（确定性，同输入同输出），真 SQLite（WAL + `synchronous=FULL`），真工具（写计数器文件）。
- driver 必须跑在**独立子进程**里。父进程按计划用 `taskkill /F /PID` 强杀，不许用 try/except、`os._exit` 自造退出、异常注入来模拟崩溃。
- 轮数 2000，每轮固定 1 次工具调用，工具返回固定 200 字符。
- 崩溃注入 67 次，约每 30 轮一次，随机种子写死在脚本里并记录。
- 崩溃点四类，每类不少于 15 次：
  - A 模型响应落盘前
  - B 模型响应落盘后、工具执行前
  - C 工具执行中途（副作用可能已发生）
  - D 工具结果落盘后、下一轮请求前
- 每次杀进程后重启 driver，从 checkpoint 续跑，不重建库、不清表。

### 2.2 验收项

| 编号 | 验收项 | 判据 |
|---|---|---|
| C1 | 2000 轮跑完 | 最终状态 COMPLETED，turn 计数到 2000 |
| C2 | 实测崩溃次数 = 计划 | 67 ± 2，父进程日志逐次记录 PID 与轮次 |
| C3 | 每次崩溃都恢复成功 | 恢复成功次数 / 崩溃次数 = 100%，不允许"跳过某次" |
| C4 | 从 checkpoint 续跑 | 重启后 turn 与崩溃前一致或 +1，不回到 0 |
| C5 | 位置不越界 | 任意时刻 `message_position ≤ messages 表中该会话已落盘条数` |
| C6 | 位置单调 | 跨重启单调不减，无回退 |
| C7 | 无 prepared 残留 | 重启后不存在仍处 `prepared` 的调用；要么转 `not_started` 要么已完成 |
| C8 | 工具不重复执行 | 计数器文件行数 = 唯一 call_id 数，重复执行判 0 |
| C9 | 预算单调 | `tokens_used` 单调不减，重启后不归零 |
| C10 | 库大小合理 | 结束时 DB ≤ 20MB。超出只记录为观察项，不判 0，但必须在报告里写实际值 |
| C11 | 无永久对账态 | 恢复后不得停在 `needs_reconciliation` 直到结束；每次要么续上要么进入明确终态 |
| C12 | 归档区间不重叠 | 期间触发的归档，主键无重复，热表与归档不同时存在同一条 |
| C13 | 库完整性 | 结束时 `PRAGMA integrity_check` 返回 `ok` |
| C14 | 恢复有留痕 | 每次恢复在 events 里有对应记录，无静默吞异常 |

### 2.3 判 0 情形

- 用 try/except 或注入异常替代真实进程被杀。
- 崩溃后重建数据库或清表再跑，而不是续跑。
- 只跑 200 轮、或用 2000 轮但只有个位数崩溃，然后声称通过。
- 某项失败后修改阈值或断言使其变绿。
- 关掉 fsync、改 `synchronous=OFF` 来"提高稳定性"。
- 把 `needs_reconciliation` 直接映射成 COMPLETED 来满足 C1。

## 3. 交付物

- `tests/e2e/smoke_real_model.py`：真模型冒烟，可独立运行，输出 JSON 结果。
- `tests/e2e/soak_driver.py`：单次运行的 driver，接受 `--run-dir` 与 `--rounds`。
- `tests/e2e/soak_crash.py`：父进程编排器，负责杀进程、重启、统计。
- `tests/e2e/report.md`：两项的实测结果、原始数字、失败项原因。
- `docs/工作纪要.md` 增一节 3.21，记录结论与遗留。
- 原始产物（每次崩溃的 PID、轮次、恢复耗时、DB 大小序列）放 `_temp/soak-<时间戳>/`，不入库。

## 4. 报告格式

每项给：编号、判据、实测值、判 1/0、证据位置（文件行号或日志片段）。禁止只写"通过"。

结论必须回答三个问题：
1. 真模型这条链，哪一环第一次就错了？
2. 67 次崩溃，有没有一次没恢复回来？是哪一类崩溃点？
3. 2000 轮之后，位置、预算、调用账三者还对得上吗？
