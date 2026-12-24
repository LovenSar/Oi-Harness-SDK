# Oi-CTF-Harness 离线 CTF 智能体环境工具清单

用于把 Oi-CTF-Harness 打包成可在断网状态下完成 CTF 题目的镜像。

> 口径说明：本文是离线环境的规划盘点与选型参考，不是当前可执行制品清单。当前打包产物、版本和校验值以 `harness/tools/vendor/CTF_Agents_Tools/toolkit.json`、`MANIFEST.json` 与各方向 README 为准。现行 toolkit 按 `00-base` 加 `01-misc` 至 `10-blockchain` 组织，不单列 Executable 方向；默认形态是 Ubuntu 22.04 x86_64 工具目录加可选的 Windows 逆向虚拟机；Docker 目标镜像单独预拉，不随工具目录分发；JDK、Python、SageMath、Ghidra、IDA 等版本以 vendor 文档为准。

## 0 这份清单怎么用

- 方向划分沿用 ctf-wiki 现行的 11 个技术方向（Misc、Crypto、Web、Assembly、Executable、Reverse、Pwn、AI、Android、ICS、Blockchain），另加 L0 系统底座与 L1 智能体运行时两层。
- 每个工具都给了「离线怎么拿到」这一列。这列比工具名更重要，因为离线环境翻车基本都是安装闭包不全，不是工具选错。
- 必要度：⭐ 必装 ｜ ● 建议装 ｜ ○ 有余量再装。
- 默认形态是 Linux 底座加一个 Windows 虚拟机。PE 逆向、x64dbg、dnSpy 这条线在 Linux 上跑不顺。

## 1 分层模型

```
L3  方向工具层   11 个方向各自的专用工具链
L2  数据与知识层 题目语料、字典、符号文件、文档镜像、模型权重
L1  智能体运行时 推理引擎、模型、向量库、浏览器、沙箱、MCP 桥
L0  系统底座层   OS、离线软件源、语言运行时、容器、编译工具链
```

L0 缺一块，L1 就装不上。L1 缺一块，智能体只能靠人喂结果。L2 缺一块，工具在但用不动，例如没有 libc 数据库就查不到偏移，没有 PDB 符号就跑不了内存取证。

## 2 L0 系统底座层

| 工具 | 干什么 | 离线怎么拿 | 必要度 |
| --- | --- | --- | --- |
| Ubuntu 22.04 LTS 基础镜像 | 主流 CTF 二进制工具在 glibc 2.35 上兼容性最好，老题也能跑 | 官方 cloud image 离线导入 | ⭐ |
| Windows 10/11 精简虚拟机 | PE 逆向、x64dbg、dnSpy、OllyDbg 只能在 Windows 里跑 | 自制 qcow2 或 vmdk 随包分发 | ⭐ |
| apt 离线源（aptly 或 apt-mirror） | 断网时 `apt install` 的唯一出路，闭包不全当场卡死 | 提前 mirror 或建 aptly 快照 | ⭐ |
| Nexus 3 或 devpi 加 verdaccio | 一个服务同时代理 pypi、npm、maven、apt、docker，不用装五套源 | 离线安装包加本地 blob 仓 | ⭐ |
| pip wheel 闭包 | `pip install --no-index` 的前提，缺 wheel 就得现场编译 | `pip download -r req.txt -d wheels` | ⭐ |
| conda-pack 加本地 conda 频道 | 交叉架构和老版本 Python 依赖用 conda 比 pip 省事 | conda-pack 打成 tar.gz | ● |
| Go vendor 加 Athens | `GOPROXY=off` 时只能靠 vendor 目录 | `go mod vendor` | ● |
| cargo vendor 加 Panamax | binwalk3、stegseek 这类 Rust 工具编译要离线 crates | `cargo vendor` | ● |
| Maven 本地仓加 Gradle 缓存 | 反序列化链、Burp 插件、Spring 靶场都要离线依赖 | `mvn dependency:go-offline` | ● |
| RubyGems 镜像 | one_gadget、seccomp-tools、zsteg 都是 gem | `gem mirror` 或 bundler cache | ● |
| JDK 8 加 11 加 17 加 21 | 老 Java 题要 8，Spring 靶场要 17，只能多版本并存 | sdkman 离线包 | ⭐ |
| Python 3.10 加 3.11 加 3.12 加 uv | 各方向脚本依赖冲突严重，按方向分 venv 最省心 | 系统包加预装 wheel | ⭐ |
| build-essential 加 cmake 加 ninja 加 pkg-config | 现场编译 exp、qemu、指定版本 glibc | apt 快照 | ⭐ |
| git 加 git bundle 镜像 | 断网拉不了 GitHub，工具和题解只能走 bundle | `git bundle create` | ⭐ |
| 7z 加 unar 加 cpio 加 cabextract 加 unblob | Misc 与固件题的第一层解包 | apt 快照 | ⭐ |
| tmux 加 neovim 加 jq 加 yq 加 ripgrep 加 fd 加 fzf | 智能体跑长任务的交互底座 | apt 快照 | ⭐ |
| nmap 加 nse 脚本库 | 网络面识别与 ICS 协议识别都靠它 | apt 快照，脚本随包 | ⭐ |
| tcpdump 加 tshark 加 wireshark-cli | 流量分析题主力，GUI 只在必要时装 | apt 快照 | ⭐ |
| socat 加 ncat 加 netcat-openbsd | 起监听、做转发、验证连通 | apt 快照 | ⭐ |
| openssl 加 gnupg 加 xxd 加 hexyl | 编解码和证书题的日常操作 | apt 快照 | ⭐ |
| sshd 加 rsync | 离线环境里最可靠的传文件方式 | apt 快照 | ● |
| dnsmasq 加 自定义 hosts | 内网靶场域名解析，不依赖外网 DNS | apt 快照 | ● |

