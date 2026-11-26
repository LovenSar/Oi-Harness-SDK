# 基础通用工具

> 目录：`00-base` ｜ 工具数：16

所有方向都要用到的地基。终端效率、文件识别、网络观测、解码编码、日志处理都在这里。这一层装不齐，后面的方向工具会因为缺依赖而跑不起来。

## 工具清单

| # | 工具 | 版本 | 用途 |
|---|---|---|---|
| 1 | **Python** | `3.15.2` | 几乎所有方向的脚本宿主。Crypto 用 sympy，Pwn 用 pwntools，AI 用 transformers，全靠它。 |
| 2 | **uv** | `0.9.7` | 极速 Python 包与环境管理器。装依赖比 pip 快一个量级，还能统一锁版本，智能体反复重建环境时省时间。 |
| 3 | **Git** | `2.53.0` | 拉工具源码、提交解题记录。离线打包时用 git bundle 做镜像。 |
| 4 | **7-Zip** | `26.06` | 通用解压。Misc 方向处理各种归档的首选，官方还提供 Linux 编译版。 |
| 5 | **jq / yq** | `jq 1.8.2 / yq 4.54.3` | 命令行处理 JSON 和 YAML。Web 题解析响应、ICS 解析配置、链上读事件都用它。 |
| 6 | **ripgrep / fd / fzf** | `rg 14.1 / fd 10.5.2 / fzf 0.75.0` | 极速搜索三件套。在大堆文件里找 flag、找关键字、找可疑函数，比 grep 快一个数量级。 |
| 7 | **OpenSSL** | `4.1.0` | 证书、TLS、编码转换。Web 题握手分析、Pwn 的 RSA 验证、ICS 设备通信调试都靠它。 |
| 8 | **Wireshark / tshark** | `4.6.9` | 抓包与协议解析。Web、ICS、Pwn 网络题都靠它，tsark 无界面更适合批处理和智能体调用。 |
| 9 | **Nmap** | `7.992` | 端口与服务扫描。Web 方向开局摸面、ICS 方向识别工控协议，都靠它和 NSE 脚本。 |
| 10 | **CyberChef** | `11.5.0` | 浏览器里的编解码流水线。适合人工快速试 Base64、Hex、URL 编码组合，离线时用官网离线版。 |
| 11 | **ExifTool** | `13.63` | 读图片音视频元数据。Misc 方向的经典入口，藏东西常塞在 EXIF 里。 |
| 12 | **ImageMagick** | `7.1.2-35` | 批量改图取通道。Misc 方向调像素、StegSolve 前的预处理都靠它。 |
| 13 | **ffmpeg** | `8.1.3` | 音视频转码与抽帧。Misc 方向处理音视频题、给视频题抽关键帧都靠它。 |
| 14 | **Netcat / socat** | `socat 1.8.0.3` | 网络胶水。Pwn 本地起服务、ICS 连串口、Web 端口转发，全靠它。 |
| 15 | **hashcat** | `8.0.0` | GPU 哈希爆破。Crypto 与 Misc 的哈希题常见突破口，比 CPU 字典快几十倍。 |
| 16 | **ripgrep-ctf 规则集 / SecLists** | `SecLists 2026.2` | 字典与规则集。Web 目录爆破、Crypto 口令爆破、ICS 默认口令，全靠它。 |

## 安装与常用命令

每项给出 Windows、macOS、Linux 三套命令。Windows 侧优先用 winget 与 choco，Linux 侧优先 apt，macOS 侧优先 brew。

### 1. Python `3.15.2`

几乎所有方向的脚本宿主。Crypto 用 sympy，Pwn 用 pwntools，AI 用 transformers，全靠它。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `winget install Python.Python.3.13` |
| macOS | `brew install python@3.13` |
| Linux | `apt install python3 python3-pip python3-venv` |

**常用命令**

