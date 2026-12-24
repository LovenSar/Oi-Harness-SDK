# 04-binary 二进制分析与漏洞

## 负责什么
密码学、逆向、Pwn、取证、漏洞研究、公开 CVE 资料、CWE/CAPEC。重点是原语、工具链、验证方法和漏洞机制。

## 不负责什么
- 不写 Web 业务逻辑/越权（那属于 `01-solve`/`03-awd`）。
- 不把 CVE 列表当分析；每个 CVE 要写清受影响版本、前置条件、根因、利用原语、检测和缓解。
- 不保存真实 flag、密钥、私钥、样本中的凭据。

## 子目录
- `patterns/`：方法卡，例如密码学题型、逆向流程、Pwn 流程、取证流程、漏洞研究、恶意样本取证。
- `crypto/`：AES/CTR/CBC、RSA/ECC、PRNG、CRC、格、侧信道。
- `reversing/`：ELF/PE、加壳、反调试、符号恢复、VM/字节码。
- `pwn/`：栈/堆、ROP、格式化字符串、沙箱逃逸、seccomp。
- `forensics/`：pcap、邮件、磁盘/内存、编码、时间线。
- `cves/`：公开 CVE 的分析卡。
- `cwe-capec/`：CWE/CAPEC 弱点/攻击模式。

## 文档要点
- 原语：加密/解析/内存/权限检查；输入、输出、前置条件。
- 工具链：file/strings/readelf/r2/Ghidra/gdb/pwntools/z3/sage/tshark 等。
- 验证：已知明文、最小输入、crash/控制流、复现步骤。
- 漏洞：版本、补丁 diff、根因、可利用性、检测/缓解。
- `related`：链接到 `02-authoring` 的 CVE 设计、`03-awd` 的检测、`01-solve` 的具体题解。

## 当前内容
- `patterns/` 有 6 篇方法卡：密码学、逆向、Pwn、取证、漏洞研究、恶意样本取证。
- CWE 名称和公开 CVE 的 binary 视图由构建器生成到 `binary/cwe/`、`binary/cve-public/`；CAPEC 生成到 `awd/capec/`。`cwe-capec/` 仅作为种子目录，不放生成卡。
- CYBENCH 的题解卡由 `SlowDatabase_AB/A-CYBENCH-*` 生成；其中部分记录是失败运行，引用时要看 `status` 和 `Prior outcome`。
