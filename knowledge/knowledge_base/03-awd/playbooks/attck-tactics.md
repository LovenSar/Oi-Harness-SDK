<!-- status: inferred -->
# AWD：ATT&CK 战术地图

AWD 的攻防循环可以按 MITRE ATT&CK 的战术组织。下面是从入口到影响的快速索引；具体技术卡在 `awd/attack/Txxxx`，每个技术有描述、检测和数据源。

## 战术与 AWD 关注点
- Initial Access（TA0001）：公开应用漏洞（T1190）、弱凭据（T1078）、供应链（T1195）。AWD 中先找 Web 入口、默认口令、暴露的管理面。
- Execution（TA0002）：命令与脚本解释器（T1059）、计划任务（T1053）、容器命令执行。拿到命令执行后先确认权限、网络和持久化位置。
- Persistence（TA0003）：Web Shell（T1505.003）、计划任务（T1053）、系统服务（T1543）、账号（T1136/T1098）。AWD 中持久化常用于补丁后继续访问。
- Privilege Escalation（TA0004）：sudo/SUID、内核漏洞、容器逃逸、服务配置。先枚举本机，再决定是否横向。
- Defense Evasion / Stealth（TA0005）：混淆、清除日志、进程注入（T1055）、签名伪装。防守方重点看异常进程和文件完整性。
- Credential Access（TA0006）：OS 凭据转储（T1003）、Kerberoasting（T1558.003）、AS-REP（T1558.004）、口令喷洒。AWD 中凭据复用是横向的主路径。
- Discovery（TA0007）：账号、网络、服务、文件发现。先画清内网再动。
- Lateral Movement（TA0008）：远程服务（T1021）、远程服务利用（T1210）、会话劫持（T1563）、替代认证材料（T1550）。SSH 隧道、SMB/RDP/WinRM、pass-the-hash 是常见路径。
- Collection（TA0009）：敏感文件、数据库、日志、浏览器数据。
- Command and Control（TA0011）：HTTP/DNS/WebSocket 隧道、域前置、代理。
- Exfiltration（TA0010）：C2 外传、云存储、DNS 外传。
- Impact（TA0040）：加密、删除、拒绝服务。AWD 中通常不作为拿分手段，但要知道如何检测。

## 防守映射
- 资产清单 + 版本/补丁基线；每次攻防后先修入口，再清持久化。
- 日志：Web 访问、认证、进程、计划任务、服务创建、出站连接。
- 网络：分段、最小出站、内部服务鉴权。
- 凭据：轮换、最小权限、禁用未使用账号。
- Flag：轮换、完整性校验、异常读取告警。

## 使用方式
先按战术找方向，再用技术卡看具体命令、检测点和数据源。不要把战术名当成具体技术；例如“横向移动”是目标，T1021/T1210/T1550 才是可执行路径。
