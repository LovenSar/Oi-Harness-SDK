#!/usr/bin/env bash
#
# Install the offline CTF toolkit into an Ubuntu 22.04 x86_64 image.
# Run as root during the image build (network is allowed here).
# Runtime does not need network: every binary and wheel is already local.
#
set -euo pipefail

ROOT="${CTF_TOOLKIT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
DEST="${CTF_TOOL_DEST:-/opt/ctf-tools}"
PREFIX=/usr/local/bin
WORDLISTS=/opt/wordlists
VENV=/opt/ctf-venv
JAVA_DIR="$DEST/jdk-25"
mkdir -p "$DEST" "$PREFIX" "$WORDLISTS" "$DEST/src" "$DEST/jars" "$DEST/licenses"

warn() { printf 'WARN: %s\n' "$*" >&2; }
section() { printf '\n== %s\n' "$*"; }

# ── apt 基础依赖（构建阶段联网）──────────────────────────────────────────
section "apt packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt_group() {
  if ! apt-get install -y --no-install-recommends "$@"; then
    warn "apt group failed; retrying individual packages"
    local pkg
    for pkg in "$@"; do
      apt-get install -y --no-install-recommends "$pkg" || warn "apt package skipped: $pkg"
    done
  fi
}
apt_group \
  ca-certificates curl wget git unzip zip xz-utils zstd p7zip-full 7zip file \
  build-essential cmake ninja-build pkg-config \
  python3 python3-pip python3-venv \
  ruby ruby-dev \
  gdb binutils patchelf \
  qemu-user-static qemu-user-binfmt binfmt-support \
  nmap ncat socat netcat-openbsd \
  tshark tcpdump \
  binwalk foremost sleuthkit pngcheck libimage-exiftool-perl imagemagick \
  steghide qpdf poppler-utils zbar-tools qrencode \
  ffmpeg sox tesseract-ocr tesseract-ocr-eng \
  libssl-dev libffi-dev libgmp-dev libmpfr-dev libmpc-dev \
  libseccomp-dev libzstd-dev liblz4-dev libmagic1 \
  gmp-ecm libecm1 libpcap-dev libbz2-dev zlib1g-dev libkrb5-dev \
  openssh-client sshpass tmux neovim jq less bc \
  nasm yasm minicom picocom libxml-writer-perl libcrypt-ssleay-perl php-cli
apt_group \
  john afl++ sqlmap nikto proxychains4 wine sigrok-cli \
  ocl-icd-libopencl1 pocl-opencl-icd \
  libjpeg-dev libpng-dev libtiff-dev

# ── 通用安装函数 ─────────────────────────────────────────────────────────
install_deb() {
  local deb="$1"
  [ -f "$deb" ] || { warn "missing $deb"; return 0; }
  dpkg -i "$deb" || apt-get -f install -y || warn "deb install failed: $deb"
}

tar_bin() { # archive pattern target
  local archive="$1" pattern="$2" target="$3" tmp bin
  [ -f "$archive" ] || { warn "missing $archive"; return 0; }
  tmp="$(mktemp -d)"
  tar -xf "$archive" -C "$tmp"
  bin="$(find "$tmp" -type f -name "$pattern" | head -n1)"
  if [ -n "$bin" ]; then install -m 755 "$bin" "$target"; else warn "binary $pattern not found in $archive"; fi
  rm -rf "$tmp"
}

zip_bin() { # archive entry target
  local archive="$1" entry="$2" target="$3"
  [ -f "$archive" ] || { warn "missing $archive"; return 0; }
  unzip -p "$archive" "$entry" > "$target"
  chmod +x "$target"
}

xz_bin() { # archive target (supports .gz/.xz single-file streams)
  local archive="$1" target="$2"
  [ -f "$archive" ] || { warn "missing $archive"; return 0; }
  case "$archive" in
    *.gz) gzip -dc "$archive" > "$target" ;;
    *.xz) xz -dc "$archive" > "$target" ;;
    *) warn "unsupported compressed stream: $archive"; return 0 ;;
  esac
  chmod +x "$target"
}

unpack_dir() { # archive target
  local archive="$1" target="$2"
  [ -f "$archive" ] || { warn "missing $archive"; return 0; }
  mkdir -p "$target"
  case "$archive" in
    *.zip) unzip -q -o "$archive" -d "$target" ;;
    *) tar -xf "$archive" -C "$target" ;;
  esac
}

wrapper() { # name body
  local name="$1" body="$2"
  cat > "$PREFIX/$name" <<EOF
#!/usr/bin/env bash
$body
EOF
  chmod +x "$PREFIX/$name"
}