## 3 L1 智能体运行时层

| 工具 | 干什么 | 离线怎么拿 | 必要度 |
| --- | --- | --- | --- |
| llama.cpp | GGUF 量化模型在 CPU 或单卡上推理，离线最稳 | 源码编译加 gguf 权重 | ⭐ |
| Ollama | 模型管理和 OpenAI 兼容接口，装机最快 | 离线安装包加 models 导入 | ● |
| vLLM 或 SGLang | 有 GPU 时的高吞吐推理，多轮 agent 才跑得动 | wheel 闭包加权重 | ○ |
| 主模型 30B 级 Q4 | 规划和长链路推理的主力 | 提前下 gguf 或 safetensors | ⭐ |
| 快模型 7B 级 Q4 | 高频小步骤调用，省时间也省显存 | 同上 | ⭐ |
| 代码模型 7B 到 14B | 写 exp 和脚本比通用模型准 | 同上 | ● |
| bge-m3 嵌入模型 | 本地知识库检索，全程不出网 | HF 权重加 sentence-transformers | ⭐ |
| bge-reranker-v2-m3 | 检索结果重排，压误召回 | HF 权重 | ● |
| LiteLLM Proxy | 统一 OpenAI 接口，换模型不动 agent 代码 | pip 闭包 | ● |
| sqlite-vec 或 FAISS 或 Qdrant | 本地向量库，题目与解法检索 | pip 闭包 | ● |
| 静态站点镜像（ctf-wiki 等） | 知识来源全离线，mkdocs build 后用 nginx 托管 | site build 加 nginx | ⭐ |
| Playwright 加 Chromium | Web 题自动化，浏览器和中日韩字体必须预置 | `PLAYWRIGHT_BROWSERS_PATH` 加离线浏览器 | ⭐ |
| mitmproxy 加 自签 CA | 抓 HTTPS，浏览器和 agent 共用同一张 CA | pip 闭包 | ⭐ |
| Selenium 加 对应 driver | 少数站点 Playwright 不灵时的备胎 | 手动落 driver | ○ |
| Docker 加 预拉镜像 | 每题一个隔离环境，libc 和依赖不污染主机 | `docker save` 或 `skopeo copy` | ⭐ |
| qemu 加 KVM 加 快照 | 内核题、Windows 逆向、可回滚沙箱 | apt 快照加镜像 | ⭐ |
| bwrap 或 firejail 或 gVisor | 跑不可信样本和不可信模型代码 | apt 快照 | ● |
| 逆向工具的 MCP 桥（IDA、Ghidra、jadx） | 让 agent 直接调反编译器，不用截图看界面 | 各项目 pip 包或扩展 | ⭐ |
| Jupyter 加 ipykernel | 分步执行，中间结果留痕 | pip 闭包 | ● |
| tesseract 加 poppler 加 ffmpeg | 图片 OCR、PDF 取文、音视频转码 | apt 快照 | ● |
| 遥测关闭模板 | 不关就会卡在超时，是离线包里最容易漏的一步 | 配置文件模板 | ⭐ |

## 4 Misc

