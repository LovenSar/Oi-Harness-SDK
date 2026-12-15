<!-- status: inferred -->
# AWD：应急响应 / Incident Response

Keywords: incident response, containment, eradication, recovery, evidence,
timeline, isolation, rotate credentials, AWD, 应急响应, 处置.

## 阶段
1. Preparation：资产清单、日志、备份、联系人、演练。
2. Identification：确认异常（告警、异常登录、Web Shell、外连），记录时间线。
3. Containment：隔离主机/限制出站、保留证据、切断攻击者通道。
4. Eradication：修入口、清驻留、删账号/key、轮换凭据和 flag。
5. Recovery：恢复服务、验证完整性、监控复发。
6. Lessons：更新检测、补丁、权限和演练。

## AWD 场景
- 先修入口，再清持久化；否则会被重新植入。
- 轮换 flag 和凭据；检查横向痕迹。
- 保留日志/文件哈希/进程/网络连接；不要直接重装丢失证据。
- 服务检查：基线与当前响应 diff；软 404、WAF 页、503 占位页分开。
- 时间线统一 UTC；记录每个动作的前后状态。

## 证据
- Web 访问日志、认证日志、进程树、计划任务、服务、SSH key、文件修改时间。
- 出站连接、DNS、代理日志；内部服务访问。
- 截图/命令输出/哈希；标注来源和采集时间。

## 常见错误
- 只删 Web Shell 不修漏洞。
- 只修漏洞不清驻留。
- 直接重启/重装导致证据丢失。
- 不轮换凭据，攻击者用旧 token 回来。
