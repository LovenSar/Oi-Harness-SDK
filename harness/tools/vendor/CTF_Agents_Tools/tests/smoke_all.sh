#!/usr/bin/env bash
#
# 在已安装工具链的 Ubuntu 主机上做可用性冒烟测试。
# 用法：bash tests/smoke_all.sh
#
set -u

export JAVA_HOME=/opt/ctf-tools/jdk-25
export ANDROID_SDK_ROOT=/opt/ctf-tools/android-sdk
export ANDROID_HOME=/opt/ctf-tools/android-sdk
export WORDLISTS=/opt/wordlists
export PATH="/opt/ctf-venv/bin:/opt/ctf-tools/jdk-25/bin:/opt/ctf-tools/ghidra:/opt/ctf-tools/ghidra/support:/opt/ctf-tools/jadx/bin:/opt/ctf-tools/rizin/bin:/opt/ctf-tools/retdec/bin:/opt/ctf-tools/llama.cpp/llama-b12318:/opt/ctf-tools/android-sdk/cmdline-tools/latest/bin:/opt/ctf-tools/android-sdk/platform-tools:/opt/ctf-tools/android-sdk/build-tools/34.0.0:/usr/local/bin:/usr/bin:/bin"

WORK=${WORK:-/tmp/ctf-smoke}
rm -rf "$WORK"
mkdir -p "$WORK/logs" "$WORK/webroot"
cd "$WORK" || exit 1

PASS=0
FAIL=0
SKIP=0
declare -a FAILED

pass() { PASS=$((PASS + 1)); printf 'PASS %s\n' "$1"; }
skip() { SKIP=$((SKIP + 1)); printf 'SKIP %s: %s\n' "$1" "$2"; }
fail() {
  FAIL=$((FAIL + 1))
  FAILED+=("$1")
  printf 'FAIL %s\n' "$1"
  if [ -n "${2:-}" ] && [ -f "$2" ]; then
    tail -4 "$2" | sed 's/^/     /'
  fi
}
run() {
  local name="$1"
  shift
  local safe="${name// /_}"
  safe="${safe//\//_}"
  local log="$WORK/logs/$safe.log"
  if timeout "${TIMEOUT:-120}" "$@" >"$log" 2>&1; then
    pass "$name"
  else
    fail "$name" "$log"
  fi
}
runsh() {
  local name="$1"
  shift
  local safe="${name// /_}"
  safe="${safe//\//_}"
  local log="$WORK/logs/$safe.log"
  if timeout "${TIMEOUT:-120}" bash -c "$*" >"$log" 2>&1; then
    pass "$name"
  else
    fail "$name" "$log"
  fi
}
expect() {
  local name="$1" pattern="$2"
  shift 2
  local safe="${name// /_}"
  safe="${safe//\//_}"
  local log="$WORK/logs/$safe.log"
  local out
  out=$(timeout "${TIMEOUT:-120}" "$@" 2>&1)
  printf '%s\n' "$out" >"$log"
  if printf '%s\n' "$out" | grep -qE "$pattern"; then
    pass "$name"
  else
    fail "$name" "$log"
  fi
}

section() { printf '\n== %s\n' "$*"; }

# ── 测试夹具 ─────────────────────────────────────────────────────────────
section "fixtures"
cat >hello.c <<'EOF'
#include <stdio.h>
int main(void) { puts("hello"); return 0; }
EOF
gcc -O0 -o hello hello.c
cp hello hello.copy
cat >Hello.java <<'EOF'
public class Hello { public static void main(String[] a) { System.out.println("hello"); } }
EOF
javac Hello.java
jar cf sample.jar Hello.class
printf 'flag{smoke_test}\n' >secret.txt
convert -size 96x96 gradient:blue-white sample.png
convert -size 256x256 gradient:red-yellow sample.jpg
steghide embed -cf sample.jpg -ef secret.txt -p hunter2 -q
printf 'hunter2\n123456\npassword\nletmein\n' >words.txt
printf 'password' | md5sum | awk '{print $1}' >hash.txt
printf 'admin.php\nbackup.zip\nindex.html\nnope.txt\n' >webwords.txt
printf 'index\n' >webroot/index.html
printf 'admin\n' >webroot/admin.php
printf 'backup\n' >webroot/backup.zip
zip -q sample.zip hello.c
cat hello sample.zip >sample.bin
cat >contract.sol <<'EOF'
pragma solidity ^0.8.0;
contract Smoke { uint public x; function set(uint v) public { x = v; } }
EOF
cat >PrintFunctions.py <<'EOF'
fm = currentProgram.getFunctionManager()
for f in fm.getFunctions(True):
    print("FUNC", f.getName())
EOF
cat >nuclei-smoke.yaml <<'EOF'
id: smoke
info:
  name: smoke
  author: toolkit
  severity: info
