# 区块链

> 目录：`10-blockchain` ｜ 工具数：11

智能合约漏洞方向。核心是 Foundry 全家桶加 Slither 做静态分析，用 anvil 起本地链复现攻击。链上题要会用 cast 读链上状态。

## 工具清单

| # | 工具 | 版本 | 用途 |
|---|---|---|---|
| 1 | **Foundry (forge / cast / anvil / chisel)** | `nightly` | 合约开发四件套。forge 编译测试，cast 读链上数据，anvil 起本地链，chisel 写 Solidity 脚本。 |
| 2 | **Hardhat** | `3.21.2` | JS 生态合约框架。写测试脚本比 forge 更灵活，适合与前端交互的题。 |
| 3 | **solc / solc-select / svm** | `solidity 0.8.38 / solc-select 1.2.0` | 多版本编译器管理。老合约必须用老编译器编译，版本切换是硬需求。 |
| 4 | **Slither** | `0.11.6` | 静态分析。常见漏洞一条命令出结果，比人工审计快得多。 |
| 5 | **Mythril** | `0.24.8` | 符号执行找漏洞。慢但深，能挖出静态分析漏掉的逻辑漏洞。 |
| 6 | **Echidna / Medusa / Halmos** | `echidna 2.4.0 / medusa 1.5.1 / halmos 0.3.3` | 属性模糊测试与符号执行。链上题最有效的自动手段，能自动构造攻击序列。 |
| 7 | **heimdall-rs / evmole** | `evmole 0.9.4` | EVM 字节码反编译与函数选择器提取。反编译合约的入口。 |
| 8 | **web3.py / eth-abi / eth-utils / py-evm** | `web3 8.0.0 / eth-abi 6.0.0 / py-evm 0.12.1` | Python 侧链交互。写自动化脚本发交易、算 ABI 编码，比手写 RPC 快。 |
| 9 | **geth / Blockscout / Remix** | `go-ethereum 1.17.10 / Blockscout 12.0.4 / Remix 2.6.14` | 本地链与可视化调试。geth 起私有链，Blockscout 看链上交易，Remix 手工调合约。 |
| 10 | **vyper** | `0.4.3` | 第二合约语言。有些题刻意用 Vyper 写，漏洞模式与 Solidity 不同。 |
| 11 | **Manticore / ityfuzz** | `manticore 0.3.7` | 链上状态 fuzz 与符号执行。ityfuzz 找资损失路径，manticore 做精确控制。 |

## 安装与常用命令

每项给出 Windows、macOS、Linux 三套命令。Windows 侧优先用 winget 与 choco，Linux 侧优先 apt，macOS 侧优先 brew。

### 1. Foundry (forge / cast / anvil / chisel) `nightly`

合约开发四件套。forge 编译测试，cast 读链上数据，anvil 起本地链，chisel 写 Solidity 脚本。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载 foundryup 后 foundryup` |
| macOS | `brew install foundry && foundryup` |
| Linux | `curl -L https://foundry.paradigm.xyz \| bash && foundryup` |

**常用命令**

```Windows
forge build --sizes
forge build --sizes
forge build --sizes
```

```Windows
forge test -vvvv
forge test -vvvv
forge test -vvvv
```

```Windows
anvil --port 8545
anvil --port 8545
anvil --port 8545
```

```Windows
cast call 0xContract "balanceOf(address)" 0xYourAddr --rpc-url http://127.0.0.1:8545
cast call 0xContract "balanceOf(address)" 0xYourAddr --rpc-url http://127.0.0.1:8545
cast call 0xContract "balanceOf(address)" 0xYourAddr --rpc-url http://127.0.0.1:8545
```

```Windows
chisel
chisel
chisel
```

### 2. Hardhat `3.21.2`

JS 生态合约框架。写测试脚本比 forge 更灵活，适合与前端交互的题。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `npm install --save-dev hardhat && npx hardhat init` |
| macOS | `npm install --save-dev hardhat && npx hardhat init` |
| Linux | `npm install --save-dev hardhat && npx hardhat init` |

**常用命令**

```Windows
npx hardhat compile
npx hardhat compile
npx hardhat compile
```

```Windows
npx hardhat test
npx hardhat test
npx hardhat test
```

```Windows
npx hardhat node
npx hardhat node
npx hardhat node
```

### 3. solc / solc-select / svm `solidity 0.8.38 / solc-select 1.2.0`

多版本编译器管理。老合约必须用老编译器编译，版本切换是硬需求。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install solc-select && solc-select install 0.8.20 && solc-select use 0.8.20` |
| macOS | `pip3 install solc-select && solc-select install 0.8.20 && solc-select use 0.8.20` |
| Linux | `pip3 install solc-select && solc-select install 0.8.20 && solc-select use 0.8.20` |

**常用命令**

```Windows
solc --version
solc --version
solc --version
```

```Windows
solc-select versions
solc-select versions
solc-select versions
```

### 4. Slither `0.11.6`

静态分析。常见漏洞一条命令出结果，比人工审计快得多。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install slither-analyzer && pip install solc-select` |
| macOS | `pip3 install slither-analyzer && pip3 install solc-select` |
| Linux | `pip3 install slither-analyzer && pip3 install solc-select` |

