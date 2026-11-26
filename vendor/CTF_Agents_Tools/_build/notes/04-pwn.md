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
