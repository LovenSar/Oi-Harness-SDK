# 逆向工程

> 目录：`05-reverse` ｜ 工具数：11

从二进制里还原逻辑。静态看 IDA、Ghidra，动态看 x64dbg、WinDbg，脚本化看 radare2、angr。Java、.NET、Python 各自的反编译工具要单独准备。

## 工具清单

| # | 工具 | 版本 | 用途 |
|---|---|---|---|
| 1 | **IDA Pro / IDA Free** | `IDA 9.5` | 商业级反编译器，反编译质量最高。Free 版免费但只支持 x86，Pro 需要授权。 |
| 2 | **Ghidra** | `12.2` | NSA 开源全架构反编译器。免费且支持最广，脚本能力也够用。 |
| 3 | **x64dbg / WinDbg** | `x64dbg 2026.05.27` | Windows 动态调试主力。x64dbg 调用户态程序，WinDbg 调内核与驱动，也看崩溃转储。 |
| 4 | **OllyDbg / Detect It Easy** | `DIE db` | OllyDbg 兼容老 32 位壳题，DIE 识别壳与编译器。遇到老程序先用 DIE 看壳。 |
| 5 | **dnSpyEx / ILSpy** | `dnSpyEx 6.6.0 / ILSpy 11.2` | .NET 反编译与调试。dnSpyEx 能直接改程序集并重新编译。 |
| 6 | **jadx / CFR / Procyon / JD-GUI** | `jadx 1.5.6 / CFR 0.152` | Java 反编译四件套。jadx 出项目结构，CFR 与 Procyon 补细节，JD-GUI 看单个类。 |
| 7 | **PyInstaller 还原 / uncompyle6 / pycdc** | `pyinstxtractor 2026.07 / uncompyle6 3.9.3` | Python 字节码还原。PyInstaller 打包的题先用 pyinstxtractor 拆出 pyc。 |
| 8 | **UPX / capa / FLOSS / YARA** | `UPX 5.3.0 / capa 10.0.0 / FLOSS 4.0.0` | 脱壳与静态识别。capa 识别能力，FLOSS 还原混淆字符串，YARA 做规则匹配。 |
| 9 | **Frida / objection** | `Frida 17.26.2 / objection 1.12.5` | 动态插桩。运行时改参数、抓函数调用、绕过检测，移动与桌面通用。 |
| 10 | **RetDec / Miasm / Qiling** | `RetDec 5.0 / Miasm 0.1.5` | 反编译到 C 与中间表示。Qiling 做用户态模拟，脱离真机跑程序。 |
| 11 | **Il2CppDumper / AssetRipper** | `Il2CppDumper 6.7.46 / AssetRipper 2.0.0` | Unity 游戏资源还原。IL2CPP 编译的游戏用它导出类结构与元数据。 |

## 安装与常用命令

每项给出 Windows、macOS、Linux 三套命令。Windows 侧优先用 winget 与 choco，Linux 侧优先 apt，macOS 侧优先 brew。

### 1. IDA Pro / IDA Free `IDA 9.5`

商业级反编译器，反编译质量最高。Free 版免费但只支持 x86，Pro 需要授权。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载安装包，选 Free 或 Pro` |
| macOS | `brew install --cask ida-pro` |
| Linux | `下载 tar 包解压运行 idat64` |

**常用命令**

```Windows
idat64.exe -A -S"script.py" pwn
idat64 -A -S"script.py" pwn
idat64 -A -S"script.py" pwn
```

```Windows
idat64.exe -A -B pwn
idat64 -A -B pwn
idat64 -A -B pwn
```

### 2. Ghidra `12.2`

NSA 开源全架构反编译器。免费且支持最广，脚本能力也够用。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载 zip 解压，需 JDK 25` |
| macOS | `brew install --cask ghidra` |
| Linux | `wget ghidra zip 后解压，需 JDK 25` |

**常用命令**

```Windows
analyzeHeadless.bat proj_dir proj -import pwn -postScript Export.java
analyzeHeadless proj_dir proj -import pwn -postScript Export.java
analyzeHeadless proj_dir proj -import pwn -postScript Export.java
```

