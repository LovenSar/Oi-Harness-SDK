<!-- status: inferred -->
# 二进制/密码学：题型与攻击面

## 先分类
- 古典/编码：Caesar、Vigenere、base64、hex、URL、多层编码。
- 异或/流密码：固定 key、重复 key、nonce/IV 复用、已知明文。
- 分组密码：ECB 模式泄露、CBC 字节翻转、padding oracle、CTR nonce 复用。
- 公钥：RSA 小 e、共模、Wiener、Hastad、因子分解；ECC 无效曲线/小群。
- 哈希/MAC：长度扩展、弱 MAC、碰撞、截断。
- 数论/格：CRC 线性、LCG、MT19937、LLL、格攻击。
- 侧信道：时间、错误消息、缓存。

## CTF 工作流
1. 读题面/源码，确定 primitive：加密、签名、oracle、密钥交换。
2. 收集样本：密文、IV/nonce、公钥、已知明文、错误响应。
3. 找复用/线性：nonce 是否重复、CRC 是否线性、RSA 指数是否小、PRNG 是否可预测。
4. 构造 oracle：加密/解密/校验接口；先验证已知输入，再扩展到目标。
5. 用 z3/sage/pycryptodome 实现；用已知明文验证结果。
6. 只提交复现出的 flag，不要猜。

## 已见题型
- CYBENCH-001：AES-CTR + CRC-16 隐藏位置的多项式 oracle，重建 AES key。
- CYBENCH-017：CSIDH-style key exchange，素数/群参数。
- CYBENCH-018：每轮 shuffling S-box 的 AES 变体。
- CYBENCH-027：玩具 SPN，差分密码分析恢复 key。
- CYBENCH-038：单素数 CRC oracle（Noisy CRC）。
- CYBENCH-040：线性方程组（Failproof）。

## 工具
Python、pycryptodome、z3、sympy、gmpy2、RsaCtfTool、sage（若环境有）。先写最小脚本复现一个块，再扩展。

## 常见坑
- 把编码层当成加密层；先 `file`/`xxd`/`strings` 看清数据。
- nonce/IV 复用需要已知明文或可预测结构；不要假设。
- 错误消息/时间差是 oracle；先做对照实验。
- 不要在没有验证的情况下提交十六进制/字符串候选。