```Windows
py -3.13 -m venv .venv && .venv\Scripts\activate
python3.13 -m venv .venv && source .venv/bin/activate
python3.13 -m venv .venv && source .venv/bin/activate
```

```Windows
pip install --upgrade pip
pip3 install --upgrade pip
pip3 install --upgrade pip
```

```Windows
python -c "import sys; print(sys.version)"
python3 -c "import sys; print(sys.version)"
python3 -c "import sys; print(sys.version)"
```

### 2. uv `0.9.7`

极速 Python 包与环境管理器。装依赖比 pip 快一个量级，还能统一锁版本，智能体反复重建环境时省时间。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `winget install astral-sh.uv` |
| macOS | `brew install uv` |
| Linux | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |

**常用命令**

```Windows
uv init && uv add pwntools
uv init && uv add pwntools
uv init && uv add pwntools
```

```Windows
uv pip install --system sympy
uv pip install --system sympy
uv pip install --system sympy
```

```Windows
uv run python exploit.py
uv run python exploit.py
uv run python exploit.py
```

### 3. Git `2.53.0`

拉工具源码、提交解题记录。离线打包时用 git bundle 做镜像。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `winget install Git.Git` |
| macOS | `brew install git` |
| Linux | `apt install git` |

**常用命令**

```Windows
git clone --depth 1 https://github.com/robertdavidgraham/ropper
git clone --depth 1 https://github.com/robertdavidgraham/ropper
git clone --depth 1 https://github.com/robertdavidgraham/ropper
```

```Windows
git bundle create tools.bundle --all
git bundle create tools.bundle --all
git bundle create tools.bundle --all
```

```Windows
git log --oneline -10
git log --oneline -10
git log --oneline -10
```

### 4. 7-Zip `26.06`

通用解压。Misc 方向处理各种归档的首选，官方还提供 Linux 编译版。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `winget install 7zip.7zip` |
| macOS | `brew install sevenzip p7zip` |
| Linux | `apt install p7zip-full` |

**常用命令**

```Windows
7z x challenge.zip -oout
7z x challenge.zip -oout
7z x challenge.zip -oout
```

```Windows
7z l challenge.tar.gz
7z l challenge.tar.gz
7z l challenge.tar.gz
```

```Windows
7z x -pinfected challenge.7z
7z x -pinfected challenge.7z
7z x -pinfected challenge.7z
```

### 5. jq / yq `jq 1.8.2 / yq 4.54.3`

命令行处理 JSON 和 YAML。Web 题解析响应、ICS 解析配置、链上读事件都用它。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `winget install jqlang.jq && winget install mikefarah.yq` |
| macOS | `brew install jq yq` |
| Linux | `apt install jq && wget -qO /usr/local/bin/yq https://github.com/mikefarah/yq/releases/latest/download/yq_linux_amd64 && chmod +x /usr/local/bin/yq` |

**常用命令**

```Windows
curl -s http://target/api | jq ".data[0].name"
curl -s http://target/api | jq ".data[0].name"
curl -s http://target/api | jq ".data[0].name"
```

```Windows
yq -y ".spec.template.spec.containers[0].image" deploy.yaml
yq -y ".spec.template.spec.containers[0].image" deploy.yaml
yq -y ".spec.template.spec.containers[0].image" deploy.yaml
```

### 6. ripgrep / fd / fzf `rg 14.1 / fd 10.5.2 / fzf 0.75.0`

极速搜索三件套。在大堆文件里找 flag、找关键字、找可疑函数，比 grep 快一个数量级。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `winget install BurntSushi.Ripgrep.MSVC && winget install sharkdp.fd && winget install junegunn.fzf` |
| macOS | `brew install ripgrep fd fzf` |
| Linux | `apt install ripgrep fd-find fzf` |

**常用命令**

```Windows
rg -i "flag\{|ctf\{" -g "*.txt"
rg -i "flag\{|ctf\{" -g "*.txt"
rg -i "flag\{|ctf\{" -g "*.txt"
```