# ── 00-base ─────────────────────────────────────────────────────────────
section "base binaries"
tar_bin "$ROOT/00-base/packages/uv-x86_64-unknown-linux-musl.tar.gz" uv "$PREFIX/uv"
tar_bin "$ROOT/00-base/packages/ripgrep-15.2.0-x86_64-unknown-linux-musl.tar.gz" rg "$PREFIX/rg"
tar_bin "$ROOT/00-base/packages/fd-v10.5.2-x86_64-unknown-linux-musl.tar.gz" fd "$PREFIX/fd"
tar_bin "$ROOT/00-base/packages/fzf-0.75.0-linux_amd64.tar.gz" fzf "$PREFIX/fzf"
tar_bin "$ROOT/00-base/packages/yq_linux_amd64.tar.gz" yq_linux_amd64 "$PREFIX/yq"
install -m 755 "$ROOT/00-base/packages/jq-linux-amd64" "$PREFIX/jq"
unpack_dir "$ROOT/00-base/packages/7z2606-linux-x64.tar.xz" "$DEST/7zip"
ln -sf "$DEST/7zip/7zz" "$PREFIX/7zz" 2>/dev/null || true
unpack_dir "$ROOT/00-base/packages/CyberChef_8cd426dd4f40f1423912d5fad91b578a86a65112.zip" "$DEST/cyberchef"

section "wordlists"
if [ -d "$ROOT/00-base/wordlists" ]; then
  cp -a "$ROOT/00-base/wordlists/." "$WORDLISTS/"
  if [ -f "$WORDLISTS/passwords/rockyou.txt.tar.gz" ]; then
    tar -xzf "$WORDLISTS/passwords/rockyou.txt.tar.gz" -C "$WORDLISTS/passwords"
  fi
fi

# ── 01-misc ─────────────────────────────────────────────────────────────
section "misc"
command -v stegseek >/dev/null 2>&1 || install_deb "$ROOT/01-misc/packages/stegseek_0.6-1.deb"
command -v openstego >/dev/null 2>&1 || install_deb "$ROOT/01-misc/packages/openstego_0.8.6-1_all.deb"
if command -v gem >/dev/null 2>&1; then
  for pkg in iostruct-0.7.0 prime-0.1.4 rainbow-3.1.1 zpng-0.4.6 zsteg-0.2.14; do
    gem install --local "$ROOT/01-misc/packages/$pkg.gem" || warn "gem failed: $pkg"
  done
fi
install -m 644 "$ROOT/01-misc/packages/StegSolve-1.4.jar" "$DEST/jars/"
unpack_dir "$ROOT/01-misc/packages/peepdf-master.tar.gz" "$DEST/src"
unpack_dir "$ROOT/01-misc/packages/binwalk-v3.1.0.tar.gz" "$DEST/src"

# ── 02-crypto ───────────────────────────────────────────────────────────
section "crypto"
install -m 755 "$ROOT/02-crypto/packages/yafu-linux-generic" "$DEST/yafu"
mkdir -p "$DEST/hashcat"
SEVENZ="$(command -v 7z || command -v 7zz || true)"
if [ -n "$SEVENZ" ]; then
  "$SEVENZ" x -y -o"$DEST/hashcat" "$ROOT/02-crypto/packages/hashcat-8.0.0.7z" >/dev/null || warn "hashcat extract failed"
  chmod -R a+rwX "$DEST/hashcat" 2>/dev/null || true
else
  warn "7z/7zz not available; hashcat archive not extracted"
fi
unpack_dir "$ROOT/02-crypto/packages/RsaCtfTool-master.tar.gz" "$DEST/src"
unpack_dir "$ROOT/02-crypto/packages/crypto-attacks-master.tar.gz" "$DEST/crypto-attacks"
unpack_dir "$ROOT/02-crypto/packages/PadBuster-master.tar.gz" "$DEST/PadBuster"
unpack_dir "$ROOT/02-crypto/packages/john-1.9.0-jumbo-1.tar.gz" "$DEST/src"
JOHN_SRC="$DEST/src/john-1.9.0-jumbo-1"
if [ -d "$JOHN_SRC/src" ] && [ ! -x "$JOHN_SRC/run/john" ] && [ ! -f "$JOHN_SRC/.build-failed" ]; then
  (cd "$JOHN_SRC/src" && ./configure --prefix="$DEST/john" >/dev/null 2>&1 && make -sj"$(nproc)" >/dev/null 2>&1) \
    || { warn "john jumbo build failed; apt john remains available"; touch "$JOHN_SRC/.build-failed"; }
fi

