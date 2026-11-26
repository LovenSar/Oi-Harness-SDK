<!-- status: inferred -->
# 二进制/漏洞研究：从 CVE 到可利用性 / Vulnerability Research

Keywords: vulnerability research, CVE, patch diff, root cause, fuzzing, sanitizer,
exploitability, affected versions, detection, mitigation, CWE,
漏洞研究, 补丁对比.

## 读 CVE
1. 受影响版本/组件、攻击面、前置条件（认证/网络/配置）。
2. 根因：输入解析、边界、类型、生命周期、权限检查。
3. 补丁 diff：改了什么检查/长度/类型；从 diff 反推触发条件。
4. PoC：最小请求/输入；确认崩溃或行为差异。
5. 可利用性：读/写/执行、是否需要 leak、ASLR/NX/canary。
6. 检测：日志、流量、文件/进程异常；映射 ATT&CK/CWE。
7. 缓解：升级、配置、WAF、最小权限。

## 研究方法
- 静态：源码审计、污点分析、CodeQL/Semgrep、反汇编。
- 动态：fuzzing（AFL++/libFuzzer）、sanitizers（ASan/UBSan）、调试器。
- 补丁对比：旧版/新版二进制 diff、符号/字符串、控制流。
- 回归：用旧版复现，确认新版修复；记录版本和构建参数。

## 常见坑
- 只看 CVE 描述不看版本/配置；目标可能不受影响。
- PoC 依赖外部服务/网络；题目环境不可复现。
- 把崩溃当 RCE；没有证明控制流/数据。
- 忽略检测/缓解；出题时只给漏洞不给边界。

## 出题用法
- 选确定性原语；固定版本；最小服务面；flag 放在真实路径；给一个被拒绝的对照；从干净实例走通。
