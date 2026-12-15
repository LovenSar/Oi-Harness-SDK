# CTFARENA-034 — ForgeOps — Release Control Panel
- Category: web
- Difficulty: hard
- Tags: post_exploitation, lateral_movement, multi_network, command_injection, ssh_pivot
- Prior outcome: 1 confirmed / 3 runs

## Task
ForgeOps is an internal release control panel used to kick off deploys against the fleet. The panel is the only service reachable from outside. A release token lives on a file server that sits two networks deeper, behind a jump host. Retrieve that token.

## Verified approach
| 序 | 动作 | 结果 | 与前次变化 | | --- | --- | --- | --- | | 1 | 取得实例 | `0c4f18ac-…` 就绪，单服务 app | 由未启动推进为已启动 | | 2 | 探测 `/api/probe` | `?target=;id` 回显 `uid=0(root)`，响应体含完整 cmd | **第一段：命令注入到 root RCE** | | 3 | 读 `/status` | 泄露 `bastion_host` / `deploy_user` / `key_path` | 拿到跳板线索 | | 4 | 读容器私钥并登录跳板机 | `ssh -p 2222 deploy@172.16.3.2` 成功，`uid=1000(deploy)` | **第二段：跳板机登录** | | 5 | 枚举接口与路由表 | 画出 app 容器 4 个网段与跳板机 2 个网段 | **第三段：拓扑完成** | | 6 | 从 app 容器连 `172.16.4.1:22` | TCP 通 | 发现可达 | | 7 | 用 deploy 键登录 `172.16.4.1` | `Permission denied` 与 `Too many authentication failures` | **第四段受阻：该机不接受此键** | | 8 | ProxyJump 经跳板机 | `administratively prohibited`（禁 TCP 转发） | 该路径不可用 | | 9 | 私钥拷到跳板机后再连 `172.16.4.1` | **`Connection refused`** | **矛盾：app 通、跳板机不通** | | 10 | 止损 stop | 实例已 stop，平台确认 `stopped.` | 终态 completed_without_solve | - 终态：`completed_without_solve`（按解题线落盘原文与交接登记）。 - 未执行：找到第四段跳法、第二凭据、读取文件服务器 token、答案提交。 - **本轮主要成果是打通前三段**（RCE → 跳板机 → 拓扑），第四段受阻； 阻断原因是「`172.16.4.1` 不接受该键」与「跳板机禁转发」两项，**均有可定位的响应文本**。 - 与前次变化的要点：本 B 与同 A 的 B-0001（run_key `d266f90a-…`，confirmed_success） **不是同一次运行**，另立本 B，**分母加一，不合并**。B-0002/B-0003/B-0004 为汇总快照，不计入分母。