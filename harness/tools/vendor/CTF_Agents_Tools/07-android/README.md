# 安卓应用

> 目录：`07-android` ｜ 工具数：10

APK 拆包、dex 反编译、smali 改写重打包、动态调试。核心链路是 apktool 拆包加 jadx 看代码加 apktool 回包，签名用 apksigner。

## 工具清单

| # | 工具 | 版本 | 用途 |
|---|---|---|---|
| 1 | **Android SDK build-tools / platform-tools** | `platform-tools 36.x` | aapt2、apksigner、zipalign、adb、fastboot 全套。安卓题的基础工具链。 |
| 2 | **jadx** | `1.5.6` | dex 到 Java 反编译。静态分析 Android 题的首选，能直接看到类与方法。 |
| 3 | **apktool / smali / baksmali** | `apktool 3.0.3 / smali 2.5.2` | 资源解码与 smali 层改写重打包。要改逻辑而不是看逻辑时走这条路。 |
| 4 | **dex2jar / enjarify / JAD-GUI** | `dex2jar 2.4` | dex 转 jar。jadx 还原失败时用它转成 jar 再用 CFR 反编译。 |
| 5 | **Androguard / APKiD** | `androguard 4.1.4 / APKiD 3.2.0` | Python 解析 APK。写自动化脚本时用 Androguard，识别壳与保护用 APKiD。 |
| 6 | **Frida / objection / frida-server** | `Frida 17.26.2` | 动态插桩与 Hook。native 层绕过检测、抓加密参数，动态调试的标配。 |
| 7 | **Magisk / LSPosed / scrcpy** | `Magisk 31.1 / LSPosed 1.9.2 / scrcpy 5.0.1` | Root 与模块化 Hook 环境，配合 scrcpy 把手机画面投到电脑做可视化调试。 |
| 8 | **MobSF / Quark-Engine** | `MobSF 4.6.4 / Quark-Engine 26.11.1` | 自动化静态与动态报告。快速摸底整个 APK 的风险面，省下逐个文件翻的时间。 |
| 9 | **drozer** | `3.1.0` | 组件暴露面检测。四大组件的 exported 属性与权限问题是 Android 题的高频考点。 |
| 10 | **GDA** | `master` | 开源 Android 逆向工具。带反编译与 Smali 视图，作为 jadx 的补充视角。 |

## 安装与常用命令

每项给出 Windows、macOS、Linux 三套命令。Windows 侧优先用 winget 与 choco，Linux 侧优先 apt，macOS 侧优先 brew。

### 1. Android SDK build-tools / platform-tools `platform-tools 36.x`

aapt2、apksigner、zipalign、adb、fastboot 全套。安卓题的基础工具链。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载 cmdline-tools 后 sdkmanager "platform-tools" "build-tools;34.0.0"` |
| macOS | `brew install --cask android-platform-tools && brew install android-commandlinetools` |
| Linux | `apt install adb && sdkmanager "platform-tools" "build-tools;34.0.0"` |

**常用命令**

```Windows
adb devices
adb devices
adb devices
```

```Windows
apksigner sign --ks debug.keystore app.apk
apksigner sign --ks debug.keystore app.apk
apksigner sign --ks debug.keystore app.apk
```

```Windows
zipalign -f -v 4 app.apk aligned.apk
zipalign -f -v 4 app.apk aligned.apk
zipalign -f -v 4 app.apk aligned.apk
```

### 2. jadx `1.5.6`

dex 到 Java 反编译。静态分析 Android 题的首选，能直接看到类与方法。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载 jadx zip 解压` |
| macOS | `brew install jadx` |
| Linux | `apt install jadx` |

**常用命令**

```Windows
jadx -d out app.apk
jadx -d out app.apk
jadx -d out app.apk
```

```Windows
jadx --show-bad-code -d out app.apk
jadx --show-bad-code -d out app.apk
jadx --show-bad-code -d out app.apk
```

```Windows
jadx -d out --deobf app.apk
jadx -d out --deobf app.apk
jadx -d out --deobf app.apk
```

### 3. apktool / smali / baksmali `apktool 3.0.3 / smali 2.5.2`