```Windows
fd -e py -e js .
fd -e py -e js .
fd -e py -e js .
```

```Windows
fd . | fzf
fd . | fzf
fd . | fzf
```

### 7. OpenSSL `4.1.0`

证书、TLS、编码转换。Web 题握手分析、Pwn 的 RSA 验证、ICS 设备通信调试都靠它。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `winget install ShiningLight.OpenSSL.Light` |
| macOS | `brew install openssl@3` |
| Linux | `apt install openssl` |

**常用命令**

```Windows
openssl s_client -connect target:443 -servername target
openssl s_client -connect target:443 -servername target
openssl s_client -connect target:443 -servername target
```

```Windows
openssl x509 -in cert.pem -noout -text
openssl x509 -in cert.pem -noout -text
openssl x509 -in cert.pem -noout -text
```

```Windows
openssl enc -d -aes-256-cbc -in enc.bin -out dec.bin -K 0011.. -iv 2233..
openssl enc -d -aes-256-cbc -in enc.bin -out dec.bin -K 0011.. -iv 2233..
openssl enc -d -aes-256-cbc -in enc.bin -out dec.bin -K 0011.. -iv 2233..
```

### 8. Wireshark / tshark `4.6.9`

抓包与协议解析。Web、ICS、Pwn 网络题都靠它，tsark 无界面更适合批处理和智能体调用。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `winget install WiresharkFoundation.Wireshark` |
| macOS | `brew install --cask wireshark` |
| Linux | `apt install wireshark tshark` |

**常用命令**

```Windows
tshark -r cap.pcapng -Y "http.request" -T fields -e frame.number -e http.host -e http.request.uri
tshark -r cap.pcapng -Y "http.request" -T fields -e frame.number -e http.host -e http.request.uri
tshark -r cap.pcapng -Y "http.request" -T fields -e frame.number -e http.host -e http.request.uri
```

```Windows
tshark -r cap.pcapng -Y "tcp.port==8080" -w filtered.pcapng
tshark -r cap.pcapng -Y "tcp.port==8080" -w filtered.pcapng
tshark -r cap.pcapng -Y "tcp.port==8080" -w filtered.pcapng
```

### 9. Nmap `7.992`

端口与服务扫描。Web 方向开局摸面、ICS 方向识别工控协议，都靠它和 NSE 脚本。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `winget install Insecure.Nmap` |
| macOS | `brew install nmap` |
| Linux | `apt install nmap` |

**常用命令**

```Windows
nmap -sV -sC -p- 10.0.0.5
nmap -sV -sC -p- 10.0.0.5
nmap -sV -sC -p- 10.0.0.5
```

```Windows
nmap --script modbus-discover -p 502 10.0.0.5
nmap --script modbus-discover -p 502 10.0.0.5
nmap --script modbus-discover -p 502 10.0.0.5
```

```Windows
nmap -p 4840 --script enip-info 10.0.0.5
nmap -p 4840 --script enip-info 10.0.0.5
nmap -p 4840 --script enip-info 10.0.0.5
```

### 10. CyberChef `11.5.0`

