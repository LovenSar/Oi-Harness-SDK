# 二进制漏洞利用

> 目录：`04-pwn` ｜ 工具数：11

栈溢出、堆利用、格式化字符串、内核与浏览器漏洞。核心是 pwntools 加 gdb 动态调试，加 libc 数据库查偏移。RCE 只能在授权靶场环境使用。

## 工具清单

| # | 工具 | 版本 | 用途 |
|---|---|---|---|
| 1 | **pwntools** | `4.15.0` | 漏洞利用的事实标准框架。ROP 链构造、远程交互、格式串自动生成都在里面。 |
| 2 | **ROPgadget / ropper** | `ROPgadget 7.7 / ropper 1.13.13` | gadget 搜索。两者结果互补，ROPgadget 全量列举，ropper 支持按寄存器过滤。 |
| 3 | **one_gadget / libc-database** | `one_gadget 2.1.1` | libc 里一发 getshell 的偏移，以及按符号尾数反查 libc 版本。查到版本才能算出正确偏移。 |
| 4 | **GDB / pwndbg / GEF / peda** | `gdb 18.1 / pwndbg 2026.10.28 / GEF 2026.01` | 动态调试四选二。堆题看 pwndbg 最清楚，gef 通用性最好，peda 是老牌兼容方案。 |
| 5 | **patchelf / seccomp-tools** | `patchelf 0.19.3 / seccomp-tools 1.7.1` | 改 ELF 解释器与 rpath，看沙箱放行的系统调用。判断该走 ORW 还是 getshell。 |
| 6 | **angr / Triton / Qiling** | `angr 10.0.6 / Triton 0.9 / Qiling 1.4.11` | 符号执行与模拟执行。约束太复杂手工逆不动时，用它们找路径或还原算法。 |
| 7 | **capstone / keystone / unicorn** | `capstone 5.0.9 / keystone 0.9.2 / unicorn 2.1.4` | 汇编、反汇编、模拟执行三件套。写 shellcode 与指令级分析的基础件。 |
| 8 | **AFL++ / honggfuzz** | `AFL++ 5.03c / honggfuzz 2.6` | 模糊测试。部分题目直接 fuzz 出崩溃点，比手工审计快得多。 |
| 9 | **qemu-user-static** | `11.1.3` | 非 x86 架构的用户态执行。ARM、MIPS 题用它跑起来看行为。 |
| 10 | **pwninit / libc-blame / vmlinux-to-elf** | `master` | 一键配环境与内核符号还原。pwninit 能自动把 checksec、libc 版本都配好。 |
| 11 | **checksec / ROPgadget 联动** | `随 pwntools` | 二进制安全属性检查。NX、PIE、Canary、RELRO 一眼看清，决定利用路线。 |

## 安装与常用命令

每项给出 Windows、macOS、Linux 三套命令。Windows 侧优先用 winget 与 choco，Linux 侧优先 apt，macOS 侧优先 brew。

### 1. pwntools `4.15.0`

漏洞利用的事实标准框架。ROP 链构造、远程交互、格式串自动生成都在里面。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install pwntools` |
| macOS | `pip3 install pwntools` |
| Linux | `pip3 install pwntools` |

**常用命令**

```Windows
python -c "from pwn import *; print(context.arch)"
python3 -c "from pwn import *; print(context.arch)"
python3 -c "from pwn import *; print(context.arch)"
```

```Windows
python exploit.py
python3 exploit.py
python3 exploit.py
```

### 2. ROPgadget / ropper `ROPgadget 7.7 / ropper 1.13.13`

gadget 搜索。两者结果互补，ROPgadget 全量列举，ropper 支持按寄存器过滤。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install ROPgadget ropper` |
| macOS | `pip3 install ROPgadget ropper` |
| Linux | `pip3 install ROPgadget ropper` |

**常用命令**

```Windows
ROPgadget --binary pwn --only "pop|ret"
ROPgadget --binary pwn --only "pop|ret"
ROPgadget --binary pwn --only "pop|ret"
```

```Windows
ropper --file pwn --search "pop rdi"
ropper --file pwn --search "pop rdi"
ropper --file pwn --search "pop rdi"
```

