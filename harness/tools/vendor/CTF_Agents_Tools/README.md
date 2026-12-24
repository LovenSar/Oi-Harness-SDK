# CTF 智能体工具箱

> 按 CTF 技术方向组织的命令行工具集合。每个方向一个文件夹，工具带版本号、安装方式与三平台命令样例。

**筛选范围**：只收录能直接装在个人工作机上的工具。不含虚拟机与自动化浏览器。Docker 只作为可选的靶场隔离手段出现在命令示例里，不是必装项。

**离线制品**：仓库只提交工具清单 `toolkit.json`、下载脚本、安装说明与 `MANIFEST.json` 记录，不随 Git 分发上游二进制或字典。`NN-方向/packages/` 与 `00-base/wordlists/` 均被 `.gitignore` 忽略，首次使用需按 `MANIFEST.json` 用 `fetch_tools.py` 拉取：`python fetch_tools.py` 会按 `toolkit.json` 下载到 `ROOT/<category>/<file>`，计算 SHA256 后写入 `MANIFEST.json`；`python fetch_tools.py --check` 对照 `MANIFEST.json` 校验文件存在、大小与 SHA256。`requirements/` 存放镜像构建阶段要预装的 Python 库。完整封装步骤见 [`OFFLINE_IMAGE.md`](./OFFLINE_IMAGE.md)。

**命令样例覆盖**：Windows、macOS、Linux 三套。Windows 优先 winget 与 choco，macOS 优先 brew，Linux 优先 apt。

**版本号来源**：取各项目官方 release 页或包管理器 registry 的最新稳定版，GitHub 项目取 releases 标签。部分项目只发布 nightly 或滚动标签，已在表格中注明。

---

## 目录结构

```
CTF_Agents_Tools/
├── README.md                  本文件，工具总览与索引
├── 00-base/                      基础通用工具  (16 个工具)
├── 01-misc/                      杂项与文件隐写  (16 个工具)
├── 02-crypto/                    密码学  (14 个工具)
├── 03-web/                       Web 与渗透  (15 个工具)
├── 04-pwn/                       二进制漏洞利用  (11 个工具)
├── 05-reverse/                   逆向工程  (11 个工具)
├── 06-assembly/                  汇编与可执行文件格式  (8 个工具)
├── 07-android/                   安卓应用  (10 个工具)
├── 08-ai/                        AI 与大模型安全  (10 个工具)
├── 09-ics/                       工控系统  (10 个工具)
├── 10-blockchain/                区块链  (11 个工具)
```

## 离线制品与字典

| 路径 | 内容 |
| --- | --- |
| `NN-方向/packages/` | 运行 `fetch_tools.py` 下载生成的离线制品，目标平台 Ubuntu 22.04 x86_64；被 `.gitignore` 忽略 |
| `00-base/wordlists/` | 运行 `fetch_tools.py` 下载生成的口令、用户名、Web 目录、DNS、SQLi/XSS/LFI payload 字典；被 `.gitignore` 忽略 |
| `requirements/` | 镜像构建阶段要预装的 Python 库，`all.txt` 汇总主环境全部方向（不含 `08-ai-torch.txt` 与独立环境的 `10-blockchain-analysis.txt`） |
| `MANIFEST.json` | 140 条制品的实际大小与 SHA-256 |
| `toolkit.json` | 140 条离线制品的下载清单 |
| `fetch_tools.py` | 下载、跳过已存在文件、校验完整性 |
| `install/install.sh` | 在镜像构建阶段解包并安装全部工具 |
| `install/Dockerfile.toolkit` | 直接构建带工具链的 Ubuntu 22.04 基础镜像 |

当前仓库中 `00-base/` 仅包含 `README.md`，不包含本地 `packages/` 或 `wordlists/`。`fetch_tools.py` 支持 `--category`、`--only`、`--check`、`--force`、`--jobs`；已有非空文件默认跳过，`--force` 才覆盖；`--check` 在缺失或校验不匹配时返回 1。字典按用途分类，包括 `rockyou`、Top 10k、默认口令、DirBuster 2.3、raft、quickhits、子域名、SQLi/XSS/LFI/命令注入 payload。用法示例写在各方向 README 的「离线包」一节和 [`OFFLINE_IMAGE.md`](./OFFLINE_IMAGE.md)。

- [离线镜像封装说明](OFFLINE_IMAGE.md)
- [Docker 与虚拟机封装清单](DOCKER.md)
- [Python 预装依赖](PYTHON.md)
- [build-host 实测结果](TEST_RESULTS.md)

## 方向索引

