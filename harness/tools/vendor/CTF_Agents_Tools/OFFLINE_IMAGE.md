# 离线镜像封装说明

本目录不只是工具清单，已经包含可直接打进镜像的制品。目标平台是 **Ubuntu 22.04 x86_64（glibc 2.35）**。

## 1 目录里有什么

| 路径 | 内容 |
| --- | --- |
| `NN-方向/packages/` | 上游 release 的完整二进制、deb、jar、gem、wheel 或源码包 |
| `00-base/wordlists/` | 常用口令、用户名、Web 目录、DNS、注入/XSS/LFI payload 字典 |
| `requirements/` | 各方向的 Python 预装依赖；`all.txt` 汇总主环境依赖，不含 PyTorch 与区块链分析独立环境 `10-blockchain-analysis.txt` |
| `toolkit.json` | 制品清单：版本、URL、文件名、安装位置 |
| `MANIFEST.json` | 实际下载结果：大小与 SHA-256 |
| `fetch_tools.py` | 下载、断点跳过与校验脚本 |
| `install/install.sh` | 在镜像构建阶段解包并安装全部工具 |
| `install/Dockerfile.toolkit` | 可直接构建的 Ubuntu 22.04 工具链基础镜像 |
| `install/verify_offline.sh` | 断网后检查命令与 Python 模块是否完整 |

每个方向的 README 末尾都有自动生成的「离线包」「Python 依赖」「Docker 与未内置」三节，写明每个文件的版本、大小、安装位置和使用限制。

## 2 构建流程

构建机需要网络，运行镜像不需要。

```bash
cd CTF_Agents_Tools

# 1. 下载全部制品（已存在的文件会跳过）
python fetch_tools.py

# 2. 校验大小与 SHA-256
python fetch_tools.py --check

# 3. 构建工具链基础镜像
docker build -f install/Dockerfile.toolkit -t ctf-toolkit:2026.11 .

# 4. 在题目镜像中复用
#    FROM ctf-toolkit:2026.11
```

手工安装到已有镜像：

```bash
sudo bash install/install.sh
source /etc/profile.d/ctf-toolkit.sh
```

接到现有智能体镜像时，有两种方式：

```dockerfile
# 方式一：直接以工具链镜像为基础
FROM ctf-toolkit:2026.11
```

```dockerfile
# 方式二：保留原来的 ubuntu:22.04，只复制工具链和 Python 环境
FROM ubuntu:22.04
COPY --from=ctf-toolkit:2026.11 /opt/ctf-tools /opt/ctf-tools
COPY --from=ctf-toolkit:2026.11 /opt/ctf-venv /opt/ctf-venv
COPY --from=ctf-toolkit:2026.11 /opt/wordlists /opt/wordlists
ENV PATH=/opt/ctf-venv/bin:/opt/ctf-tools/jdk-25/bin:/opt/ctf-tools/ghidra:/opt/ctf-tools/ghidra/support:/opt/ctf-tools/jadx/bin:/opt/ctf-tools/rizin/bin:/opt/ctf-tools/android-sdk/cmdline-tools/latest/bin:/usr/local/bin:$PATH
```

第二种方式不会覆盖项目镜像里已有的 `python3`，但 `PATH` 最前面的 `/opt/ctf-venv/bin` 会让 `python3`、`pip` 和已安装的 CTF 库优先命中工具链环境。

安装位置：

- 二进制与解包目录：`/opt/ctf-tools/`
- Python 虚拟环境：`/opt/ctf-venv/`（优先 Python 3.12，由 uv 在构建阶段安装）
- 字典：`/opt/wordlists/`
- PATH 与 `JAVA_HOME`：`/etc/profile.d/ctf-toolkit.sh`

## 3 Python 依赖

Python 库必须在镜像构建阶段装好，运行阶段不能访问 PyPI。

```bash
# 全部方向（不含 PyTorch）
pip install -r requirements/all.txt

# 按方向
pip install -r requirements/05-reverse.txt
```

