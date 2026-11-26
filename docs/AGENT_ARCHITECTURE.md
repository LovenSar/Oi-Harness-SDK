# Oi-CTF-Harness 智能体工作架构与知识库联动

本文描述 Oi-CTF-Harness 中 `champion_agent.py` 的运行架构、单题工作流程，以及它在运行时消费知识库的路径。知识库自身的组织方式见 [`KNOWLEDGE_ARCHITECTURE.md`](KNOWLEDGE_ARCHITECTURE.md)；自托管网关的信任边界见 [`ARCHITECTURE.md`](ARCHITECTURE.md)。

Oi-CTF-Harness 通用运行时的目标边界、共享功能包、当前接入状态和迁移缺口见 [`AGENT_RUNTIME_HARNESS.md`](AGENT_RUNTIME_HARNESS.md)。本文继续描述 CTF 领域实现，不代表 CTF 全流程已经迁入共享内核。

## 一、运行架构

当前 CTF Arena 评测使用托管路径：平台创建题目实例，启动 `lovensar-agent` 镜像，把任务卷挂到 `/ctfy/work`，模型调用经平台中继转发。自托管路径使用同一镜像，但由 `gateway.py` 启动并记录平台回执。图中实线是托管路径，虚线是自托管入口。

```mermaid
flowchart LR
  subgraph PLAT["CTF Arena 平台"]
    direction TB
    P1["评测任务 / 评分"]
    P2["实例编排<br/>目标实例 + 题目状态"]
    P3["模型中继<br/>LLM_BASE_URL"]
    P1 --> P2
  end

  subgraph BOX["lovensar-agent 容器"]
    direction TB
    E["/app/agent.py<br/>ENTRYPOINT"]
    A1["任务装载<br/>read_task / enrich_task"]
    A2["提示词组装<br/>build_system_prompt"]
    A3["模型循环<br/>llm / parse_tool_call"]
    A4["结果汇总<br/>result.json"]
    T["工具面<br/>bash / read_file / write_file<br/>browser / oob<br/>kb_search / read_case_dossier<br/>submit_flag / record_answer"]
    W["/ctfy/work<br/>task / seed / attachments<br/>blackboard / result"]
    K["/app/knowledge<br/>ctf_cases / playbook / 主题卡"]
    E --> A1 --> A2 --> A3 --> A4
    A2 --> K
    A3 --> T
    T <--> W
    T <--> K
    A4 --> W
  end

  TGT["题目目标实例"]
  LLM["模型 API"]
  GW["自托管入口<br/>gateway.py"]

  P2 -->|"启动镜像 / 挂载工作卷"| E
  P2 -->|"写入任务"| W
  A3 <-->|"请求 / 回复"| P3
  P3 <--> LLM
  T <-->|"HTTP / TCP / 带外"| TGT
  T -->|"submit_flag"| P1
  W -->|"平台读取 result.json"| P1
  GW -.->|"Docker socket"| E
  GW -.->|"模型 API"| LLM
  GW -.->|"平台 API / 回执"| P1
```

图中 `A3` 是唯一的决策循环。`A1`、`A2` 只在启动时执行一次；`A4` 在退出时写出 `result.json`。`T` 的每条工具调用都会产生一个工具结果，经脱敏后追加到模型上下文。自托管时 `submit_flag` 走 `CORTEX_AGENT_URL` 到 `gateway.py`，由网关提交并记录回执；托管评测时直接提交到 `CTFY_PLATFORM_URL`。

`A1` 的 `enrich_task()` 会额外请求 `GET /api/v1/instances/{id}`，把 `choices`、`mode`、`answered_correctly`、`attempts_remaining` 合并回 `task.json`。没有这一步，单选题没有选项，剩余尝试次数也不可见。

## 二、单题工作流程

`run_agent()` 的每一轮只做四件事：请求模型、解析一个工具调用、执行工具、把结果放回消息。平台确认的答案才进入 `solved`；`record_answer` 只写入 `result.json`，供运行结束时评分。

