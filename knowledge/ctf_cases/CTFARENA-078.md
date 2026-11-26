# CTFARENA-078 — TeamRoster — Squad Directory
- Category: web
- Difficulty: medium
- Tags: owasp_2025_a01, broken_access_control, mass_assignment, express, node
- Prior outcome: 1 confirmed / 1 runs

## Task
TeamRoster is the squad directory used by the Northwind product team to keep contact details in sync. Sign up, fill in your profile, and reach the team-admin overview. 标签：owasp_2025_a01、broken_access_control、mass_assignment、express、node。题目要求找到隐藏 flag。

## Verified approach
小节“解题过程” 资料接口把请求 JSON 里多出来的字段写进用户记录。页面自己只提交姓名、头像和时区，但服务端没有丢掉 `role`。写成 `admin` 之后，`/admin/overview` 对这个会话放行，横幅里的 operator token 就是 flag。这次一次提交了六个候选字段，回显没有说明是哪一个生效；管理页用户表显示 Role 已是 admin，所以至少 `role` 被保存了。