`requirements/08-ai-torch.txt` 单独放置 PyTorch、torchvision、FlagEmbedding、lm-eval 等体积较大的包。CPU 环境建议：

```bash
pip install --index-url https://download.pytorch.org/whl/cpu -r requirements/08-ai-torch.txt
```

如果某个包在 Python 3.10 上装不上，`install.sh` 会继续安装其余方向，并在日志里保留失败项；优先使用 `uv` 创建的 Python 3.12 虚拟环境。

## 4 字典

镜像内统一放在 `/opt/wordlists/`：

```text
passwords/   rockyou、Top 10k、默认口令、SSH/FTP/MSSQL/MySQL/PostgreSQL/Tomcat/Oracle/Telnet/VNC
usernames/   常见用户名、CIRT 默认用户名、人名
web/         common、raft、DirBuster 2.3、quickhits、big、bo0oM fuzz、API 端点
dns/         子域名 5000/20000/110000、Jhaddix DNS
fuzzing/     SQLi、XSS、LFI、命令注入、XXE、HTTP 方法、特殊字符
```

完整 SecLists、PayloadsAllTheThings、OneListForAll 体积过大，没有整包放入；需要时在构建机克隆后放进 `/opt/wordlists/`，或在题目镜像里挂载数据卷。

## 5 需要 Docker 的工具

这些工具不放进工具目录，构建时预拉镜像并 `docker save`，运行环境 `docker load`：

| 工具 | 镜像或说明 |
| --- | --- |
| SageMath | `sagemath/sagemath`，约 6 GB |
| MobSF | `opensecurity/mobile-security-framework-mobsf` |
| OpenPLC / Conpot / GRFICSv2 | 工控靶场镜像 |
| vulhub 靶场栈 | 按题目预拉 nginx/php/tomcat/spring/mysql/redis/mongo 等 |
| Ollama / vLLM | 模型推理镜像；权重单独放 `/models` |
| geth / Blockscout / Remix | 链上靶场镜像 |
| EMBA / FACT | 固件审计镜像 |

Windows 专用工具放 Windows 虚拟机，不放进 Linux 镜像：x64dbg、OllyDbg、WinDbg、dnSpy、Detect It Easy、IDA、Burp、ZAP、GDA。

## 6 断网验收

```bash
bash install/verify_offline.sh
```

检查项：

1. 所有命令在 PATH 中可见。
2. `/opt/ctf-tools/jdk-25`、`/opt/ctf-tools/ghidra`、`/opt/wordlists`、Frida server 存在。
3. `pwn`、`Crypto`、`sympy`、`z3`、`capstone`、`unicorn`、`lief`、`frida`、`androguard`、`web3`、`pymodbus` 等模块可导入。
4. `docker images` 中题目需要的镜像已经存在，运行时不触发 `docker pull`。该项不在 `verify_offline.sh` 中检查，需要人工确认。

## 7 体积

当前制品总量约 2.5 GB。体积主要来自 Ghidra（543 MB）、RetDec（181 MB）、pwndbg（170 MB）、Temurin JDK 25（135 MB）、rizin（131 MB）、Foundry（113 MB）、CyberChef（83 MB）、jadx（69 MB）、Android SDK（224 MB）。

如果镜像体积吃紧，可以按方向删除不需要的 `packages/` 文件，再运行 `python fetch_tools.py --check` 会报告缺失项；`install.sh` 对缺失文件只告警，不会中断其余安装。

## 8 实测记录

2026-11-13 已在 `build-host`（Ubuntu 26.04.1，x86_64）完成一次完整安装与测试：

```text
PASS=163 FAIL=0 SKIP=4
```

跳过的四项及原因是 John jumbo 在 GCC 15 下编译失败、Gopherus 上游 Python 2 脚本损坏、pydnp3 和 conpot 没有 Python 3.12 兼容包。完整结果、真实用例和测试暴露后修正的问题见 [`TEST_RESULTS.md`](./TEST_RESULTS.md)。