```Windows
analyzeHeadless.bat proj_dir proj -import pwn -scriptPath . -postScript DecompileAll.java
analyzeHeadless proj_dir proj -import pwn -scriptPath . -postScript DecompileAll.java
analyzeHeadless proj_dir proj -import pwn -scriptPath . -postScript DecompileAll.java
```

### 3. x64dbg / WinDbg `x64dbg 2026.05.27`

Windows 动态调试主力。x64dbg 调用户态程序，WinDbg 调内核与驱动，也看崩溃转储。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载 x64dbg 官方 snapshot 包；WinDbg 装 Microsoft Store 版` |
| macOS | `不适用（Windows 专用）` |
| Linux | `不适用（Windows 专用）` |

**常用命令**

```Windows
x64dbg.exe app.exe
不适用
不适用
```

```Windows
windbg -z C:\crash\dump.dmp
不适用
不适用
```

### 4. OllyDbg / Detect It Easy `DIE db`

OllyDbg 兼容老 32 位壳题，DIE 识别壳与编译器。遇到老程序先用 DIE 看壳。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载官方包直接运行` |
| macOS | `brew install --cask detect-it-easy` |
| Linux | `apt install detect-it-easy` |

**常用命令**

```Windows
diec.exe app.exe
diec app.exe
diec app.exe
```

```Windows
OllyDbg.exe app.exe
不适用
不适用
```

### 5. dnSpyEx / ILSpy `dnSpyEx 6.6.0 / ILSpy 11.2`

.NET 反编译与调试。dnSpyEx 能直接改程序集并重新编译。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载 dnSpyEx 官方包；ILSpy 装 Microsoft Store 版` |
| macOS | `brew install --cask ilspy` |
| Linux | `dotnet tool install -g ilspycmd` |

**常用命令**

```Windows
dnSpy.exe app.exe
不适用（需 .NET Framework）
ilspycmd app.exe -o out/
```

```Windows
ilspycmd.exe app.exe -o out\
ilspycmd app.exe -o out/
ilspycmd app.exe -o out/
```

### 6. jadx / CFR / Procyon / JD-GUI `jadx 1.5.6 / CFR 0.152`

Java 反编译四件套。jadx 出项目结构，CFR 与 Procyon 补细节，JD-GUI 看单个类。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载 jadx zip；CFR 与 Procyon 是单个 jar` |
| macOS | `brew install jadx && brew install openjdk` |
| Linux | `apt install jadx && wget cfr.jar` |

**常用命令**

```Windows
jadx -d out app.apk
jadx -d out app.apk
jadx -d out app.apk
```

```Windows
java -jar cfr.jar app.jar --outputdir out
java -jar cfr.jar app.jar --outputdir out
java -jar cfr.jar app.jar --outputdir out
```

```Windows
java -jar procyon.jar app.jar -o out
java -jar procyon.jar app.jar -o out
java -jar procyon.jar app.jar -o out
```

### 7. PyInstaller 还原 / uncompyle6 / pycdc `pyinstxtractor 2026.07 / uncompyle6 3.9.3`

Python 字节码还原。PyInstaller 打包的题先用 pyinstxtractor 拆出 pyc。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `git clone https://github.com/extremecoders-re/pyinstxtractor && pip install uncompyle6` |
| macOS | `git clone https://github.com/extremecoders-re/pyinstxtractor && pip3 install uncompyle6` |
| Linux | `git clone https://github.com/extremecoders-re/pyinstxtractor && pip3 install uncompyle6` |

**常用命令**

```Windows
python pyinstxtractor.py app.exe
python3 pyinstxtractor.py app.exe
python3 pyinstxtractor.py app.exe
```

```Windows
uncompyle6 app.pyc > app.py
uncompyle6 app.pyc > app.py
uncompyle6 app.pyc > app.py
```

```Windows
pycdc app.pyc > app.py
pycdc app.pyc > app.py
pycdc app.pyc > app.py
```

### 8. UPX / capa / FLOSS / YARA `UPX 5.3.0 / capa 10.0.0 / FLOSS 4.0.0`

脱壳与静态识别。capa 识别能力，FLOSS 还原混淆字符串，YARA 做规则匹配。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `winget install upx.uwx && pip install flare-floss yara-python` |
| macOS | `brew install upx && pip3 install flare-floss yara-python` |
| Linux | `apt install upx-ucl && pip3 install flare-floss yara-python` |