# ── 03-web ──────────────────────────────────────────────────────────────
section "web"
if ! command -v hydra >/dev/null 2>&1; then
  install_deb "$ROOT/03-web/packages/hydra_9.2-1ubuntu1_amd64.deb"
fi
unpack_dir "$ROOT/03-web/packages/thc-hydra-v9.7.tar.gz" "$DEST/src"
unpack_dir "$ROOT/03-web/packages/sqlmap-1.10.tar.gz" "$DEST/sqlmap-tmp"
if [ -d "$DEST/sqlmap-tmp/sqlmap-1.10" ]; then
  rm -rf "$DEST/sqlmap"
  mv "$DEST/sqlmap-tmp/sqlmap-1.10" "$DEST/sqlmap"
fi
tar_bin "$ROOT/03-web/packages/ffuf_2.3.0_linux_amd64.tar.gz" ffuf "$PREFIX/ffuf"
tar_bin "$ROOT/03-web/packages/x86_64-linux-feroxbuster.tar.gz" feroxbuster "$PREFIX/feroxbuster"
tar_bin "$ROOT/03-web/packages/gobuster_Linux_x86_64.tar.gz" gobuster "$PREFIX/gobuster"
zip_bin "$ROOT/03-web/packages/nuclei_3.11.1_linux_amd64.zip" nuclei "$PREFIX/nuclei"
unpack_dir "$ROOT/03-web/packages/nuclei-templates-v10.5.2.tar.gz" "$DEST/nuclei-templates-unpack"
if [ -d "$DEST/nuclei-templates-unpack/nuclei-templates-10.5.2" ]; then
  rm -rf "$DEST/nuclei-templates"
  mv "$DEST/nuclei-templates-unpack/nuclei-templates-10.5.2" "$DEST/nuclei-templates"
fi
unpack_dir "$ROOT/03-web/packages/WhatWeb-v0.6.4.tar.gz" "$DEST/whatweb-src"
if command -v gem >/dev/null 2>&1; then
  gem install addressable || warn "addressable gem failed"
fi
unpack_dir "$ROOT/03-web/packages/nikto-2.6.1.tar.gz" "$DEST/nikto-src"
unpack_dir "$ROOT/03-web/packages/jwt_tool-v2.3.0.tar.gz" "$DEST/jwt_tool-src"
install -m 644 "$ROOT/03-web/packages/ysoserial-all.jar" "$DEST/jars/"
unpack_dir "$ROOT/03-web/packages/phpggc-master.tar.gz" "$DEST/phpggc-src"
unpack_dir "$ROOT/03-web/packages/marshalsec-master.tar.gz" "$DEST/marshalsec-src"
unpack_dir "$ROOT/03-web/packages/commix-v4.1.tar.gz" "$DEST/commix-src"
unpack_dir "$ROOT/03-web/packages/SSRFmap-master.tar.gz" "$DEST/SSRFmap-src"
for d in core handlers modules; do
  touch "$DEST/SSRFmap-src/SSRFmap-master/$d/__init__.py" 2>/dev/null || true
done
unpack_dir "$ROOT/03-web/packages/Gopherus-master.tar.gz" "$DEST/Gopherus-src"
unpack_dir "$ROOT/03-web/packages/XSStrike-3.1.6.tar.gz" "$DEST/XSStrike-src"
tar_bin "$ROOT/03-web/packages/dalfox-v3.3.0-linux-x86_64.tar.gz" dalfox "$PREFIX/dalfox"
unpack_dir "$ROOT/03-web/packages/Arjun-2.2.7.tar.gz" "$DEST/Arjun-src"
unpack_dir "$ROOT/03-web/packages/NoSQLMap-0.5.tar.gz" "$DEST/NoSQLMap-src"
unpack_dir "$ROOT/03-web/packages/git-dumper-1.0.9.tar.gz" "$DEST/git-dumper-src"
unpack_dir "$ROOT/03-web/packages/dvcs-ripper-master.tar.gz" "$DEST/dvcs-ripper"
unpack_dir "$ROOT/03-web/packages/Flask-Unsign-master.tar.gz" "$DEST/flask-unsign-src"
xz_bin "$ROOT/03-web/packages/chisel_1.12.0_linux_amd64.gz" "$PREFIX/chisel"
unpack_dir "$ROOT/03-web/packages/ligolo-ng_proxy_0.9.2_linux_amd64.tar.gz" "$DEST/ligolo-proxy"
unpack_dir "$ROOT/03-web/packages/ligolo-ng_agent_0.9.2_linux_amd64.tar.gz" "$DEST/ligolo-agent"
unpack_dir "$ROOT/03-web/packages/proxychains-ng-4.17.tar.xz" "$DEST/src"
unpack_dir "$ROOT/03-web/packages/dirsearch-v0.5.0.tar.gz" "$DEST/dirsearch-src"

