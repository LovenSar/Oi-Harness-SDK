# 杂项与文件隐写

> 目录：`01-misc` ｜ 工具数：16

题型最杂的方向。文件头伪装、嵌套压缩包、图片隐写、音频频谱、内存镜像取证都归这里。核心思路是先把文件结构剥干净，再找异常。

## 工具清单

| # | 工具 | 版本 | 用途 |
|---|---|---|---|
| 1 | **binwalk** | `3.1.0` | 固件与文件的自动特征识别。扫出嵌入的压缩包、固件头、文件系统，直接拆开。 |
| 2 | **unblob** | `26.6.4` | 复杂嵌套格式解包。binwalk 拆不动的时候换它，能处理多层压缩和自定义容器。 |
| 3 | **foremost** | `0.7.1` | 按文件特征切分恢复。文件被拼接或删除后，用它把里面的内容捞出来。 |
| 4 | **zsteg** | `0.2.14` | PNG 与 BMP 的 LSB 隐写扫描。一条命令列出所有低位通道里藏的东西。 |
| 5 | **StegSolve** | `1.0.7` | 图片隐写图形化工具。通道分离、位平面、颜色滤镜全在界面里，肉眼找异常最快。 |
| 6 | **stegseek** | `0.6.1` | 对 steghide 做高速口令爆破。原版 steghide 极慢，stegseek 快几个数量级。 |
| 7 | **openstego** | `0.8.6` | 现代水印工具。它做的 LSB 水印 stegsolve 未必看得出来，需要用对工具提取。 |
| 8 | **pngcheck** | `1.2.0` | 校验 PNG 结构与 CRC。文件被改过或拼接过，它能立刻指出哪块坏了。 |
| 9 | **SoX / Audacity** | `SoX 14.4.2 / Audacity 4.0.2` | 音频处理。频谱图和波形是找 DTMF、频谱隐写、逆向音频的主要入口。 |
| 10 | **Sonic Visualiser** | `5.2.1` | 频谱与相位可视化。音频题的频谱细节比 Audacity 看得清楚得多。 |
| 11 | **qpdf / pdfid / peepdf** | `qpdf 12.4.2` | PDF 结构拆解。能解掉嵌套对象流、JS 动作和隐藏附件。 |
| 12 | **oletools / msoffcrypto-tool** | `oletools 0.60.2 / msoffcrypto-tool 6.1.0` | Office 文档的宏提取与加密破解。加密 Office 题的标准两步走。 |
| 13 | **Volatility 3** | `2.28.2` | 内存取证框架。从内存镜像里挖出进程、网络连接、注入痕迹。 |
| 14 | **Sleuth Kit** | `4.0.0` | 磁盘镜像文件系统分析。恢复删除文件、还原分区，Linux 下直接用 sleuthkit 命令。 |
| 15 | **Scapy** | `2.8.0` | Python 构造与解析数据包。自定义协议、畸形包、流量重放都靠它。 |
| 16 | **CyberChef 离线版** | `11.5.0` | 编解码流水线。Misc 里各种编码套编码的题，用它省大量手写脚本时间。 |

## 安装与常用命令

每项给出 Windows、macOS、Linux 三套命令。Windows 侧优先用 winget 与 choco，Linux 侧优先 apt，macOS 侧优先 brew。

### 1. binwalk `3.1.0`

固件与文件的自动特征识别。扫出嵌入的压缩包、固件头、文件系统，直接拆开。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install binwalk && py -m binwalk` |
| macOS | `brew install binwalk && python3 -m binwalk` |
| Linux | `pipx install binwalk && binwalk` |

**常用命令**

```Windows
py -m binwalk target.bin
python3 -m binwalk target.bin
binwalk target.bin
```

```Windows
py -m binwalk -e --run-as=root target.bin
python3 -m binwalk -e target.bin
binwalk -e target.bin
```

```Windows
py -m binwalk --dd "PNG image data" target.bin
python3 -m binwalk --dd "PNG image data" target.bin
binwalk --dd "PNG image data" target.bin
```

### 2. unblob `26.6.4`

复杂嵌套格式解包。binwalk 拆不动的时候换它，能处理多层压缩和自定义容器。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install unblob` |
| macOS | `brew install unblob && pipx install unblob` |
| Linux | `pipx install unblob` |

**常用命令**

```Windows
unblob -e target.bin -d out
unblob -e target.bin -d out
unblob -e target.bin -d out
```

```Windows
unblob --report report.json target.bin
unblob --report report.json target.bin
unblob --report report.json target.bin
```

### 3. foremost `0.7.1`

