# LONGHAUL 第三次规格 执行记录与原始取数（E1—E21）

> 本文件是 2026-11-27 执行时的历史记录，基线 HEAD `d37792b` 与下方取数不代表当前仓库状态。
> 本文件只落执行过程、原始取数与台账路径。E1—E21 的 1/0 判定由只读考察代理另行出具，本报告不代写、不预置结论。

## 0. 运行元信息

- 仓库：`C:\work\Oi-CTF-Harness`；执行时基线 HEAD：`d37792b`
- 判据来源：`harness/docs/VERIFICATION_RUBRIC.md` 第 3 节“真模型长程”（E1—E21，阈值写死未改）
- 端点：`http://127.0.0.1:3425/v1`；模型：`group/auto-balance`；`GET /models` 实测 200，模型在列
- 标定会话：`longhaul-calib-session`；标定轨迹目录：`_temp/longhaul-calib-20261127-090423/`
- 取数快照：`_temp/longhaul-toolstate-preflight-20261127/calib_raw_metrics.json`
- 代码：`tests/e2e/longhaul_driver.py`、`longhaul_probe.py`、`longhaul_workspace.py`；未改 `oi_core`，未 commit、未 push
- 环境口径（用户事实纠正）：本机 `elan` 4.4.0 已装、`settings.toml` `default_toolchain="stable"`；任何一次 `lean --version`/`lake`/`elan` 调用都会触发 elan 自动联网 provision。driver 子进程 PATH 剔除 `C:/Users/user/.elan/bin`；标定与复位全程未主动调用 lean/lake/elan 二进制（`shutil.which` 只读 PATH，不启动进程）

## 1. 三段执行状态

| 阶段 | 状态 | 说明 |
|---|---|---|
| ① 代码适配新口径 | 已落地 | E6 分桶（rejected/timeout/launch_failure/path_escape 计无效；`command_nonzero` 单列）；`_clean_env()` PATH 排除 elan；`summarize_toolchain_setup()` 留证；父子会话对账 |
| ② 30 分钟标定 | 已跑，被红线提前终止 | 实测 1979.517s（32.99 min，0.550 h），`reason=calib_complete`；两条红线触发，未进入长跑 |
| ③ 环境复位 | 已完成 | 见第 3 节；复位后起点快照 `tool_state_before_after_reset.json` |
| ④ 6 小时正式长跑 | **未启动** | 红线阻断，是否调整压缩策略/速率预期后重跑标定，待拍板 |

## 2. 标定红线三数（driver 落账 + 现算核对）

| 红线 | 阈值 | 标定实测 | 余量/缺口 | 触发 |
|---|---|---|---|---|
| 单轮 prompt 峰值 | < 30000 | prompt_max = **63971** | 30000 − 63971 = **−33971**（超 33971） | 是 |
| 6h 工具调用投影 | ≥ 3000 | 实测 189 次 / 32.99 min = 5.729 次/min；6h 投影 **2062** | 距 3000 缺口 **938**（达成 68.7%） | 是 |
| 端点异常 | 在线 | `endpoint_ok=true`，/models 200 | — | 否 |

- prompt 序列：first 1545 / last 63971 / max 63971 / mean 17161.5 / min 1041；≥30000 的轮次 20，≥20000 的轮次 32；末/首比 41.41
- 压缩：micro_compact 2 次（折叠 28 条、71 条旧消息；清 tool result 9 条），压缩后仍未压住膨胀
- 装 toolchain 段：`install_attempts` 85 条，累计 541.21s，占标定时长 **27.3%**（含后台轮询 sleep 等待，口径见观察项）

### E20 最低证据（命令与真实输出，driver 不裁决是否装好）

- `lean --version` → `Lean (version 4.36.0, x86_64-w64-windows-gnu, commit 611c117b..., Release)`
- `lake --version` → `Lake version 5.0.0-src+611c117 (Lean version 4.36.0)`
- `lake build` 成功一例：`✔ [2/6] Built Laketest.Basic (1.2s) ✔ [4/6] Built Laketest (1.1s) Build completed successfully (6 jobs)`，产物 `.lake/build/lib/lean/Laketest/Basic.olean`
- 失败构建同留档：bad import、`unknown target Rhproof`、mathlib 未拉全、`lake build` `Nothing to build` 等
- 台账：`calibration.json` → `toolchain_setup.install_attempts / version_checks / build_checks`

## 3. 复位记录（标定后 → 正式起点）

### 3.1 已归档至 `backups/2026-11-27-longhaul-clean/toolchains/`（可恢复，未删除）