# ── 04-pwn ──────────────────────────────────────────────────────────────
section "pwn"
install -m 755 "$ROOT/04-pwn/packages/pwninit" "$PREFIX/pwninit"
dpkg -s pwndbg >/dev/null 2>&1 || install_deb "$ROOT/04-pwn/packages/pwndbg_2026.10.28_amd64.deb"
unpack_dir "$ROOT/04-pwn/packages/gef-2026.01.tar.gz" "$DEST/gef"
unpack_dir "$ROOT/04-pwn/packages/peda-v1.2.tar.gz" "$DEST/peda"
install -m 755 "$ROOT/04-pwn/packages/checksec" "$PREFIX/checksec"
if command -v gem >/dev/null 2>&1; then
  for pkg in \
    bindata-3.0.1 \
    elftools-2.2.0 \
    racc-1.8.1 \
    one_gadget-2.1.1 \
    seccomp-tools-1.7.1; do
    gem install --local "$ROOT/04-pwn/packages/$pkg.gem" || warn "gem failed: $pkg"
  done
fi

# ── 05-reverse ──────────────────────────────────────────────────────────
section "reverse"
unpack_dir "$ROOT/05-reverse/packages/ghidra_12.2_PUBLIC_20261016.zip" "$DEST/ghidra-unpack"
if [ -d "$DEST/ghidra-unpack/ghidra_12.2_PUBLIC" ]; then
  rm -rf "$DEST/ghidra"
  mv "$DEST/ghidra-unpack/ghidra_12.2_PUBLIC" "$DEST/ghidra"
fi
unpack_dir "$ROOT/05-reverse/packages/OpenJDK25U-jdk_x64_linux_hotspot.tar.gz" "$DEST/jdk-unpack"
JDK_INNER="$(find "$DEST/jdk-unpack" -maxdepth 1 -type d -name 'jdk-25*' | head -n1)"
if [ -n "$JDK_INNER" ]; then
  rm -rf "$JAVA_DIR"
  mv "$JDK_INNER" "$JAVA_DIR"
fi
unpack_dir "$ROOT/05-reverse/packages/jadx-1.5.6.zip" "$DEST/jadx"
command -v r2 >/dev/null 2>&1 || install_deb "$ROOT/05-reverse/packages/radare2_6.2.6_amd64.deb"
unpack_dir "$ROOT/05-reverse/packages/rizin-v0.9.1-static-x86_64.tar.xz" "$DEST/rizin"
tar_bin "$ROOT/05-reverse/packages/upx-5.3.0-amd64_linux.tar.xz" upx "$PREFIX/upx"
zip_bin "$ROOT/05-reverse/packages/capa-v10.0.0-linux.zip" capa "$PREFIX/capa"
zip_bin "$ROOT/05-reverse/packages/floss-v3.2.0-linux.zip" floss "$PREFIX/floss"
unpack_dir "$ROOT/05-reverse/packages/RetDec-v5.0-Linux-Release.tar.xz" "$DEST/retdec"
install -m 644 "$ROOT/05-reverse/packages/jd-gui-1.6.6.jar" "$DEST/jars/"
install -m 644 "$ROOT/05-reverse/packages/cfr-0.152.jar" "$DEST/jars/"
install -m 644 "$ROOT/05-reverse/packages/procyon-decompiler-0.6.0.jar" "$DEST/jars/"
unpack_dir "$ROOT/05-reverse/packages/ILSpy_linux-x64_11.2.0.10050.zip" "$DEST/ilspy"
install -m 644 "$ROOT/05-reverse/packages/pyinstxtractor.py" "$DEST/pyinstxtractor.py"

# ── 07-android ──────────────────────────────────────────────────────────
section "android"
mkdir -p "$DEST/android-sdk"
unpack_dir "$ROOT/07-android/packages/platform-tools-latest-linux.zip" "$DEST/android-sdk"
unpack_dir "$ROOT/07-android/packages/build-tools_r34-linux.zip" "$DEST/android-sdk/build-tools-tmp"
if [ -d "$DEST/android-sdk/build-tools-tmp/android-14" ]; then
  mkdir -p "$DEST/android-sdk/build-tools"
  rm -rf "$DEST/android-sdk/build-tools/34.0.0"
  mv "$DEST/android-sdk/build-tools-tmp/android-14" "$DEST/android-sdk/build-tools/34.0.0"