资源解码与 smali 层改写重打包。要改逻辑而不是看逻辑时走这条路。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载 apktool.jar 与 smali.jar` |
| macOS | `brew install apktool && brew install smali` |
| Linux | `apt install apktool && apt install smali` |

**常用命令**

```Windows
java -jar apktool.jar d app.apk -o out -f
apktool d app.apk -o out -f
apktool d app.apk -o out -f
```

```Windows
java -jar apktool.jar b out -o patched.apk
apktool b out -o patched.apk
apktool b out -o patched.apk
```

```Windows
java -jar baksmali.jar d classes.dex -o smali_out
baksmali d classes.dex -o smali_out
baksmali d classes.dex -o smali_out
```

### 4. dex2jar / enjarify / JAD-GUI `dex2jar 2.4`

dex 转 jar。jadx 还原失败时用它转成 jar 再用 CFR 反编译。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载 dex2jar 发行包` |
| macOS | `brew install enjarify` |
| Linux | `apt install dex2jar` |

**常用命令**

```Windows
d2j-dex2jar.sh app.apk -o app.jar
enjarify app.apk -o app.jar
d2j-dex2jar.sh app.apk -o app.jar
```

```Windows
java -jar cfr.jar app.jar --outputdir out
java -jar cfr.jar app.jar --outputdir out
java -jar cfr.jar app.jar --outputdir out
```

### 5. Androguard / APKiD `androguard 4.1.4 / APKiD 3.2.0`

Python 解析 APK。写自动化脚本时用 Androguard，识别壳与保护用 APKiD。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install androguard apkid` |
| macOS | `pip3 install androguard apkid` |
| Linux | `pip3 install androguard apkid` |

**常用命令**

```Windows
python -m androguard axml app.apk
python3 -m androguard axml app.apk
python3 -m androguard axml app.apk
```

```Windows
apkid app.apk
apkid app.apk
apkid app.apk
```

### 6. Frida / objection / frida-server `Frida 17.26.2`

动态插桩与 Hook。native 层绕过检测、抓加密参数，动态调试的标配。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install frida-tools objection && adb push frida-server /data/local/tmp/` |
| macOS | `pip3 install frida-tools objection && adb push frida-server /data/local/tmp/` |
| Linux | `pip3 install frida-tools objection && adb push frida-server /data/local/tmp/` |

**常用命令**

```Windows
adb shell chmod 755 /data/local/tmp/frida-server && adb shell su -c /data/local/tmp/frida-server -D
adb shell chmod 755 /data/local/tmp/frida-server && adb shell su -c /data/local/tmp/frida-server -D
adb shell chmod 755 /data/local/tmp/frida-server && adb shell su -c /data/local/tmp/frida-server -D
```

```Windows
frida -U -f com.example.app -l hook.js --no-pause
frida -U -f com.example.app -l hook.js --no-pause
frida -U -f com.example.app -l hook.js --no-pause
```

```Windows
objection -g com.example.app explore
objection -g com.example.app explore
objection -g com.example.app explore
```

### 7. Magisk / LSPosed / scrcpy `Magisk 31.1 / LSPosed 1.9.2 / scrcpy 5.0.1`

Root 与模块化 Hook 环境，配合 scrcpy 把手机画面投到电脑做可视化调试。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `手机装 Magisk 与 LSPosed 刷入；电脑装 scrcpy` |
| macOS | `brew install scrcpy` |
| Linux | `apt install scrcpy` |

**常用命令**

```Windows
scrcpy -s 192.168.1.10:5555
scrcpy -s 192.168.1.10:5555
scrcpy -s 192.168.1.10:5555
```

```Windows
adb shell su -c magisk --sqlite "select * from policies"
adb shell su -c magisk --sqlite "select * from policies"
adb shell su -c magisk --sqlite "select * from policies"
```

### 8. MobSF / Quark-Engine `MobSF 4.6.4 / Quark-Engine 26.11.1`