http:
  - method: GET
    path:
      - "{{BaseURL}}/index.html"
    matchers:
      - type: word
        words:
          - "index"
EOF

python3 - <<'PY'
from PIL import Image
img = Image.new("RGB", (64, 64), (10, 20, 30))
msg = b"flag{lsb_smoke}"
bits = "".join(f"{b:08b}" for b in msg)
px = img.load()
i = 0
for y in range(img.height):
    for x in range(img.width):
        if i >= len(bits):
            break
        r, g, b = px[x, y]
        r = (r & 0xFE) | int(bits[i])
        i += 1
        px[x, y] = (r, g, b)
img.save("sample_lsb.png")
PY

python3 - <<'PY'
import struct
payload = b"hello-smoke"
eth = b"\x00\x11\x22\x33\x44\x55" + b"\x66\x77\x88\x99\xaa\xbb" + b"\x08\x00"
ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + 8 + len(payload), 1, 0, 64, 17, 0,
                 bytes([10, 0, 0, 1]), bytes([10, 0, 0, 2]))
udp = struct.pack("!HHHH", 12345, 18080, 8 + len(payload), 0)
pkt = eth + ip + udp + payload
with open("sample.pcap", "wb") as f:
    f.write(struct.pack("<IHHIIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, 1))
    f.write(struct.pack("<IIII", 1, 0, len(pkt), len(pkt)) + pkt)
PY

# ── 00-base ──────────────────────────────────────────────────────────────
section "00-base"
run "base/rg" rg --version
run "base/fd" fd --version
run "base/fzf" fzf --version
run "base/jq" jq --version
run "base/yq" yq --version
run "base/uv" uv --version
run "base/7zz" 7zz i
run "base/cyberchef" test -f /opt/ctf-tools/cyberchef/CyberChef_v11.5.0.html
run "base/wordlists" test -s /opt/wordlists/passwords/rockyou.txt
runsh "base/rg-usage" "rg -n hello hello.c"
runsh "base/jq-usage" "printf '{\"a\":1}' | jq .a | grep -q 1"
runsh "base/yq-usage" "printf 'a: 1' | yq .a | grep -q 1"
runsh "base/7z-usage" "7zz a -y $WORK/test.7z hello.c"
run "base/nmap" nmap --version
run "base/tshark" tshark --version
run "base/openssl" openssl version
run "base/exiftool" exiftool -ver
run "base/imagemagick" convert --version
run "base/ffmpeg" ffmpeg -version
run "base/sox" sox --version
run "base/tesseract" tesseract --version

# ── 01-misc ──────────────────────────────────────────────────────────────
section "01-misc"
run "misc/binwalk" binwalk sample.bin
run "misc/pngcheck" pngcheck -v sample.png
run "misc/exiftool-run" exiftool sample.png
run "misc/steghide" steghide --version
run "misc/stegseek" stegseek --version
expect "misc/stegseek-run" "hunter2" stegseek sample.jpg words.txt
expect "misc/zsteg" "flag\\{lsb_smoke\\}" zsteg sample_lsb.png
run "misc/openstego" openstego --help
run "misc/qpdf" qpdf --version
run "misc/foremost" foremost -h
run "misc/sleuthkit" fls -V
run "misc/unblob" unblob --help
run "misc/volatility3" vol --help
run "misc/olevba" olevba -h
run "misc/pdfid" pdfid -h
runsh "misc/scapy" "python3 -c 'import scapy; print(scapy.__version__)'"
run "misc/tshark-run" tshark -r sample.pcap

# ── 02-crypto ────────────────────────────────────────────────────────────
section "02-crypto"
runsh "crypto/yafu" "echo 'factor(104729)' | yafu | grep -q 104729"
run "crypto/hashcat-version" hashcat --version
run "crypto/hashcat-run" hashcat -m 0 -a 0 hash.txt words.txt --potfile-disable --quiet
if john --list=formats >/dev/null 2>&1; then
  run "crypto/john" john --format=raw-md5 --wordlist=words.txt hash.txt
else
  skip "crypto/john" "apt john 非 jumbo；jumbo 源码在 GCC 15 下编译失败，见 README"
fi
run "crypto/openssl-run" openssl version
run "crypto/rsactftool" RsaCtfTool --help
expect "crypto/padbuster" "PadBuster|Usage" padbuster -h
runsh "crypto/pycryptodome" "python3 -c 'from Crypto.PublicKey import RSA; RSA.generate(1024); print(1)'"
runsh "crypto/sympy" "python3 -c 'import sympy; print(sympy.factorint(104729))'"
runsh "crypto/z3" "python3 -c 'from z3 import *; x=Int(\"x\"); print(solve(x*x==4))'"
runsh "crypto/fpylll" "python3 -c 'import fpylll; print(1)'"

# ── 03-web ───────────────────────────────────────────────────────────────
section "03-web"
expect "web/hydra" "hydra" hydra -h
run "web/sqlmap" sqlmap --version
run "web/ffuf" ffuf -V
run "web/feroxbuster" feroxbuster --version
run "web/gobuster" gobuster --help
run "web/nuclei" nuclei -version
run "web/whatweb" whatweb --version
run "web/nikto" nikto -Version
run "web/jwt_tool" jwt_tool --help
expect "web/ysoserial" "ROME|Usage" java -jar /opt/ctf-tools/jars/ysoserial-all.jar
run "web/phpggc" phpggc -l
run "web/commix" commix --version
run "web/ssrfmap" ssrfmap -h
skip "web/gopherus" "上游 Python 2 脚本缩进损坏，未预装"
run "web/xsstrike" xsstrike --help
run "web/dalfox" dalfox --version
run "web/arjun" arjun --help
runsh "web/nosqlmap" "printf '0

' | timeout 10 nosqlmap 2>&1 | grep -q 'Select an option'"
run "web/git-dumper" git-dumper --help
run "web/dvcs-ripper" perl /opt/ctf-tools/dvcs-ripper/dvcs-ripper-master/rip-git.pl -h
run "web/flask-unsign" flask-unsign --help
run "web/chisel" chisel --version
run "web/ligolo" ligolo-proxy -h
run "web/proxychains" proxychains4 -q true
run "web/dirsearch" dirsearch --version

PORT=$((20000 + RANDOM % 10000))
python3 -m http.server "$PORT" --directory webroot >/dev/null 2>&1 &
SERVER_PID=$!
trap 'kill "$SERVER_PID" 2>/dev/null' EXIT
sleep 1
for i in 1 2 3; do
  runsh "web/ffuf-$i" "ffuf -u http://127.0.0.1:$PORT/FUZZ -w $WORK/webwords.txt -mc 200 -s | grep -q admin"
  runsh "web/gobuster-$i" "gobuster dir -u http://127.0.0.1:$PORT -w $WORK/webwords.txt -q | grep -q admin"
  runsh "web/feroxbuster-$i" "feroxbuster -u http://127.0.0.1:$PORT -w $WORK/webwords.txt --silent | grep -q admin"
  runsh "web/nuclei-run-$i" "nuclei -u http://127.0.0.1:$PORT -t $WORK/nuclei-smoke.yaml -duc -silent | grep -q smoke"
done
runsh "web/sqlmap-run" "sqlmap -u 'http://127.0.0.1:$PORT/index.html?id=1' --batch --level=1 --risk=1 --timeout=5 --retries=0 --flush-session"
kill "$SERVER_PID" 2>/dev/null || true

# ── 04-pwn ───────────────────────────────────────────────────────────────
section "04-pwn"
run "pwn/pwninit" pwninit --help
run "pwn/checksec" checksec hello
runsh "pwn/pwndbg" "pwndbg -q -batch -ex 'python import pwndbg; print(pwndbg.__file__)'"
run "pwn/ROPgadget" ROPgadget --binary hello --only "pop|ret"
run "pwn/ropper" ropper --file hello --search "pop rdi"
run "pwn/one_gadget" one_gadget "$(ldd /bin/true | awk '/libc/ {print $3}')"
run "pwn/seccomp-tools" seccomp-tools dump /bin/true
runsh "pwn/pwntools" "python3 -c 'from pwn import *; e=ELF(\"/bin/true\"); print(e.checksec())'"
runsh "pwn/angr" "python3 -c 'import angr; print(angr.__version__)'"
runsh "pwn/qiling" "python3 -c 'import qiling; print(qiling.__version__)'"
runsh "pwn/capstone" "python3 -c 'import capstone; print(capstone.__version__)'"
runsh "pwn/keystone" "python3 -c 'import keystone; print(keystone.__version__)'"
runsh "pwn/unicorn" "python3 -c 'import unicorn; print(unicorn.__version__)'"
run "pwn/patchelf" patchelf --version
run "pwn/qemu" qemu-x86_64 --version

# ── 06-assembly ──────────────────────────────────────────────────────────
section "06-assembly"
run "asm/nasm" nasm -v
run "asm/readelf" readelf -h hello
run "asm/objdump" objdump -d hello
run "asm/ld" ld --version
run "asm/gdb" gdb --version
runsh "asm/lief" "python3 -c 'import lief; print(lief.__version__)'"

# ── 05-reverse ───────────────────────────────────────────────────────────
section "05-reverse"
run "reverse/java" java -version
TIMEOUT=240 runsh "reverse/ghidra-headless" "mkdir -p $WORK/ghidra_proj && analyzeHeadless $WORK/ghidra_proj proj -import $WORK/hello -deleteProject | grep -q 'Import succeeded'"
run "reverse/jadx" jadx --version
run "reverse/jadx-run" jadx -d "$WORK/jadx-out" sample.jar
run "reverse/radare2" r2 -v
runsh "reverse/radare2-run" "r2 -q -c 'aaa; afl' $WORK/hello"
run "reverse/rizin" rizin -v
run "reverse/rizin-run" rz-bin -zz hello
run "reverse/upx" upx -V
runsh "reverse/upx-run" "cp hello hello.upx && upx -q hello.upx && upx -q -d hello.upx"
run "reverse/capa" capa --version
TIMEOUT=240 run "reverse/capa-run" capa hello
run "reverse/floss" floss --version
TIMEOUT=240 run "reverse/floss-run" floss hello
run "reverse/retdec" retdec-decompiler --help
TIMEOUT=240 run "reverse/retdec-run" retdec-decompiler hello -o hello.c
run "reverse/cfr" java -jar /opt/ctf-tools/jars/cfr-0.152.jar Hello.class
run "reverse/procyon" java -jar /opt/ctf-tools/jars/procyon-decompiler-0.6.0.jar Hello.class
run "reverse/pyinstxtractor" python3 /opt/ctf-tools/pyinstxtractor.py --help
run "reverse/frida" frida --version
run "reverse/objection" objection version

# ── 07-android ───────────────────────────────────────────────────────────
section "07-android"
run "android/adb" adb version
run "android/fastboot" fastboot --version
run "android/aapt2" aapt2 version
run "android/apksigner" apksigner --version
expect "android/zipalign" "zipalign" zipalign -h
run "android/sdkmanager" sdkmanager --version
run "android/apktool" apktool --version
runsh "android/dex2jar" "/opt/ctf-tools/dex2jar/dex-tools-v2.4/d2j-dex2jar.sh --help"
run "android/frida-server-linux" /opt/ctf-tools/frida/linux-x86_64/frida-server --version
run "android/frida-server-android" file /opt/ctf-tools/frida/android-arm64/frida-server
run "android/scrcpy" scrcpy --version

# ── 08-ai ────────────────────────────────────────────────────────────────
section "08-ai"
run "ai/llama-cli" llama-cli --version
run "ai/llama-cli-help" llama-cli --help
runsh "ai/python-core" "python3 -c 'import numpy, scipy, pandas, sklearn, transformers, onnxruntime, faiss, modelscan, picklescan, fickling; print(\"ok\")'"

# ── 09-ics ───────────────────────────────────────────────────────────────
section "09-ics"
run "ics/mbpoll" mbpoll -h
runsh "ics/pymodbus" "python3 -c 'import pymodbus; print(pymodbus.__version__)'"
runsh "ics/snap7" "python3 -c 'import snap7; print(snap7.__version__)'"
runsh "ics/cpppo" "python3 -c 'import cpppo; print(\"ok\")'"
skip "ics/pydnp3" "pydnp3 没有 Python 3.12 轮子"
skip "ics/conpot" "conpot 依赖过旧的 pycrypto"
runsh "ics/serial" "python3 -c 'import serial; print(serial.__version__)'"
runsh "ics/isf" "printf 'exit
' | timeout 20 isf 2>&1 | grep -q 'Autorun\|isf >'"
runsh "ics/nmap-modbus" "nmap --script-help modbus-discover | grep -qi modbus"
runsh "ics/tshark-modbus" "tshark -G protocols | grep -qi modbus"

# ── 10-blockchain ────────────────────────────────────────────────────────
section "10-blockchain"
run "chain/forge" forge --version
run "chain/cast" cast --version
run "chain/anvil" anvil --version
run "chain/chisel" chisel --version
run "chain/solc" solc --version
run "chain/solc-run" solc --bin contract.sol
run "chain/echidna" echidna --version
run "chain/medusa" medusa --version
run "chain/ityfuzz" ityfuzz --version
run "chain/heimdall" heimdall --version
run "chain/slither" slither --version
run "chain/halmos" halmos --help
runsh "chain/python" "python3 -c 'import web3, eth_abi, eth_utils, eth, vyper, solc_select, evmole; print(\"ok\")'"
TIMEOUT=240 runsh "chain/forge-build" "mkdir -p $WORK/forge-smoke/src && printf 'pragma solidity ^0.8.0; contract Smoke { uint public x; }' > $WORK/forge-smoke/src/Smoke.sol && cd $WORK/forge-smoke && forge build --offline --use /usr/local/bin/solc"

# ── 汇总 ─────────────────────────────────────────────────────────────────
printf '\n== summary\n'
printf 'PASS=%d FAIL=%d\n' "$PASS" "$FAIL"
if [ "$FAIL" -gt 0 ]; then
  printf 'failed:\n'
  printf '  %s\n' "${FAILED[@]}"
  printf 'logs: %s/logs\n' "$WORK"
  exit 1
fi
exit 0