按文件特征切分恢复。文件被拼接或删除后，用它把里面的内容捞出来。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `choco install foremost` |
| macOS | `brew install foremost` |
| Linux | `apt install foremost` |

**常用命令**

```Windows
foremost -i target.bin -o out
foremost -i target.bin -o out
foremost -i target.bin -o out
```

```Windows
foremost -i disk.dd -o out -t jpg,png,pdf
foremost -i disk.dd -o out -t jpg,png,pdf
foremost -i disk.dd -o out -t jpg,png,pdf
```

### 4. zsteg `0.2.14`

PNG 与 BMP 的 LSB 隐写扫描。一条命令列出所有低位通道里藏的东西。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `gem install zsteg` |
| macOS | `gem install zsteg` |
| Linux | `gem install zsteg` |

**常用命令**

```Windows
zsteg -a image.png
zsteg -a image.png
zsteg -a image.png
```

```Windows
zsteg --lsb image.png
zsteg --lsb image.png
zsteg --lsb image.png
```

```Windows
zsteg -e "LSB,lsb" image.png > out.txt
zsteg -e "LSB,lsb" image.png > out.txt
zsteg -e "LSB,lsb" image.png > out.txt
```

### 5. StegSolve `1.0.7`

图片隐写图形化工具。通道分离、位平面、颜色滤镜全在界面里，肉眼找异常最快。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载 stegsolve.jar，java -jar stegsolve.jar` |
| macOS | `brew install --cask java && java -jar stegsolve.jar` |
| Linux | `apt install default-jre && java -jar stegsolve.jar` |

**常用命令**

```Windows
java -jar stegsolve.jar
java -jar stegsolve.jar
java -jar stegsolve.jar
```

### 6. stegseek `0.6.1`

对 steghide 做高速口令爆破。原版 steghide 极慢，stegseek 快几个数量级。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载 stegseek.exe` |
| macOS | `brew install stegseek` |
| Linux | `wget https://github.com/RUB-NDS/stegseek/releases/download/0.6.1/stegseek-0.6.1-linux.zip && unzip stegseek-*.zip && chmod +x stegseek` |

**常用命令**

```Windows
stegseek image.jpg rockyou.txt
stegseek image.jpg rockyou.txt
./stegseek image.jpg rockyou.txt
```

```Windows
stegseek --seed image.jpg crack.txt
stegseek --seed image.jpg crack.txt
./stegseek --seed image.jpg crack.txt
```

### 7. openstego `0.8.6`

现代水印工具。它做的 LSB 水印 stegsolve 未必看得出来，需要用对工具提取。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载 openstego.jar` |
| macOS | `brew install --cask java && java -jar openstego.jar` |
| Linux | `apt install default-jre && java -jar openstego.jar` |

**常用命令**

```Windows
java -jar openstego.jar extract -sf secret.txt -df out.txt image.png
java -jar openstego.jar extract -sf secret.txt -df out.txt image.png
java -jar openstego.jar extract -sf secret.txt -df out.txt image.png
```

### 8. pngcheck `1.2.0`

校验 PNG 结构与 CRC。文件被改过或拼接过，它能立刻指出哪块坏了。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `choco install pngcheck` |
| macOS | `brew install pngcheck` |
| Linux | `apt install pngcheck` |

**常用命令**

```Windows
pngcheck -v image.png
pngcheck -v image.png
pngcheck -v image.png
```

```Windows
pngcheck -f image.png
pngcheck -f image.png
pngcheck -f image.png
```

### 9. SoX / Audacity `SoX 14.4.2 / Audacity 4.0.2`

音频处理。频谱图和波形是找 DTMF、频谱隐写、逆向音频的主要入口。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `choco install sox && winget install Audacity.Audacity` |
| macOS | `brew install sox && brew install --cask audacity` |
| Linux | `apt install sox && apt install audacity` |

**常用命令**

```Windows
sox in.wav out.wav spectrogram -o spec.png
sox in.wav out.wav spectrogram -o spec.png
sox in.wav out.wav spectrogram -o spec.png
```

```Windows
sox in.wav out.wav reverse
sox in.wav out.wav reverse
sox in.wav out.wav reverse
```

```Windows
sox in.wav -n stat 2>&1 | findstr "Maximum amplitude"
sox in.wav -n stat 2>&1 | grep "Maximum amplitude"
sox in.wav -n stat 2>&1 | grep "Maximum amplitude"
```

### 10. Sonic Visualiser `5.2.1`

频谱与相位可视化。音频题的频谱细节比 Audacity 看得清楚得多。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载 zip 包解压运行 Sonic Visualiser.exe` |
| macOS | `brew install --cask sonic-visualiser` |
| Linux | `apt install sonic-visualiser` |