**常用命令**

```Windows
upx -d app.exe
upx -d app
upx -d app
```

```Windows
capa app.exe > capa.txt
capa app.exe > capa.txt
capa app.exe > capa.txt
```

```Windows
floss app.exe > strings.txt
floss app.exe > strings.txt
floss app.exe > strings.txt
```

### 9. Frida / objection `Frida 17.26.2 / objection 1.12.5`

动态插桩。运行时改参数、抓函数调用、绕过检测，移动与桌面通用。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install frida-tools objection` |
| macOS | `pip3 install frida-tools objection` |
| Linux | `pip3 install frida-tools objection` |

**常用命令**

```Windows
frida-ps -U
frida-ps -U
frida-ps -U
```

```Windows
frida -U -f com.example.app -l hook.js --no-pause
frida -U -f com.example.app -l hook.js --no-pause
frida -U -f com.example.app -l hook.js --no-pause
```

```Windows
objection -g com.example.app explore
objection -g com.example.app explore
objection -g com.example.app explore
```

### 10. RetDec / Miasm / Qiling `RetDec 5.0 / Miasm 0.1.5`

反编译到 C 与中间表示。Qiling 做用户态模拟，脱离真机跑程序。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install miasm qiling` |
| macOS | `brew install miasm && pip3 install qiling` |
| Linux | `apt install miasm && pip3 install qiling` |

**常用命令**

```Windows
retdec-decompiler app.exe -o out
retdec-decompiler app -o out
retdec-decompiler app -o out
```

```Windows
python -c "from miasm.analysis.binary import Container; print('ok')"
python3 -c "from miasm.analysis.binary import Container; print('ok')"
python3 -c "from miasm.analysis.binary import Container; print('ok')"
```

### 11. Il2CppDumper / AssetRipper `Il2CppDumper 6.7.46 / AssetRipper 2.0.0`

