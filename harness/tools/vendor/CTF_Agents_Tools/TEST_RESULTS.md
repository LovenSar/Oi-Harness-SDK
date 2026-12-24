# build-host 实测结果

测试时间：2026-11-13
测试主机：`build-host`（build-host:22），Ubuntu 26.04.1 LTS，x86_64，61 GB 内存，Docker 29.9.3。

## 1 上传与校验

```bash
cd ~/ctf-toolkit
python3 fetch_tools.py --check
# CHECK OK (140 artifacts)
```

工具目录已完整上传到 `/home/user/ctf-toolkit`，约 2.5 GB。

## 2 安装

```bash
sudo bash install/install.sh
```

安装位置：

- `/opt/ctf-tools/`：二进制、解包目录、JDK 25、Ghidra、jadx、Android SDK、Foundry、hashcat、wordlists 等
- `/opt/ctf-venv/`：主 Python 3.12 环境（angr、pwntools、web3、misc、reverse、android、ics 等）
- `/opt/ctf-blockchain-venv/`：独立区块链分析环境（slither、halmos，z3 4.12 / web3 7）
- `/opt/wordlists/`：口令、用户名、Web、DNS、payload 字典
- `/etc/profile.d/ctf-toolkit.sh`：PATH、JAVA_HOME、ANDROID_HOME

## 3 冒烟与真实用例

```bash
bash tests/smoke_all.sh
```

最终结果：

```text
PASS=163 FAIL=0 SKIP=4
```

测试覆盖：

- 基础：rg、fd、fzf、jq、yq、uv、7zz、CyberChef、nmap、tshark、openssl、exiftool、ImageMagick、ffmpeg、SoX、Tesseract
- Misc：binwalk、pngcheck、steghide + stegseek 实际爆破、zsteg LSB 提取、openstego、qpdf、foremost、sleuthkit、unblob、volatility3、oletools、pdfid、scapy、tshark 读 pcap
- Crypto：yafu 实际分解、hashcat 实际破 MD5、openssl、RsaCtfTool、PadBuster、PyCryptodome、sympy、z3、fpylll
- Web：Hydra、sqlmap 本地请求、WhatWeb、Nikto、jwt_tool、ysoserial、PHPGGC、commix、SSRFmap、XSStrike、dalfox、Arjun、NoSQLMap、dvcs-ripper、flask-unsign、chisel、ligolo-ng、proxychains、dirsearch
- Web 压力：ffuf、gobuster、feroxbuster、nuclei 对本地 HTTP 服务各跑 3 轮，均命中目标文件
- Pwn：pwntools、checksec、pwndbg、ROPgadget、ropper、one_gadget、seccomp-tools、angr、qiling、capstone、keystone、unicorn、patchelf、qemu-user
- Reverse：Ghidra analyzeHeadless 实际导入、jadx 实际反编译 jar、radare2/rizin 实际分析、UPX 实际加壳脱壳、capa、FLOSS、RetDec 实际反编译、CFR、Procyon、pyinstxtractor、Frida、objection
- Android：adb、fastboot、aapt2、apksigner、zipalign、sdkmanager、apktool、dex2jar、frida-server、scrcpy
- AI：llama.cpp `llama-cli`、numpy/scipy/pandas/sklearn/transformers/onnxruntime/faiss/modelscan/picklescan/fickling
- ICS：mbpoll、pymodbus、snap7、cpppo、serial、nmap NSE Modbus、tshark Modbus、ISF
- Blockchain：Foundry（forge/cast/anvil/chisel）、solc 实际编译、Echidna、Medusa、ityfuzz、heimdall、web3/eth-abi/eth-utils/py-evm/vyper/solc-select/evmole、独立环境里的 slither 和 halmos

## 4 跳过的四项

| 项目 | 原因 | 替代方案 |
| --- | --- | --- |
| `crypto/john` | Ubuntu 26.04 的 GCC 15 无法编译 John 1.9.0-jumbo（旧 `blake2.h` 对齐检查报错）；apt 的 john 不是 jumbo，不支持 `--format=raw-md5` | 在 Ubuntu 22.04 镜像或单独容器里编译 jumbo |
| `web/gopherus` | 上游是 Python 2 脚本，`scripts/PostgreSQL.py` 本身缩进损坏 | 用 Python 2 容器运行，或手工生成 gopher URL |
| `ics/pydnp3` | 没有 Python 3.12 轮子，源码构建失败 | Python 3.10 环境或直接编译 opendnp3 |
| `ics/conpot` | 依赖旧版 `pycrypto`，Python 3.12 构建失败 | Docker 镜像或 Python 3.10 环境 |

## 5 测试暴露并已修正的问题

- Ghidra 12.2 要求 **JDK 25**，原清单写的是 JDK 21；已换成 Temurin 25。
- `volatility3` 的命令是 `vol`，不是 `volatility3`。
- CyberChef release 的主页是 `CyberChef_v11.5.0.html`，不是 `index.html`。
- `pdfid` 只提供模块，已加 `python -m pdfid` 包装脚本。
- hashcat 需要可写的安装目录，已 `chmod -R a+rwX`。
- yafu 需要 `libecm.so.1`，已安装 `libecm1/gmp-ecm`。
- `john` 的 jumbo 构建失败会记录 `.build-failed`，避免每次重装重复失败。
- PadBuster 需要 `Crypt::SSLeay`，已加 `libcrypt-ssleay-perl`。
- WhatWeb 需要 `addressable` gem，构建时安装。
- Nikto 需要 `XML::Writer`，已加 `libxml-writer-perl`。
- NoSQLMap 需要 `couchdb`、`pymongo`、`pbkdf2`、`httplib2`、`ipcalc`，并需要 2to3 和相对导入修正。
- ISF 需要 2to3、`readline` 替代 `pyreadline`、可写的 `isf.pth`、`decode` 兼容补丁。
- SSRFmap 需要 `core/__init__.py` 才能作为包导入。
- angr 10.0.6 固定要求 z3 5.3.3.0，和 halmos/mythril 的 z3 4.12 冲突；已把这两类工具拆到独立环境。
- 测试脚本的本地 HTTP 服务改用随机端口，避免上一轮残留进程占用 18080。

## 6 复跑

```bash
cd ~/ctf-toolkit
python3 fetch_tools.py --check
sudo bash install/install.sh
bash tests/smoke_all.sh
```

失败项日志在 `/tmp/ctf-smoke/logs/`。