**常用命令**

```Windows
Sonic Visualiser.exe in.wav
open -a "Sonic Visualiser" in.wav
sonic-visualiser in.wav
```

### 11. qpdf / pdfid / peepdf `qpdf 12.4.2`

PDF 结构拆解。能解掉嵌套对象流、JS 动作和隐藏附件。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `winget install qpdf` |
| macOS | `brew install qpdf` |
| Linux | `apt install qpdf` |

**常用命令**

```Windows
qpdf --qdf --object-streams=disable in.pdf out.pdf
qpdf --qdf --object-streams=disable in.pdf out.pdf
qpdf --qdf --object-streams=disable in.pdf out.pdf
```

```Windows
pdfid in.pdf
pdfid in.pdf
pdfid in.pdf
```

```Windows
peepdf in.pdf
peepdf in.pdf
peepdf in.pdf
```

### 12. oletools / msoffcrypto-tool `oletools 0.60.2 / msoffcrypto-tool 6.1.0`

Office 文档的宏提取与加密破解。加密 Office 题的标准两步走。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install oletools msoffcrypto-tool` |
| macOS | `pip3 install oletools msoffcrypto-tool` |
| Linux | `pipx install oletools && pipx install msoffcrypto-tool` |

**常用命令**

```Windows
oleid in.docx
oleid in.docx
oleid in.docx
```

```Windows
olevba in.docx
olevba in.docx
olevba in.docx
```

```Windows
msoffcrypto-tool in.docx out.docx -p password
msoffcrypto-tool in.docx out.docx -p password
msoffcrypto-tool in.docx out.docx -p password
```

### 13. Volatility 3 `2.28.2`

内存取证框架。从内存镜像里挖出进程、网络连接、注入痕迹。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install volatility3` |
| macOS | `pip3 install volatility3` |
| Linux | `pipx install volatility3` |

**常用命令**

```Windows
py -m volatility3 -f mem.dmp windows.pstables
vol -f mem.dmp windows.pstables
vol -f mem.dmp windows.pstables
```

```Windows
py -m volatility3 -f mem.dmp windows.pslist
vol -f mem.dmp windows.pslist
vol -f mem.dmp windows.pslist
```

```Windows
py -m volatility3 -f mem.dmp windows.netscan
vol -f mem.dmp windows.netscan
vol -f mem.dmp windows.netscan
```

### 14. Sleuth Kit `4.0.0`

磁盘镜像文件系统分析。恢复删除文件、还原分区，Linux 下直接用 sleuthkit 命令。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `choco install sleuthkit` |
| macOS | `brew install sleuthkit` |
| Linux | `apt install sleuthkit` |

**常用命令**

```Windows
fls -r disk.img
fls -r disk.img
fls -r disk.img
```

```Windows
icat disk.img 1234 > out.txt
icat disk.img 1234 > out.txt
icat disk.img 1234 > out.txt
```

```Windows
mmls disk.img
mmls disk.img
mmls disk.img
```

### 15. Scapy `2.8.0`

Python 构造与解析数据包。自定义协议、畸形包、流量重放都靠它。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install scapy` |
| macOS | `pip3 install scapy` |
| Linux | `pip3 install scapy` |

**常用命令**

```Windows
scapy -c "sniff()"
scapy -c "sniff()"
scapy -c "sniff()"
```

```Windows
scapy -r cap.pcapng -c "p[TCP].dport==8080"
scapy -r cap.pcapng -c "p[TCP].dport==8080"
scapy -r cap.pcapng -c "p[TCP].dport==8080"
```

### 16. CyberChef 离线版 `11.5.0`

编解码流水线。Misc 里各种编码套编码的题，用它省大量手写脚本时间。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载 cyberchef_offline.html` |
| macOS | `下载 cyberchef_offline.html` |
| Linux | `下载 cyberchef_offline.html` |

**常用命令**

```Windows
certutil -decode in.b64 out.bin
base64 -D -i in.b64 -o out.bin
base64 -d in.b64 > out.bin
```

```Windows
certutil -decodehex in.hex out.bin
xxd -r -p in.hex > out.bin
xxd -r -p in.hex > out.bin
```

<!-- OFFLINE-TOOLKIT:BEGIN -->
## 离线包（已随目录提供）

目标平台为 Ubuntu 22.04 x86_64。下表文件位于本目录 `packages/`，校验值记录在根目录 `MANIFEST.json`，可用 `python fetch_tools.py --check` 复核。