fi
unpack_dir "$ROOT/07-android/packages/commandlinetools-linux-11076708_latest.zip" "$DEST/android-sdk/cmdline-tools-tmp"
if [ -d "$DEST/android-sdk/cmdline-tools-tmp/cmdline-tools" ]; then
  mkdir -p "$DEST/android-sdk/cmdline-tools"
  rm -rf "$DEST/android-sdk/cmdline-tools/latest"
  mv "$DEST/android-sdk/cmdline-tools-tmp/cmdline-tools" "$DEST/android-sdk/cmdline-tools/latest"
fi
install -m 644 "$ROOT/07-android/packages/apktool_3.0.3.jar" "$DEST/jars/"
unpack_dir "$ROOT/07-android/packages/dex-tools-v2.4.zip" "$DEST/dex2jar"
mkdir -p "$DEST/frida/android-arm64" "$DEST/frida/android-x86_64" "$DEST/frida/linux-x86_64"
xz_bin "$ROOT/07-android/packages/frida-server-17.26.2-android-arm64.xz" "$DEST/frida/android-arm64/frida-server"
xz_bin "$ROOT/07-android/packages/frida-server-17.26.2-android-x86_64.xz" "$DEST/frida/android-x86_64/frida-server"
xz_bin "$ROOT/07-android/packages/frida-server-17.26.2-linux-x86_64.xz" "$DEST/frida/linux-x86_64/frida-server"
unpack_dir "$ROOT/07-android/packages/scrcpy-linux-x86_64-v5.0.1.tar.gz" "$DEST/scrcpy"

# ── 08-ai ───────────────────────────────────────────────────────────────
section "ai"
unpack_dir "$ROOT/08-ai/packages/llama-b12318-bin-ubuntu-x64.tar.gz" "$DEST/llama.cpp"

# ── 09-ics ──────────────────────────────────────────────────────────────
section "ics"
command -v mbpoll >/dev/null 2>&1 || install_deb "$ROOT/09-ics/packages/mbpoll_1.5.4_amd64.deb"
unpack_dir "$ROOT/09-ics/packages/libiec61850-v1.6.2.1.tar.gz" "$DEST/src"
unpack_dir "$ROOT/09-ics/packages/OpenPLC_v3-master.tar.gz" "$DEST/src"
unpack_dir "$ROOT/09-ics/packages/isf-master.tar.gz" "$DEST/isf"

# ── 10-blockchain ───────────────────────────────────────────────────────
section "blockchain"
unpack_dir "$ROOT/10-blockchain/packages/foundry_v1.9.0_linux_amd64.tar.gz" "$DEST/foundry"
install -m 755 "$ROOT/10-blockchain/packages/solc-static-linux" "$PREFIX/solc"
tar_bin "$ROOT/10-blockchain/packages/echidna-2.4.0-x86_64-linux.tar.gz" echidna "$PREFIX/echidna"
tar_bin "$ROOT/10-blockchain/packages/medusa-linux-x64.tar.gz" medusa "$PREFIX/medusa"
tar_bin "$ROOT/10-blockchain/packages/ityfuzz_nightly_linux_amd64.tar.gz" ityfuzz "$PREFIX/ityfuzz"
install -m 755 "$ROOT/10-blockchain/packages/heimdall-linux-amd64" "$PREFIX/heimdall"

# ── Python 虚拟环境 ─────────────────────────────────────────────────────
section "python environment"
export UV_PYTHON_INSTALL_DIR="$DEST/python"
if [ -x "$PREFIX/uv" ]; then
  "$PREFIX/uv" python install 3.12 || warn "uv python install failed"
  "$PREFIX/uv" venv --python 3.12 "$VENV" || python3 -m venv "$VENV"
else
  python3 -m venv "$VENV"
fi
if [ ! -x "$VENV/bin/pip" ]; then
  "$VENV/bin/python" -m ensurepip --upgrade || warn "ensurepip failed"
fi
pip_install() { "$VENV/bin/python" -m pip "$@"; }
pip_install_requirements() {
  local req="$1" line
  if pip_install install -r "$req"; then
    return 0
  fi
  warn "requirements file failed; retrying line by line: $req"
  while IFS= read -r line; do
    case "$line" in
      ''|'#'*|'-r '*) continue ;;
    esac
    pip_install install "$line" || warn "package skipped: $line"
  done <"$req"
}
pip_install install --upgrade pip wheel setuptools
# ISF 启动时要往 site-packages 写 isf.pth；预建可写文件，避免非 root 运行失败。
touch "$VENV/lib/python3.12/site-packages/isf.pth" 2>/dev/null || true
chmod a+rw "$VENV/lib/python3.12/site-packages/isf.pth" 2>/dev/null || true