| 工具 | 干什么 | 离线怎么拿 | 必要度 |
| --- | --- | --- | --- |
| binwalk v3 | 固件和隐写容器的一键分离，Rust 版比 v2 快很多 | cargo vendor 编译或预编译二进制 | ⭐ |
| unblob | 复杂嵌套镜像的解包，binwalk 解不动的靠它 | pip 闭包加 lz4、zstd 库 | ● |
| foremost 加 scalpel 加 photorec | 按文件头做 carve，恢复被删或拼接的文件 | apt 快照 | ⭐ |
| 7z 加 unar 加 cabextract | 保留原始时间戳和编码的解压，Windows 包常用 | apt 快照 | ⭐ |
| exiftool 加 mediainfo | 读元数据，图片和音视频题的入口 | apt 快照 | ⭐ |
| zsteg | PNG 和 BMP 的 LSB 隐写扫描，Ruby gem | `gem install zsteg` 离线包 | ⭐ |
| Stegsolve | 通道分离、位平面、颜色滤镜，Java jar 直接跑 | 单 jar 分发 | ⭐ |
| stegseek | 对 steghide 做高速字典爆破 | 预编译二进制 | ● |
| steghide 加 outguess 加 openstego | 三种主流隐写载体，互相不能替代 | apt 加 java | ● |
| F5-steganography | JPEG 的 F5 算法提取 | 单 jar 分发 | ○ |
| pngcheck | 校验 PNG 结构和 CRC，改坏的文件一眼看出来 | apt 快照 | ● |
| ImageMagick 加 GIMP | 批量改图、取通道、看像素 | apt 快照 | ● |
| ffmpeg 加 sox 加 Audacity | 音频重采样、看波形、导出频谱图 | apt 快照 | ⭐ |
| Sonic Visualiser | 频谱和相位可视化，音频隐写比 Audacity 好用 | 预编译包 | ● |
| qpdf 加 pdfid 加 pdf-parser 加 peepdf | PDF 结构分析，脚本和对象流都能拆 | pip 加 单脚本分发 | ● |
| oletools 加 msoffcrypto-tool | Office 文档宏和加密分析 | pip 闭包 | ● |
| CyberChef | 编解码流水线，离线静态版双击即用 | 官方 release 静态包 | ⭐ |
| zbarimg 加 qrencode | 二维码识别与生成 | apt 快照 | ● |
| volatility3 | 内存取证，缺 Windows PDB 符号就基本残废 | pip 闭包加离线符号包 | ⭐ |
| sleuthkit 加 ewftools | 磁盘镜像分析，E01 格式要 ewftools 才能开 | apt 快照 | ● |
| wireshark 加 tshark 加 scapy | 流量分析加自定义协议构造 | apt 加 pip 闭包 | ⭐ |
| z3 加 sympy 加 gmpy2 | 逻辑约束和数论小工具，Misc 里也天天用 | pip 闭包 | ⭐ |

最小验证：给一个改过后缀的压缩包加一张带 LSB 的 PNG，工具链能自动解出两层。

## 5 Crypto

| 工具 | 干什么 | 离线怎么拿 | 必要度 |
| --- | --- | --- | --- |
| SageMath 10.x | 数论、有限域、椭圆曲线、格基约减的母语环境 | 官方二进制或 docker 镜像 | ⭐ |
| PARI/GP 加 gp2c | 大整数分解和代数数论的快解 | apt 快照 | ● |
| sympy 加 gmpy2 加 pycryptodome | 日常脚本三件套，对称和非对称基本操作 | pip 闭包 | ⭐ |
| cryptography 加 pyOpenSSL | 标准算法实现，避免手写踩坑 | pip 闭包 | ⭐ |
| z3-solver | 约束求解，CTF 里 blasted 掉一半杂题 | pip 闭包 | ⭐ |
| fpylll 加 fplll 加 flatter | 格攻击必备，flatter 比 fplll 快一个量级 | apt 加 预编译二进制 | ⭐ |
| RsaCtfTool | RSA 攻击面自动枚举，先跑一遍能省很多时间 | git bundle 加 pip 闭包 | ⭐ |
| yafu 加 msieve 加 gmp-ecm | 中等规模整数分解，纯 Python 跑不动 | 预编译二进制 | ● |
| cado-nfs | 大整数分解的最后手段，要多核 | apt 或 源码编译 | ○ |
| hashcat 加 规则集 | GPU 或 CPU 哈希爆破，CTF 里最常见的突破口 | 预编译二进制加 rules | ⭐ |
| John the Ripper jumbo | CPU 侧格式支持最全，和 hashcat 互补 | 预编译二进制 | ● |
| rockyou 加 SecLists 加 常见字典 | 没有字典的 hashcat 等于没装 | 随包分发 | ⭐ |
| xortool 加 cribdrag | 异或与一次性密码本分析 | pip 闭包 | ● |
| hashpumpy | 哈希长度扩展攻击，脚本化最快 | pip 闭包 | ● |
| PadBuster | 分组密码 padding oracle 的成套流程 | 单 jar 分发 | ● |
| crypto-attacks 仓库 | 现成攻击脚本合集，格和 Coppersmith 都有 | git bundle | ● |
| openssl 命令行 | 证书、密钥、编码转换的兜底 | apt 快照 | ⭐ |

最小验证：一道 RSA 低指数题加一道格题，从题目到明文全自动走通。

## 6 Web