自动化静态与动态报告。快速摸底整个 APK 的风险面，省下逐个文件翻的时间。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install mobsf` |
| macOS | `pip3 install mobsf` |
| Linux | `pip3 install mobsf` |

**常用命令**

```Windows
mobsfscan app.apk -o out.html
mobsfscan app.apk -o out.html
mobsfscan app.apk -o out.html
```

```Windows
python quark.py -a app.apk
python3 quark.py -a app.apk
python3 quark.py -a app.apk
```

### 9. drozer `3.1.0`

组件暴露面检测。四大组件的 exported 属性与权限问题是 Android 题的高频考点。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `pip install drozer` |
| macOS | `pip3 install drozer` |
| Linux | `pip3 install drozer` |

**常用命令**

```Windows
drozer agent connect 10.0.2.2:9050
drozer agent connect 10.0.2.2:9050
drozer agent connect 10.0.2.2:9050
```

```Windows
drozer console run app.package.provider --content query --uri content://provider
drozer console run app.package.provider --content query --uri content://provider
drozer console run app.package.provider --content query --uri content://provider
```

### 10. GDA `master`

开源 Android 逆向工具。带反编译与 Smali 视图，作为 jadx 的补充视角。

**安装**

| 系统 | 命令 |
|---|---|
| Windows | `下载 GDA 发行包` |
| macOS | `brew install --cask gda` |
| Linux | `下载 GDA 发行包` |

**常用命令**

```Windows
GDA.exe app.apk
open -a GDA app.apk
java -jar gda.jar app.apk
```

<!-- OFFLINE-TOOLKIT:BEGIN -->
## 离线包（已随目录提供）

目标平台为 Ubuntu 22.04 x86_64。下表文件位于本目录 `packages/`，校验值记录在根目录 `MANIFEST.json`，可用 `python fetch_tools.py --check` 复核。

| 工具 | 版本 | 文件 | 大小 | 安装位置 | 说明 |
| --- | --- | --- | --- | --- | --- |
| Android-platform-tools | `latest` | `platform-tools-latest-linux.zip` | 8.6 MB | /opt/android-sdk/platform-tools | adb/fastboot |
| Android-build-tools | `34.0.0` | `build-tools_r34-linux.zip` | 58.4 MB | /opt/android-sdk/build-tools/34.0.0 | aapt2/apksigner/zipalign |
| Android-cmdline-tools | `11076708` | `commandlinetools-linux-11076708_latest.zip` | 146.5 MB | /opt/android-sdk/cmdline-tools/latest | sdkmanager/avdmanager |
| apktool | `3.0.3` | `apktool_3.0.3.jar` | 14.8 MB | /usr/local/bin/apktool（包装脚本） | 资源解码与重打包 |
| dex2jar | `2.4` | `dex-tools-v2.4.zip` | 18.2 MB | /opt/dex2jar | dex 转 jar |
| frida-server-android-arm64 | `17.26.2` | `frida-server-17.26.2-android-arm64.xz` | 23.5 MB | /opt/frida/android-arm64/frida-server | 真机 arm64 |
| frida-server-android-x86_64 | `17.26.2` | `frida-server-17.26.2-android-x86_64.xz` | 42.8 MB | /opt/frida/android-x86_64/frida-server | 模拟器 x86_64 |
| frida-server-linux-x86_64 | `17.26.2` | `frida-server-17.26.2-linux-x86_64.xz` | 26.9 MB | /opt/frida/linux-x86_64/frida-server | Linux 本地动态插桩 |
| scrcpy | `5.0.1` | `scrcpy-linux-x86_64-v5.0.1.tar.gz` | 17.1 MB | /opt/scrcpy | 安卓画面投屏（需要显示环境） |

## Python 依赖（镜像构建时预装）

本方向需要的 Python 包已经整理为 `requirements/07-android.txt`。镜像构建阶段联网安装，运行阶段不再访问 PyPI：

```bash
python3 -m pip install -r requirements/07-android.txt
```

```text
-r 05-reverse.txt
pyaxmlparser>=0.3
asn1crypto>=1.5
pycryptodome>=3.20
```

`requirements/all.txt` 汇总了除 PyTorch 之外的全部方向依赖；`requirements/08-ai-torch.txt` 单独放置体积较大的 PyTorch 相关包。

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

## 安装到镜像

在联网构建阶段执行 `bash install/install.sh`，会把本目录的全部制品解包、安装到 `/opt/ctf-tools` 并写入 `/etc/profile.d/ctf-toolkit.sh`。也可以直接用 `install/Dockerfile.toolkit` 构建带工具链的 Ubuntu 22.04 基础镜像。
<!-- OFFLINE-TOOLKIT:END -->
