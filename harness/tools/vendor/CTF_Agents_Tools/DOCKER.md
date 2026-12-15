# Docker 与虚拟机封装清单

工具目录里的制品已经覆盖纯命令行工具。下面这些软件体积大、需要 GUI、需要 GPU，或者本身就是一个服务，必须用 Docker 镜像或独立虚拟机封装。构建机联网时 `docker pull`，然后 `docker save`；运行环境断网时 `docker load`。

## 1 需要预拉的镜像

| 方向 | 工具 | 推荐镜像（按项目文档确认 tag） | 用途 |
| --- | --- | --- | --- |
| Crypto | SageMath | `sagemath/sagemath:latest` | 数论、有限域、格基约减 |
| Android | MobSF | `opensecurity/mobile-security-framework-mobsf:latest` | APK 静态与动态报告 |
| ICS | OpenPLC | 项目自带 Dockerfile 构建 | 软 PLC 靶场 |
| ICS | Conpot | 项目自带 Dockerfile 构建 | 工控蜜罐与协议模拟 |
| ICS | GRFICSv2 | 项目自带 compose 构建 | 虚拟化工靶场 |
| ICS | EMBA / FACT | 项目自带镜像 | 固件自动化审计 |
| Web | vulhub 靶场 | 按题目选择对应 CVE 镜像 | 本地复现漏洞 |
| AI | Ollama | `ollama/ollama:latest` | 本地模型管理与推理 |
| AI | vLLM | `vllm/vllm-openai:latest` | GPU 高吞吐推理 |
| Blockchain | geth | `ethereum/client-go:latest` | 私有链 |
| Blockchain | Blockscout | `blockscout/blockscout:latest` | 本地区块浏览器 |
| Blockchain | Remix | 官方镜像或静态构建 | 合约手工调试 |

构建阶段保存镜像：

```bash
docker pull sagemath/sagemath:latest
docker save sagemath/sagemath:latest -o /pkg/images/sagemath.tar

docker pull opensecurity/mobile-security-framework-mobsf:latest
docker save opensecurity/mobile-security-framework-mobsf:latest -o /pkg/images/mobsf.tar
```

运行环境加载：

```bash
docker load -i /pkg/images/sagemath.tar
docker load -i /pkg/images/mobsf.tar
```

验收时执行 `docker images`，确认所有题目需要的镜像已经本地存在，运行时不出现 `docker pull`。

## 2 需要 npm 离线缓存的工具

| 工具 | 说明 |
| --- | --- |
| Hardhat | 构建时 `npm install -g hardhat`，保留 `~/.npm` 缓存；断网后不能重新解析依赖 |
| promptfoo | 构建时 `npm install -g promptfoo`，保留 npm 缓存 |
| Remix 本地构建 | 构建时 `npm ci` 生成静态产物 |

建议在构建机执行：

```bash
npm install -g hardhat promptfoo
npm cache add hardhat promptfoo
```

## 3 Windows 虚拟机

这些工具只能在 Windows 里跑，不放进 Linux 镜像：

| 工具 | 用途 |
| --- | --- |
| x64dbg / x32dbg | Windows 用户态动态调试 |
| OllyDbg | 老 32 位壳题 |
| WinDbg | 内核与驱动调试、崩溃转储 |
| dnSpyEx | .NET 反编译与修改 |
| Detect It Easy | 壳与编译器识别 |
| IDA Pro / IDA Free | 商业级反编译器，GUI |
| Burp Suite / OWASP ZAP / Caido | Web 手工测试工作台 |
| GDA | Android 逆向 |
| HxD / Cheat Engine | 十六进制编辑、内存搜索 |

建议做一个精简 Windows 10/11 虚拟机，把这些工具和常用运行库预装好，随镜像分发。

## 4 不需要 Docker 的部分

以下工具已经以二进制、deb、jar、gem 或 wheel 的形式放在各方向 `packages/`，`install/install.sh` 会直接安装：

- 逆向：Ghidra、jadx、radare2、rizin、UPX、capa、FLOSS、RetDec、JD-GUI、CFR、Procyon、ILSpy
- Pwn：pwndbg、GEF、peda、pwninit、checksec、one_gadget、seccomp-tools
- Web：Hydra、sqlmap、ffuf、feroxbuster、gobuster、nuclei、dalfox、chisel、ligolo-ng
- Misc：stegseek、openstego、StegSolve、unblob、volatility3、oletools
- Crypto：yafu、hashcat、RsaCtfTool、crypto-attacks、PadBuster
- Android：platform-tools、build-tools、cmdline-tools、apktool、dex2jar、frida-server
- Blockchain：Foundry、solc、Echidna、Medusa、ityfuzz、heimdall-rs
- AI：llama.cpp CPU 版

## 5 授权与隔离

- IDA Pro、Binary Ninja、Burp Suite Pro、JEB、Caido 付费版、Windows 与 Office 镜像需要单独登记授权，不能直接打进公开镜像。
- JNDI 利用工具、反序列化 payload 生成器、工控漏洞利用框架只建议在隔离靶场使用，给它们单独的网络段和显式开关，默认不启动。
- 商业软件的授权表不要混进镜像环境变量，单独维护。
