### Docker 与未内置

- MobSF：使用官方 Docker 镜像，构建时 `docker pull` 后 `docker save`。
- Android 模拟器与 system-images：体积 20 GB 以上，不放入镜像；使用宿主机模拟器或独立虚拟机。
- Magisk / LSPosed：需要真机或可 root 的模拟器，不放入基础镜像。
- JEB、GDA：商业授权或 Windows 专用。
- jadx：直接复用 `05-reverse/packages/jadx-1.5.6.zip`，不重复打包。
- Android SDK：`platform-tools`、`build-tools`、`cmdline-tools` 已放入。首次使用 `sdkmanager` 需要接受 license，构建时执行 `yes | sdkmanager --licenses`。

### 实测用法

- `sdkmanager`/`avdmanager` 在 `/opt/ctf-tools/android-sdk/cmdline-tools/latest/bin`，已加入 PATH。
- scrcpy 已符号链接到 `/usr/local/bin/scrcpy`。
- `zipalign -h` 返回非 0，但输出正常。
- dex2jar 脚本在 `/opt/ctf-tools/dex2jar/dex-tools-v2.4/d2j-dex2jar.sh`。