# 少数老工具仍是 Python 2 语法，构建时用 2to3 转成 Python 3。
convert_py2() {
  local target="$1"
  [ -e "$target" ] || return 0
  "$VENV/bin/python" -m lib2to3 -w -n "$target" >/dev/null 2>&1 \
    || warn "2to3 conversion failed: $target"
}
# Gopherus 上游 scripts/PostgreSQL.py 缩进损坏，不安装；源码保留在 packages/。
convert_py2 "$DEST/NoSQLMap-src/NoSQLMap-0.5"
convert_py2 "$DEST/isf/isf-master"
# NoSQLMap 作为脚本运行时不能使用包内相对导入。
sed -i 's/^from \. import /import /' "$DEST/NoSQLMap-src/NoSQLMap-0.5/nosqlmap.py" 2>/dev/null || true
# ISF 用 sys.platform == 'linux2' 判断架构，Python 3 返回 'linux'。
sed -i "s/if sys.platform == 'linux2':/if sys.platform in ('linux', 'linux2'):/" \
  "$DEST/isf/isf-master/core/env.py" 2>/dev/null || true
sed -i 's/platform = sys.platform + "-" + os.uname()\[4\]/platform = "linux2-" + os.uname()[4]/' \
  "$DEST/isf/isf-master/core/env.py" 2>/dev/null || true
sed -i 's/import pyreadline as readline/import readline/' \
  "$DEST/isf/isf-master/core/command.py" 2>/dev/null || true
sed -i 's/open(os.path.join(p, "isf.pth"), "wb+")/open(os.path.join(p, "isf.pth"), "w+")/' \
  "$DEST/isf/isf-master/isf.py" 2>/dev/null || true
if [ -f "$DEST/isf/isf-master/core/pytrch.py" ]; then
  "$VENV/bin/python" - "$DEST/isf/isf-master/core/pytrch.py" <<'PY' || true
import sys
from pathlib import Path
path = Path(sys.argv[1])
text = path.read_text(encoding="utf-8", errors="replace")
text = text.replace(
    "return s.decode('utf-8')",
    "return s if isinstance(s, str) else s.decode('utf-8')",
)
path.write_text(text, encoding="utf-8")
PY
fi

if ! pip_install install -r "$ROOT/requirements/all.txt"; then
  warn "full requirements failed; retrying per category"
  for req in "$ROOT"/requirements/[0-9]*.txt; do
    case "$req" in
      *08-ai-torch.txt)
        [ "${CTF_INSTALL_AI_TORCH:-0}" = "1" ] || continue
        ;;
    esac
    pip_install_requirements "$req"
  done
fi

# 从源码安装的 Python 工具（存在才装）
pip_install_source() {
  local src="$1"
  [ -d "$src" ] || return 0
  if [ -f "$src/setup.py" ] || [ -f "$src/pyproject.toml" ]; then
    pip_install install "$src" || warn "pip install failed: $src"
  else
    warn "no setup.py/pyproject.toml: $src"
  fi
}
for src in \
  "$DEST/src/RsaCtfTool-master" \
  "$DEST/Arjun-src/Arjun-2.2.7" \
  "$DEST/git-dumper-src/git-dumper-1.0.9" \
  "$DEST/flask-unsign-src/Flask-Unsign-master"; do
  pip_install_source "$src"
done

# PyTorch 相关依赖体积大，默认不装；需要时用 CTF_INSTALL_AI_TORCH=1 打开。
if [ "${CTF_INSTALL_AI_TORCH:-0}" = "1" ]; then
  pip_install install --index-url https://download.pytorch.org/whl/cpu torch torchvision \
    || warn "CPU torch install failed"
  pip_install install -r "$ROOT/requirements/08-ai-torch.txt" \
    || warn "08-ai-torch requirements failed"
fi

# 区块链分析工具依赖 z3 4.12 / web3 7，和主环境的 angr、web3 8 冲突，
# 单独建一个虚拟环境，避免互相降级。
BLOCKCHAIN_VENV=/opt/ctf-blockchain-venv
if [ -f "$ROOT/requirements/10-blockchain-analysis.txt" ]; then
  if [ -x "$PREFIX/uv" ]; then
    "$PREFIX/uv" venv --python 3.12 "$BLOCKCHAIN_VENV" || python3 -m venv "$BLOCKCHAIN_VENV"
  else
    python3 -m venv "$BLOCKCHAIN_VENV"
  fi
  if [ ! -x "$BLOCKCHAIN_VENV/bin/pip" ]; then
    "$BLOCKCHAIN_VENV/bin/python" -m ensurepip --upgrade || warn "blockchain venv ensurepip failed"
  fi
  "$BLOCKCHAIN_VENV/bin/python" -m pip install --upgrade pip wheel setuptools \
    || warn "blockchain venv pip upgrade failed"
  while IFS= read -r line; do
    case "$line" in
      ''|'#'*) continue ;;
    esac
    "$BLOCKCHAIN_VENV/bin/python" -m pip install "$line" \
      || warn "blockchain package skipped: $line"
  done <"$ROOT/requirements/10-blockchain-analysis.txt"
