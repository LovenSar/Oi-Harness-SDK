# 密码学

> 目录：`02-crypto` ｜ 工具数：14

数学与实现两条线。经典密码考实现漏洞，现代密码考数学推导。大数、有限域、椭圆曲线离不开 Sage 和 PARI，破解侧靠格攻击和整数分解。

## 工具清单

| # | 工具 | 版本 | 用途 |
|---|---|---|---|
| 1 | **SageMath** | `11.0.beta6` | 数论与代数系统。有限域、格基约减、椭圆曲线、自同态密码的母语环境。 |
| 2 | **PARI/GP** | `2.19.0` | 高精度数论计算。大数分解、椭圆曲线点乘速度比纯 Python 快几个数量级。 |
| 3 | **sympy / gmpy2** | `sympy 1.14.0 / gmpy2 2.3.2` | Python 侧符号数学与高速大数。写解法脚本的主力，gmpy2 提供底层加速。 |
| 4 | **PyCryptodome / cryptography** | `pycryptodome 4.4.0 / cryptography 50.0.2` | 标准算法的 Python 实现。对称、非对称、签名都能直接调，省掉手写实现的坑。 |
| 5 | **z3-solver** | `5.4.1.0` | 约束求解器。CTF 杂题里近一半能直接建模求解，比硬算快得多。 |
| 6 | **fpylll / flatter** | `fpylll 0.6.4 / flatter 0.1.0` | 格基约减。RSA 低指数、LLL、Coppersmith 类攻击的基础，flatter 比 fplll 快很多。 |
| 7 | **RsaCtfTool** | `1.1` | RSA 攻击面自动枚举。先跑一遍能省大量手工试参数的时间。 |
| 8 | **yafu / msieve / gmp-ecm** | `gmp-ecm 6.3.0` | 大整数分解工具链。中等规模 RSA 与通用大数分解的主力，比 Python 快几个量级。 |
| 9 | **cado-nfs** | `2.0.1` | 数域筛。超大 RSA 的最后手段，需要多核和较长时间，配置完基本就等结果。 |
| 10 | **hashcat / John the Ripper** | `hashcat 8.0.0 / John 1.9.0-Jumbo` | 哈希爆破。hashcat 走 GPU，John 的格式支持最全，两者互补。 |
| 11 | **xortool / hashpumpy** | `xortool 1.1.0 / hashpumpy 1.2` | 异或分析与哈希长度扩展。杂项加密题的常见两件套。 |
| 12 | **PadBuster** | `1.4` | 分组密码 padding oracle 的成套流程。自动遍历填充，自动判断响应差异。 |
| 13 | **Crypto-Attacks** | `master` | 现成攻击脚本合集。格攻击、Coppersmith、ECDSA 弱签名都有现成实现。 |
| 14 | **OpenSSL** | `4.1.0` | 证书与编解码。RSA 私钥格式转换、DES 弱密钥检查、证书解析都靠它。 |

## 安装与常用命令

每项给出 Windows、macOS、Linux 三套命令。Windows 侧优先用 winget 与 choco，Linux 侧优先 apt，macOS 侧优先 brew。

### 1. SageMath `11.0.beta6`

数论与代数系统。有限域、格基约减、椭圆曲线、自同态密码的母语环境。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `W64devw64dev-...项目目录：C:\SageMath\sage.bat` |
| macOS | `brew install --cask sage` |
| Linux | `conda install -c conda-forge sage 或 apt install sagemath` |

**常用命令**

```Windows
sage solve.sage
sage solve.sage
sage solve.sage
```

```Windows
sage -c "print(factor(2023))"
sage -c "print(factor(2023))"
sage -c "print(factor(2023))"
```

```Windows
sage -c "M=Matrix(GF(2),4,4); print(M.rank())"
sage -c "M=Matrix(GF(2),4,4); print(M.rank())"
sage -c "M=Matrix(GF(2),4,4); print(M.rank())"
```

### 2. PARI/GP `2.19.0`

高精度数论计算。大数分解、椭圆曲线点乘速度比纯 Python 快几个数量级。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `choco install pari-gp` |
| macOS | `brew install pari` |
| Linux | `apt install pari-gp` |

**常用命令**

```Windows
gp -q
gp -q
gp -q
```

```Windows
echo "factor(2^127-1)" | gp -q
echo "factor(2^127-1)" | gp -q
echo "factor(2^127-1)" | gp -q
```

```Windows
echo "ellsearch([0,0,0,0,7])" | gp -q
echo "ellsearch([0,0,0,0,7])" | gp -q
echo "ellsearch([0,0,0,0,7])" | gp -q
```

