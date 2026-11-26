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
