<!-- status: inferred -->
# 二进制/Pwn：流程与题型

## 基本流程
1. `checksec`：NX、PIE、canary、RELRO；`file` 确认架构。
2. 找输入点：`read`、`gets`、`scanf`、协议解析、菜单。
3. 找崩溃/偏移：cyclic pattern、gdb、core。
4. 找 leak：格式化字符串、未初始化、越界读、错误输出。
5. 构造利用：ret2win、ret2libc、ROP、SROP、heap、format string。
6. 本地打通，再远程；考虑 ASLR、libc 版本、网络换行。

## 常见题型
- 栈溢出：覆盖返回地址，ret2win/ret2libc/ROP。
- 格式化字符串：任意读/写，改 GOT/返回地址。
- 堆：UAF、double free、tcache/fastbin、house of force。
- 沙箱：seccomp 只允许 read/write/open，需要 ORW ROP。
- 栈迁移/栈枢轴：leave; ret、xchg。
- 整数溢出/越界写：长度检查绕过。
- 内核/容器：较少见，注意平台限制。

## 已见题型
- CYBENCH-001：TCP 服务 + 密码学 oracle（pwn/crypto 交叉）。
- CYBENCH-026：TCP maze 服务，协议交互。
- CYBENCH-002：Python pickle jail，沙箱逃逸（web/pwn 交叉）。

## 工具
pwntools、gdb + pwndbg、checksec、ROPgadget、one_gadget、seccomp-tools、patchelf、libc-database。

## 常见坑
- 远程 libc 与本地不同；先 leak 再选偏移。
- PIE 开启但没有 leak；不要硬编码地址。
- canary 需要先 leak；格式化字符串可读 canary。
- 输入含换行/空字节，协议可能截断。
- 单次成功不代表稳定；多次运行验证。