| 工具 | 干什么 | 离线怎么拿 | 必要度 |
| --- | --- | --- | --- |
| Burp Suite Community 或 Pro | 手工测试的主工作台，Pro 才有扫描器 | 官方安装包加授权文件 | ⭐ |
| OWASP ZAP | 免费替代，也能做被动扫描和 fuzz | 官方安装包 | ● |
| Caido | 轻量代理，资源占用低，适合容器里跑 | 官方安装包 | ○ |
| mitmproxy | 可脚本化的代理，agent 抓包改包首选 | pip 闭包 | ⭐ |
| sqlmap | SQL 注入自动化，tamper 脚本要一起带 | pip 包或 git bundle | ⭐ |
| ffuf 加 feroxbuster 加 dirsearch | 目录与参数爆破，三选二够用 | 预编译二进制 | ⭐ |
| gobuster 加 wfuzz | 备用爆破器，某些响应判定更准 | 预编译二进制 | ● |
| nuclei 加 模板库 | 模板化漏洞验证，关闭自动更新才能离线跑 | 二进制加 templates 快照 | ⭐ |
| nikto 加 whatweb 加 wafw00f | 指纹与中间件识别，决定后面打哪条链 | 预编译加 pip | ● |
| wpscan | WordPress 专用，漏洞库必须离线快照 | gem 加 离线库 | ○ |
| jwt_tool | JWT 篡改、密钥爆破、算法混淆一条龙 | git bundle | ● |
| ysoserial 加 ysoserial.net | Java 和 .NET 反序列化 payload 生成 | 预编译 jar 加 exe | ● |
| PHPGGC | PHP 反序列化链，配合框架版本选 gadget | git bundle | ● |
| marshalsec | JNDI 与 LDAP 注入的服务端 | maven 构建产物 | ● |
| commix | 命令注入自动化 | git bundle | ● |
| SSTImap | 模板注入检测与利用，tplmap 的替代品 | pip 闭包 | ● |
| SSRFmap 加 gopherus | SSRF 探测与 gopher 协议利用 | pip 闭包 加 python 脚本 | ● |
| XXEinjector | XXE 成套利用 | git bundle | ○ |
| XSStrike 加 dalfox | XSS 扫描与验证 | pip 加 go 二进制 | ● |
| Arjun | 隐藏参数发现 | pip 闭包 | ● |
| NoSQLMap | NoSQL 注入 | git bundle | ○ |
| git-dumper 加 dvcs-ripper | 泄露的 .git 和 .svn 还原 | pip 加 perl 脚本 | ● |
| flask-unsign | Flask session 解密与伪造 | pip 闭包 | ● |
| xray 社区版 | 中文社区常用的被动扫描器，离线可用 | 官方二进制加 授权 | ○ |
| chisel 加 ligolo-ng 加 proxychains-ng | 内网穿透与代理链，多容器靶场必备 | go 二进制加 apt | ● |
| 靶场栈（nginx、php、tomcat、spring、node、mysql、redis、mongo） | 本地复现漏洞，不靠外网服务 | 全走 Docker 镜像 | ⭐ |
| curl 加 httpie | 手工验证与脚本化请求 | apt 加 pip | ⭐ |

最小验证：本地起一个含 SQL 注入和反序列化的靶场，agent 能自己打通两条链。

## 7 Pwn

| 工具 | 干什么 | 离线怎么拿 | 必要度 |
| --- | --- | --- | --- |
| pwntools | exp 编写与远程交互的事实标准 | pip 闭包 | ⭐ |
| pwncli 加 ptrlib | pwntools 的补充，调试和 ELF 处理更顺手 | pip 闭包 | ● |
| ROPgadget 加 ropper | gadget 搜索，两者结果互补 | pip 闭包 | ⭐ |
| one_gadget | libc 里一发 getshell 的偏移 | gem 离线包 | ⭐ |
| libc-database | 按符号尾数反查 libc 版本，离线必须预建库 | git clone 后本地建库 | ⭐ |
| libcsearcher 加 LibcSearcher | libc-database 的 Python 封装 | pip 闭包 | ● |
| glibc-all-in-one | 各版本 libc 与 ld.so 的合集，堆题离不开 | 预下载全量包 | ⭐ |
| gdb 加 pwndbg 加 gef 加 peda | 动态调试三套皮，堆题看 pwndbg 最清楚 | apt 加 git bundle | ⭐ |
| rr | 记录重放调试，堆题和竞态题效率翻倍 | apt 或 预编译 | ● |
| qemu-user-static | 非 x86 题目的用户态执行，配 binfmt 才透明 | apt 快照 加 注册 binfmt | ⭐ |
| 交叉工具链（arm、aarch64、mips、riscv64） | 交叉编译 exp，非 x86 题刚需 | apt 快照 | ⭐ |
| patchelf | 换 ld.so 和 rpath，跑指定版本 libc | apt 快照 | ⭐ |
| seccomp-tools | 看沙箱允许哪些系统调用，决定 ORW 还是 getshell | gem 离线包 | ⭐ |
| socat 加 ncat | 本地起题、端口转发 | apt 快照 | ⭐ |
| Docker 加 每题镜像 | 隔离 libc 环境，避免版本污染 | 预拉镜像 | ⭐ |
| capstone 加 keystone 加 unicorn | 反汇编、汇编、模拟执行三件套 | pip 闭包 | ⭐ |
| angr | 复杂路径约束求解，逆向题也能用 | pip 闭包 | ● |
| Triton | 动态符号执行，比 angr 更适合精确控制 | pip 闭包 | ○ |
| AFL++ 加 honggfuzz | fuzz 找崩溃点，部分题直接 fuzz 出 flag | apt 加 预编译 | ● |
| 内核题套件（vmlinux-to-elf、pahole、busybox initramfs、kernelCTF 镜像） | 内核 pwn 的启动与符号还原 | 预编译加 预下载 | ● |
| V8 套件（d8 debug 构建 加 turbolizer 本地版） | 浏览器 pwn 的调试与图优化观察 | 预编译 d8 加 静态站 | ○ |
| IDA 或 Ghidra | 定位漏洞点和栈布局 | 见 Reverse 一节 | ⭐ |

