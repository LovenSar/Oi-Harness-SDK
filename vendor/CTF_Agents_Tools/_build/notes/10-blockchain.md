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