| 工具 | 版本 | 文件 | 大小 | 安装位置 | 说明 |
| --- | --- | --- | --- | --- | --- |
| stegseek | `0.6` | `stegseek_0.6-1.deb` | 112.0 KB | dpkg -i | steghide 字典爆破，Debian 包 |
| oletools | `0.60.2` | `oletools-0.60.2-py2.py3-none-any.whl` | 966.3 KB | pip install | Office 宏与加密分析 |
| unblob | `26.6.4` | `unblob-26.6.4-cp39-abi3-manylinux_2_17_x86_64.manylinux2014_x86_64.whl` | 518.3 KB | pip install | 复杂嵌套镜像解包 |
| volatility3 | `2.28.2` | `volatility3-2.28.2-py3-none-any.whl` | 1.4 MB | pip install | 内存取证；Windows 符号包需另行预下载 |
| openstego | `0.8.6` | `openstego_0.8.6-1_all.deb` | 176.7 KB | dpkg -i | LSB 水印提取 |
| iostruct-gem | `0.7.0` | `iostruct-0.7.0.gem` | 17.5 KB | 本地 gem 安装 | zpng/zsteg 的依赖 |
| prime-gem | `0.1.4` | `prime-0.1.4.gem` | 13.0 KB | 本地 gem 安装 | zsteg 的依赖 |
| rainbow-gem | `3.1.1` | `rainbow-3.1.1.gem` | 13.5 KB | 本地 gem 安装 | zpng 的依赖 |
| zpng-gem | `0.4.6` | `zpng-0.4.6.gem` | 66.5 KB | 本地 gem 安装 | zsteg 的依赖 |
| zsteg | `0.2.14` | `zsteg-0.2.14.gem` | 33.0 KB | 本地 gem 安装 | PNG/BMP LSB 隐写扫描 |
| StegSolve | `1.4` | `StegSolve-1.4.jar` | 74.5 KB | java -jar | 位平面与通道查看 |
| peepdf | `master` | `peepdf-master.tar.gz` | 155.9 KB | 解压后 pip install -e . | PDF 对象流分析 |
| binwalk-source | `3.1.0` | `binwalk-v3.1.0.tar.gz` | 569.2 KB | 源码；镜像内优先 apt install binwalk | v3 Rust 版源码，离线编译需 cargo vendor |

## Python 依赖（镜像构建时预装）

本方向需要的 Python 包已经整理为 `requirements/01-misc.txt`。镜像构建阶段联网安装，运行阶段不再访问 PyPI：

```bash
python3 -m pip install -r requirements/01-misc.txt
```

```text
-r 00-base.txt
oletools>=0.60
msoffcrypto-tool>=5.4
unblob>=26.6
volatility3>=2.28
scapy>=2.5
pillow>=10.0
pytesseract>=0.3.10
qrcode[pil]>=7.4
pyzbar>=0.1.9
pdfid>=1.1
pycdlib>=1.14
python-magic>=0.4.27
zstandard>=0.22
lz4>=4.3
```

`requirements/all.txt` 汇总了除 PyTorch 之外的全部方向依赖；`requirements/08-ai-torch.txt` 单独放置体积较大的 PyTorch 相关包。

### Docker 与未内置

- 本层不需要 Docker。
- Sonic Visualiser、Audacity、GIMP：GUI 工具，放在宿主机；无头镜像里只保留 SoX、ffmpeg、ImageMagick 命令行。
- Volatility 3 的 Windows 符号包：体积大且随内核版本变化，构建时按 `volatility3 -vv` 提示的 URL 预下载到 `/opt/volatility3/symbols`。
- binwalk v3：源码已放入，镜像内优先使用 `apt install binwalk`（v2）；需要 v3 时在构建阶段用 cargo 编译。
- StegSolve 需要 Java，运行时复用 `05-reverse` 里的 JDK 25。

### 实测用法

- Volatility 3 的命令是 `vol`，不是 `volatility3`。
- `pdfid` 以 Python 模块安装，已提供 `pdfid` 包装命令；也可以 `python -m pdfid`。
- `stegseek cover.jpg words.txt` 会直接输出命中的口令。

## 安装到镜像

在联网构建阶段执行 `bash install/install.sh`，会把本目录的全部制品解包、安装到 `/opt/ctf-tools` 并写入 `/etc/profile.d/ctf-toolkit.sh`。也可以直接用 `install/Dockerfile.toolkit` 构建带工具链的 Ubuntu 22.04 基础镜像。
<!-- OFFLINE-TOOLKIT:END -->