最小验证：一道栈溢出加一道堆题，从找偏移到拿 shell 全自动。

## 8 Reverse

| 工具 | 干什么 | 离线怎么拿 | 必要度 |
| --- | --- | --- | --- |
| IDA Free 9.x | 免费版够看 x86 和 ARM 反汇编，反编译能力有限 | 官方安装包 | ⭐ |
| IDA Pro | 反编译质量最好，商业授权要单独登记 | 官方安装包加 授权 | ● |
| Ghidra 11.x | 全免费全架构反编译，脚本化能力强 | 官方 release 加 JDK | ⭐ |
| Binary Ninja | 中间表示清晰，写自动化分析最舒服 | 商业授权 | ○ |
| radare2 加 rizin 加 Cutter | 命令行批量分析，适合 agent 脚本调用 | apt 或 预编译 | ⭐ |
| x64dbg 加 x32dbg | Windows 动态调试主力，插件生态最全 | 预编译 加 插件包 | ⭐ |
| OllyDbg | 老 32 位壳题的兼容性兜底 | 预编译 | ○ |
| WinDbg | 内核和驱动调试，也看崩溃转储 | 官方安装包 | ● |
| gdb 加 lldb | Linux 和 macOS 侧的原生调试 | apt 快照 | ⭐ |
| Detect It Easy | 壳和编译器指纹识别，第一步就靠它 | 预编译 | ⭐ |
| PE-bear 加 CFF Explorer 加 ExeInfoPE | PE 结构查看与手工修补 | 预编译 | ● |
| System Informer 加 Procmon 加 API Monitor | 进程、文件、注册表、API 行为观测 | 官方安装包 | ● |
| Frida 加 frida-tools 加 objection | 动态插桩，移动和桌面通用 | pip 闭包 加 server | ⭐ |
| dnSpyEx 加 ILSpy 加 de4dot | .NET 反编译与反混淆 | 预编译 | ⭐ |
| jadx 加 CFR 加 procyon 加 JD-GUI | Java 反编译，jadx 出结构，CFR 补细节 | 预编译加 jar | ⭐ |
| pycdc 加 uncompyle6 加 pyinstxtractor | Python 字节码和 PyInstaller 打包还原 | 源码编译 加 pip | ⭐ |
| UPX 加 upx-unpack | 脱壳第一层，改过头的要手工修 | apt 快照 | ⭐ |
| CAPA 加 FLOSS 加 YARA | 能力识别、混淆字符串还原、规则扫描 | 预编译 加 pip | ● |
| angr 加 Triton 加 Miasm 加 Qiling | 符号执行与模拟执行，算法题绕开手工还原 | pip 闭包 | ● |
| Wine | 少量 Windows 程序在 Linux 里跑通 | apt 快照 | ● |
| HxD | Windows 侧十六进制编辑，改文件最快 | 预编译 | ● |
| Cheat Engine | 游戏和 Unity 题的内存搜索 | 预编译 | ○ |
| Il2CppDumper 加 AssetStudio 加 AssetRipper | Unity 与 IL2CPP 资源还原 | 预编译 | ● |
| IDA 与 Ghidra 的 MCP 桥 | agent 直接读函数、改注释、交叉引用 | 各项目包 | ⭐ |

最小验证：一个带壳 PE 加一个 Java 混淆包，能自动脱壳并还原关键校验逻辑。

## 9 Assembly 与 Executable