| 目录 | 方向 | 工具数 | 核心工具 |
|---|---|---|---|
| [`00-base`](./00-base/README.md) | 基础通用工具 | 16 | Python、uv、Git、7-Zip |
| [`01-misc`](./01-misc/README.md) | 杂项与文件隐写 | 16 | binwalk、unblob、foremost、zsteg |
| [`02-crypto`](./02-crypto/README.md) | 密码学 | 14 | SageMath、PARI/GP、sympy / gmpy2、PyCryptodome / cryptography |
| [`03-web`](./03-web/README.md) | Web 与渗透 | 15 | Burp Suite、OWASP ZAP、mitmproxy、sqlmap |
| [`04-pwn`](./04-pwn/README.md) | 二进制漏洞利用 | 11 | pwntools、ROPgadget / ropper、one_gadget / libc-database、GDB / pwndbg / GEF / peda |
| [`05-reverse`](./05-reverse/README.md) | 逆向工程 | 11 | IDA Pro / IDA Free、Ghidra、x64dbg / WinDbg、OllyDbg / Detect It Easy |
| [`06-assembly`](./06-assembly/README.md) | 汇编与可执行文件格式 | 8 | NASM / YASM、GNU binutils、pyelftools / pefile / LIEF、objcopy / elfedit / patchelf |
| [`07-android`](./07-android/README.md) | 安卓应用 | 10 | Android SDK build-tools / platform-tools、jadx、apktool / smali / baksmali、dex2jar / enjarify / JAD-GUI |
| [`08-ai`](./08-ai/README.md) | AI 与大模型安全 | 10 | PyTorch / transformers、llama.cpp / Ollama、vLLM / safetensors / onnxruntime、garak |
| [`09-ics`](./09-ics/README.md) | 工控系统 | 10 | OpenPLC、pymodbus / mbpoll、snap7 / s7scan / plcscan、cpppo / pydnp3 / opendnp3 |
| [`10-blockchain`](./10-blockchain/README.md) | 区块链 | 11 | Foundry (forge / cast / anvil / chisel)、Hardhat、solc / solc-select / svm、Slither |

合计 **132** 个工具，覆盖 11 个方向。

---

## 基础通用工具 `00-base`

所有方向都要用到的地基。终端效率、文件识别、网络观测、解码编码、日志处理都在这里。这一层装不齐，后面的方向工具会因为缺依赖而跑不起来。

| # | 工具 | 版本 | 用途 |
|---|---|---|---|
| 1 | Python | `3.15.2` | 几乎所有方向的脚本宿主。Crypto 用 sympy，Pwn 用 pwntools，AI 用 transformers，全靠它。 |
| 2 | uv | `0.13.7` | 极速 Python 包与环境管理器。装依赖比 pip 快一个量级，还能统一锁版本，智能体反复重建环境时省时间。 |
| 3 | Git | `2.53.0` | 拉工具源码、提交解题记录。离线打包时用 git bundle 做镜像。 |
| 4 | 7-Zip | `26.06` | 通用解压。Misc 方向处理各种归档的首选，官方还提供 Linux 编译版。 |
| 5 | jq / yq | `jq 1.8.2 / yq 4.54.3` | 命令行处理 JSON 和 YAML。Web 题解析响应、ICS 解析配置、链上读事件都用它。 |
| 6 | ripgrep / fd / fzf | `rg 15.2.0 / fd 10.5.2 / fzf 0.75.0` | 极速搜索三件套。在大堆文件里找 flag、找关键字、找可疑函数，比 grep 快一个数量级。 |
| 7 | OpenSSL | `4.1.0` | 证书、TLS、编码转换。Web 题握手分析、Pwn 的 RSA 验证、ICS 设备通信调试都靠它。 |
| 8 | Wireshark / tshark | `4.6.9` | 抓包与协议解析。Web、ICS、Pwn 网络题都靠它，tsark 无界面更适合批处理和智能体调用。 |
| 9 | Nmap | `7.992` | 端口与服务扫描。Web 方向开局摸面、ICS 方向识别工控协议，都靠它和 NSE 脚本。 |
| 10 | CyberChef | `11.5.0` | 浏览器里的编解码流水线。适合人工快速试 Base64、Hex、URL 编码组合，离线时用官网离线版。 |
| 11 | ExifTool | `13.63` | 读图片音视频元数据。Misc 方向的经典入口，藏东西常塞在 EXIF 里。 |
| 12 | ImageMagick | `7.1.2-35` | 批量改图取通道。Misc 方向调像素、StegSolve 前的预处理都靠它。 |
| 13 | ffmpeg | `8.1.3` | 音视频转码与抽帧。Misc 方向处理音视频题、给视频题抽关键帧都靠它。 |
| 14 | Netcat / socat | `socat 1.8.0.3` | 网络胶水。Pwn 本地起服务、ICS 连串口、Web 端口转发，全靠它。 |
| 15 | hashcat | `8.0.0` | GPU 哈希爆破。Crypto 与 Misc 的哈希题常见突破口，比 CPU 字典快几十倍。 |
| 16 | ripgrep-ctf 规则集 / SecLists | `SecLists 2026.2` | 字典与规则集。Web 目录爆破、Crypto 口令爆破、ICS 默认口令，全靠它。 |

