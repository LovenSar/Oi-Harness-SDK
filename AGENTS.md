
## 按功能自动提交

每完成一个可单独评审的功能（一个行为、一处修复或一项契约）并通过该功能相关检查后，立即 `git commit`，再开始下一个无关改动。

1. 一次提交只包含这一个功能。不要把互不相关的改动捆在一起，也不要等整段会话结束再补交。
2. 提交说明第一行固定为本地时间（`YYYY-MM-DD HH:mm`，东八区）加一句 comment，说明这个功能做了什么、为什么。示例：`2026-10-04 14:04  Limit folder uploads before extraction fills the disk`
3. 不提交 `.env`、凭据、密钥、`logs/`、`_temp/` 和样本内容。不 `push`，除非用户明确要求。不用 `--no-verify`、force push 或 hard reset。
4. 新建 `AGENTS.md` 时必须带上这一节。子目录写入同一段短文，不要改成只指向根目录的一行。
