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