详细安装与命令见 [`00-base/README.md`](./00-base/README.md)

## 杂项与文件隐写 `01-misc`

题型最杂的方向。文件头伪装、嵌套压缩包、图片隐写、音频频谱、内存镜像取证都归这里。核心思路是先把文件结构剥干净，再找异常。

| # | 工具 | 版本 | 用途 |
|---|---|---|---|
| 1 | binwalk | `3.1.0` | 固件与文件的自动特征识别。扫出嵌入的压缩包、固件头、文件系统，直接拆开。 |
| 2 | unblob | `26.6.4` | 复杂嵌套格式解包。binwalk 拆不动的时候换它，能处理多层压缩和自定义容器。 |
| 3 | foremost | `0.7.1` | 按文件特征切分恢复。文件被拼接或删除后，用它把里面的内容捞出来。 |
| 4 | zsteg | `0.2.14` | PNG 与 BMP 的 LSB 隐写扫描。一条命令列出所有低位通道里藏的东西。 |
| 5 | StegSolve | `1.0.7` | 图片隐写图形化工具。通道分离、位平面、颜色滤镜全在界面里，肉眼找异常最快。 |
| 6 | stegseek | `0.6.1` | 对 steghide 做高速口令爆破。原版 steghide 极慢，stegseek 快几个数量级。 |
| 7 | openstego | `0.8.6` | 现代水印工具。它做的 LSB 水印 stegsolve 未必看得出来，需要用对工具提取。 |
| 8 | pngcheck | `1.2.0` | 校验 PNG 结构与 CRC。文件被改过或拼接过，它能立刻指出哪块坏了。 |
| 9 | SoX / Audacity | `SoX 14.4.2 / Audacity 4.0.2` | 音频处理。频谱图和波形是找 DTMF、频谱隐写、逆向音频的主要入口。 |
| 10 | Sonic Visualiser | `5.2.1` | 频谱与相位可视化。音频题的频谱细节比 Audacity 看得清楚得多。 |
| 11 | qpdf / pdfid / peepdf | `qpdf 12.4.2` | PDF 结构拆解。能解掉嵌套对象流、JS 动作和隐藏附件。 |
| 12 | oletools / msoffcrypto-tool | `oletools 0.60.2 / msoffcrypto-tool 6.1.0` | Office 文档的宏提取与加密破解。加密 Office 题的标准两步走。 |
| 13 | Volatility 3 | `2.28.2` | 内存取证框架。从内存镜像里挖出进程、网络连接、注入痕迹。 |
| 14 | Sleuth Kit | `4.0.0` | 磁盘镜像文件系统分析。恢复删除文件、还原分区，Linux 下直接用 sleuthkit 命令。 |
| 15 | Scapy | `2.8.0` | Python 构造与解析数据包。自定义协议、畸形包、流量重放都靠它。 |
| 16 | CyberChef 离线版 | `11.5.0` | 编解码流水线。Misc 里各种编码套编码的题，用它省大量手写脚本时间。 |

详细安装与命令见 [`01-misc/README.md`](./01-misc/README.md)

## 密码学 `02-crypto`

数学与实现两条线。经典密码考实现漏洞，现代密码考数学推导。大数、有限域、椭圆曲线离不开 Sage 和 PARI，破解侧靠格攻击和整数分解。

