### 字典

`wordlists/` 下按类别放了常用字典，镜像内统一安装到 `/opt/wordlists/`：

| 类别 | 路径 | 说明 |
| --- | --- | --- |
| 口令 | `wordlists/passwords/rockyou.txt.tar.gz` | rockyou，解压后约 139 MB |
| 口令 | `wordlists/passwords/10k-most-common.txt` | 最常见 1 万口令 |
| 口令 | `wordlists/passwords/default-passwords.csv` | 设备与中间件默认口令总表 |
| 口令 | `wordlists/passwords/*-betterdefaultpasslist.txt` | SSH/FTP/MSSQL/MySQL/PostgreSQL/Tomcat/Oracle/Telnet/VNC |
| 用户名 | `wordlists/usernames/*` | 常见用户名、CIRT 默认用户名、人名 |
| Web 目录 | `wordlists/web/*` | common、raft、DirBuster 2.3、quickhits、big、bo0oM fuzz |
| DNS | `wordlists/dns/*` | 子域名 5000/20000/110000、Jhaddix DNS |
| Payload | `wordlists/fuzzing/*` | SQLi、XSS、LFI、命令注入、XXE、HTTP 方法、特殊字符 |

常用命令：

```bash
# Web 目录爆破
ffuf -w /opt/wordlists/web/raft-medium-directories.txt -u http://TARGET/FUZZ
gobuster dir -u http://TARGET -w /opt/wordlists/web/directory-list-2.3-medium.txt

# 口令爆破
hydra -L /opt/wordlists/usernames/top-usernames-shortlist.txt \
      -P /opt/wordlists/passwords/10k-most-common.txt ssh://TARGET
hashcat -m 0 hashes.txt /opt/wordlists/passwords/rockyou.txt

# 子域名枚举
ffuf -w /opt/wordlists/dns/subdomains-top1million-5000.txt -u http://FUZZ.TARGET

# SQL 注入 fuzz
ffuf -w /opt/wordlists/fuzzing/SQLi-Generic.txt -u 'http://TARGET/?id=FUZZ'
```

### 未内置

- 完整 SecLists、PayloadsAllTheThings、OneListForAll：体积大，只保留常用子集。需要全量时在联网构建机执行 `git clone --depth 1`，把仓库放进 `/opt/wordlists/` 后再封装镜像。
- 自定义题目字典：放在 `00-base/wordlists/custom/`，该目录不纳入校验清单。

### 实测用法

- CyberChef 解压后打开 `CyberChef_v11.5.0.html`，release 里没有 `index.html`。
- 7-Zip 命令是 `7zz`。
- 字典统一在 `/opt/wordlists/`。
