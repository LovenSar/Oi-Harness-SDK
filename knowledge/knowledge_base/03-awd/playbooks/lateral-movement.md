<!-- status: inferred -->
# AWD：横向移动

## 常见路径
- 远程服务：SSH、RDP、SMB、WinRM、数据库、Redis、Docker API（T1021）。
- 远程服务利用：MS17-010、WebLogic、Jenkins、Gitea、CI/CD（T1210）。
- 替代认证材料：pass-the-hash（T1550.002）、pass-the-ticket、SSH 私钥、API token、云元数据凭据。
- 会话劫持：Cookie/JWT、tmux/screen、RDP 会话（T1563）。
- 有效账号：复用弱口令、服务账号、数据库账号（T1078）。
- 工具转移：scp/curl/wget、SMB 共享、内部包镜像（T1570）。

## Linux 实战顺序
1. `id`、`sudo -l`、SUID、capabilities、cron、systemd、SSH 配置。
2. 读应用配置/环境变量/数据库连接串；找可复用凭据。
3. 看路由和 DNS：`ip route`、`/etc/hosts`、`/etc/resolv.conf`。
4. 建隧道：`ssh -L 8080:internal:80 user@host`、`ssh -D 1080`、`chisel`、`socat`、`proxychains`。
5. 横向后用最小请求验证目标，不要一上来全端口扫描。

## Windows/AD 要点
- 账号/组枚举、Kerberoasting（T1558.003）、AS-REP Roasting（T1558.004）、ACL 滥用、BloodHound。
- pass-the-hash（T1550.002）、overpass-the-hash、Silver/Golden Ticket。
- SMB/RDP/WinRM 远程执行；服务创建、计划任务。

## 检测
- Web 服务器发起的 SMB/RDP/SSH 连接、异常出站、内网扫描。
- 新 SSH key、authorized_keys 变化、sudoers 变化、新服务/计划任务。
- 同一凭据在多个主机登录、非工作时间登录、失败后成功。
- 代理链/隧道进程（ssh -L/-R/-D、chisel、socat、proxychains）。

## 防守
网络分段、最小出站、服务间鉴权、凭据轮换、禁用未使用服务、MFA、主机日志。AWD 中先清持久化和隧道，再修入口。