### 3. sympy / gmpy2 `sympy 1.14.0 / gmpy2 2.3.2`

Python 侧符号数学与高速大数。写解法脚本的主力，gmpy2 提供底层加速。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install sympy gmpy2` |
| macOS | `pip3 install sympy gmpy2` |
| Linux | `pip3 install sympy gmpy2` |

**常用命令**

```Windows
python -c "from sympy import *; print(discrete_log(23,5,7))"
python3 -c "from sympy import *; print(discrete_log(23,5,7))"
python3 -c "from sympy import *; print(discrete_log(23,5,7))"
```

```Windows
python -c "import gmpy2; print(gmpy2.is_prime(2**127-1))"
python3 -c "import gmpy2; print(gmpy2.is_prime(2**127-1))"
python3 -c "import gmpy2; print(gmpy2.is_prime(2**127-1))"
```

### 4. PyCryptodome / cryptography `pycryptodome 4.4.0 / cryptography 50.0.2`

标准算法的 Python 实现。对称、非对称、签名都能直接调，省掉手写实现的坑。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install pycryptodome cryptography` |
| macOS | `pip3 install pycryptodome cryptography` |
| Linux | `pip3 install pycryptodome cryptography` |

**常用命令**

```Windows
python -c "from Crypto.Cipher import AES; print(AES.MODE_CBC)"
python3 -c "from Crypto.Cipher import AES; print(AES.MODE_CBC)"
python3 -c "from Crypto.Cipher import AES; print(AES.MODE_CBC)"
```

```Windows
python -c "from Crypto.Util.number import *; print(bytes_to_long(b'hi'))"
python3 -c "from Crypto.Util.number import *; print(bytes_to_long(b'hi'))"
python3 -c "from Crypto.Util.number import *; print(bytes_to_long(b'hi'))"
```

### 5. z3-solver `5.4.1.0`

约束求解器。CTF 杂题里近一半能直接建模求解，比硬算快得多。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install z3-solver` |
| macOS | `pip3 install z3-solver` |
| Linux | `pip3 install z3-solver` |

**常用命令**

```Windows
python -c "from z3 import *; x=Int('x'); s=Solver(); s.add(x*x==64); print(s.check(), s.model())"
python3 -c "from z3 import *; x=Int('x'); s=Solver(); s.add(x*x==64); print(s.check(), s.model())"
python3 -c "from z3 import *; x=Int('x'); s=Solver(); s.add(x*x==64); print(s.check(), s.model())"
```

### 6. fpylll / flatter `fpylll 0.6.4 / flatter 0.1.0`

格基约减。RSA 低指数、LLL、Coppersmith 类攻击的基础，flatter 比 fplll 快很多。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install fpylll` |
| macOS | `pip3 install fpylll && cargo install flatter` |
| Linux | `pip3 install fpylll && cargo install flatter` |

**常用命令**

```Windows
python -c "from fpylll import *; print(LLL.reduction)"
python3 -c "from fpylll import *; print(LLL.reduction)"
python3 -c "from fpylll import *; print(LLL.reduction)"
```

```Windows
flatter 2 10 2 100
flatter 2 10 2 100
flatter 2 10 2 100
```

### 7. RsaCtfTool `1.1`

RSA 攻击面自动枚举。先跑一遍能省大量手工试参数的时间。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `git clone https://github.com/RsaCtfTool/RsaCtfTool && pip install -r RsaCtfTool\requirements.txt` |
| macOS | `git clone https://github.com/RsaCtfTool/RsaCtfTool && pip3 install -r RsaCtfTool/requirements.txt` |
| Linux | `git clone https://github.com/RsaCtfTool/RsaCtfTool && pip3 install -r RsaCtfTool/requirements.txt` |

**常用命令**

```Windows
python RsaCtfTool.py --publickey pub.pem --privatekey priv.pem --attack all
python3 RsaCtfTool.py --publickey pub.pem --privatekey priv.pem --attack all
python3 RsaCtfTool.py --publickey pub.pem --privatekey priv.pem --attack all
```

```Windows
python RsaCtfTool.py --publickey pub.pem --attack franken --exploit "FrankenCoppersmith"
python3 RsaCtfTool.py --publickey pub.pem --attack franken --exploit "FrankenCoppersmith"
python3 RsaCtfTool.py --publickey pub.pem --attack franken --exploit "FrankenCoppersmith"
```

### 8. yafu / msieve / gmp-ecm `gmp-ecm 6.3.0`