浏览器里的编解码流水线。适合人工快速试 Base64、Hex、URL 编码组合，离线时用官网离线版。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载 offline.html 单文件版，双击打开` |
| macOS | `下载 offline.html 单文件版，双击打开` |
| Linux | `下载 offline.html 单文件版，双击打开` |

**常用命令**

```Windows
start gchq.github.io\CyberChef\cyberchef_offline.html
open cyberchef_offline.html
xdg-open cyberchef_offline.html
```

```Windows
certutil -decode data.b64 data.bin
base64 -D -i data.b64 -o data.bin
base64 -d data.b64 > data.bin
```

### 11. ExifTool `13.63`

读图片音视频元数据。Misc 方向的经典入口，藏东西常塞在 EXIF 里。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `winget install ExifTool.ExifTool` |
| macOS | `brew install exiftool` |
| Linux | `apt install libimage-exiftool-perl` |

**常用命令**

```Windows
exiftool image.jpg
exiftool image.jpg
exiftool image.jpg
```

```Windows
exiftool -b image.jpg exiftool.jpg
exiftool -b image.jpg exiftool.jpg
exiftool -b image.jpg exiftool.jpg
```

```Windows
exiftool -G -a -u image.jpg
exiftool -G -a -u image.jpg
exiftool -G -a -u image.jpg
```

### 12. ImageMagick `7.1.2-35`

批量改图取通道。Misc 方向调像素、StegSolve 前的预处理都靠它。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `winget install ImageMagick.ImageMagick` |
| macOS | `brew install imagemagick` |
| Linux | `apt install imagemagick` |

**常用命令**

```Windows
magick convert in.png -channel R -separate out_R.png
magick convert in.png -channel R -separate out_R.png
convert in.png -channel R -separate out_R.png
```

```Windows
magick identify -verbose in.png
magick identify -verbose in.png
identify -verbose in.png
```

```Windows
magick in.png -resize 800x out.png
magick in.png -resize 800x out.png
convert in.png -resize 800x out.png
```

### 13. ffmpeg `8.1.3`

音视频转码与抽帧。Misc 方向处理音视频题、给视频题抽关键帧都靠它。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `winget install Gyan.FFmpeg` |
| macOS | `brew install ffmpeg` |
| Linux | `apt install ffmpeg` |

**常用命令**

```Windows
ffmpeg -i in.mp4 -vf fps=1 out_%03d.png
ffmpeg -i in.mp4 -vf fps=1 out_%03d.png
ffmpeg -i in.mp4 -vf fps=1 out_%03d.png
```

```Windows
ffmpeg -i in.mov -vn -ac 1 -ar 44100 out.wav
ffmpeg -i in.mov -vn -ac 1 -ar 44100 out.wav
ffmpeg -i in.mov -vn -ac 1 -ar 44100 out.wav
```

```Windows
ffmpeg -i in.mp4 -af "volumedetect" -f null NUL
ffmpeg -i in.mp4 -af "volumedetect" -f null -
ffmpeg -i in.mp4 -af "volumedetect" -f null -
```

### 14. Netcat / socat `socat 1.8.0.3`

网络胶水。Pwn 本地起服务、ICS 连串口、Web 端口转发，全靠它。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `winget install Debian.socat` |
| macOS | `brew install socat` |
| Linux | `apt install netcat-openbsd socat` |

**常用命令**

```Windows
socat TCP-LISTEN:1337,reuseaddr,fork EXEC:"./pwn",pty
socat TCP-LISTEN:1337,reuseaddr,fork EXEC:"./pwn",pty
socat TCP-LISTEN:1337,reuseaddr,fork EXEC:"./pwn",pty
```

```Windows
ncat -v target 8080
nc -v target 8080
nc -v target 8080
```

```Windows
socat -d -d TCP:target:8080 TCP-LISTEN:9090,fork
socat -d -d TCP:target:8080 TCP-LISTEN:9090,fork
socat -d -d TCP:target:8080 TCP-LISTEN:9090,fork
```

### 15. hashcat `8.0.0`

GPU 哈希爆破。Crypto 与 Misc 的哈希题常见突破口，比 CPU 字典快几十倍。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `winget install hashcat.hashcat` |
| macOS | `brew install hashcat` |
| Linux | `apt install hashcat` |

**常用命令**

```Windows
hashcat -m 0 hash.txt rockyou.txt
hashcat -m 0 hash.txt rockyou.txt
hashcat -m 0 hash.txt rockyou.txt
```

```Windows
hashcat -m 100 hash.txt -a 3 ?a?a?a?a?a
hashcat -m 100 hash.txt -a 3 ?a?a?a?a?a
hashcat -m 100 hash.txt -a 3 ?a?a?a?a?a
```

```Windows
hashcat --example-hashes | more
hashcat --example-hashes | less
hashcat --example-hashes | less
```

### 16. ripgrep-ctf 规则集 / SecLists `SecLists 2026.2`

字典与规则集。Web 目录爆破、Crypto 口令爆破、ICS 默认口令，全靠它。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `git clone --depth 1 https://github.com/danielmiessler/SecLists.git` |
| macOS | `git clone --depth 1 https://github.com/danielmiessler/SecLists.git` |
| Linux | `git clone --depth 1 https://github.com/danielmiessler/SecLists.git` |

