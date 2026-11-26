#!/usr/bin/env bash
#
# 在断网镜像里检查工具链是否完整。只读，不访问网络。
#
set -u

fail=0
check_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "MISSING command: $1"
    fail=1
  fi
}
check_path() {
  if [ ! -e "$1" ]; then
    echo "MISSING path: $1"
    fail=1
  fi
}

for cmd in \
  rg fd fzf jq yq uv 7zz upx radare2 r2 rizin rz-bin \
  jadx apktool java ghidra analyzeHeadless capa floss \
  sqlmap ffuf feroxbuster gobuster nuclei hydra dalfox chisel \
  pwninit checksec yafu solc forge cast anvil echidna medusa heimdall \
  adb apksigner zipalign python3; do
  check_cmd "$cmd"
done

for path in \
  /opt/ghidra/support/analyzeHeadless \
  /opt/ctf-tools/jdk-25/bin/java \
  /opt/ctf-venv/bin/python \
  /opt/wordlists/passwords/rockyou.txt \
  /opt/wordlists/web/raft-medium-directories.txt \
  /opt/ctf-tools/frida/android-arm64/frida-server \
  /opt/ctf-tools/frida/android-x86_64/frida-server \
  /opt/ctf-tools/android-sdk/platform-tools/adb; do
  check_path "$path"
done

/opt/ctf-venv/bin/python - <<'PY'
import importlib
mods = [
    "pwn", "Crypto", "sympy", "z3", "capstone", "unicorn", "lief",
    "requests", "frida", "androguard", "web3", "pymodbus", "scapy",
    "volatility3", "oletools", "unblob", "mitmproxy",
]
failed = []
for name in mods:
    try:
        importlib.import_module(name)
    except Exception as exc:
        failed.append(f"{name}: {type(exc).__name__}: {exc}")
if failed:
    print("MISSING python modules:")
    for line in failed:
        print("  ", line)
    raise SystemExit(1)
print("python modules ok")
PY
py_status=$?

if [ "$fail" -ne 0 ] || [ "$py_status" -ne 0 ]; then
  echo "verify_offline: FAILED"
  exit 1
fi
echo "verify_offline: OK"
