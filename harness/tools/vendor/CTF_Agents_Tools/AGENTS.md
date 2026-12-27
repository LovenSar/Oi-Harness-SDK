## 文件规模

当单个源代码文件或手写 Markdown（含本文件与各级 `AGENTS.md`）超过 500 行时，应检查是否存在可独立拆分的职责。500 行是软阈值：触发检查，不要求必须拆。

当文件超过 800 行时，除非属于以下情况，否则应主动按职责拆分：

1. 自动生成代码；
2. 大型常量、数据表、协议定义或同类定义集合；
3. 拆分会明显破坏模块内聚或文档阅读连贯性。

超过 1000 行仍保持单文件时，必须在所属目录 `AGENTS.md` 的文件清单中写明不拆的原因。

拆分必须按照职责、领域对象或功能边界进行，禁止仅为了降低行数机械拆分。

## 生成文件

以下文件由脚本生成，不要手工修改：

- `toolkit.json`：由 `_build/build_manifest.py` 生成，定义每个方向的离线制品、版本、URL 与安装位置。
- `MANIFEST.json`：由 `fetch_tools.py` 生成，记录实际文件大小与 SHA-256。
- 各方向 README 中 `<!-- OFFLINE-TOOLKIT:BEGIN -->` 与 `<!-- OFFLINE-TOOLKIT:END -->` 之间的内容：由 `_build/update_readmes.py` 根据 `toolkit.json`、`MANIFEST.json`、`requirements/` 和 `_build/notes/` 生成。

修改制品后按顺序执行：

```bash
python _build/build_manifest.py
python fetch_tools.py
python fetch_tools.py --check
python _build/update_readmes.py
```

## 测试

- 在安装好工具链的 Linux 主机上执行 `bash tests/smoke_all.sh`。
- 结果维护在 `TEST_RESULTS.md`；失败日志在 `/tmp/ctf-smoke/logs/`。
- 跳过项必须在 `TEST_RESULTS.md` 写明原因，不允许静默跳过。
- 修改工具版本、安装路径或 Python 依赖后，重跑完整冒烟测试并更新 `TEST_RESULTS.md`。

## 按功能自动提交

每完成一个可单独评审的功能（一个行为、一处修复或一项契约）并通过该功能相关检查后，立即 `git commit`，再开始下一个无关改动。

1. 一次提交只包含这一个功能。不要把互不相关的改动捆在一起，也不要等整段会话结束再补交。
2. 提交说明第一行固定为本地时间（`YYYY-MM-DD HH:mm`，东八区）加一句 comment，说明这个功能做了什么、为什么。
3. 不提交 `.env`、凭据、密钥、`logs/`、`_temp/` 和样本内容。不 `push`，除非用户明确要求。不用 `--no-verify`、force push 或 hard reset。
4. 新建 `AGENTS.md` 时必须带上这一节。子目录写入同一段短文，不要改成只指向根目录的一行。

## 生成工具中的模型与证据边界

- 生成文件和第三方工具不得携带 `SVIP_BASE_URL`、`SVIP_API_KEY`、`SVIP_MODEL_NAME` 的值、API Key 或其他凭据。
- README、测试结果或实验说明若涉及模型行为，必须引用模型专属 Prompt profile id、版本和哈希、同任务同评分规则以及独立拒答分类，不得出现拆题或改词规避 Provider 过滤的建议。
- 独立拒答分类至少保留 `MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER` 和 `INCOMPLETE_REASONING`，不得把 Provider 过滤写成普通工具失败。
- 运行结果保留可复核的原始证据位置，避免把模型自述或临时日志写成机制结论。
