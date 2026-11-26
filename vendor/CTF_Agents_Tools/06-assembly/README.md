# 汇编与可执行文件格式

> 目录：`06-assembly` ｜ 工具数：8

底层两件事。写 shellcode 靠汇编器，读可执行文件结构靠 pyelftools、pefile、LIEF。三大主流格式 ELF、PE、Mach-O 都要能解析。

## 工具清单

| # | 工具 | 版本 | 用途 |
|---|---|---|---|
| 1 | **NASM / YASM** | `NASM 2.16.x` | x86 汇编器。写 shellcode 与修改机器码时用来做精确字节控制。 |
| 2 | **GNU binutils** | `2.47` | gas、ld、objdump、readelf 全套。汇编、链接、结构查看的基础工具集。 |
| 3 | **pyelftools / pefile / LIEF** | `pyelftools 0.33 / pefile 2024.8.26 / LIEF 1.0.0` | 三种可执行格式的结构解析与改写。写自动化分析脚本时用它们代替手写 parser。 |
| 4 | **objcopy / elfedit / patchelf** | `objcopy 2.47 / patchelf 0.19.3` | 二进制改写。改入口点、抽段、换解释器，让程序按你想要的路径启动。 |
| 5 | **radare2 / rizin / cutter** | `radare2 6.2.6 / rizin 0.9.1 / cutter 2.5.0` | 命令行反汇编与分析。适合批量脚本化，比 GUI 工具更适合自动化流程。 |
| 6 | **GDB / LLDB** | `gdb 18.1 / lldb 19.x` | 动态调试器。GDB 在 Linux 下通用，LLDB 在 macOS 上是系统自带。 |
| 7 | **objcopy + Intel SDM** | `SDK 文档随版本更新` | 指令语义参考书。逆向题碰到不确定的指令行为，查规范比猜靠谱。 |
| 8 | **Wine / QEMU** | `Wine 11.21 / QEMU 11.1.3` | 跨平台执行验证。Linux 上跑 Windows 程序，或用 qemu 跑别的架构。 |

## 安装与常用命令

每项给出 Windows、macOS、Linux 三套命令。Windows 侧优先用 winget 与 choco，Linux 侧优先 apt，macOS 侧优先 brew。

### 1. NASM / YASM `NASM 2.16.x`

x86 汇编器。写 shellcode 与修改机器码时用来做精确字节控制。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `choco install nasm` |
| macOS | `brew install nasm` |
| Linux | `apt install nasm` |

**常用命令**

```Windows
nasm -f elf64 shellcode.asm -o shellcode.o
nasm -f elf64 shellcode.asm -o shellcode.o
nasm -f elf64 shellcode.asm -o shellcode.o
```

```Windows
nasm -f bin shellcode.asm -o shellcode.bin
nasm -f bin shellcode.asm -o shellcode.bin
nasm -f bin shellcode.asm -o shellcode.bin
```

```Windows
nasm -f macho64 shellcode.asm -o shellcode.macho
nasm -f macho64 shellcode.asm -o shellcode.macho
nasm -f macho64 shellcode.asm -o shellcode.macho
```

### 2. GNU binutils `2.47`

gas、ld、objdump、readelf 全套。汇编、链接、结构查看的基础工具集。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `choco install binutils` |
| macOS | `brew install binutils` |
| Linux | `apt install binutils` |

**常用命令**

```Windows
objdump -d pwn | more
objdump -d pwn | less
objdump -d pwn | less
```

```Windows
readelf -a pwn > elf.txt
readelf -a pwn > elf.txt
readelf -a pwn > elf.txt
```

```Windows
nm -C pwn > syms.txt
nm -C pwn > syms.txt
nm -C pwn > syms.txt
```

### 3. pyelftools / pefile / LIEF `pyelftools 0.33 / pefile 2024.8.26 / LIEF 1.0.0`