**常用命令**

```Windows
slither . --print human-summary
slither . --print human-summary
slither . --print human-summary
```

```Windows
slither target.sol --detect reentrancy-eth,arbitrary-send-eth
slither target.sol --detect reentrancy-eth,arbitrary-send-eth
slither target.sol --detect reentrancy-eth,arbitrary-send-eth
```

```Windows
slither . --triage-mode
slither . --triage-mode
slither . --triage-mode
```

### 5. Mythril `0.24.8`

符号执行找漏洞。慢但深，能挖出静态分析漏掉的逻辑漏洞。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install mythril` |
| macOS | `pip3 install mythril` |
| Linux | `pip3 install mythril` |

**常用命令**

```Windows
myth analyze target.sol --solver z3
myth analyze target.sol --solver z3
myth analyze target.sol --solver z3
```

```Windows
myth analyze target.sol --solv-time 300
myth analyze target.sol --solv-time 300
myth analyze target.sol --solv-time 300
```

### 6. Echidna / Medusa / Halmos `echidna 2.4.0 / medusa 1.5.1 / halmos 0.3.3`

属性模糊测试与符号执行。链上题最有效的自动手段，能自动构造攻击序列。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install echidna-medusa 或下载官方包` |
| macOS | `pip3 install echidna-medusa` |
| Linux | `pip3 install echidna-medusa` |

**常用命令**

```Windows
echidna test.sol --contract TestToken
echidna test.sol --contract TestToken
echidna test.sol --contract TestToken
```

```Windows
medusa fuzz
medusa fuzz
medusa fuzz
```

```Windows
halmos --solver z3 --solver-timeout 300 TestToken
halmos --solver z3 --solver-timeout 300 TestToken
halmos --solver z3 --solver-timeout 300 TestToken
```

### 7. heimdall-rs / evmole `evmole 0.9.4`

EVM 字节码反编译与函数选择器提取。反编译合约的入口。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `cargo install heimdall-rs evmole` |
| macOS | `cargo install heimdall-rs evmole` |
| Linux | `cargo install heimdall-rs evmole` |

**常用命令**

```Windows
heimdall decompile 0xContract --include-sol
heimdall decompile 0xContract --include-sol
heimdall decompile 0xContract --include-sol
```

```Windows
evmole selectors target.bin
evmole selectors target.bin
evmole selectors target.bin
```

### 8. web3.py / eth-abi / eth-utils / py-evm `web3 8.0.0 / eth-abi 6.0.0 / py-evm 0.12.1`

Python 侧链交互。写自动化脚本发交易、算 ABI 编码，比手写 RPC 快。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install web3 eth-abi eth-utils py-evm` |
| macOS | `pip3 install web3 eth-abi eth-utils py-evm` |
| Linux | `pip3 install web3 eth-abi eth-utils py-evm` |

**常用命令**

```Windows
python -c "from web3 import Web3; print(Web3.to_checksum_address('0xabc'))"
python3 -c "from web3 import Web3; print(Web3.to_checksum_address('0xabc'))"
python3 -c "from web3 import Web3; print(Web3.to_checksum_address('0xabc'))"
```

```Windows
python -c "from eth_abi import encode; print(encode(['uint256'],[123]).hex())"
python3 -c "from eth_abi import encode; print(encode(['uint256'],[123]).hex())"
python3 -c "from eth_abi import encode; print(encode(['uint256'],[123]).hex())"
```

### 9. geth / Blockscout / Remix `go-ethereum 1.17.10 / Blockscout 12.0.4 / Remix 2.6.14`

本地链与可视化调试。geth 起私有链，Blockscout 看链上交易，Remix 手工调合约。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载 geth 与 Remix 静态站` |
| macOS | `brew install geth && 下载 Remix 静态站` |
| Linux | `apt install geth && 下载 Remix 静态站` |

**常用命令**

```Windows
geth --http --datadir .\chaindata --port 8545
geth --http --datadir ./chaindata --port 8545
geth --http --datadir ./chaindata --port 8545
```

```Windows
docker run -p 3000:3000 blockscout/blockscout
docker run -p 3000:3000 blockscout/blockscout
docker run -p 3000:3000 blockscout/blockscout
```

### 10. vyper `0.4.3`