| 工具 | 干什么 | 离线怎么拿 | 必要度 |
| --- | --- | --- | --- |
| nasm 加 yasm | x86 汇编与重打包 | apt 快照 | ⭐ |
| binutils（gas、ld、objdump、readelf、nm） | 汇编、链接、结构查看的全套底层 | apt 快照 | ⭐ |
| 交叉 gcc 工具链 | 四类架构的编译与反汇编 | apt 快照 | ⭐ |
| keystone 加 capstone 加 unicorn | 汇编、反汇编、模拟执行的库化封装 | pip 闭包 | ⭐ |
| LIEF | ELF、PE、Mach-O 的结构级改写，比手写 parser 稳 | pip 闭包 | ⭐ |
| pyelftools 加 pefile 加 macholib | 三种可执行格式的解析 | pip 闭包 | ⭐ |
| patchelf 加 elfedit | 改解释器、rpath、入口点 | apt 快照 | ⭐ |
| qemu 加 wine | 跨架构与跨平台执行验证 | apt 快照 | ⭐ |
| Intel SDM 加 ARM ARM 加 RISC-V 规范 PDF | 指令语义的唯一权威来源，离线必须存 | 官方 PDF | ⭐ |
| Compiler Explorer 本地部署 | 看编译器优化输出，体量大按需 | docker 镜像 | ○ |

最小验证：手写一段汇编，能编译、反汇编、单步，并对照规范解释每条指令。

## 10 Android

| 工具 | 干什么 | 离线怎么拿 | 必要度 |
| --- | --- | --- | --- |
| cmdline-tools 加 platform-tools | sdkmanager、avdmanager、adb、fastboot | 官方 zip 加 本地 SDK 目录 | ⭐ |
| build-tools 加 platforms 33 与 34 | aapt2、apksigner、zipalign 与系统 API | sdkmanager 离线包 | ⭐ |
| NDK | 编译和调试 .so，native 题刚需 | 官方 zip | ⭐ |
| emulator 加 system-images | 可 root 的模拟器，镜像必须预先落地 | sdkmanager 离线包 | ⭐ |
| jadx | dex 反编译到 Java，静态分析首选 | 预编译 | ⭐ |
| apktool 加 baksmali 加 smali | 资源解码与 smali 层改写重打包 | 预编译 jar | ⭐ |
| dex2jar 加 enjarify | dex 转 jar，配合 JD-GUI 看 | 预编译 | ● |
| CFR 加 procyon | jadx 还原失败时的补充反编译 | jar | ● |
| GDA | Windows 侧免费反编译器，对混淆更耐受 | 预编译 | ○ |
| JEB | 商业反编译器，dex 和 native 都强 | 商业授权 | ○ |
| frida 加 frida-server 多架构 | 动态插桩，绕过检测和抓参数 | pip 加 各架构 server | ⭐ |
| objection | Frida 的常用操作封装，省写脚本 | pip 闭包 | ● |
| Magisk 加 LSPosed | root 与模块化 Hook 环境 | 预置镜像 | ● |
| MobSF | 一键静态加动态报告，适合快速摸底 | docker 镜像 加 离线库 | ● |
| Drozer | 组件暴露面检测，四大组件题常用 | pip 加 agent apk | ○ |
| scrcpy | 模拟器画面投到桌面，便于人工确认 | 预编译 | ● |
| Androguard | 纯 Python 解析 APK，脚本化首选 | pip 闭包 | ● |
| APKiD | 加壳与保护方案识别 | pip 闭包 | ● |
| Quark-Engine | 恶意行为评分，快速判断样本性质 | pip 闭包 | ○ |
| gdb-multiarch 加 lldb-server | native 层动态调试 | apt 加 预编译 | ● |
| IDA 或 Ghidra | .so 静态分析 | 见 Reverse 一节 | ⭐ |

最小验证：一个加固 APK，能脱壳、反编译到关键校验函数，并在模拟器里动态验证。

## 11 AI