三种可执行格式的结构解析与改写。写自动化分析脚本时用它们代替手写 parser。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install pyelftools pefile lief` |
| macOS | `pip3 install pyelftools pefile lief` |
| Linux | `pip3 install pyelftools pefile lief` |

**常用命令**

```Windows
python -c "from elftools.elf.elffile import ELFFile; f=open('pwn','rb'); e=ELFFile(f); print([s.name for s in e.iter_sections()])"
python3 -c "from elftools.elf.elffile import ELFFile; f=open('pwn','rb'); e=ELFFile(f); print([s.name for s in e.iter_sections()])"
python3 -c "from elftools.elf.elffile import ELFFile; f=open('pwn','rb'); e=ELFFile(f); print([s.name for s in e.iter_sections()])"
```

```Windows
python -c "import pefile; pe=pefile.PE('app.exe'); print(pe.OPTIONAL_HEADER.AddressOfEntryPoint)"
python3 -c "import pefile; pe=pefile.PE('app.exe'); print(pe.OPTIONAL_HEADER.AddressOfEntryPoint)"
python3 -c "import pefile; pe=pefile.PE('app.exe'); print(pe.OPTIONAL_HEADER.AddressOfEntryPoint)"
```

```Windows
python -c "import lief; b=lief.parse('pwn'); print(b.header.machine_type)"
python3 -c "import lief; b=lief.parse('pwn'); print(b.header.machine_type)"
python3 -c "import lief; b=lief.parse('pwn'); print(b.header.machine_type)"
```

### 4. objcopy / elfedit / patchelf `objcopy 2.47 / patchelf 0.19.3`

二进制改写。改入口点、抽段、换解释器，让程序按你想要的路径启动。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `choco install binutils && pip install patchelf` |
| macOS | `brew install binutils patchelf` |
| Linux | `apt install binutils patchelf` |

**常用命令**

```Windows
objcopy --only-section=.text -O binary pwn shell.bin
objcopy --only-section=.text -O binary pwn shell.bin
objcopy --only-section=.text -O binary pwn shell.bin
```

```Windows
patchelf --set-rpath /lib64 ./pwn
patchelf --set-rpath /lib64 ./pwn
patchelf --set-rpath /lib64 ./pwn
```

```Windows
elfedit --output-type exec pwn pwn2
elfedit --output-type exec pwn pwn2
elfedit --output-type exec pwn pwn2
```

### 5. radare2 / rizin / cutter `radare2 6.2.6 / rizin 0.9.1 / cutter 2.5.0`

命令行反汇编与分析。适合批量脚本化，比 GUI 工具更适合自动化流程。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `choco install radare2` |
| macOS | `brew install radare2 rizin` |
| Linux | `apt install radare2 rizin` |

**常用命令**

```Windows
r2 -q -c "aaa; afl" pwn
r2 -q -c "aaa; afl" pwn
r2 -q -c "aaa; afl" pwn
```

```Windows
rizin -q -c "aaa; afl" pwn
rizin -q -c "aaa; afl" pwn
rizin -q -c "aaa; afl" pwn
```

```Windows
r2 -q -c "aaa; pdf @ main" pwn
r2 -q -c "aaa; pdf @ main" pwn
r2 -q -c "aaa; pdf @ main" pwn
```

### 6. GDB / LLDB `gdb 18.1 / lldb 19.x`

动态调试器。GDB 在 Linux 下通用，LLDB 在 macOS 上是系统自带。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `winget install LLVM.LLVM 或 MSYS2 pacman -S mingw-w64-x86_64-gdb` |
| macOS | `xcode-select --install` |
| Linux | `apt install gdb lldb` |

**常用命令**

```Windows
gdb -ex "starti" -ex "info registers" ./pwn
lldb -o "image lookup -a $pc" ./pwn
gdb -ex "starti" -ex "info registers" ./pwn
```

```Windows
gdb -batch -ex "disas main" ./pwn
lldb -b -o "disassemble main" ./pwn
gdb -batch -ex "disas main" ./pwn
```

### 7. objcopy + Intel SDM `SDK 文档随版本更新`

指令语义参考书。逆向题碰到不确定的指令行为，查规范比猜靠谱。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载 Intel 官方 PDF 存档` |
| macOS | `下载 Intel 官方 PDF 存档` |
| Linux | `下载 Intel 官方 PDF 存档` |