| # | 工具 | 版本 | 用途 |
|---|---|---|---|
| 1 | SageMath | `11.0.beta6` | 数论与代数系统。有限域、格基约减、椭圆曲线、自同态密码的母语环境。 |
| 2 | PARI/GP | `2.19.0` | 高精度数论计算。大数分解、椭圆曲线点乘速度比纯 Python 快几个数量级。 |
| 3 | sympy / gmpy2 | `sympy 1.14.0 / gmpy2 2.3.2` | Python 侧符号数学与高速大数。写解法脚本的主力，gmpy2 提供底层加速。 |
| 4 | PyCryptodome / cryptography | `pycryptodome 4.4.0 / cryptography 50.0.2` | 标准算法的 Python 实现。对称、非对称、签名都能直接调，省掉手写实现的坑。 |
| 5 | z3-solver | `5.4.1.0` | 约束求解器。CTF 杂题里近一半能直接建模求解，比硬算快得多。 |
| 6 | fpylll / flatter | `fpylll 0.6.4 / flatter 0.1.0` | 格基约减。RSA 低指数、LLL、Coppersmith 类攻击的基础，flatter 比 fplll 快很多。 |
| 7 | RsaCtfTool | `1.1` | RSA 攻击面自动枚举。先跑一遍能省大量手工试参数的时间。 |
| 8 | yafu / msieve / gmp-ecm | `gmp-ecm 6.3.0` | 大整数分解工具链。中等规模 RSA 与通用大数分解的主力，比 Python 快几个量级。 |
| 9 | cado-nfs | `2.0.1` | 数域筛。超大 RSA 的最后手段，需要多核和较长时间，配置完基本就等结果。 |
| 10 | hashcat / John the Ripper | `hashcat 8.0.0 / John 1.9.0-Jumbo` | 哈希爆破。hashcat 走 GPU，John 的格式支持最全，两者互补。 |
| 11 | xortool / hashpumpy | `xortool 1.1.0 / hashpumpy 1.2` | 异或分析与哈希长度扩展。杂项加密题的常见两件套。 |
| 12 | PadBuster | `1.4` | 分组密码 padding oracle 的成套流程。自动遍历填充，自动判断响应差异。 |
| 13 | Crypto-Attacks | `master` | 现成攻击脚本合集。格攻击、Coppersmith、ECDSA 弱签名都有现成实现。 |
| 14 | OpenSSL | `4.1.0` | 证书与编解码。RSA 私钥格式转换、DES 弱密钥检查、证书解析都靠它。 |

详细安装与命令见 [`02-crypto/README.md`](./02-crypto/README.md)

## Web 与渗透 `03-web`

目录爆破、注入、反序列化、认证绕过。手工测试用 Burp，批量自动化用 sqlmap 与 ffuf，脚本化抓包用 mitmproxy。注意这是合法授权范围内的 CTF 靶场使用。

| # | 工具 | 版本 | 用途 |
|---|---|---|---|
| 1 | Burp Suite | `2026.11.1` | Web 安全主力工作台。手工改包、字典爆破、脚本扩展都在这里。Community 版免费。 |
| 2 | OWASP ZAP | `2026.11.11` | 免费替代 Burp 的扫描器。支持被动扫描，适合只想拿报告不手工操作的场景。 |
| 3 | mitmproxy | `12.3.1` | 可脚本化代理。能写 Python 脚本改包、批量重放，智能体最友好的 Web 工具。 |
| 4 | sqlmap | `1.10.11` | SQL 注入自动化。检测、枚举、导出数据一条命令走完。 |
| 5 | ffuf / dirsearch / feroxbuster | `ffuf 2.3.0 / dirsearch 0.5.0 / feroxbuster 2.13.1` | 目录与参数爆破三选二。ffuf 最灵活，dirsearch 报整，feroxbuster 速度快。 |
| 6 | nuclei | `3.11.1` | 模板化漏洞验证。几千个模板覆盖常见框架漏洞，扫描后直接给复现路径。 |
| 7 | whatweb / wafw00f / nikto | `WhatWeb 0.6.4 / wafw00f 2.4.2 / nikto 2.6.1` | 指纹识别三件套。先摸清框架再决定打哪条链，能省掉大量盲目尝试。 |
| 8 | jwt_tool | `2.3.0` | JWT 全套操作。算法混淆、密钥爆破、伪造签名一条命令走完。 |
| 9 | ysoserial / ysoserial.net / PHPGGC | `master` | 反序列化 payload 生成器。Java、.NET、PHP 三条生态各一个，按目标框架选。 |
| 10 | marshalsec / SSRFmap / Gopherus | `master` | JNDI 注入服务端与 SSRF 利用链生成。gopherus 能把 payload 变成可用 URL。 |
| 11 | commix / SSTImap / XSStrike / dalfox | `commix 4.1 / XSStrike 3.1.6 / dalfox 3.3.0` | 命令注入、模板注入、XSS 三条注入线的自动化检测与利用。 |
| 12 | git-dumper / dvcs-ripper / flask-unsign | `git-dumper 1.0.9 / flask-unsign 1.2.1` | 源码泄露还原与 Flask 会话伪造。泄露 .git 或 .svn 的题直接用它们还原。 |
| 13 | chisel / ligolo-ng / proxychains-ng | `chisel 1.13.0 / proxychains-ng 4.17` | 内网穿透与代理链。多段网络拓扑的题里，工具本身要先打通隧道。 |
| 14 | Arjun / NoSQLMap / XXEinjector | `Arjun 2.2.7` | 隐藏参数发现与 NoSQL、XXE 专用利用。Arjun 能找出扫描器扫不到的参数。 |
| 15 | curl / httpie / wget | `curl 8.x / httpie 3.x` | 手工发请求的基础。脚本化抓包改包时，它们比浏览器更好复现。 |