大整数分解工具链。中等规模 RSA 与通用大数分解的主力，比 Python 快几个量级。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载 gmp-ecm 与 yafu 的 Windows 版解压` |
| macOS | `brew install gmp-ecm` |
| Linux | `apt install gmp-ecm` |

**常用命令**

```Windows
gmp-ecm -c 100 2 3 5 7 1000000
gmp-ecm -c 100 1000000
gmp-ecm -c 100 1000000
```

```Windows
yafu -factor 1000000000000000000001
yafu -factor 1000000000000000000001
yafu -factor 1000000000000000000001
```

### 9. cado-nfs `2.0.1`

数域筛。超大 RSA 的最后手段，需要多核和较长时间，配置完基本就等结果。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `WSL2 内编译 CADO-NFS` |
| macOS | `brew install cmake gmp && 源码编译` |
| Linux | `git clone https://gitlab.inria.fr/cado-nfs/cado-nfs && cd cado-nfs && make` |

**常用命令**

```Windows
wsl ./polynomials/x509_aux -elliptic -curves p256
cd cado-nfs && ./polynomials/x509_aux -elliptic -curves p256
cd cado-nfs && ./polynomials/x509_aux -elliptic -curves p256
```

### 10. hashcat / John the Ripper `hashcat 8.0.0 / John 1.9.0-Jumbo`

哈希爆破。hashcat 走 GPU，John 的格式支持最全，两者互补。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `winget install hashcat.hashcat && 解压 john-jumbo 官方包` |
| macOS | `brew install hashcat john` |
| Linux | `apt install hashcat john` |

**常用命令**

```Windows
hashcat -m 1000 hash.txt rockyou.txt
hashcat -m 1000 hash.txt rockyou.txt
hashcat -m 1000 hash.txt rockyou.txt
```

```Windows
john --wordlist=rockyou.txt hash.txt
john --wordlist=rockyou.txt hash.txt
john --wordlist=rockyou.txt hash.txt
```

```Windows
john --list=formats | more
john --list=formats | less
john --list=formats | less
```

### 11. xortool / hashpumpy `xortool 1.1.0 / hashpumpy 1.2`

异或分析与哈希长度扩展。杂项加密题的常见两件套。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install xortool hashpumpy` |
| macOS | `pip3 install xortool hashpumpy` |
| Linux | `pip3 install xortool hashpumpy` |

**常用命令**

```Windows
xortool -f enc.bin -x "key" -p plain.txt
xortool -f enc.bin -x "key" -p plain.txt
xortool -f enc.bin -x "key" -p plain.txt
```

```Windows
python -c "import hashpumpy; print(hashpumpy.hashpump('sha1', b'salt', b'pass', 8))"
python3 -c "import hashpumpy; print(hashpumpy.hashpump('sha1', b'salt', b'pass', 8))"
python3 -c "import hashpumpy; print(hashpumpy.hashpump('sha1', b'salt', b'pass', 8))"
```

### 12. PadBuster `1.4`

分组密码 padding oracle 的成套流程。自动遍历填充，自动判断响应差异。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载 padbuster.jar` |
| macOS | `java -jar padbuster.jar` |
| Linux | `apt install default-jre && java -jar padbuster.jar` |

**常用命令**

```Windows
java -jar padbuster.jar http://target/decrypt "<{ciphertext}>" -cookies "<{session}>" -blocksize 16 -encoding uri
java -jar padbuster.jar http://target/decrypt "<{ciphertext}>" -blocksize 16 -encoding uri
java -jar padbuster.jar http://target/decrypt "<{ciphertext}>" -blocksize 16 -encoding uri
```

### 13. Crypto-Attacks `master`

现成攻击脚本合集。格攻击、Coppersmith、ECDSA 弱签名都有现成实现。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `git clone https://github.com/PortSwigger/crypto-attacks && pip install -r crypto-attacks\requirements.txt` |
| macOS | `git clone https://github.com/PortSwigger/crypto-attacks && pip3 install -r crypto-attacks/requirements.txt` |
| Linux | `git clone https://github.com/PortSwigger/crypto-attacks && pip3 install -r crypto-attacks/requirements.txt` |

**常用命令**

```Windows
python crypto-attacks\rsa\attack.py --publickey pub.pem
python3 crypto-attacks/rsa/attack.py --publickey pub.pem
python3 crypto-attacks/rsa/attack.py --publickey pub.pem
```

### 14. OpenSSL `4.1.0`

证书与编解码。RSA 私钥格式转换、DES 弱密钥检查、证书解析都靠它。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `winget install ShiningLight.OpenSSL.Light` |
| macOS | `brew install openssl@3` |
| Linux | `apt install openssl` |

**常用命令**