**常用命令**

```Windows
python -c "from capstone import *; md=Cs(CS_ARCH_X86,CS_MODE_64); print(list(md.disasm(bytes.fromhex('0f05'),2))[0].mnemonic)"
python3 -c "from capstone import *; md=Cs(CS_ARCH_X86,CS_MODE_64); print(list(md.disasm(bytes.fromhex('0f05'),2))[0].mnemonic)"
python3 -c "from capstone import *; md=Cs(CS_ARCH_X86,CS_MODE_64); print(list(md.disasm(bytes.fromhex('0f05'),2))[0].mnemonic)"
```

### 8. Wine / QEMU `Wine 11.21 / QEMU 11.1.3`

跨平台执行验证。Linux 上跑 Windows 程序，或用 qemu 跑别的架构。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `无需安装（本身就是 Windows）` |
| macOS | `brew install wine qemu` |
| Linux | `apt install wine qemu-user-static` |

**常用命令**

```Windows
wine app.exe
wine app.exe
wine app.exe
```

```Windows
qemu-system-x86_64 -m 512 -hda disk.img
qemu-system-x86_64 -m 512 -hda disk.img
qemu-system-x86_64 -m 512 -hda disk.img
```

<!-- OFFLINE-TOOLKIT:BEGIN -->
## 离线包（已随目录提供）

本方向没有需要单独打包的上游二进制；工具通过 apt 和 `requirements/06-assembly.txt` 在镜像构建阶段安装。

## Python 依赖（镜像构建时预装）

本方向需要的 Python 包已经整理为 `requirements/06-assembly.txt`。镜像构建阶段联网安装，运行阶段不再访问 PyPI：

```bash
python3 -m pip install -r requirements/06-assembly.txt
```

```text
-r 00-base.txt
pwntools>=4.13
keystone-engine>=0.9.2
capstone>=5.0
unicorn>=2.0
lief>=0.15
pyelftools>=0.31
pefile>=2024.8.26
macholib>=1.16
```

`requirements/all.txt` 汇总了除 PyTorch 之外的全部方向依赖；`requirements/08-ai-torch.txt` 单独放置体积较大的 PyTorch 相关包。

### Docker 与未内置

- NASM/YASM、GNU binutils、GDB、LLDB、QEMU、Wine：镜像内 apt 安装，不单独放二进制。
- Intel SDM、ARM ARM、RISC-V 规范 PDF：体积大，构建时下载到 `/opt/docs/`，不随工具目录分发。
- Compiler Explorer：可选 Docker 镜像，按需预拉。
- 交叉编译工具链：apt 安装对应架构的 `gcc-*-linux-gnu` 包。

### 实测用法

- NASM：`nasm -f elf64 hello.asm -o hello.o`，再用 `ld` 链接。
- binutils：`readelf -h hello`、`objdump -d hello`、`nm hello`。
- Python 三件套：`keystone` 汇编、`capstone` 反汇编、`unicorn` 模拟执行，导入和基本调用已通过。
- LIEF：`python3 -c "import lief; print(lief.__version__)"`。
- 交叉执行：`qemu-x86_64 hello`、`qemu-aarch64 hello`（需要 binfmt 或显式指定）。

## 安装到镜像

在联网构建阶段执行 `bash install/install.sh`，会把本目录的全部制品解包、安装到 `/opt/ctf-tools` 并写入 `/etc/profile.d/ctf-toolkit.sh`。也可以直接用 `install/Dockerfile.toolkit` 构建带工具链的 Ubuntu 22.04 基础镜像。
<!-- OFFLINE-TOOLKIT:END -->