| 工具 | 干什么 | 离线怎么拿 | 必要度 |
| --- | --- | --- | --- |
| PyTorch CPU 与 cu12x 两套 wheel | 跑模型和攻击脚本的底座，两套都要备 | `pip download` 指定 index | ⭐ |
| torchvision 加 transformers 加 accelerate | 视觉与文本模型的通用加载层 | pip 闭包 | ⭐ |
| safetensors 加 onnxruntime | 安全权重格式与跨平台推理 | pip 闭包 | ● |
| TensorRT 加 CUDA 加 cuDNN | GPU 加速，离线安装包体积大 | 官方 runfile 本地源 | ○ |
| llama.cpp 加 Ollama 加 vLLM | 本地模型推理的三档选择 | 见 L1 | ⭐ |
| CLIP 加 whisper.cpp | 图文匹配与语音转写，多模态题会用到 | 权重加 预编译 | ● |
| garak | LLM 漏洞扫描，提示注入与越狱的成套用例 | pip 闭包 | ⭐ |
| PyRIT | 微软的红队框架，自动化攻击编排 | pip 闭包 | ● |
| promptfoo | 提示词与模型行为对比评测 | npm 离线包 | ● |
| ART 加 foolbox 加 textattack | 对抗样本生成与鲁棒性评估 | pip 闭包 | ● |
| AdvBench 加 HarmBench 加 JailbreakBench 加 StrongREJECT | 越狱与有害输出评测集，离线要存档 | 数据快照 | ● |
| modelscan 加 picklescan 加 fickling | 检测恶意模型文件，反序列化题同源 | pip 闭包 | ⭐ |
| gguf 工具链 加 optimum | 权重量化与格式转换 | pip 闭包 | ● |
| lm-evaluation-harness | 本地模型能力基线，判断模型能不能干活 | pip 闭包 | ○ |
| captum | 归因与特征可视化，可解释性题 | pip 闭包 | ○ |
| HF 离线缓存目录 | 所有模型走 `HF_HUB_OFFLINE=1`，一次都不许外连 | 预下载 cache | ⭐ |

最小验证：断网加载本地模型，跑一次提示注入用例并给出可复现的判定结果。

## 12 ICS

| 工具 | 干什么 | 离线怎么拿 | 必要度 |
| --- | --- | --- | --- |
| OpenPLC | 软 PLC，既能当靶场也能当数据源 | docker 或 源码编译 | ⭐ |
| pymodbus 加 mbpoll 加 modbus-cli | Modbus 读写与寄存器枚举 | pip 加 预编译 | ⭐ |
| snap7 加 s7scan 加 plcscan | 西门子 S7 通讯与设备发现 | pip 加 预编译 | ⭐ |
| pydnp3 加 opendnp3 | DNP3 协议栈，电力题常用 | pip 或 源码编译 | ● |
| cpppo | EtherNet/IP 与 CIP 协议实现 | pip 闭包 | ● |
| libiec61850 | IEC 61850 与 GOOSE 报文 | 源码编译 | ● |
| nmap nse（modbus-discover、s7-info、enip-info） | 协议级资产发现 | 随 nmap 打包 | ⭐ |
| Wireshark 工业协议解析器 | 流量里认协议、看寄存器读写 | 随 wireshark 打包 | ⭐ |
| GRASSMARLIN | 工控网络拓扑与资产测绘 | 预编译 | ○ |
| Conpot | 工控蜜罐，也能当协议模拟器用 | pip 闭包 | ● |
| ISF | 工控漏洞利用框架 | git bundle 加 pip | ● |
| GRFICSv2 | 虚拟化工靶场，全 docker 可离线 | 预拉镜像 | ● |
| binwalk 加 unblob 加 EMBA 加 FACT | 固件解包与自动化审计 | 预编译加 docker | ● |
| sigrok-cli 加 PulseView | 逻辑分析仪数据解析，硬件题会用 | 预编译 | ○ |
| minicom 加 picocom | 串口接入，现场和题目都可能用 | apt 快照 | ● |
| Zeek 加 Suricata | 流量侧批量分析，可选 | apt 快照 | ○ |

最小验证：本地起一个 Modbus 从站，能扫描、读写寄存器并识别协议版本。

## 13 Blockchain

| 工具 | 干什么 | 离线怎么拿 | 必要度 |
| --- | --- | --- | --- |
| Foundry（forge、cast、anvil、chisel） | 编译、测试、起本地链、发交易的全套 | 预编译二进制 | ⭐ |
| Hardhat | JS 生态的合约开发与测试框架 | npm 离线包 | ● |
| solc 多版本 加 solc-select 加 svm | 老合约要老编译器，版本必须预置 | 预下载 solc 二进制 | ⭐ |
| vyper | 合约语言的第二选择 | pip 闭包 | ● |
| Slither | 静态分析，常见漏洞一条命令出结果 | pip 闭包 | ⭐ |
| Mythril | 符号执行找漏洞，慢但深 | pip 闭包 | ● |
| Echidna 加 Medusa | 属性 fuzz，链上题最有效的自动手段 | 预编译 | ● |
| Manticore | 符号执行框架，复杂约束题用 | pip 闭包 | ○ |
| Halmos | EVM 符号执行，比 Mythril 更现代 | pip 闭包 | ● |
| Ityfuzz | 链上状态 fuzz，找资损失路径 | 预编译 | ○ |
| heimdall-rs 加 evmole | 字节码反编译与函数选择器提取 | 预编译加 pip | ⭐ |
| Ethersplay | Binary Ninja 的 EVM 反汇编插件 | 商业授权加插件 | ○ |
| anvil 加 geth | 本地链，复现题目状态 | 随 Foundry 或 预编译 | ⭐ |
| Blockscout | 本地区块浏览器，看交易和存储方便 | docker 镜像 | ○ |
| Remix 本地构建 | 手工调试合约的图形界面 | npm 构建产物 | ○ |
| web3.py 加 eth-abi 加 eth-utils 加 py-evm | Python 侧交互与本地 EVM | pip 闭包 | ⭐ |
| 通用链上靶场模板 | 一把私钥、一个 RPC、一个目标合约的标准形态 | 自制模板 | ⭐ |