```Windows
openssl rsa -in key.pem -out key_pkcs1.pem -traditional
openssl rsa -in key.pem -out key_pkcs1.pem -traditional
openssl rsa -in key.pem -out key_pkcs1.pem -traditional
```

```Windows
openssl dgst -sha256 -sign key.pem -out sig.bin data.txt
openssl dgst -sha256 -sign key.pem -out sig.bin data.txt
openssl dgst -sha256 -sign key.pem -out sig.bin data.txt
```

<!-- OFFLINE-TOOLKIT:BEGIN -->
## 离线包（已随目录提供）

目标平台为 Ubuntu 22.04 x86_64。下表文件位于本目录 `packages/`，校验值记录在根目录 `MANIFEST.json`，可用 `python fetch_tools.py --check` 复核。

| 工具 | 版本 | 文件 | 大小 | 安装位置 | 说明 |
| --- | --- | --- | --- | --- | --- |
| yafu | `3.1.9` | `yafu-linux-generic` | 1.5 MB | /opt/yafu/yafu | 通用 x86-64 构建，不依赖 AVX512 |
| hashcat | `8.0.0` | `hashcat-8.0.0.7z` | 19.4 MB | /opt/hashcat | 含 Linux 二进制；CPU 模式可用 |
| RsaCtfTool | `master` | `RsaCtfTool-master.tar.gz` | 4.5 MB | 解压后 pip install | RSA 攻击面枚举 |
| crypto-attacks | `master` | `crypto-attacks-master.tar.gz` | 91.3 KB | /opt/crypto-attacks | 格、Coppersmith、ECDSA 攻击脚本集 |
| PadBuster | `master` | `PadBuster-master.tar.gz` | 13.4 KB | /opt/PadBuster | Padding Oracle 自动化 |
| john-jumbo-source | `1.9.0-jumbo-1` | `john-1.9.0-jumbo-1.tar.gz` | 42.3 MB | 源码编译；镜像内优先 apt install john | CPU 侧格式支持最全 |

## Python 依赖（镜像构建时预装）

本方向需要的 Python 包已经整理为 `requirements/02-crypto.txt`。镜像构建阶段联网安装，运行阶段不再访问 PyPI：

```bash
python3 -m pip install -r requirements/02-crypto.txt
```

```text
-r 00-base.txt
sympy>=1.13
gmpy2>=2.1
pycryptodome>=3.20
pycryptodomex>=3.20
cryptography>=42.0
z3-solver>=4.13
fpylll>=0.6.2
cysignals>=1.11
xortool>=1.0
hashpumpy>=1.2
ecdsa>=0.19
libnum>=1.7
primefac>=2.0
```

`requirements/all.txt` 汇总了除 PyTorch 之外的全部方向依赖；`requirements/08-ai-torch.txt` 单独放置体积较大的 PyTorch 相关包。

### Docker 与未内置

- SageMath：使用官方镜像 `sagemath/sagemath`（约 6 GB）。构建时 `docker pull` 后 `docker save`，断网环境 `docker load`。
- cado-nfs：体积和编译成本高，按需源码编译；中小规模分解优先用已内置的 yafu 和 `gmp-ecm`。
- flatter：上游没有 release 二进制。优先用 `fpylll`；需要 flatter 时在构建机执行 `cargo install flatter`。
- John the Ripper：源码已放入。Ubuntu 22.04 的 GCC 11 可以正常编译 jumbo；Ubuntu 26.04 的 GCC 15 会因旧版 `blake2.h` 对齐检查失败，构建脚本会记录 `.build-failed` 并回退到 apt 的非 jumbo 版。非 jumbo 版不支持 `--format=raw-md5`，复杂哈希题建议在 22.04 镜像或单独容器里跑 jumbo。
- 口令字典：使用 `00-base/wordlists/passwords/`，不要在每个方向重复打包。

### 实测用法

- `yafu` 直接运行；`libecm1` 和 `gmp-ecm` 已安装。
- hashcat 在 `/opt/ctf-tools/hashcat/hashcat-8.0.0/hashcat.bin`，安装目录已设为可写，非 root 用户可直接运行。
- John：Ubuntu 22.04 的 GCC 11 可编译 jumbo；Ubuntu 26.04 的 GCC 15 会失败并回退到 apt 的非 jumbo 版，后者不支持 `--format=raw-md5`。

## 安装到镜像

在联网构建阶段执行 `bash install/install.sh`，会把本目录的全部制品解包、安装到 `/opt/ctf-tools` 并写入 `/etc/profile.d/ctf-toolkit.sh`。也可以直接用 `install/Dockerfile.toolkit` 构建带工具链的 Ubuntu 22.04 基础镜像。
<!-- OFFLINE-TOOLKIT:END -->
