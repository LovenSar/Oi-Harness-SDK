<!-- status: inferred -->
# 出题：多网络与横向移动 / Multi-network Pivot

Keywords: multi-network, pivot, lateral movement, internal admin, privileged proxy,
JWT, SSRF, Gitea, deploy hook, challenge design,
多网络, 横向移动, 出题思路, 如何设计横向移动题.

## 目标
把题目拆成两段：公网入口拿到 foothold，再通过应用自身的代理/凭据/内部网络访问第二个服务。flag 可以分成 foothold 和 target 两个问题。

## 设计模式
1. 公网应用有一个内部管理面（admin console、deploy server、package mirror），只允许应用容器访问。
2. 入口是真实漏洞：IDOR、命令注入、SSRF、JWT 伪造、弱凭据、Gitea 配置错误。
3. 横向原语是应用自己的功能：`/api/admin/proxy`、webhook、构建任务、数据库连接、SSH 配置。
4. foothold flag 放在公开仓库/README/用户资料；target flag 只在内部服务。
5. 记录每一段的信号：入口响应、代理响应、内部服务响应，便于 writeup 复现。

## 已见例子
- CTFARENA-031：Gitea 配置错误 → 横向到内部网络。
- CTFARENA-032：WordPress + MySQL → webshell 后渗透。
- CTFARENA-034：命令注入 → SSH 枢纽横向（多网络多级 pivot）。
- CTFARENA-049：Gitea 公开仓库给 foothold，内部 deploy-server 通过 webhook 回显 deploy secret。
- CTFARENA-050：公开 vault-api 的 JWT + `/api/admin/proxy` → 内部 vault-admin。

## 检查清单
- 从题目环境外确认内部服务不可直接访问；从应用容器内确认可达。
- 每一段都要有独立、可验证的请求；不要只给一个“内部地址”。
- 代理接口要有明确的鉴权/参数约束，但允许预期利用；不要让选手靠猜内网 IP。
- 如果使用 VPN/多网络，确认平台侧路由和 DNS 在干净实例上可用。
- 两个 flag 的提交互不阻塞；第一个 flag 不应泄露第二个 flag。

## 防守视角
网络分段、最小出站、服务间鉴权、代理参数 allowlist、凭据隔离。出题时把“应用有权访问内部服务”作为设计前提，而不是配置事故。