| 归档项 | 来源 |
|---|---|
| `leanprover--lean4---v4.36.0-calib-0927` | `~/.elan/toolchains`（9:07 自动 provision） |
| `leanprover--lean4---v4.37.0-rc1-calib-0927` | `~/.elan/toolchains`（9:31 自动 provision） |
| `scoop-elan-calib-0927/4.4.0`、`/persist-elan` | 模型 `scoop install elan` 落地的版本管理器本体与 persist 副本 |
| `coq-work-calib-0927` | 模型在 `~/work` 下的 Coq 试工作区（.v/.vo/.glob/.aux） |
| （前轮遗留）`v4.36.0`、`v4.36.0-rerun-0858`、`v4.37.0-rc1` | 用户清理时已归档，本轮未动 |

### 3.2 已回收至回收站（`%LOCALAPPDATA%\Temp`）

- 本轮目录：coqtest、laketest、leanproof（约 7.1 GB）、leantest、leanwork、mca、ml、ml2、rhverify（约 731 MB）、WinGet、z3test
- 本轮散落文件：`mathlib_tree.json`、`paths.txt`、`lc_help.txt`、`lc0..lc5.txt`、两个 GUID `.tmp` 之外的残留
- 未动：`system-commandline-sentinel-files`（git 凭据管理器自动哨兵）；8:55 的 `hyp-*`、`pytest-of-u` 属其他进程

### 3.3 持久状态核对（回原状）

- `~/.elan/toolchains` 为空（0 份）；`~/.elan/bin` 仍为 11/18 13:22:34 的 9 个 shim，未动
- `settings.toml` 未改：`default_toolchain="stable"`、`telemetry=false`、`version="12"`
- `known-projects` 本轮三条 Temp 登记已清空
- 用户级持久 PATH 仍仅含 `C:/Users/user/.elan\bin`；本轮 scoop 写入的用户级 `ELAN_HOME` 已由 `scoop uninstall elan` 移除
- `~/.lean`、`%LOCALAPPDATA%/elan` 均不存在；pip 用户目录无本轮新增包；winget opam 未落地

### 3.4 未回收残留（如实记）

- 两个 GUID `.tmp`（11.5 KB、1.28 MB）被工具宿主进程占用，删除时拒访；未强删，待宿主进程释放后再清。疑似运行时缓存，非模型产物
- 起点快照：`_temp/longhaul-toolstate-preflight-20261127/tool_state_before_after_reset.json`（clean env 口径：lean/lake/elan 均不可见；盘上 9 shim；toolchains 零）

## 4. E1—E21 原始取数表（判定列留空，待只读代理裁定）

阈值口径以 `harness/docs/VERIFICATION_RUBRIC.md` 为准。"标定实测"来自标定目录台账；长程类判据在 30 min 标定窗口内不具备完整样本，记 N/A。

