### Docker 与未内置

- OpenPLC、Conpot、GRFICSv2、EMBA、FACT：优先使用 Docker 镜像，构建时预拉并保存。
- GRASSMARLIN：Java GUI，放宿主机。
- plcscan：上游仓库不可达，使用 nmap NSE 的 `modbus-discover`、`s7-info`、`enip-info` 替代。
- pydnp3 / opendnp3：pydnp3 没有 Python 3.12 轮子，构建时会跳过；需要时在 Python 3.10 环境或源码编译 opendnp3。
- conpot：依赖旧版 pycrypto，Python 3.12 构建会失败；优先用 Docker 镜像，或单独建 Python 3.10 环境。
- 串口设备：容器需要 `--device` 映射；只做协议分析时可用 `socat` 虚拟串口。

### 实测用法

- ISF 是交互式 shell，运行 `isf` 进入 `isf >` 提示；`--help` 不是有效参数。
- pydnp3 和 conpot 在 Python 3.12 下不可用，原因见上。
