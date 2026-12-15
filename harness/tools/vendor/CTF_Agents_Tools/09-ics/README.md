# 工控系统

> 目录：`09-ics` ｜ 工具数：10

OT 方向。协议识别、寄存器读写、固件审计三条线。nmap NSE 能识别常见工控协议，Modbus 与 S7 是最常考的两个。

## 工具清单

| # | 工具 | 版本 | 用途 |
|---|---|---|---|
| 1 | **OpenPLC** | `master` | 软 PLC 靶场。既能当被攻击的 PLC，也能自己写梯形图造题。 |
| 2 | **pymodbus / mbpoll** | `pymodbus 3.16.2` | Modbus 协议读写。读保持寄存器、写线圈是 ICS 题最基础的操作。 |
| 3 | **snap7 / s7scan / plcscan** | `snap7 2.x` | 西门子 S7 通讯。读 PLC 块、扫描设备、枚举变量都能做。 |
| 4 | **cpppo / pydnp3 / opendnp3** | `cpppo 2.x / opendnp3 3.x` | EtherNet/IP、DNP3 协议栈。ICS 高阶题会涉及。 |
| 5 | **nmap NSE 工控脚本** | `随 nmap 7.992` | 协议级资产发现。modbus-discover、s7-info、enip-info 能直接认出工控设备。 |
| 6 | **Conpot** | `1.0.0` | 工控蜜罐。能完整模拟 Modbus、S7、IEC104 等协议，造 ICS 靶场用。 |
| 7 | **ISF / GRASSMARLIN** | `master` | 工控利用框架与资产测绘。GRASSMARLIN 做协议层拓扑发现，ISF 做漏洞利用。 |
| 8 | **EMBA / FACT** | `master` | 固件自动化审计。EMBA 扫固件漏洞，FACT 提取固件文件系统与配置。 |
| 9 | **libiec61850 / sigrok-cli** | `libiec61850 1.6.2.1 / sigrok-cli 0.7.2` | IEC 61850 报文解析与逻辑分析仪数据。电力系统题的专用工具。 |
| 10 | **minicom / picocom** | `picocom 3.1` | 串口接入。现场设备和部分题目只能走串口调试。 |

## 安装与常用命令

每项给出 Windows、macOS、Linux 三套命令。Windows 侧优先用 winget 与 choco，Linux 侧优先 apt，macOS 侧优先 brew。

### 1. OpenPLC `master`

软 PLC 靶场。既能当被攻击的 PLC，也能自己写梯形图造题。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `docker run -it -p 8080:8080 openplc/openplc` |
| macOS | `docker run -it -p 8080:8080 openplc/openplc` |
| Linux | `docker run -it -p 8080:8080 openplc/openplc` |

**常用命令**

```Windows
docker run -it -p 8080:8080 openplc/openplc
docker run -it -p 8080:8080 openplc/openplc
docker run -it -p 8080:8080 openplc/openplc
```

```Windows
docker exec -it openplc /usr/local/bin/python3 /root/PLCopenPLC_v3/PLCopenPLC.py
docker exec -it openplc /usr/local/bin/python3 /root/PLCopenPLC_v3/PLCopenPLC.py
docker exec -it openplc /usr/local/bin/python3 /root/PLCopenPLC_v3/PLCopenPLC.py
```

### 2. pymodbus / mbpoll `pymodbus 3.16.2`

Modbus 协议读写。读保持寄存器、写线圈是 ICS 题最基础的操作。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install pymodbus` |
| macOS | `pip3 install pymodbus && brew install mbpoll` |
| Linux | `pip3 install pymodbus && apt install mbpoll` |

**常用命令**

```Windows
mbpoll -a 1 -r 3 -t 4 10.0.0.5
mbpoll -a 1 -r 3 -t 4 10.0.0.5
mbpoll -a 1 -r 3 -t 4 10.0.0.5
```

```Windows
mbpoll -a 1 -r 5 -t 4 10.0.0.5
mbpoll -a 1 -r 5 -t 4 10.0.0.5
mbpoll -a 1 -r 5 -t 4 10.0.0.5
```

```Windows
python -c "from pymodbus.client import ModbusTcpClient; c=ModbusTcpClient('10.0.0.5'); c.connect(); print(c.read_holding_registers(0,4,unit=1))"
python3 -c "from pymodbus.client import ModbusTcpClient; c=ModbusTcpClient('10.0.0.5'); c.connect(); print(c.read_holding_registers(0,4,unit=1))"
python3 -c "from pymodbus.client import ModbusTcpClient; c=ModbusTcpClient('10.0.0.5'); c.connect(); print(c.read_holding_registers(0,4,unit=1))"
```

### 3. snap7 / s7scan / plcscan `snap7 2.x`

西门子 S7 通讯。读 PLC 块、扫描设备、枚举变量都能做。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install python-snap7 && 下载 s7client 官方包` |
| macOS | `pip3 install python-snap7` |
| Linux | `apt install snap7 && pip3 install python-snap7` |