第二合约语言。有些题刻意用 Vyper 写，漏洞模式与 Solidity 不同。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install vyper` |
| macOS | `pip3 install vyper` |
| Linux | `pip3 install vyper` |

**常用命令**

```Windows
vyper target.vy -f bytecode
vyper target.vy -f bytecode
vyper target.vy -f bytecode
```

```Windows
vyper -p target.vy
vyper -p target.vy
vyper -p target.vy
```

### 11. Manticore / ityfuzz `manticore 0.3.7`

链上状态 fuzz 与符号执行。ityfuzz 找资损失路径，manticore 做精确控制。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install manticore` |
| macOS | `pip3 install manticore` |
| Linux | `pip3 install manticore` |

**常用命令**

```Windows
manticore target.sol --solc-version 0.8.20
manticore target.sol --solc-version 0.8.20
manticore target.sol --solc-version 0.8.20
```

```Windows
ityfuzz --corpus corpus/ --contract TestToken
ityfuzz --corpus corpus/ --contract TestToken
ityfuzz --corpus corpus/ --contract TestToken
```

<!-- OFFLINE-TOOLKIT:BEGIN -->
## 离线包（已随目录提供）

目标平台为 Ubuntu 22.04 x86_64。下表文件位于本目录 `packages/`，校验值记录在根目录 `MANIFEST.json`，可用 `python fetch_tools.py --check` 复核。

| 工具 | 版本 | 文件 | 大小 | 安装位置 | 说明 |
| --- | --- | --- | --- | --- | --- |
| Foundry | `1.9.0` | `foundry_v1.9.0_linux_amd64.tar.gz` | 112.8 MB | /usr/local/bin（forge/cast/anvil/chisel） | 合约编译、测试、本地链 |
| solc | `0.8.38` | `solc-static-linux` | 14.8 MB | /usr/local/bin/solc | 最新稳定编译器 |
| Echidna | `2.4.0` | `echidna-2.4.0-x86_64-linux.tar.gz` | 10.0 MB | /usr/local/bin/echidna | 属性 fuzz |
| Medusa | `1.5.1` | `medusa-linux-x64.tar.gz` | 11.4 MB | /usr/local/bin/medusa | EVM 模糊测试 |
| ityfuzz | `nightly` | `ityfuzz_nightly_linux_amd64.tar.gz` | 20.5 MB | /usr/local/bin/ityfuzz | 链上状态 fuzz |
| heimdall-rs | `0.9.3` | `heimdall-linux-amd64` | 13.6 MB | /usr/local/bin/heimdall | EVM 字节码反编译 |

## Python 依赖（镜像构建时预装）

本方向需要的 Python 包已经整理为 `requirements/10-blockchain.txt`。镜像构建阶段联网安装，运行阶段不再访问 PyPI：

```bash
python3 -m pip install -r requirements/10-blockchain.txt
```

```text
-r 00-base.txt
web3>=8.0
eth-abi>=6.0
eth-utils>=5.3
eth-typing>=5.0
py-evm>=0.10
vyper>=0.4
solc-select>=1.0
evmole>=0.6
```

`requirements/all.txt` 汇总了除 PyTorch 之外的全部方向依赖；`requirements/08-ai-torch.txt` 单独放置体积较大的 PyTorch 相关包。

### Docker 与未内置

- geth、Blockscout、Remix：优先 Docker 镜像。geth 官方 release 当前没有 Linux 资产，使用 `docker pull ethereum/client-go`。
- Hardhat：npm 依赖大，构建时 `npm install -g hardhat` 并保留 npm cache；断网后不能重新解析依赖。
- 老版本 solc：构建时用 `solc-select install <version>` 预装；已内置 0.8.38 的静态二进制。
- 主环境 `requirements/10-blockchain.txt` 只放 web3 8、eth-abi 6、eth-utils 5、py-evm、vyper、solc-select、evmole。
- Slither、Halmos、Mythril、Manticore 需要 z3 4.12 / web3 7，和主环境的 angr（z3 5.3）冲突，放在独立环境 `requirements/10-blockchain-analysis.txt`，安装脚本会创建 `/opt/ctf-blockchain-venv` 并提供 `slither`、`halmos` 包装脚本。Mythril/Manticore 的版本约束更旧，必要时单独建第三个环境。
- Echidna、Medusa、ityfuzz 需要 solc 或 Foundry，安装后把 `solc`、`forge` 放到 `PATH`。

### 实测用法

- `forge build --offline --use /usr/local/bin/solc` 可离线编译；`forge init` 默认会 clone forge-std，离线时加 `--offline`。
- slither 和 halmos 在 `/opt/ctf-blockchain-venv`，用包装命令 `slither`、`halmos` 调用。
- solc 0.8.38 在 `/usr/local/bin/solc`。

## 安装到镜像

在联网构建阶段执行 `bash install/install.sh`，会把本目录的全部制品解包、安装到 `/opt/ctf-tools` 并写入 `/etc/profile.d/ctf-toolkit.sh`。也可以直接用 `install/Dockerfile.toolkit` 构建带工具链的 Ubuntu 22.04 基础镜像。
<!-- OFFLINE-TOOLKIT:END -->
