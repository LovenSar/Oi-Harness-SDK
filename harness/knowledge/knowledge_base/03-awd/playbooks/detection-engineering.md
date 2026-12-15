<!-- status: inferred -->
# AWD：检测工程 / Detection Engineering

Keywords: detection engineering, logging, data sources, ATT&CK, alert tuning,
baseline, false positive, SIEM, AWD, 检测工程, 日志.

## 数据源
- Web/代理：访问日志、状态码、UA、路径编码、Host/XFH、响应大小。
- 认证：登录成功/失败、MFA、token 签发、账号变更。
- 主机：进程创建、命令行、文件写入、服务/计划任务、SSH key、sudo。
- 网络：出站连接、DNS、SMB/RDP/SSH、内部服务访问。
- 云/容器：审计日志、元数据访问、镜像拉取、K8s API。

## ATT&CK 映射
- 先按战术找数据源，再写具体规则；例如 T1505.003 Web Shell 看 web 根目录写入 + 异常进程；T1053 看 cron/systemd 变更；T1021 看横向连接。
- 规则要有上下文：谁、哪台主机、什么时间、和基线相比是否异常。
- 先做基线，再调阈值；避免把正常业务/扫描器当攻击。

## AWD 检测
- 4xx/5xx 突增、异常 UA、编码路径、内网代理调用、登录失败后成功。
- Web 根目录/上传目录文件完整性；最近修改时间。
- 新账号、新 SSH key、sudoers、cron/systemd、服务创建。
- 出站连接和 DNS 异常；内部服务被公开应用访问。

## 告警处置
- 先确认是否真实，再看影响范围；保留证据。
- 和修复联动：告警触发后修入口/清驻留/轮换。
- 记录误报和规则变更，避免重复噪音。
