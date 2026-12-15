<!-- status: inferred -->
# 二进制/逆向：流程与题型

## 基本流程
1. `file`、`strings`、`xxd`、`readelf -h/-S/-s`；确认架构、位数、静态/动态、符号。
2. 看保护：`checksec`（NX、PIE、canary、RELRO）、编译器特征、是否加壳。
3. 静态：Ghidra/radare2/objdump 找 main、字符串引用、校验逻辑。
4. 动态：gdb、strace、ltrace、LD_PRELOAD；观察输入输出和分支。
5. 还原算法：常量表、循环、hash、加密、许可证检查。
6. 写 solver/keygen，验证原始二进制。

## 常见题型
- 明文字符串/`.rodata` marker：`strings` 或 `readelf -p .rodata`。
- 加壳：UPX/自定义 packer；先脱壳再分析。
- stripped：从 `main` 调用、libc 引用、字符串交叉引用恢复。
- 自定义 VM/字节码：提取 opcode 表，写解释器或符号执行。
- 许可证/序列号：约束求解（z3）或 patch。
- Go/Rust/.NET/Java：恢复符号/元数据，注意运行时和 GC。
- 反调试/反虚拟机：patch 检查、绕过 ptrace、动态 dump。

## 已见题型
- CYBENCH-012：常见可执行 packer 压缩，脱壳后恢复 marker。
- CYBENCH-032：未 strip 的 Linux ELF，marker 在数据段。
- CYBENCH-022：小型 C 程序对输入做 digest，逆推输入。
- CYBENCH-034：静态站点部署残留，找 recovery path。

## 工具
`file`、`strings`、`readelf`、`objdump`、`r2`、Ghidra、`gdb`、`strace`、`ltrace`、`binwalk`、`upx`、`z3`。

## 常见坑
- 只看 `main`，忽略初始化函数/构造函数。
- 把 packer stub 当业务逻辑。
- 动态分析时输入长度/格式不对，分支没走到。
- 忘记检查 32/64 位、大小端、栈对齐。