### 3. one_gadget / libc-database `one_gadget 2.1.1`

libc 里一发 getshell 的偏移，以及按符号尾数反查 libc 版本。查到版本才能算出正确偏移。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `gem install one_gadget && git clone https://github.com/nccgroup/libc-database` |
| macOS | `gem install one_gadget && git clone https://github.com/nccgroup/libc-database` |
| Linux | `gem install one_gadget && git clone https://github.com/nccgroup/libc-database` |

**常用命令**

```Windows
one_gadget libc.so.6
one_gadget libc.so.6
one_gadget libc.so.6
```

```Windows
python libc-database\find.py 0x7f
python3 libc-database/find.py 0x7f
python3 libc-database/find.py 0x7f
```

```Windows
python libc-database\get.py 0x7f 0x1234
python3 libc-database/get.py 0x7f 0x1234
python3 libc-database/get.py 0x7f 0x1234
```

### 4. GDB / pwndbg / GEF / peda `gdb 18.1 / pwndbg 2026.10.28 / GEF 2026.01`

动态调试四选二。堆题看 pwndbg 最清楚，gef 通用性最好，peda 是老牌兼容方案。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `winget install GnuWin32.GDB 或 MSYS2 pacman -S mingw-w64-x86_64-gdb` |
| macOS | `brew install gdb && git clone https://github.com/pwndbg/pwndbg && pip3 install ./pwndbg` |
| Linux | `apt install gdb && git clone https://github.com/pwndbg/pwndbg && pip3 install ./pwndbg` |

**常用命令**

```Windows
gdb -p ./pwn
gdb ./pwn
gdb ./pwn
```

```Windows
gdb -p <pid> -ex "vmmap <addr>"
gdb -p <pid> -ex "vmmap <addr>"
gdb -p <pid> -ex "vmmap <addr>"
```

```Windows
gdb -batch -ex "info functions" ./pwn
gdb -batch -ex "info functions" ./pwn
gdb -batch -ex "info functions" ./pwn
```

### 5. patchelf / seccomp-tools `patchelf 0.19.3 / seccomp-tools 1.7.1`

改 ELF 解释器与 rpath，看沙箱放行的系统调用。判断该走 ORW 还是 getshell。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install patchelf` |
| macOS | `brew install patchelf && gem install seccomp-tools` |
| Linux | `apt install patchelf && gem install seccomp-tools` |

**常用命令**

```Windows
patchelf --set-interpreter ./ld-2.35.so --set-rpath . ./pwn
patchelf --set-interpreter ./ld-2.35.so --set-rpath . ./pwn
patchelf --set-interpreter ./ld-2.35.so --set-rpath . ./pwn
```

```Windows
seccomp-tools dump ./pwn
seccomp-tools dump ./pwn
seccomp-tools dump ./pwn
```

### 6. angr / Triton / Qiling `angr 10.0.6 / Triton 0.9 / Qiling 1.4.11`

符号执行与模拟执行。约束太复杂手工逆不动时，用它们找路径或还原算法。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install angr triton qiling` |
| macOS | `pip3 install angr triton qiling` |
| Linux | `pip3 install angr triton qiling` |

**常用命令**

```Windows
python -c "import angr; p=angr.Project('./pwn'); print(p.arch)"
python3 -c "import angr; p=angr.Project('./pwn'); print(p.arch)"
python3 -c "import angr; p=angr.Project('./pwn'); print(p.arch)"
```

```Windows
python -c "from qiling import Qiling; print('ok')"
python3 -c "from qiling import Qiling; print('ok')"
python3 -c "from qiling import Qiling; print('ok')"
```

### 7. capstone / keystone / unicorn `capstone 5.0.9 / keystone 0.9.2 / unicorn 2.1.4`