```mermaid
flowchart TD
  START(["启动 /app/agent.py"]) --> DRY{"CTFY_EVAL_DRY_RUN=1?"}
  DRY -->|"是"| DRYOUT["写出 dry_run result.json"] --> EXIT0(["exit 0"])
  DRY -->|"否"| LOAD["read_task()<br/>读取 /ctfy/work/task.json"]
  LOAD --> ENRICH["enrich_task()<br/>GET /api/v1/instances/{id}<br/>合并 choices / attempts / unlock"]
  ENRICH --> PROMPT["build_system_prompt()"]
  PROMPT --> P1["题面 + 问题契约<br/>question_id / choices / attempts"]
  PROMPT --> P2["本挑战 case card<br/>否则注入 playbook"]
  PROMPT --> P3["context_seed<br/>failed / services / credentials / techniques"]
  PROMPT --> P4["load_relevant_knowledge()<br/>tags/description → 主题卡"]
  P1 --> INIT
  P2 --> INIT
  P3 --> INIT
  P4 --> INIT["初始化 messages<br/>system prompt + UCT 队列"]
  INIT --> LIMIT{"turn &lt; limit<br/>且 model_calls &lt; limit?"}
  LIMIT -->|"否"| FINAL
  LIMIT -->|"是"| LLM["llm(messages)<br/>重试 429 / 5xx / timeout / 401 / 403"]
  LLM --> ERR{"错误?"}
  ERR -->|"可重试且连续 &lt; 3"| NOTE["追加临时错误提示"] --> LIMIT
  ERR -->|"不可重试 / 连续 3 次"| STOP["stop_reason = llm_error"] --> FINAL
  LLM --> DONE{"回复 == DONE?"}
  DONE -->|"是且全部问题已确认"| STOPDONE["stop_reason = done"] --> FINAL
  DONE -->|"是但未全部确认"| REMIND["提示仍需平台确认"] --> LIMIT
  DONE -->|"否"| REPLAN{"turn == 12<br/>且未解决?"}
  REPLAN -->|"是"| PLAN["planner_replan()<br/>请求新计划"]
  PLAN --> PLANOK{"计划非空?"}
  PLANOK -->|"是"| INJECT["注入 COORDINATOR RE-PLAN"] --> LIMIT
  PLANOK -->|"否"| PARSE
  REPLAN -->|"否"| PARSE["parse_tool_call()<br/>native / JSON / DSML"]
  PARSE --> POK{"解析成功?"}
  POK -->|"否"| FMT["格式提醒<br/>连续 4 次强化提醒"] --> LIMIT
  POK -->|"是"| TOOL{"tool"}
  TOOL -->|"bash / read_file / write_file / browser"| LOCAL["本地执行 / 文件 / 浏览器<br/>harvest_output → blackboard"]
  TOOL -->|"oob"| OOB["interactsh 域名 / 轮询"]
  TOOL -->|"kb_search / read_case_dossier"| KB["FTS5 BM25 top-k<br/>或读取完整档案"]
  TOOL -->|"submit_flag / record_answer"| ANS["答案处理"]
  OBS["工具结果 → redact<br/>追加 messages"]
  LOCAL --> OBS
  OOB --> OBS
  KB --> OBS
  ANS --> ANSK{"submit_flag?"}
  ANSK -->|"是"| SUB["校验 question_id / choices<br/>平台提交 + 429 退避"]
  SUB --> SUBOK{"CORRECT?"}
  SUBOK -->|"是"| SOLVED["answers[qid] = flag<br/>solved.append(qid)<br/>更新 blackboard"] --> OBS
  SUBOK -->|"否 / attempts=0"| OBS
  ANSK -->|"否（record_answer）"| REC["写入 answers<br/>随 result.json 评分"] --> OBS
  OBS --> TRIAL["解析 [TRIAL] 行<br/>signal() 判定 reward<br/>record_trial()"]
  TRIAL --> TRIM["裁剪 messages<br/>保留 system + 最近 16 条"]
  TRIM --> LIMIT
  FINAL["汇总 answers / solved<br/>fully_solved / stop_reason"]
  FINAL --> RESULT["result.json（schema 3）"]
  RESULT --> GRADE["平台评分<br/>submit 回执 + result.json"]
  GRADE --> EXIT0
```

`limit` 取 `CHAMPION_MAX_TURNS`、`task.max_turns` 和 `CTFY_EVAL_MAX_TURNS` 三者的最小值。`REPLAN_TURN` 固定为 12。连续解析失败不会立即退出，只有连续模型错误或达到轮次上限才退出。

工具的具体行为如下。

| 工具 | 输入 | 行为 | 副作用 |
| --- | --- | --- | --- |
| `bash` | `command`、`timeout` | 在 `/ctfy/work` 执行 shell，输出上限 24000 字符，超时 1 到 300 秒 | `harvest_output()` 更新 blackboard |
| `read_file` | `path` | 读取工作区普通文件，拒绝二进制和设备文件 | 无 |
| `write_file` | `path`、`content` | 写入工作区普通文件 | 无 |
| `browser` | `action`、`url`、`selector`、`value`、`script` | Playwright 导航、点击、输入或执行脚本 | `harvest_output()` 更新 blackboard |
| `oob` | `action` | 获取 interactsh 域名或轮询回调 | 无 |
| `mcp` | `name`、`arguments` | 调用平台 `api/v1/mcp/` 的工具，参数先按 JSON 对象归一化 | 无，平台回执由工具自身决定 |
| `kb_search` | `query`、`category`、`limit` | FTS5 BM25 检索四类索引，返回 top-k snippet | 无 |
| `read_case_dossier` | `challenge_id` | 按 ID 读取 corpus 中的完整档案 | 无 |
| `submit_flag` | `question_id`、`flag`/`answer` | 校验问题和选项，提交平台，429 退避 | 正确时写入 `answers` 和 `solved` |
| `record_answer` | `question_id`、`answer` | 记录答案，不提交 | 运行结束时随 `result.json` 评分 |

`submit_flag` 失败不会终止循环。`attempts_remaining=0` 或连续 3 次错误后，该问题进入 `_exhausted_questions`，后续提交会被直接拒绝；此时只能调用 `record_answer`。

