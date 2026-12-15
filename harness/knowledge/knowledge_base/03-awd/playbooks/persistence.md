<!-- status: inferred -->
# AWD：驻留与清理

## 常见驻留
- Web Shell（T1505.003）：上传目录、模板目录、静态资源目录、`.well-known`、备份目录。
- 计划任务（T1053）：cron、systemd timer、Windows Task Scheduler。
- 服务（T1543）：systemd unit、init.d、Windows 服务。
- 账号（T1136/T1098）：新建用户、改 SSH key、改 sudoers、加域账号。
- 启动项（T1547）：`.bashrc`、`.profile`、profile.d、registry Run、startup folder。
- 执行流劫持（T1574）：PATH、LD_PRELOAD、动态库、插件目录。
- 事件触发（T1546）：inotify、udev、WMI subscription、login hooks。
- 软件二进制篡改（T1554）：替换合法二进制、alias、wrapper。

## Linux 排查
- `crontab -l`、`/etc/cron*`、`/var/spool/cron`、systemd timers。
- `systemctl list-units --type=service`、`/etc/systemd/system`、`/lib/systemd/system`。
- `~/.ssh/authorized_keys`、`/etc/ssh/sshd_config`、新私钥。
- `~/.bashrc`、`/etc/profile.d`、`/etc/rc.local`。
- Web 根目录与上传目录的文件完整性；最近修改时间。
- 进程树、监听端口、出站连接；`/proc/<pid>/exe` 是否被删除/替换。

## Windows 排查
- `schtasks /query`、服务列表、Run/RunOnce、Startup 文件夹。
- WMI event subscription、PowerShell profile、COM hijack。
- 本地用户/组、域账号、Kerberos 票据。

## 清理顺序
1. 隔离主机/限制出站，保留证据。
2. 修入口（漏洞/弱口令/暴露服务），否则清完会被重新植入。
3. 移除驻留：Web Shell、计划任务、服务、账号、key、启动项。
4. 轮换凭据/flag，检查横向痕迹。
5. 复核：文件完整性、进程、网络、日志；确认没有第二套驻留。

## 防守原则
驻留是“补丁后继续访问”的手段。AWD 中只修 Web 漏洞不清驻留，攻击者仍能拿分；只清驻留不修入口，会被重新植入。两者必须一起做。