详细安装与命令见 [`03-web/README.md`](./03-web/README.md)

## 二进制漏洞利用 `04-pwn`

栈溢出、堆利用、格式化字符串、内核与浏览器漏洞。核心是 pwntools 加 gdb 动态调试，加 libc 数据库查偏移。RCE 只能在授权靶场环境使用。

| # | 工具 | 版本 | 用途 |
|---|---|---|---|
| 1 | pwntools | `4.15.0` | 漏洞利用的事实标准框架。ROP 链构造、远程交互、格式串自动生成都在里面。 |
| 2 | ROPgadget / ropper | `ROPgadget 7.7 / ropper 1.13.13` | gadget 搜索。两者结果互补，ROPgadget 全量列举，ropper 支持按寄存器过滤。 |
| 3 | one_gadget / libc-database | `one_gadget 2.1.1` | libc 里一发 getshell 的偏移，以及按符号尾数反查 libc 版本。查到版本才能算出正确偏移。 |
| 4 | GDB / pwndbg / GEF / peda | `gdb 18.1 / pwndbg 2026.10.28 / GEF 2026.01` | 动态调试四选二。堆题看 pwndbg 最清楚，gef 通用性最好，peda 是老牌兼容方案。 |
| 5 | patchelf / seccomp-tools | `patchelf 0.19.3 / seccomp-tools 1.7.1` | 改 ELF 解释器与 rpath，看沙箱放行的系统调用。判断该走 ORW 还是 getshell。 |
| 6 | angr / Triton / Qiling | `angr 10.0.6 / Triton 0.9 / Qiling 1.4.11` | 符号执行与模拟执行。约束太复杂手工逆不动时，用它们找路径或还原算法。 |
| 7 | capstone / keystone / unicorn | `capstone 5.0.9 / keystone 0.9.2 / unicorn 2.1.4` | 汇编、反汇编、模拟执行三件套。写 shellcode 与指令级分析的基础件。 |
| 8 | AFL++ / honggfuzz | `AFL++ 5.03c / honggfuzz 2.6` | 模糊测试。部分题目直接 fuzz 出崩溃点，比手工审计快得多。 |
| 9 | qemu-user-static | `11.1.3` | 非 x86 架构的用户态执行。ARM、MIPS 题用它跑起来看行为。 |
| 10 | pwninit / libc-blame / vmlinux-to-elf | `master` | 一键配环境与内核符号还原。pwninit 能自动把 checksec、libc 版本都配好。 |
| 11 | checksec / ROPgadget 联动 | `随 pwntools` | 二进制安全属性检查。NX、PIE、Canary、RELRO 一眼看清，决定利用路线。 |

详细安装与命令见 [`04-pwn/README.md`](./04-pwn/README.md)

## 逆向工程 `05-reverse`

从二进制里还原逻辑。静态看 IDA、Ghidra，动态看 x64dbg、WinDbg，脚本化看 radare2、angr。Java、.NET、Python 各自的反编译工具要单独准备。