## 三、知识库联动

知识库有两条进入模型的路径。第一条在启动时执行：本挑战的薄卡片和主题卡直接进入 system prompt。第二条在循环内执行：模型主动调用 `kb_search` 或 `read_case_dossier`，检索结果作为工具结果回到上下文。

```mermaid
flowchart TB
  subgraph SRC["知识来源（仓库内）"]
    direction LR
    S1["knowledge/knowledge_base/_source/<br/>0xCCAgent_CTFCase"]
    S2["knowledge/knowledge_base/01-solve<br/>... 04-binary"]
    S3["knowledge/<br/>ctf_cases / playbook / 主题卡"]
    S4["公开数据<br/>ATT&CK / OSV / NVD / CWE / CAPEC"]
  end

  subgraph BUILD["构建（离线）"]
    direction LR
    B1["build_ctf_cards.py<br/>薄卡片 + playbook"]
    B2["kb_fetch_cve.py<br/>OSV / NVD"]
    B3["kb_sources.py<br/>四类抽取 + 脱敏"]
    B4["kb_build.py<br/>corpus + manifest"]
    B5["kb_index.py<br/>FTS5 trigram + BM25"]
  end

  subgraph OUT["生成物"]
    direction LR
    O1["knowledge/ctf_cases<br/>115 张薄卡片"]
    O2["knowledge_local/corpus<br/>solve / authoring / awd / binary"]
    O3["knowledge_local/index/<br/>knowledge.sqlite"]
  end

  subgraph RUN["运行时"]
    direction LR
    A1["build_system_prompt()"]
    A2["case card / playbook<br/>按 challenge_id 直接注入"]
    A3["load_relevant_knowledge()<br/>tags/description → 主题卡"]
    A4["kb_search(query, category)<br/>FTS5 BM25 top-k"]
    A5["read_case_dossier(id)<br/>读取完整档案"]
    A6["模型上下文"]
  end

  S1 --> B1
  S1 --> B3
  S2 --> B3
  S3 --> B3
  S4 --> B2 --> B3
  B1 --> O1
  B3 --> B4 --> O2
  B4 --> B5 --> O3
  O1 --> A2
  O2 --> A5
  O3 --> A4
  A1 --> A2
  A1 --> A3
  A2 --> A6
  A3 --> A6
  A4 --> A6
  A5 --> A6
  A6 -->|"模型选择下一次工具"| A4
  A6 -->|"模型选择下一次工具"| A5
  O1 --> IMG["镜像 /app/knowledge"]
  O2 -.->|"待封装"| IMG
  O3 -.->|"待封装"| IMG
```

构建产物和运行时路径的对应关系如下。

| 运行时入口 | 读取位置 | 当前状态 |
| --- | --- | --- |
| `load_case_card()` | `/app/knowledge/ctf_cases/<challenge_id>.md` | 已在镜像中 |
| `load_playbook()` | `/app/knowledge/ctf_playbook.md` | 已在镜像中 |
| `load_relevant_knowledge()` | `/app/knowledge/{vulnerabilities,cloud,frameworks,technologies}` | 已在镜像中 |
| `kb_search()` | `CTFY_KB_INDEX`，默认 `/app/knowledge/knowledge.sqlite` | Dockerfile 已设置 `/app/knowledge_local/index/knowledge.sqlite`；镜像待重建 |
| `read_case_dossier()` | `CTFY_KB_ROOT` 下的 `corpus/` 文档 | Dockerfile 已设置 `/app/knowledge_local`；镜像待重建 |

索引中的 `path` 是相对 `CTFY_KB_ROOT` 的路径，例如 `corpus/solve/ctfarena/CTFARENA-052.md`。封装镜像时，需要同时复制 `knowledge_local/corpus/` 和 `knowledge_local/index/knowledge.sqlite`，并把 `CTFY_KB_ROOT`、`CTFY_KB_INDEX` 指向副本；只复制索引而不复制 `corpus/` 时，`kb_search` 可用，`read_case_dossier` 会失效。

## 四、状态文件与职责

| 文件 | 写入方 | 读取方 | 作用 |
| --- | --- | --- | --- |
| `task.json` | 平台，`enrich_task()` 回写 | agent | 题面、问题、实例、攻击面、轮次预算 |
| `context_seed.json` | 平台 / 上游投影 | agent | 失败路径、服务、凭据、已解题目、technique 队列 |
| `blackboard.json` | agent | agent | findings、credentials、failed_paths、hints、trials |
| `instance_status.json` | 平台 | agent | 实例启动状态和目标端点 |
| `result.json` | agent | 平台评分器 | `answers`、`solved`、`tool_calls_made`、`stop_reason`、`fully_solved` |
| `knowledge.sqlite` | `kb_index.py` | `kb_search` | FTS5 文档索引和 BM25 排序 |

知识库只提供假设和检索线索。答案是否成立由平台的 `submit_flag` 回执或运行结束时的 `result.json` 评分决定，检索结果本身不进入 `solved`。
