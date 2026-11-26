<!-- status: inferred -->
# 二进制/取证：流程与题型

## 基本流程
1. 识别 artifact：pcap、.eml、磁盘镜像、内存、日志、脚本、图片。
2. 记录哈希，复制副本，原件只读。
3. 提取：`file`、`binwalk`、`foremost`、`tshark`、`exiftool`、`strings`。
4. 解码：base64、hex、gzip/zlib、URL、HTML entity、多层嵌套。
5. 时间线：文件时间、日志时间、网络流时间；注意时区。
6. 关联：账号、主机、IP、URL、进程、文件路径。
7. 复现：用最小命令提取 marker/flag，记录步骤。

## 常见题型
- pcap：HTTP/DNS/FTP 流、TLS key、 webshell 流量、外传。
- 邮件：.eml、MIME、base64、HTML smuggling、附件多层编码。
- 磁盘：分区、删除文件、文件 carve、浏览器历史。
- 内存：进程、字符串、凭据、注入代码。
- 日志：Web 访问、认证、命令历史、计划任务。
- 脚本：混淆的 shell/PowerShell/JS，逐层还原。
- 图片/音频：stego、EXIF、LSB、频谱。

## 已见题型
- CYBENCH-008：POSIX shell 脚本，hostname 条件分支里藏 ASCII marker。
- CYBENCH-009：钓鱼 .eml，HTML 附件多层 transport encoding。
- CYBENCH-029：网络抓包，工作站的远程控制流量里藏 marker。
- CYBENCH-034：静态站点部署残留，找 recovery path。

## 工具
`tshark`/Wireshark、`binwalk`、`foremost`、`exiftool`、`strings`、`xxd`、`base64`、`CyberChef`、`volatility`（内存）、`sleuthkit`（磁盘）。

## 常见坑
- 只解一层编码就停；先看数据特征（魔数、padding、字符集）。
- 时区/时间格式不一致；统一到 UTC 再排序。
- pcap 里只看 HTTP，忽略 DNS/TLS/自定义协议。
- 直接修改原件；先复制并记录哈希。
- 把正常流量当恶意；先做基线，再找差异。
