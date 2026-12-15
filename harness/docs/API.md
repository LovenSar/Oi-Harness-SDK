# Oi-CTF-Harness 工作台任务列表 API

> **退役说明：** 本文的工作台 HTTP API 已退役，当前仓库不提供此接口。

本文说明 Oi-CTF-Harness 管理工作台的任务列表分页接口。请求使用部署后的工作台地址，并通过 `X-AOVS-Token` 请求头携带管理令牌；令牌的获取方式见 [运维手册](OPERATIONS.md)。服务仍校验 `Host` 和浏览器 `Origin`。

## 项目首页

`GET /api/projects/{project_id}` 返回项目、资料、结论、审批、工作区文件，以及最新一页任务摘要：

```json
{
  "project": {"id": "P0123456789ab"},
  "runs": [],
  "runs_page": {
    "limit": 50,
    "has_more": false,
    "next_before": null
  },
  "sources": [],
  "claims": [],
  "approvals": [],
  "files": []
}
```

上例省略了 `project` 的其他字段。首页的 `runs` 固定最多 50 条；不要把其长度当作项目任务总数。需要其他页或不同页大小时使用下面的任务列表接口。

## 分页读取任务

`GET /api/projects/{project_id}/runs?limit=50&before={run_id}` 返回：

```json
{
  "runs": [
    {
      "id": "R0123456789ab",
      "project_id": "P0123456789ab",
      "goal": "研究任务目标",
      "status": "paused",
      "profile_ids": ["demo"],
      "reviewer_id": "",
      "rotate_every": 4,
      "max_calls": 20,
      "max_budget": 400000,
      "max_seconds": 7200,
      "calls": 3,
      "accounted_tokens": 1200,
      "elapsed": 18.5,
      "step": 2,
      "created": "2026-11-06T00:00:00Z",
      "updated": "2026-11-06T00:00:20Z",
      "error": "",
      "report_title": "",
      "accepted_at": ""
    }
  ],
  "runs_page": {
    "limit": 50,
    "has_more": true,
    "next_before": "R0123456789ab"
  }
}
```

上例仅展示一条摘要；实际页面最多返回 `limit` 条。

| 参数 | 规则 |
| --- | --- |
| `limit` | 可省略，默认 50；整数，范围 1—100。 |
| `before` | 可省略，省略时读取最新一页；传入上一页的 `runs_page.next_before` 读取更早的任务。游标必须是同一项目中已存在的任务 ID。 |

任务按 `created DESC, id DESC` 排序。同一创建时间的任务由 ID 确定稳定顺序；下一页严格位于游标之后。分页使用排序键，不使用易受新增任务影响的行偏移。各页是请求时的数据，整次浏览不是固定的数据库快照；任务状态仍可能更新。

`has_more` 表示当前页之后是否还有任务。只有 `has_more=true` 时 `next_before` 才是可继续的游标；末页或空结果返回 `null`。需要“上一页”时，客户端保存先前页面使用的游标；返回最新页时省略 `before`。轮询历史页时复用该页游标，不必累计保留所有历史任务。

非法页大小、未知游标或其他项目的游标返回 HTTP `400`。项目不存在返回 HTTP `404`。错误响应沿用 `{"error":"说明","code":"错误代码"}` 结构。

## 摘要与完整历史

任务摘要字段如上例所示。列表查询不会读取或返回 `checkpoint`、`checkpoint_summary`、`report`、`review`、`plan`、`open_questions`、`report_dependencies` 或 `verification`。客户端若依赖旧列表中的这些字段，应在用户选择任务后读取详情。

| 接口 | 用途 |
| --- | --- |
| `GET /api/runs/{run_id}` | 读取单个任务详情、最近事件和调用记录。任务详情继续提供完整报告、审查及检查点摘要；不公开内部检查点全文。 |
| `GET /api/runs/{run_id}/report` | 下载该任务的 Markdown 报告。 |
| `GET /api/projects/{project_id}/export` | 导出全部任务及研究资料；不受列表分页限制。导出不包含 API 密钥或内部检查点续传数据，也不等同于可恢复数据库备份。 |

`GET /api/projects/{project_id}/research` 的研究控制台响应同样包含最新一页 `runs` 和 `runs_page`，任务选择器复用 `/runs` 接口浏览历史页。该接口的研究对象与关系图仍完整返回；本次分页仅限制任务摘要，不代表全部研究数据已分页。