汇编、反汇编、模拟执行三件套。写 shellcode 与指令级分析的基础件。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install capstone keystone-engine unicorn` |
| macOS | `pip3 install capstone keystone-engine unicorn` |
| Linux | `pip3 install capstone keystone-engine unicorn` |

**常用命令**

```Windows
python -c "from capstone import *; md=Cs(CS_ARCH_X86,CS_MODE_64); [print(i.mnemonic,i.op_str) for i in md.disasm(bytes.fromhex('554889e5'),16)]"
python3 -c "from capstone import *; md=Cs(CS_ARCH_X86,CS_MODE_64); [print(i.mnemonic,i.op_str) for i in md.disasm(bytes.fromhex('554889e5'),16)]"
python3 -c "from capstone import *; md=Cs(CS_ARCH_X86,CS_MODE_64); [print(i.mnemonic,i.op_str) for i in md.disasm(bytes.fromhex('554889e5'),16)]"
```

```Windows
python -c "from keystone import *; ks=Ks(KS_ARCH_X86,KS_MODE_64); print(bytes(ks.asm('mov rax,1')).hex())"
python3 -c "from keystone import *; ks=Ks(KS_ARCH_X86,KS_MODE_64); print(bytes(ks.asm('mov rax,1')).hex())"
python3 -c "from keystone import *; ks=Ks(KS_ARCH_X86,KS_MODE_64); print(bytes(ks.asm('mov rax,1')).hex())"
```

### 8. AFL++ / honggfuzz `AFL++ 5.03c / honggfuzz 2.6`

模糊测试。部分题目直接 fuzz 出崩溃点，比手工审计快得多。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `choco install aflplusplus` |
| macOS | `brew install aflplusplus && brew install honggfuzz` |
| Linux | `apt install aflplusplus honggfuzz` |

**常用命令**

```Windows
afl-fuzz -i in -o out -- ./pwn < /dev/null
afl-fuzz -i in -o out -- ./pwn < /dev/null
afl-fuzz -i in -o out -- ./pwn < /dev/null
```

```Windows
honggfuzz --input in -- ./pwn
honggfuzz --input in -- ./pwn
honggfuzz --input in -- ./pwn
```

### 9. qemu-user-static `11.1.3`

非 x86 架构的用户态执行。ARM、MIPS 题用它跑起来看行为。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `WSL2 内 apt install qemu-user-static` |
| macOS | `brew install qemu` |
| Linux | `apt install qemu-user-static binfmt-support` |

**常用命令**

```Windows
wsl qemu-arm-static -L ./sysroot ./pwn_arm
qemu-aarch64 ./pwn_arm
qemu-aarch64 ./pwn_arm
```

```Windows
wsl qemu-mips-static -L ./sysroot ./pwn_mips
qemu-mips ./pwn_mips
qemu-mips ./pwn_mips
```

### 10. pwninit / libc-blame / vmlinux-to-elf `master`

一键配环境与内核符号还原。pwninit 能自动把 checksec、libc 版本都配好。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `WSL2 内 git clone https://github.com/pwninit/pwninit && pip install pwninit` |
| macOS | `git clone https://github.com/pwninit/pwninit && pip3 install pwninit` |
| Linux | `git clone https://github.com/pwninit/pwninit && pip3 install pwninit` |

**常用命令**

```Windows
wsl pwninit
pwninit
pwninit
```

```Windows
wsl python3 vmlinux-to-elf.py vmlinux vmlinux.elf
python3 vmlinux-to-elf.py vmlinux vmlinux.elf
python3 vmlinux-to-elf.py vmlinux vmlinux.elf
```

### 11. checksec / ROPgadget 联动 `随 pwntools`