最小验证：起 anvil，部署一个重入合约，agent 能自己写出攻击合约并验证余额转移。

## 14 商业授权与合规

- 需要授权才能随包分发的：IDA Pro、Binary Ninja、Burp Suite Pro、JEB、Caido 付费版、Magma、Windows 与 Office 镜像。
- 可免费随包分发的：Ghidra、IDA Free、radare2、rizin、x64dbg、dnSpyEx、jadx、apktool、Frida、MobSF、Volatility、SageMath、Foundry、Slither、Echidna。
- 只建议在隔离靶场使用的：JNDI 利用工具、反序列化 payload 生成器、工控漏洞利用框架。给它们单独的网络段和显式开关，默认不启动。
- 授权信息单独建一张表，记清版本、席位、到期时间，别混进镜像变量里。

## 15 体积与硬件预算

| 层 | 估算体积 | 说明 |
| --- | --- | --- |
| L0 系统底座 | 12 到 18 GB | 含 apt 快照与多版本 JDK、Python |
| L1 运行时（不含主模型） | 15 到 20 GB | 推理引擎、浏览器、容器镜像 |
| L1 主模型 30B Q4 | 20 到 25 GB | 单模型体积，量化等级决定上下浮动 |
| L1 辅助模型（嵌入、重排、视觉） | 5 到 8 GB | 检索与多模态 |
| Misc 加 Crypto 加 Web | 20 到 25 GB | SageMath 一家占 6 GB |
| Pwn 加 Reverse 加 Assembly | 25 到 30 GB | 反编译器、libc 全量、交叉工具链 |
| Android | 25 到 35 GB | 模拟器镜像最占地方 |
| AI | 15 到 20 GB | 不含大模型权重 |
| ICS 加 Blockchain | 12 到 16 GB | 含固件靶场镜像 |

三档参考：

- 最小可用集 45 GB 左右，覆盖 Misc、Crypto、Web、Pwn、Reverse 五类常规题。
- 完整集 150 到 200 GB，十一方向齐全。
- 加主模型与视觉模型的完整集 220 GB 左右。

硬件建议 16 核、64 GB 内存、2 TB NVMe，有 GPU 时主模型走 GPU、快模型走 CPU 更划算。

## 16 离线预取脚本骨架

```bash
# pypi 闭包
pip download -r requirements-all.txt -d /pkg/wheels --only-binary=:all:
pip config set global.index-url http://nexus.local/repository/pypi/simple
pip config set global.no-index false

# apt 快照
aptly mirror create -architectures=amd64 ubuntu-main http://archive.ubuntu.com/ubuntu jammy main universe
aptly mirror update ubuntu-main && aptly snapshot create ubuntu-main-$(date +%F) from mirror ubuntu-main
aptly publish snapshot ubuntu-main-$(date +%F)

# npm 与 gem
npm pack --pack-destination /pkg/npm
gem mirror

# 容器镜像
skopeo copy docker://ubuntu:22.04 docker-archive:/pkg/images/ubuntu-22.04.tar

# git 仓库
git bundle create /pkg/git/ghidra.bundle --all

# 浏览器
PLAYWRIGHT_BROWSERS_PATH=/opt/playwright npx playwright install chromium
```

Windows 侧同理，用 `Invoke-WebRequest` 把安装包落地，再离线写注册表关更新。

## 17 打包验收清单

1. 断网启动全流程，不含任何外网请求，代理日志为零。
2. `apt install`、`pip install`、`npm i` 三条命令在断网下都能成功。
3. 本地模型完成一次推理，`HF_HUB_OFFLINE=1` 不报错。
4. Playwright 打开内网页面并截图成功，中文字体正常。
5. IDA 或 Ghidra 的 MCP 桥被 agent 成功调用一次。
6. Docker 无拉取动作，所有镜像 `IMAGE` 已本地存在。
7. 每个方向跑一个最小验证题，全部通过。
8. 时间同步、内网 DNS、CA 证书三项确认可用。
9. 快照回滚演练一次，回滚后服务能自启。
10. 商业软件授权表与镜像内容核对一致。

---

清单按方向组织，实际打包顺序建议反过来。先定 L0 的离线源方案，再装方向工具，最后才装模型权重，因为权重最占体积也最不影响功能验证。