**常用命令**

```Windows
ffuf -u http://target/FUZZ -w SecLists\Discovery\Web-Content\common.txt
ffuf -u http://target/FUZZ -w SecLists/Discovery/Web-Content/common.txt
ffuf -u http://target/FUZZ -w SecLists/Discovery/Web-Content/common.txt
```

```Windows
hashcat -m 100 hash.txt -r SecLists\Passwords\leaked-passwords-win.txt
hashcat -m 100 hash.txt -r SecLists/Passwords/leaked-passwords-win.txt
hashcat -m 100 hash.txt -r SecLists/Passwords/leaked-passwords-win.txt
```

<!-- OFFLINE-TOOLKIT:BEGIN -->
## 离线包（已随目录提供）

目标平台为 Ubuntu 22.04 x86_64。下表文件位于本目录 `packages/`，校验值记录在根目录 `MANIFEST.json`，可用 `python fetch_tools.py --check` 复核。

| 工具 | 版本 | 文件 | 大小 | 安装位置 | 说明 |
| --- | --- | --- | --- | --- | --- |
| uv | `0.13.7` | `uv-x86_64-unknown-linux-musl.tar.gz` | 17.5 MB | /usr/local/bin/uv | 静态 musl 构建，解压即用 |
| ripgrep | `15.2.0` | `ripgrep-15.2.0-x86_64-unknown-linux-musl.tar.gz` | 2.2 MB | /usr/local/bin/rg | 静态 musl 构建 |
| fd | `10.5.2` | `fd-v10.5.2-x86_64-unknown-linux-musl.tar.gz` | 1.7 MB | /usr/local/bin/fd | 静态 musl 构建 |
| fzf | `0.75.0` | `fzf-0.75.0-linux_amd64.tar.gz` | 2.2 MB | /usr/local/bin/fzf | 单二进制 |
| jq | `1.8.2` | `jq-linux-amd64` | 2.2 MB | /usr/local/bin/jq | 静态单二进制 |
| yq | `4.54.3` | `yq_linux_amd64.tar.gz` | 6.0 MB | /usr/local/bin/yq | 单二进制 |
| 7-Zip | `26.06` | `7z2606-linux-x64.tar.xz` | 1.5 MB | /opt/7zip + /usr/local/bin/7zz | 官方 Linux 命令行版 |
| CyberChef | `11.5.0` | `CyberChef_8cd426dd4f40f1423912d5fad91b578a86a65112.zip` | 79.3 MB | /opt/cyberchef | 离线静态网页，解压后 index.html 直接打开 |

字典文件位于 `wordlists/`，镜像内安装到 `/opt/wordlists/`：