二进制安全属性检查。NX、PIE、Canary、RELRO 一眼看清，决定利用路线。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install checksec` |
| macOS | `pip3 install checksec` |
| Linux | `pip3 install checksec` |

**常用命令**

```Windows
checksec --file=pwn
checksec --file=pwn
checksec --file=pwn
```

```Windows
python -c "from pwn import *; e=ELF('./pwn'); print(e.checksec())"
python3 -c "from pwn import *; e=ELF('./pwn'); print(e.checksec())"
python3 -c "from pwn import *; e=ELF('./pwn'); print(e.checksec())"
```

<!-- OFFLINE-TOOLKIT:BEGIN -->
## 离线包（已随目录提供）

目标平台为 Ubuntu 22.04 x86_64。下表文件位于本目录 `packages/`，校验值记录在根目录 `MANIFEST.json`，可用 `python fetch_tools.py --check` 复核。

| 工具 | 版本 | 文件 | 大小 | 安装位置 | 说明 |
| --- | --- | --- | --- | --- | --- |
| pwninit | `3.3.3` | `pwninit` | 9.1 MB | /usr/local/bin/pwninit | 自动配 libc/ld 与 patch |
| pwndbg | `2026.10.28` | `pwndbg_2026.10.28_amd64.deb` | 169.6 MB | dpkg -i | 含依赖的 GDB 插件包 |
| GEF | `2026.01` | `gef-2026.01.tar.gz` | 241.6 KB | /opt/gef | GDB 增强脚本 |
| peda | `1.2` | `peda-v1.2.tar.gz` | 63.8 KB | /opt/peda | 老牌 GDB 插件 |
| bindata-gem | `3.0.1` | `bindata-3.0.1.gem` | 83.5 KB | 本地 gem 安装 | elftools 的传递依赖 |
| elftools-gem | `2.2.0` | `elftools-2.2.0.gem` | 88.5 KB | 本地 gem 安装 | one_gadget 的依赖 |
| racc-gem | `1.8.1` | `racc-1.8.1.gem` | 64.0 KB | 本地 gem 安装 | seccomp-tools 的依赖 |
| one_gadget | `2.1.1` | `one_gadget-2.1.1.gem` | 144.0 KB | gem install --local | libc 一发 getshell 偏移 |
| seccomp-tools | `1.7.1` | `seccomp-tools-1.7.1.gem` | 94.5 KB | gem install --local（需 ruby-dev） | 查看 seccomp 放行系统调用 |
| checksec | `master` | `checksec` | 73.9 KB | /usr/local/bin/checksec | ELF 安全属性检查 |

## Python 依赖（镜像构建时预装）

本方向需要的 Python 包已经整理为 `requirements/04-pwn.txt`。镜像构建阶段联网安装，运行阶段不再访问 PyPI：

```bash
python3 -m pip install -r requirements/04-pwn.txt
```

```text
-r 00-base.txt
pwntools>=4.13
pwncli>=1.6
ptrlib>=2.6
ROPgadget>=7.6
ropper>=1.13
capstone>=5.0
keystone-engine>=0.9.2
unicorn>=2.0
angr==10.0.6
z3-solver==5.3.3.0
claripy>=9.2
qiling>=1.4
miasm>=0.1.5
pyelftools>=0.31
pefile>=2024.8.26
lief>=0.15
libcsearcher>=1.1
LibcSearcher>=1.1
```

`requirements/all.txt` 汇总了除 PyTorch 之外的全部方向依赖；`requirements/08-ai-torch.txt` 单独放置体积较大的 PyTorch 相关包。

### Docker 与未内置

- 每题 libc 环境：构建时预拉 `ubuntu:22.04`、`ubuntu:24.04` 等镜像，或按题 `docker save`。
- AFL++ / honggfuzz：镜像内 `apt install afl++`；需要最新版时源码编译。
- libc-database / glibc-all-in-one：全量数 GB，构建时 `git clone` 后放进数据卷，不随工具目录分发。
- qemu-user-static：apt 安装并注册 binfmt。
- 交叉工具链：apt 安装 `gcc-arm-linux-gnueabihf`、`gcc-aarch64-linux-gnu`、`gcc-mips-linux-gnu` 等。
- pwndbg：已放入 2026.10.28 的 deb，`dpkg -i` 后执行 `apt-get -f install -y` 补依赖。

### 实测用法

- pwndbg 用 `pwndbg` 命令（deb 自带 GDB 包装器），不要直接 `gdb`。
- angr 10.0.6 固定要求 z3 5.3.3.0；安装脚本最后会校正，不要手动升级 z3。

## 安装到镜像

在联网构建阶段执行 `bash install/install.sh`，会把本目录的全部制品解包、安装到 `/opt/ctf-tools` 并写入 `/etc/profile.d/ctf-toolkit.sh`。也可以直接用 `install/Dockerfile.toolkit` 构建带工具链的 Ubuntu 22.04 基础镜像。
<!-- OFFLINE-TOOLKIT:END -->