Unity 游戏资源还原。IL2CPP 编译的游戏用它导出类结构与元数据。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载官方发布包解压` |
| macOS | `brew install --cask il2cppdumper` |
| Linux | `下载官方发布包解压` |

**常用命令**

```Windows
Il2CppDumper.exe GameAssembly.dll global-metadata.dat
Il2CppDumper GameAssembly.dll global-metadata.dat
Il2CppDumper GameAssembly.dll global-metadata.dat
```

```Windows
AssetRipper.exe -o out game.apk
AssetRipper -o out game.apk
AssetRipper -o out game.apk
```

<!-- OFFLINE-TOOLKIT:BEGIN -->
## 离线包（已随目录提供）

目标平台为 Ubuntu 22.04 x86_64。下表文件位于本目录 `packages/`，校验值记录在根目录 `MANIFEST.json`，可用 `python fetch_tools.py --check` 复核。

| 工具 | 版本 | 文件 | 大小 | 安装位置 | 说明 |
| --- | --- | --- | --- | --- | --- |
| Ghidra | `12.2` | `ghidra_12.2_PUBLIC_20261016.zip` | 543.3 MB | /opt/ghidra | NSA 反编译器，含 analyzeHeadless |
| Temurin-JDK | `25` | `OpenJDK25U-jdk_x64_linux_hotspot.tar.gz` | 134.8 MB | /opt/jdk-25 | Ghidra 12.2 要求 JDK 25；jadx/apktool 也可用 |
| jadx | `1.5.6` | `jadx-1.5.6.zip` | 69.3 MB | /opt/jadx | dex 反编译到 Java |
| radare2 | `6.2.6` | `radare2_6.2.6_amd64.deb` | 8.5 MB | dpkg -i | 命令行反汇编与批量分析 |
| rizin | `0.9.1` | `rizin-v0.9.1-static-x86_64.tar.xz` | 131.3 MB | /opt/rizin | 静态构建，rz-bin/rz-asm 可直接跑 |
| UPX | `5.3.0` | `upx-5.3.0-amd64_linux.tar.xz` | 655.0 KB | /usr/local/bin/upx | 脱壳第一层 |
| capa | `10.0.0` | `capa-v10.0.0-linux.zip` | 45.4 MB | /opt/capa | 能力识别 |
| FLOSS | `3.2.0` | `floss-v3.2.0-linux.zip` | 42.2 MB | /opt/floss | 混淆字符串还原 |
| RetDec | `5.0` | `RetDec-v5.0-Linux-Release.tar.xz` | 180.5 MB | /opt/retdec | 反编译到 C，作为 Ghidra 补充 |
| JD-GUI | `1.6.6` | `jd-gui-1.6.6.jar` | 3.1 MB | java -jar | 单个 class 快速查看 |
| CFR | `0.152` | `cfr-0.152.jar` | 2.1 MB | java -jar | Java 反编译补充 |
| Procyon | `0.6.0` | `procyon-decompiler-0.6.0.jar` | 1.9 MB | java -jar | Java 反编译补充 |
| ILSpy | `11.2` | `ILSpy_linux-x64_11.2.0.10050.zip` | 52.1 MB | /opt/ilspy | .NET 反编译命令行 |
| pyinstxtractor | `master` | `pyinstxtractor.py` | 18.0 KB | python3 pyinstxtractor.py | PyInstaller 包还原 |

## Python 依赖（镜像构建时预装）

本方向需要的 Python 包已经整理为 `requirements/05-reverse.txt`。镜像构建阶段联网安装，运行阶段不再访问 PyPI：

```bash
python3 -m pip install -r requirements/05-reverse.txt
```

```text
-r 00-base.txt
frida>=17.0
frida-tools>=14.0
objection>=1.11
androguard>=4.1
apkid>=3.2
quark-engine>=26.0
pyaxmlparser>=0.3
asn1crypto>=1.5
uncompyle6>=3.9
decompyle3>=3.9
macholib>=1.16
r2pipe>=2.0
dnfile>=0.18
dncil>=1.0
capstone>=5.0
keystone-engine>=0.9.2
unicorn>=2.0
lief>=0.15
pyelftools>=0.31
pefile>=2024.8.26
```

`requirements/all.txt` 汇总了除 PyTorch 之外的全部方向依赖；`requirements/08-ai-torch.txt` 单独放置体积较大的 PyTorch 相关包。

### Java 运行时

`jadx`、`JD-GUI`、`CFR`、`Procyon`、`apktool` 都需要 JDK。`packages/OpenJDK25U-jdk_x64_linux_hotspot.tar.gz` 已随包提供，解压到 `/opt/jdk-25`，并设置：

```bash
export JAVA_HOME=/opt/jdk-25
export PATH="$JAVA_HOME/bin:$PATH"
```

### Docker 与未内置

- x64dbg、OllyDbg、WinDbg、dnSpy、Detect It Easy：Windows 专用，放 Windows 虚拟机；Linux 镜像不内置。
- IDA Pro / IDA Free、Binary Ninja、JEB：商业授权或需要账号的安装包，按授权单独登记。
- Cutter：137 MB AppImage 且需要 GUI，未内置；需要时从 release 下载。
- Ghidra：解压后 `analyzeHeadless` 可直接跑；GUI 需要 X11 或 Web 转发。
- RetDec：已内置 5.0 Linux 包，解压后使用 `retdec-decompiler`。
- Ghidra 的 MCP 桥、IDA 的 MCP 桥：按项目 README 单独安装 Python 包或插件。

### 实测用法

- Ghidra 12.2 必须 JDK 25；`analyzeHeadless <project_dir> <name> -import <file>`，`project_dir` 需要先存在。
- 默认没有启用 PyGhidra，`.py` postScript 会报 “Ghidra was not started with PyGhidra”；用 Java 脚本或按 Ghidra 文档启用 PyGhidra。
- jadx 支持 jar/apk/dex；`jadx -d out sample.jar`。
- RetDec 用 `retdec-decompiler hello -o hello.c`。

## 安装到镜像

在联网构建阶段执行 `bash install/install.sh`，会把本目录的全部制品解包、安装到 `/opt/ctf-tools` 并写入 `/etc/profile.d/ctf-toolkit.sh`。也可以直接用 `install/Dockerfile.toolkit` 构建带工具链的 Ubuntu 22.04 基础镜像。
<!-- OFFLINE-TOOLKIT:END -->