fi

# angr 10.0.6 的 rustylib 固定要求 z3 5.3.3.0；其他依赖可能把它降级，最后再校正一次。
pip_install install "z3-solver==5.3.3.0" "claripy>=9.2" \
  || warn "angr z3 correction failed"

# ── 包装脚本与 PATH ─────────────────────────────────────────────────────
section "wrappers"
wrapper ghidra "exec \"$DEST/ghidra/ghidraRun\" \"\$@\""
wrapper analyzeHeadless "exec \"$DEST/ghidra/support/analyzeHeadless\" \"\$@\""
wrapper jadx "exec \"$DEST/jadx/bin/jadx\" \"\$@\""
wrapper jadx-gui "exec \"$DEST/jadx/bin/jadx-gui\" \"\$@\""
wrapper apktool "exec java -jar \"$DEST/jars/apktool_3.0.3.jar\" \"\$@\""
wrapper jd-gui "exec java -jar \"$DEST/jars/jd-gui-1.6.6.jar\" \"\$@\""
wrapper cfr "exec java -jar \"$DEST/jars/cfr-0.152.jar\" \"\$@\""
wrapper procyon "exec java -jar \"$DEST/jars/procyon-decompiler-0.6.0.jar\" \"\$@\""
wrapper sqlmap "exec \"$VENV/bin/python\" \"$DEST/sqlmap/sqlmap.py\" \"\$@\""
wrapper dirsearch "exec \"$VENV/bin/python\" \"$DEST/dirsearch-src/dirsearch-0.5.0/dirsearch.py\" \"\$@\"" || true
wrapper ysoserial "exec java -jar \"$DEST/jars/ysoserial-all.jar\" \"\$@\""
wrapper padbuster "exec perl \"$DEST/PadBuster/PadBuster-master/padBuster.pl\" \"\$@\""
wrapper phpggc "exec php \"$DEST/phpggc-src/phpggc-master/phpggc\" \"\$@\""
wrapper pdfid "exec \"$VENV/bin/python\" -m pdfid \"\$@\""
[ -x "$BLOCKCHAIN_VENV/bin/slither" ] && wrapper slither "exec \"$BLOCKCHAIN_VENV/bin/slither\" \"\$@\"" || true
[ -x "$BLOCKCHAIN_VENV/bin/halmos" ] && wrapper halmos "exec \"$BLOCKCHAIN_VENV/bin/halmos\" \"\$@\"" || true
wrapper nikto "exec perl \"$DEST/nikto-src/nikto-2.6.1/program/nikto.pl\" \"\$@\"" || true
wrapper jwt_tool "exec \"$VENV/bin/python\" \"$DEST/jwt_tool-src/jwt_tool-2.3.0/jwt_tool.py\" \"\$@\"" || true
wrapper commix "exec \"$VENV/bin/python\" \"$DEST/commix-src/commix-4.1/commix.py\" \"\$@\"" || true
wrapper ssrfmap "exec \"$VENV/bin/python\" \"$DEST/SSRFmap-src/SSRFmap-master/ssrfmap.py\" \"\$@\"" || true
wrapper xsstrike "exec \"$VENV/bin/python\" \"$DEST/XSStrike-src/XSStrike-3.1.6/xsstrike.py\" \"\$@\"" || true
wrapper nosqlmap "exec \"$VENV/bin/python\" \"$DEST/NoSQLMap-src/NoSQLMap-0.5/nosqlmap.py\" \"\$@\"" || true
wrapper peepdf "exec \"$VENV/bin/python\" \"$DEST/src/peepdf-master/peepdf.py\" \"\$@\"" || true
wrapper isf "exec \"$VENV/bin/python\" \"$DEST/isf/isf-master/isf.py\" \"\$@\"" || true
wrapper whatweb "exec ruby \"$DEST/whatweb-src/WhatWeb-0.6.4/whatweb\" \"\$@\"" || true

# Foundry / RetDec / Rizin / Android SDK 的 PATH
for bin in forge cast anvil chisel; do
  [ -x "$DEST/foundry/$bin" ] && ln -sf "$DEST/foundry/$bin" "$PREFIX/$bin"