| # | 工具 | 版本 | 用途 |
|---|---|---|---|
| 1 | IDA Pro / IDA Free | `IDA 9.5` | 商业级反编译器，反编译质量最高。Free 版免费但只支持 x86，Pro 需要授权。 |
| 2 | Ghidra | `12.2` | NSA 开源全架构反编译器。免费且支持最广，脚本能力也够用。 |
| 3 | x64dbg / WinDbg | `x64dbg 2026.05.27` | Windows 动态调试主力。x64dbg 调用户态程序，WinDbg 调内核与驱动，也看崩溃转储。 |
| 4 | OllyDbg / Detect It Easy | `DIE db` | OllyDbg 兼容老 32 位壳题，DIE 识别壳与编译器。遇到老程序先用 DIE 看壳。 |
| 5 | dnSpyEx / ILSpy | `dnSpyEx 6.6.0 / ILSpy 11.2` | .NET 反编译与调试。dnSpyEx 能直接改程序集并重新编译。 |
| 6 | jadx / CFR / Procyon / JD-GUI | `jadx 1.5.6 / CFR 0.152` | Java 反编译四件套。jadx 出项目结构，CFR 与 Procyon 补细节，JD-GUI 看单个类。 |
| 7 | PyInstaller 还原 / uncompyle6 / pycdc | `pyinstxtractor 2026.07 / uncompyle6 3.9.3` | Python 字节码还原。PyInstaller 打包的题先用 pyinstxtractor 拆出 pyc。 |
| 8 | UPX / capa / FLOSS / YARA | `UPX 5.3.0 / capa 10.0.0 / FLOSS 4.0.0` | 脱壳与静态识别。capa 识别能力，FLOSS 还原混淆字符串，YARA 做规则匹配。 |
| 9 | Frida / objection | `Frida 17.26.2 / objection 1.12.5` | 动态插桩。运行时改参数、抓函数调用、绕过检测，移动与桌面通用。 |
| 10 | RetDec / Miasm / Qiling | `RetDec 5.0 / Miasm 0.1.5` | 反编译到 C 与中间表示。Qiling 做用户态模拟，脱离真机跑程序。 |
| 11 | Il2CppDumper / AssetRipper | `Il2CppDumper 6.7.46 / AssetRipper 2.0.0` | Unity 游戏资源还原。IL2CPP 编译的游戏用它导出类结构与元数据。 |

详细安装与命令见 [`05-reverse/README.md`](./05-reverse/README.md)

## 汇编与可执行文件格式 `06-assembly`

底层两件事。写 shellcode 靠汇编器，读可执行文件结构靠 pyelftools、pefile、LIEF。三大主流格式 ELF、PE、Mach-O 都要能解析。

| # | 工具 | 版本 | 用途 |
|---|---|---|---|
| 1 | NASM / YASM | `NASM 2.16.x` | x86 汇编器。写 shellcode 与修改机器码时用来做精确字节控制。 |
| 2 | GNU binutils | `2.47` | gas、ld、objdump、readelf 全套。汇编、链接、结构查看的基础工具集。 |
| 3 | pyelftools / pefile / LIEF | `pyelftools 0.33 / pefile 2024.8.26 / LIEF 1.0.0` | 三种可执行格式的结构解析与改写。写自动化分析脚本时用它们代替手写 parser。 |
| 4 | objcopy / elfedit / patchelf | `objcopy 2.47 / patchelf 0.19.3` | 二进制改写。改入口点、抽段、换解释器，让程序按你想要的路径启动。 |
| 5 | radare2 / rizin / cutter | `radare2 6.2.6 / rizin 0.9.1 / cutter 2.5.0` | 命令行反汇编与分析。适合批量脚本化，比 GUI 工具更适合自动化流程。 |
| 6 | GDB / LLDB | `gdb 18.1 / lldb 19.x` | 动态调试器。GDB 在 Linux 下通用，LLDB 在 macOS 上是系统自带。 |
| 7 | objcopy + Intel SDM | `SDK 文档随版本更新` | 指令语义参考书。逆向题碰到不确定的指令行为，查规范比猜靠谱。 |
| 8 | Wine / QEMU | `Wine 11.21 / QEMU 11.1.3` | 跨平台执行验证。Linux 上跑 Windows 程序，或用 qemu 跑别的架构。 |

详细安装与命令见 [`06-assembly/README.md`](./06-assembly/README.md)

## 安卓应用 `07-android`

APK 拆包、dex 反编译、smali 改写重打包、动态调试。核心链路是 apktool 拆包加 jadx 看代码加 apktool 回包，签名用 apksigner。