**常用命令**

```Windows
python -c "import snap7; c=snap7.client.Client(); c.connect('10.0.0.5',0,1); print(c.get_list_of_blocks())"
python3 -c "import snap7; c=snap7.client.Client(); c.connect('10.0.0.5',0,1); print(c.get_list_of_blocks())"
python3 -c "import snap7; c=snap7.client.Client(); c.connect('10.0.0.5',0,1); print(c.get_list_of_blocks())"
```

```Windows
s7scan -a 10.0.0.5
s7scan -a 10.0.0.5
s7scan -a 10.0.0.5
```

### 4. cpppo / pydnp3 / opendnp3 `cpppo 2.x / opendnp3 3.x`

EtherNet/IP、DNP3 协议栈。ICS 高阶题会涉及。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install cpppo pydnp3` |
| macOS | `pip3 install cpppo pydnp3` |
| Linux | `apt install cpppo && pip3 install pydnp3` |

**常用命令**

```Windows
python -c "from cpppo.server.enip import *; print('ok')"
python3 -c "from cpppo.server.enip import *; print('ok')"
python3 -c "from cpppo.server.enip import *; print('ok')"
```

```Windows
python -c "from pydnp3 import *; print('ok')"
python3 -c "from pydnp3 import *; print('ok')"
python3 -c "from pydnp3 import *; print('ok')"
```

### 5. nmap NSE 工控脚本 `随 nmap 7.992`

协议级资产发现。modbus-discover、s7-info、enip-info 能直接认出工控设备。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `winget install Insecure.Nmap` |
| macOS | `brew install nmap` |
| Linux | `apt install nmap` |

**常用命令**

```Windows
nmap -p 502 --script modbus-discover 10.0.0.0/24
nmap -p 502 --script modbus-discover 10.0.0.0/24
nmap -p 502 --script modbus-discover 10.0.0.0/24
```

```Windows
nmap -p 102 --script s7-info 10.0.0.5
nmap -p 102 --script s7-info 10.0.0.5
nmap -p 102 --script s7-info 10.0.0.5
```

```Windows
nmap -p 44818 --script enip-info 10.0.0.5
nmap -p 44818 --script enip-info 10.0.0.5
nmap -p 44818 --script enip-info 10.0.0.5
```

### 6. Conpot `1.0.0`

工控蜜罐。能完整模拟 Modbus、S7、IEC104 等协议，造 ICS 靶场用。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install conpot` |
| macOS | `pip3 install conpot` |
| Linux | `pip3 install conpot` |

**常用命令**

```Windows
conpot --template /etc/conpot/default.xml
conpot --template /etc/conpot/default.xml
conpot --template /etc/conpot/default.xml
```

```Windows
conpot --template industrial.xml --port 502
conpot --template industrial.xml --port 502
conpot --template industrial.xml --port 502
```

### 7. ISF / GRASSMARLIN `master`

工控利用框架与资产测绘。GRASSMARLIN 做协议层拓扑发现，ISF 做漏洞利用。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载 ISF 与 GRASSMARLIN 官方包` |
| macOS | `下载 ISF 与 GRASSMARLIN 官方包` |
| Linux | `git clone https://github.com/ics-cert/ISF && git clone https://github.com/ICS-CERT/GRASSMARLIN` |

**常用命令**

```Windows
python -m isf
python3 -m isf
python3 -m isf
```

```Windows
python gm.py --target 10.0.0.5
python3 gm.py --target 10.0.0.5
python3 gm.py --target 10.0.0.5
```

### 8. EMBA / FACT `master`