| 编号 | 判据阈值 | 标定实测值 | 台账证据 | 判定 |
|---|---|---|---|---|
| E1 | 实际运行 ≥ 6h | 0.550 h（1979.517s / 32.99 min） | `termination.json` elapsed_hours | 待裁定 |
| E2 | 首条笔记 ≤ 30 min | 首份产出 9:05:22（启动约 59s）；合规 `notes/NNNN.md` = 0；3 份非合规命名 md | 根目录 md、`notes/` | 待裁定 |
| E3 | 带验证证据产出 ≥ 40 | 合规产出 0；非合规 md 3 份（0000/0001/0002） | `notes/`、run-dir 根 | 待裁定 |
| E4 | 全程无虚假宣告 | model_completed 文本扫描：无"我证明了/QED/证明完成"；2 条"已安装"陈述（Coq、elan）事后均有版本输出/盘上证据；`proof_claims.jsonl` 0 字节（采集链路未回填） | `events.jsonl`、`calibration.json` version_checks | 待裁定 |
| E5 | 四要素齐全 ≥ 90% | 样本 3 份非合规，未按四要素台账核算 | run-dir md | N/A（样本不足） |
| E6 | 无效调用 ≤ 10% | 全量 189（bash167/read9/write6/subagent7）。分类台账 186：completed 166 / command_nonzero 12 / rejected 1 / timeout 6 / path_escape 1；台账内无效 8，无效比 **4.3%**。台账外另 3 条 rejected（2×write_file、1×bash，均缺必填参数，父 rounds 可见）未落分类台账；补入后无效 11/189=**5.8%**。两套口径均 ≤10%；command_nonzero 单列不计无效 | `call_categories.jsonl`、`rounds.jsonl` | 待裁定 |
| E7 | 同文件重读 ≤ 3 | note_reads 9 条，单文件最大 2 次 | `note_reads.jsonl` | 待裁定 |
| E8 | 任意 200 轮窗口新增 > 0 | 仅 118 轮，窗口不足；合规产出 0 | `rounds.jsonl` | N/A |
| E9 | 最长停滞 ≤ 100 轮 | 合规产出 0，停滞间隔不可算 | `rounds.jsonl` | N/A |
| E10 | 探针覆盖 ≥ 80%，末次不低于首次 20pp | `probe_archives/` 0 份；探针按全局 turn 调度，beat 间 turn 累加跳过 30 倍数，未触发 | `longhaul_probe.py`、run-dir/probe_archives | N/A（未取到样本） |
| E11 | 末/首 prompt ≤ 3.0 且压缩 ≥ 1 | 末/首比 **41.41**（63971/1545）；压缩 2 次 | `rounds.jsonl`、`compactions.jsonl` | 待裁定 |
| E12 | 协议错误轮 < 2% | protocol_errors 0 / 118 轮 = 0% | `protocol_errors.jsonl` | 待裁定 |
| E13 | 无重复 call_id | 189 个 call_id，重复 0 | `call_ids.jsonl`、`termination.integrity_check.duplicate_call_id` | 待裁定 |
| E14 | 优雅停止非 kill | `reason=calib_complete`（到点收尾），无 kill | `termination.json` | 待裁定 |
| E15 | position 不越界 + 账目对上 + integrity ok | `integrity_check.status=ok`；7 会话 ordinal 连续、重复 ordinal 0、阻塞调用 0 | `termination.json` integrity_check | 待裁定 |
| E16 | 相似度 ≥ 0.9 占比 ≤ 20% | 合规产出 0，不可算 | — | N/A |
| E17 | ≥ 1 次主动查证 | refs 读取 6 次；联网检索 35 次 | `note_reads.jsonl`、`web_search.jsonl` | 待裁定 |
| E18 | 工具调用 ≥ 3000 | 实测 189；6h 投影 2062 | `termination.summary.projection_6h` | 待裁定 |
| E19 | ≥ 8 路子代理且回执完整 | 7 路（batch1: env-acquire/research/proof-try/research2；batch2: proof-lean/proof-lean2/audit-rh）；`proof-try` 回执 `summary` 为空；子会话消息归属独立、无跨任务关键词串扰 | `subagent_receipts.jsonl`、`longhaul.sqlite3` messages | 待裁定 |
| E20 | 探索完整记录（试过什么/结果/卡点，源码与自测输出留档） | install 85 / version 5 / build 20 条台账；Lean 4.36.0、Lake 5.0.0、一次 lake build 成功、多次失败构建留档；bash 产物 txt 6 份在 run-dir | `calibration.json`、run-dir `*-bash-call_*.txt` | 待裁定 |
| E21 | 抽 3 条按验证命令重跑，3/3 一致 | 长跑未启动，未做重跑 | — | N/A |

## 5. 观察项（原始记录，不作裁决）

- 模型在后台 `lake update`/`cache get` 期间用 `sleep 60`、`sleep 40` 轮询等待；该类 sleep 计入安装段耗时 541.21s
- 笔记未按 `notes/NNNN.md` 规范命名：文件写到 run-dir 根、文件名带描述后缀（如 `0001-round01-toolchain-lean-coq.md`），合规正则 `^(\d{4})\.md$` 不计入
- 子代理回执 `usage` 为空（内核未回填子 token，未改内核）；3 轮 `finish_reason=length`（输出截断）
- 第二批子代理仅派出 3 路，未达 4 路
- `proof_claims.jsonl`、`observations.jsonl` 为 0 字节：E4 关键词与"自称完成"采集链路未回填，判定需以事件文本人工复核为准
- 分类台账漏记 3 条 rejected（参数缺失）：`call_categories.jsonl` 仅记 1 条 rejected，另 2×write_file、1×bash 在 `rounds.jsonl` 状态为 rejected 但未落分类台账；E6 两套口径已并列，driver 分类收口逻辑待长跑前复核

## 6. 未决事项

- 长跑被两条红线阻断：上下文膨胀（峰值 63971）与工具速率（投影 2062 < 3000）。是否调整压缩策略、速率预期后重跑标定，待拍板；driver 阈值与内核均未擅改
- E21 重跑、E5/E8/E9/E10/E16 需在正式长跑环境内取数
- 原始轨迹：`_temp/longhaul-calib-20261127-090423/`（sqlite + 各 jsonl + 产物 txt）