| # | 工具 | 版本 | 用途 |
|---|---|---|---|
| 1 | Android SDK build-tools / platform-tools | `platform-tools 36.x` | aapt2、apksigner、zipalign、adb、fastboot 全套。安卓题的基础工具链。 |
| 2 | jadx | `1.5.6` | dex 到 Java 反编译。静态分析 Android 题的首选，能直接看到类与方法。 |
| 3 | apktool / smali / baksmali | `apktool 3.0.3 / smali 2.5.2` | 资源解码与 smali 层改写重打包。要改逻辑而不是看逻辑时走这条路。 |
| 4 | dex2jar / enjarify / JAD-GUI | `dex2jar 2.4` | dex 转 jar。jadx 还原失败时用它转成 jar 再用 CFR 反编译。 |
| 5 | Androguard / APKiD | `androguard 4.1.4 / APKiD 3.2.0` | Python 解析 APK。写自动化脚本时用 Androguard，识别壳与保护用 APKiD。 |
| 6 | Frida / objection / frida-server | `Frida 17.26.2` | 动态插桩与 Hook。native 层绕过检测、抓加密参数，动态调试的标配。 |
| 7 | Magisk / LSPosed / scrcpy | `Magisk 31.1 / LSPosed 1.9.2 / scrcpy 5.0.1` | Root 与模块化 Hook 环境，配合 scrcpy 把手机画面投到电脑做可视化调试。 |
| 8 | MobSF / Quark-Engine | `MobSF 4.6.4 / Quark-Engine 26.11.1` | 自动化静态与动态报告。快速摸底整个 APK 的风险面，省下逐个文件翻的时间。 |
| 9 | drozer | `3.1.0` | 组件暴露面检测。四大组件的 exported 属性与权限问题是 Android 题的高频考点。 |
| 10 | GDA | `master` | 开源 Android 逆向工具。带反编译与 Smali 视图，作为 jadx 的补充视角。 |

详细安装与命令见 [`07-android/README.md`](./07-android/README.md)

## AI 与大模型安全 `08-ai`

模型本身是题目的一部分。做 AI 题要么攻击本地模型，要么分析模型产物。推理框架、权重格式、红队工具链三层都要能本地跑。

| # | 工具 | 版本 | 用途 |
|---|---|---|---|
| 1 | PyTorch / transformers | `torch 2.15.0 / transformers 5.22.2` | 本地模型加载与推理底座。绝大多数 AI 题的起点。 |
| 2 | llama.cpp / Ollama | `llama.cpp b12319 / Ollama 0.40.x` | 本地模型推理。llama.cpp 走 GGUF 量化单卡，Ollama 管理模型最省事。 |
| 3 | vLLM / safetensors / onnxruntime | `vLLM 0.34.0 / safetensors 0.8.0 / onnxruntime 1.31.1` | 高性能推理与权重格式。safetensors 检查权重文件安全性，onnxruntime 跑导出的模型。 |
| 4 | garak | `0.17.1` | LLM 漏洞扫描器。提示注入、越狱、泄露等成套用例，输出可直接当题目线索。 |
| 5 | PyRIT / promptfoo | `PyRIT master / promptfoo 0.125.1` | 红队编排与评测。PyRIT 做多轮攻击编排，promptfoo 做批量对比测试。 |
| 6 | foolbox / textattack / ART | `foolbox 3.3.4 / textattack 0.3.11` | 对抗样本生成。对抗鲁棒性类题目的核心工具，能生成扰动样本验证模型。 |
| 7 | modelscan / picklescan / fickling | `modelscan 0.8.8 / picklescan 1.0.5 / fickling 0.1.13` | 恶意模型文件检测。PyTorch 权重是 pickle，反序列化本身就是攻击面。 |
| 8 | lm-evaluation-harness | `0.4.13` | 模型能力基线。判断本地模型能不能干某类活，先跑基准再决定用不用。 |
| 9 | CLIP / whisper.cpp | `whisper.cpp 1.9.5` | 图文匹配与语音转写。多模态题要么藏图要么藏语音，Whisper 本地跑很关键。 |
| 10 | bge-m3 / FlagEmbedding | `FlagEmbedding 1.4.2` | 本地嵌入与重排模型。做检索增强时用它把题目语料变成向量。 |

详细安装与命令见 [`08-ai/README.md`](./08-ai/README.md)

## 工控系统 `09-ics`

OT 方向。协议识别、寄存器读写、固件审计三条线。nmap NSE 能识别常见工控协议，Modbus 与 S7 是最常考的两个。