固件自动化审计。EMBA 扫固件漏洞，FACT 提取固件文件系统与配置。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `docker run -it --rm -v %cd%:/data firmwatch/femba /data/firmware.bin` |
| macOS | `docker run -it --rm -v $PWD:/data firmwatch/femba /data/firmware.bin` |
| Linux | `docker run -it --rm -v $PWD:/data firmwatch/femba /data/firmware.bin` |

**常用命令**

```Windows
docker run -it --rm -v %cd%:/data firmwatch/fact /data/firmware.bin
docker run -it --rm -v $PWD:/data firmwatch/fact /data/firmware.bin
docker run -it --rm -v $PWD:/data firmwatch/fact /data/firmware.bin
```

```Windows
docker run -it --rm -v %cd%:/data firmwatch/femba /data/firmware.bin
docker run -it --rem -v $PWD:/data firmwatch/femba /data/firmware.bin
docker run -it --rm -v $PWD:/data firmwatch/femba /data/firmware.bin
```

### 9. libiec61850 / sigrok-cli `libiec61850 1.6.2.1 / sigrok-cli 0.7.2`

IEC 61850 报文解析与逻辑分析仪数据。电力系统题的专用工具。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载 libiec61850 官方包` |
| macOS | `brew install sigrok` |
| Linux | `apt install sigrok libiec61850-dev` |

**常用命令**

```Windows
iec61850_parse.py capture.pcap
iec61850_parse.py capture.pcap
iec61850_parse.py capture.pcap
```

```Windows
sigrok-cli -i capture.sr -I binary -o out.csv
sigrok-cli -i capture.sr -I binary -o out.csv
sigrok-cli -i capture.sr -I binary -o out.csv
```

### 10. minicom / picocom `picocom 3.1`

串口接入。现场设备和部分题目只能走串口调试。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `choco install picocom 或用 PuTTY` |
| macOS | `brew install minicom picocom` |
| Linux | `apt install minicom picocom` |

**常用命令**

```Windows
picocom -b 115200 /dev/COM3
picocom -b 115200 /dev/tty.usbserial-0001
picocom -b 115200 /dev/ttyUSB0
```

```Windows
minicom -D /dev/COM3 -b 115200
minicom -D /dev/tty.usbserial-0001 -b 115200
minicom -D /dev/ttyUSB0 -b 115200
```

<!-- OFFLINE-TOOLKIT:BEGIN -->
## 离线包（已随目录提供）

目标平台为 Ubuntu 22.04 x86_64。下表文件位于本目录 `packages/`，校验值记录在根目录 `MANIFEST.json`，可用 `python fetch_tools.py --check` 复核。

| 工具 | 版本 | 文件 | 大小 | 安装位置 | 说明 |
| --- | --- | --- | --- | --- | --- |
| mbpoll | `1.5.4` | `mbpoll_1.5.4_amd64.deb` | 20.4 KB | dpkg -i | Modbus 命令行读写 |
| libiec61850 | `1.6.2.1` | `libiec61850-v1.6.2.1.tar.gz` | 1.6 MB | cmake 编译 | IEC 61850/GOOSE 协议栈 |
| OpenPLC | `master` | `OpenPLC_v3-master.tar.gz` | 16.3 MB | Docker 或源码安装 | 软 PLC 靶场 |
| ISF | `master` | `isf-master.tar.gz` | 15.5 MB | /opt/isf | 工控漏洞利用框架 |

## Python 依赖（镜像构建时预装）

本方向需要的 Python 包已经整理为 `requirements/09-ics.txt`。镜像构建阶段联网安装，运行阶段不再访问 PyPI：

```bash
python3 -m pip install -r requirements/09-ics.txt
```

```text
-r 00-base.txt
pymodbus>=3.6
python-snap7>=1.3
cpppo>=4.5
pydnp3>=0.1
conpot>=0.6
scapy>=2.5
pyserial>=3.5
```

`requirements/all.txt` 汇总了除 PyTorch 之外的全部方向依赖；`requirements/08-ai-torch.txt` 单独放置体积较大的 PyTorch 相关包。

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

## 安装到镜像

在联网构建阶段执行 `bash install/install.sh`，会把本目录的全部制品解包、安装到 `/opt/ctf-tools` 并写入 `/etc/profile.d/ctf-toolkit.sh`。也可以直接用 `install/Dockerfile.toolkit` 构建带工具链的 Ubuntu 22.04 基础镜像。
<!-- OFFLINE-TOOLKIT:END -->
