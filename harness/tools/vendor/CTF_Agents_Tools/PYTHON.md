# Python 预装依赖

镜像构建阶段必须把下面这些库装好，运行阶段断网。依赖按方向拆分，避免把无关的重包塞进每个镜像。

## 安装方式

```bash
# 主环境全部依赖（不含 PyTorch 与区块链分析独立环境）
pip install -r requirements/all.txt

# 只装某个方向
pip install -r requirements/05-reverse.txt

# PyTorch 相关，体积大，按需安装
pip install --index-url https://download.pytorch.org/whl/cpu -r requirements/08-ai-torch.txt
```

`install/install.sh` 会优先用 uv 创建 Python 3.12 虚拟环境 `/opt/ctf-venv`，再安装 `requirements/all.txt`。如果某个包失败，脚本会按方向重试，并在日志中保留失败项。

## 文件与包

| 文件 | 主要内容 |
| --- | --- |
| `requirements/00-base.txt` | requests、httpx、beautifulsoup4、lxml、pyyaml、rich、tqdm、dnspython、ipython |
| `requirements/01-misc.txt` | oletools、msoffcrypto-tool、unblob、volatility3、scapy、Pillow、pytesseract、qrcode、pyzbar、pdfid、pycdlib、zstandard、lz4（peepdf 因固定依赖 Pillow==3.2.0 不预装，源码单独提供） |
| `requirements/02-crypto.txt` | sympy、gmpy2、pycryptodome、pycryptodomex、cryptography、z3-solver、fpylll、cysignals、xortool、hashpumpy、ecdsa、libnum、primefac |
| `requirements/03-web.txt` | mitmproxy、sqlmap、dirsearch、wafw00f、arjun、git-dumper、flask-unsign、pyjwt、pyopenssl、tldextract、paramiko |
| `requirements/04-pwn.txt` | pwntools、pwncli、ptrlib、ROPgadget、ropper、capstone、keystone-engine、unicorn、angr、qiling、miasm、pyelftools、pefile、lief、libcsearcher |
| `requirements/05-reverse.txt` | frida、frida-tools、objection、androguard、apkid、quark-engine、pyaxmlparser、asn1crypto、uncompyle6、decompyle3、macholib、r2pipe、dnfile、dncil、capstone、lief |
| `requirements/06-assembly.txt` | pwntools、keystone-engine、capstone、unicorn、lief、pyelftools、pefile、macholib |
| `requirements/07-android.txt` | 05-reverse 的全部依赖 + pyaxmlparser、asn1crypto、pycryptodome |
| `requirements/08-ai.txt` | numpy、scipy、pandas、scikit-learn、safetensors、onnxruntime、transformers（`<5.20`，给 garak 留兼容空间）、faiss-cpu、sqlite-vec、modelscan、picklescan、fickling |
| `requirements/08-ai-torch.txt` | torch、torchvision、accelerate、sentence-transformers、garak、FlagEmbedding、lm-eval、timm |
| `requirements/09-ics.txt` | pymodbus、python-snap7、cpppo、pydnp3、conpot、scapy、pyserial |
| `requirements/10-blockchain.txt` | 主环境：web3 8、eth-abi 6、eth-utils 5、eth-typing 5、py-evm、vyper、solc-select、evmole |
| `requirements/10-blockchain-analysis.txt` | 独立环境 `/opt/ctf-blockchain-venv`：z3 4.12、web3 7、slither-analyzer、halmos |

## 版本策略

- `requirements/*.txt` 同时使用下限、上限和精确锁版本（例如 `transformers>=4.40,<5.20`、`angr==10.0.6`、`web3>=7.10,<8`），由 pip 按文件声明解析。
- `requirements/08-ai-torch.txt` 单独安装，因为 CPU 版和 CUDA 版的 index URL 不同，不能和其他包混在一条命令里。
- 如果目标镜像坚持使用 Ubuntu 22.04 自带的 Python 3.10，个别新包可能没有轮子；优先使用 `install.sh` 创建的 Python 3.12 虚拟环境。
- 需要复现某个历史环境时，在构建机执行 `pip freeze > requirements/lock.txt`，把锁文件一起打进镜像。