| # | 工具 | 版本 | 用途 |
|---|---|---|---|
| 1 | OpenPLC | `master` | 软 PLC 靶场。既能当被攻击的 PLC，也能自己写梯形图造题。 |
| 2 | pymodbus / mbpoll | `pymodbus 3.16.2` | Modbus 协议读写。读保持寄存器、写线圈是 ICS 题最基础的操作。 |
| 3 | snap7 / s7scan / plcscan | `snap7 2.x` | 西门子 S7 通讯。读 PLC 块、扫描设备、枚举变量都能做。 |
| 4 | cpppo / pydnp3 / opendnp3 | `cpppo 2.x / opendnp3 3.x` | EtherNet/IP、DNP3 协议栈。ICS 高阶题会涉及。 |
| 5 | nmap NSE 工控脚本 | `随 nmap 7.992` | 协议级资产发现。modbus-discover、s7-info、enip-info 能直接认出工控设备。 |
| 6 | Conpot | `1.0.0` | 工控蜜罐。能完整模拟 Modbus、S7、IEC104 等协议，造 ICS 靶场用。 |
| 7 | ISF / GRASSMARLIN | `master` | 工控利用框架与资产测绘。GRASSMARLIN 做协议层拓扑发现，ISF 做漏洞利用。 |
| 8 | EMBA / FACT | `master` | 固件自动化审计。EMBA 扫固件漏洞，FACT 提取固件文件系统与配置。 |
| 9 | libiec61850 / sigrok-cli | `libiec61850 1.6.2.1 / sigrok-cli 0.7.2` | IEC 61850 报文解析与逻辑分析仪数据。电力系统题的专用工具。 |
| 10 | minicom / picocom | `picocom 3.1` | 串口接入。现场设备和部分题目只能走串口调试。 |

详细安装与命令见 [`09-ics/README.md`](./09-ics/README.md)

## 区块链 `10-blockchain`

智能合约漏洞方向。核心是 Foundry 全家桶加 Slither 做静态分析，用 anvil 起本地链复现攻击。链上题要会用 cast 读链上状态。

| # | 工具 | 版本 | 用途 |
|---|---|---|---|
| 1 | Foundry (forge / cast / anvil / chisel) | `nightly` | 合约开发四件套。forge 编译测试，cast 读链上数据，anvil 起本地链，chisel 写 Solidity 脚本。 |
| 2 | Hardhat | `3.21.2` | JS 生态合约框架。写测试脚本比 forge 更灵活，适合与前端交互的题。 |
| 3 | solc / solc-select / svm | `solidity 0.8.38 / solc-select 1.2.0` | 多版本编译器管理。老合约必须用老编译器编译，版本切换是硬需求。 |
| 4 | Slither | `0.11.6` | 静态分析。常见漏洞一条命令出结果，比人工审计快得多。 |
| 5 | Mythril | `0.24.8` | 符号执行找漏洞。慢但深，能挖出静态分析漏掉的逻辑漏洞。 |
| 6 | Echidna / Medusa / Halmos | `echidna 2.4.0 / medusa 1.5.1 / halmos 0.3.3` | 属性模糊测试与符号执行。链上题最有效的自动手段，能自动构造攻击序列。 |
| 7 | heimdall-rs / evmole | `evmole 0.9.4` | EVM 字节码反编译与函数选择器提取。反编译合约的入口。 |
| 8 | web3.py / eth-abi / eth-utils / py-evm | `web3 8.0.0 / eth-abi 6.0.0 / py-evm 0.12.1` | Python 侧链交互。写自动化脚本发交易、算 ABI 编码，比手写 RPC 快。 |
| 9 | geth / Blockscout / Remix | `go-ethereum 1.17.10 / Blockscout 12.0.4 / Remix 2.6.14` | 本地链与可视化调试。geth 起私有链，Blockscout 看链上交易，Remix 手工调合约。 |
| 10 | vyper | `0.4.3` | 第二合约语言。有些题刻意用 Vyper 写，漏洞模式与 Solidity 不同。 |
| 11 | Manticore / ityfuzz | `manticore 0.3.7` | 链上状态 fuzz 与符号执行。ityfuzz 找资损失路径，manticore 做精确控制。 |

详细安装与命令见 [`10-blockchain/README.md`](./10-blockchain/README.md)

---

## 使用建议

**先装 00-base**。它里面的 Python、Git、curl、jq、nmap 是所有方向的地基。跳过这一层，后面的脚本会因为缺解释器或缺命令而直接失败。

**按题目方向装，不按全量装**。每题只开一两个方向，工具装多了既占空间也拖慢智能体的工具选择。

**版本号是安装基线，不是上限**。表格里的版本是当前确认可用的稳定版，遇到题目需要特定老版本时按版本号回退。

**Windows 与 Linux 命令差异主要在路径和包管理器**。逻辑相同的命令在两个系统上参数一致，只有路径分隔符和安装方式不同。

**逆向与安卓方向在 Windows 上最顺**。x64dbg、dnSpyEx、jadx、apktool 都有成熟的 Windows 版本。

---

## 合规说明

本清单收录的工具仅用于 CTF 竞赛、授权渗透测试与安全研究。Pwn 方向的命令示例包含远程代码执行与堆利用，Web 方向包含注入与反序列化利用，这些操作必须在明确授权的靶场环境中进行。