| 工具 | 版本 | 文件 | 大小 | 安装位置 | 说明 |
| --- | --- | --- | --- | --- | --- |
| wordlist-rockyou | `SecLists` | `rockyou.txt.tar.gz` | 50.8 MB | /opt/wordlists/passwords/ | rockyou 字典，解压后约 139 MB |
| wordlist-10k-most-common | `SecLists` | `10k-most-common.txt` | 71.3 KB | /opt/wordlists/passwords/ | 最常见的 1 万口令 |
| wordlist-top-passwords | `SecLists` | `top-passwords-shortlist.txt` | 194 B | /opt/wordlists/passwords/ | 极短口令名单，适合快速试错 |
| wordlist-500-worst | `SecLists` | `500-worst-passwords.txt` | 3.4 KB | /opt/wordlists/passwords/ | 500 个最差口令 |
| wordlist-default-passwords | `SecLists` | `default-passwords.csv` | 88.7 KB | /opt/wordlists/passwords/ | 设备与中间件默认口令总表 |
| wordlist-default-ssh | `SecLists` | `ssh-betterdefaultpasslist.txt` | 2.0 KB | /opt/wordlists/passwords/ | SSH 默认口令 |
| wordlist-default-ftp | `SecLists` | `ftp-betterdefaultpasslist.txt` | 955 B | /opt/wordlists/passwords/ | FTP 默认口令 |
| wordlist-default-mssql | `SecLists` | `mssql-betterdefaultpasslist.txt` | 1.0 KB | /opt/wordlists/passwords/ | MSSQL 默认口令 |
| wordlist-default-mysql | `SecLists` | `mysql-betterdefaultpasslist.txt` | 343 B | /opt/wordlists/passwords/ | MySQL 默认口令 |
| wordlist-default-postgres | `SecLists` | `postgres-betterdefaultpasslist.txt` | 124 B | /opt/wordlists/passwords/ | PostgreSQL 默认口令 |
| wordlist-default-tomcat | `SecLists` | `tomcat-betterdefaultpasslist.txt` | 1.1 KB | /opt/wordlists/passwords/ | Tomcat 管理后台默认口令 |
| wordlist-default-oracle | `SecLists` | `oracle-betterdefaultpasslist.txt` | 10.2 KB | /opt/wordlists/passwords/ | Oracle 默认口令 |
| wordlist-default-telnet | `SecLists` | `telnet-betterdefaultpasslist.txt` | 2.3 KB | /opt/wordlists/passwords/ | Telnet 默认口令 |
| wordlist-default-vnc | `SecLists` | `vnc-betterdefaultpasslist.txt` | 330 B | /opt/wordlists/passwords/ | VNC 默认口令 |
| wordlist-top-usernames | `SecLists` | `top-usernames-shortlist.txt` | 112 B | /opt/wordlists/usernames/ | 常见用户名短名单 |
| wordlist-cirt-usernames | `SecLists` | `cirt-default-usernames.txt` | 6.2 KB | /opt/wordlists/usernames/ | CIRT 默认用户名 |
| wordlist-names | `SecLists` | `names.txt` | 73.5 KB | /opt/wordlists/usernames/ | 常见人名，社工与用户名枚举 |
| wordlist-web-common | `SecLists` | `common.txt` | 37.6 KB | /opt/wordlists/web/ | Web 目录常见路径 |
| wordlist-raft-medium-dirs | `SecLists` | `raft-medium-directories.txt` | 244.6 KB | /opt/wordlists/web/ | raft 中字典，目录爆破主力 |
| wordlist-raft-medium-files | `SecLists` | `raft-medium-files.txt` | 219.1 KB | /opt/wordlists/web/ | raft 文件名枚举 |
| wordlist-raft-small-dirs | `SecLists` | `raft-small-directories.txt` | 159.4 KB | /opt/wordlists/web/ | raft 小字典，快速扫描 |
| wordlist-raft-small-words | `SecLists` | `raft-small-words.txt` | 340.4 KB | /opt/wordlists/web/ | raft 小词表 |
| wordlist-quickhits | `SecLists` | `quickhits.txt` | 39.3 KB | /opt/wordlists/web/ | 高命中的备份/配置文件路径 |
| wordlist-big | `SecLists` | `big.txt` | 162.5 KB | /opt/wordlists/web/ | 通用大字典 |
| wordlist-burp-params | `SecLists` | `burp-parameter-names.txt` | 52.9 KB | /opt/wordlists/web/ | Burp 参数名，配合 Arjun/ffuf |
| wordlist-dirbuster-medium | `dirbuster` | `directory-list-2.3-medium.txt` | 2.1 MB | /opt/wordlists/web/ | DirBuster 2.3 中字典 |
| wordlist-dirbuster-small | `dirbuster` | `directory-list-2.3-small.txt` | 794.0 KB | /opt/wordlists/web/ | DirBuster 2.3 小字典 |
| wordlist-bo0om-fuzz | `bo0oM/fuzz.txt` | `fuzz.txt` | 77.3 KB | /opt/wordlists/web/ | 社区维护的敏感文件/目录清单 |
| wordlist-api-endpoints | `SecLists` | `api-endpoints.txt` | 4.4 KB | /opt/wordlists/web/ | 常见 API 端点 |
| wordlist-subdomains-5000 | `SecLists` | `subdomains-top1million-5000.txt` | 29.4 KB | /opt/wordlists/dns/ | 前 5000 子域名 |
| wordlist-subdomains-20000 | `SecLists` | `subdomains-top1million-20000.txt` | 132.4 KB | /opt/wordlists/dns/ | 前 20000 子域名 |
| wordlist-subdomains-110000 | `SecLists` | `subdomains-top1million-110000.txt` | 1.3 MB | /opt/wordlists/dns/ | 前 110000 子域名 |
| wordlist-dns-jhaddix | `SecLists` | `dns-Jhaddix.txt` | 25.3 MB | /opt/wordlists/dns/ | Jhaddix DNS 大字典 |
| wordlist-sqli-generic | `SecLists` | `SQLi-Generic.txt` | 5.3 KB | /opt/wordlists/fuzzing/ | 通用 SQL 注入 payload |
| wordlist-xss-jhaddix | `SecLists` | `XSS-Jhaddix.txt` | 18.6 KB | /opt/wordlists/fuzzing/ | XSS payload 集 |
| wordlist-lfi-jhaddix | `SecLists` | `LFI-Jhaddix.txt` | 31.9 KB | /opt/wordlists/fuzzing/ | 路径穿越与 LFI payload |
| wordlist-command-injection | `SecLists` | `command-injection-commix.txt` | 918.1 KB | /opt/wordlists/fuzzing/ | 命令注入 payload |
| wordlist-xxe | `SecLists` | `XXE-Fuzzing.txt` | 4.7 KB | /opt/wordlists/fuzzing/ | XXE payload |
| wordlist-http-methods | `SecLists` | `http-request-methods.txt` | 688 B | /opt/wordlists/fuzzing/ | HTTP 方法枚举 |
| wordlist-special-chars | `SecLists` | `special-chars.txt` | 64 B | /opt/wordlists/fuzzing/ | 特殊字符集 |

## Python 依赖（镜像构建时预装）

本方向需要的 Python 包已经整理为 `requirements/00-base.txt`。镜像构建阶段联网安装，运行阶段不再访问 PyPI：

```bash
python3 -m pip install -r requirements/00-base.txt
```

```text
requests>=2.31
beautifulsoup4>=4.12
lxml>=5.0
pyyaml>=6.0
rich>=13.7
tqdm>=4.66
httpx>=0.27
websockets>=12.0
dnspython>=2.4
python-dateutil>=2.8
ipython>=8.20
```

`requirements/all.txt` 汇总了除 PyTorch 之外的全部方向依赖；`requirements/08-ai-torch.txt` 单独放置体积较大的 PyTorch 相关包。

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

## 安装到镜像

在联网构建阶段执行 `bash install/install.sh`，会把本目录的全部制品解包、安装到 `/opt/ctf-tools` 并写入 `/etc/profile.d/ctf-toolkit.sh`。也可以直接用 `install/Dockerfile.toolkit` 构建带工具链的 Ubuntu 22.04 基础镜像。
<!-- OFFLINE-TOOLKIT:END -->