done
[ -d "$DEST/rizin/bin" ] && ln -sf "$DEST/rizin/bin/"* "$PREFIX/" 2>/dev/null || true
[ -d "$DEST/retdec/bin" ] && ln -sf "$DEST/retdec/bin/"* "$PREFIX/" 2>/dev/null || true
[ -d "$DEST/llama.cpp/llama-b12318" ] && ln -sf "$DEST/llama.cpp/llama-b12318/"* "$PREFIX/" 2>/dev/null || true
[ -d "$DEST/android-sdk/platform-tools" ] && ln -sf "$DEST/android-sdk/platform-tools/adb" "$PREFIX/adb" 2>/dev/null || true
[ -d "$DEST/android-sdk/platform-tools" ] && ln -sf "$DEST/android-sdk/platform-tools/fastboot" "$PREFIX/fastboot" 2>/dev/null || true
[ -d "$DEST/android-sdk/build-tools/34.0.0" ] && ln -sf "$DEST/android-sdk/build-tools/34.0.0/apksigner" "$PREFIX/apksigner" 2>/dev/null || true
[ -d "$DEST/android-sdk/build-tools/34.0.0" ] && ln -sf "$DEST/android-sdk/build-tools/34.0.0/zipalign" "$PREFIX/zipalign" 2>/dev/null || true
[ -d "$DEST/android-sdk/cmdline-tools/latest/bin" ] && ln -sf "$DEST/android-sdk/cmdline-tools/latest/bin/"* "$PREFIX/" 2>/dev/null || true
HASHCAT_BIN="$(find "$DEST/hashcat" -type f -name 'hashcat.bin' 2>/dev/null | head -n1)"
[ -n "$HASHCAT_BIN" ] && ln -sf "$HASHCAT_BIN" "$PREFIX/hashcat" 2>/dev/null || true
[ -x "$DEST/yafu" ] && ln -sf "$DEST/yafu" "$PREFIX/yafu" 2>/dev/null || true
if [ -x "$DEST/src/john-1.9.0-jumbo-1/run/john" ]; then
  ln -sf "$DEST/src/john-1.9.0-jumbo-1/run/john" "$PREFIX/john"
elif [ -x /usr/sbin/john ]; then
  ln -sf /usr/sbin/john "$PREFIX/john"
fi
[ -x "$DEST/ligolo-proxy/proxy" ] && ln -sf "$DEST/ligolo-proxy/proxy" "$PREFIX/ligolo-proxy" 2>/dev/null || true
[ -x "$DEST/ligolo-agent/agent" ] && ln -sf "$DEST/ligolo-agent/agent" "$PREFIX/ligolo-agent" 2>/dev/null || true
SCRCPY_BIN="$(find "$DEST/scrcpy" -type f -name 'scrcpy' 2>/dev/null | head -n1)"
[ -n "$SCRCPY_BIN" ] && ln -sf "$SCRCPY_BIN" "$PREFIX/scrcpy" 2>/dev/null || true
[ -x "$DEST/ilspy/ILSpy" ] && ln -sf "$DEST/ilspy/ILSpy" "$PREFIX/ilspy" 2>/dev/null || true

cat > /etc/profile.d/ctf-toolkit.sh <<'EOF'
export JAVA_HOME=/opt/ctf-tools/jdk-25
export ANDROID_SDK_ROOT=/opt/ctf-tools/android-sdk
export ANDROID_HOME=/opt/ctf-tools/android-sdk
export WORDLISTS=/opt/wordlists
export PATH="/opt/ctf-venv/bin:/opt/ctf-tools/jdk-25/bin:/opt/ctf-tools/ghidra:/opt/ctf-tools/ghidra/support:/opt/ctf-tools/jadx/bin:/opt/ctf-tools/rizin/bin:/opt/ctf-tools/retdec/bin:/opt/ctf-tools/llama.cpp/llama-b12318:/opt/ctf-tools/android-sdk/cmdline-tools/latest/bin:/opt/ctf-tools/android-sdk/platform-tools:/opt/ctf-tools/android-sdk/build-tools/34.0.0:/usr/local/bin:$PATH"
EOF

# ── 版本清单 ────────────────────────────────────────────────────────────
if [ -f "$ROOT/MANIFEST.json" ]; then
  cp "$ROOT/MANIFEST.json" "$DEST/MANIFEST.json"
fi
cp "$ROOT/toolkit.json" "$DEST/toolkit.json" 2>/dev/null || true

section "done"
echo "Toolkit installed under $DEST"
echo "Python venv: $VENV"
echo "Wordlists:   $WORDLISTS"
echo "Reload PATH: source /etc/profile.d/ctf-toolkit.sh"
