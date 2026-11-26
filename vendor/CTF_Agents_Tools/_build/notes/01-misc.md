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
