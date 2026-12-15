#!/usr/bin/env python3
"""Probe GitHub latest releases for CTF toolkit assets.

Uses the public releases pages instead of the REST API so the 60/h
unauthenticated rate limit does not apply.
"""
from __future__ import annotations

import concurrent.futures
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "releases.json"

REPOS = {
    "00-base": [
        "astral-sh/uv",
        "BurntSushi/ripgrep",
        "sharkdp/fd",
        "junegunn/fzf",
        "jqlang/jq",
        "mikefarah/yq",
        "ip7z/7zip",
        "GCHQ/CyberChef",
    ],
    "01-misc": [
        "ReFirmLabs/binwalk",
        "RickdeJager/stegseek",
        "kolobok123/StegSolve",
        "onekey-sec/unblob",
        "volatilityfoundation/volatility3",
        "decalage2/oletools",
        "jesparza/peepdf",
    ],
    "02-crypto": [
        "keeganryan/flatter",
        "RsaCtfTool/RsaCtfTool",
        "hashcat/hashcat",
        "AonCyberLabs/PadBuster",
        "jvdsn/crypto-attacks",
        "bbuhrow/yafu",
    ],
    "03-web": [
        "vanhauser-thc/thc-hydra",
        "sqlmapproject/sqlmap",
        "ffuf/ffuf",
        "epi052/feroxbuster",
        "OJ/gobuster",
        "projectdiscovery/nuclei",
        "urbanadventurer/WhatWeb",
        "sullo/nikto",
        "ticarpi/jwt_tool",
        "frohoff/ysoserial",
        "pwntester/ysoserial.net",
        "ambionics/phpggc",
        "mbechler/marshalsec",
        "commixproject/commix",
        "m4ll0k/SSTImap",
        "swisskyrepo/SSRFmap",
        "tarunkant/Gopherus",
        "enjoiz/XXEinjector",
        "s0md3v/XSStrike",
        "hahwul/dalfox",
        "s0md3v/Arjun",
        "codingo/NoSQLMap",
        "arthaud/git-dumper",
        "kost/dvcs-ripper",
        "paradoxis/flask-unsign",
        "jpillora/chisel",
        "nicocha30/ligolo-ng",
        "rofl0r/proxychains-ng",
        "maurosoria/dirsearch",
    ],
    "04-pwn": [
        "Gallopsled/pwntools",
        "JonathanSalwan/ROPgadget",
        "sasdf/ropper",
        "pwndbg/pwndbg",
        "hugsy/gef",
        "longld/peda",
        "io12/pwninit",
        "david942j/one_gadget",
        "david942j/seccomp-tools",
        "AFLplusplus/AFLplusplus",
    ],
    "05-reverse": [
        "NationalSecurityAgency/ghidra",
        "skylot/jadx",
        "radareorg/radare2",
        "rizinorg/rizin",
        "rizinorg/cutter",
        "upx/upx",
        "mandiant/capa",
        "mandiant/flare-floss",
        "horsicq/Detect-It-Easy",
        "java-decompiler/jd-gui",
        "leibnitz27/cfr",
        "iBotPeaches/Apktool",
        "JesusFreke/smali",
        "pxb1988/dex2jar",
        "Storyyeller/enjarify",
        "dnSpyEx/dnSpyEx",
        "icsharpcode/ILSpy",
        "avast-retdec/retdec",
        "lief-project/LIEF",
    ],
    "07-android": [
        "frida/frida",
        "Magisk-Modules-Repo/LSPosed",
        "Genymobile/scrcpy",
        "MobSF/Mobile-Security-Framework-MobSF",
        "quark-engine/quark-engine",
        "sensepost/drozer",
        "androguard/androguard",
    ],
    "08-ai": [
        "ggml-org/llama.cpp",
        "ollama/ollama",
        "NVIDIA/garak",
        "Azure/PyRIT",
        "promptfoo/promptfoo",
        "bethgelab/foolbox",
        "QData/TextAttack",
        "Trusted-AI/adversarial-robustness-toolbox",
        "protectai/modelscan",
        "microsoft/picklescan",
        "trailofbits/fickling",
    ],
    "09-ics": [
        "thiagoralves/OpenPLC_v3",
        "epsilonrt/mbpoll",
        "gijzelaerr/python-snap7",
        "plcscan/plcscan",
        "w3h/isf",
        "mz-automation/libiec61850",
        "conpot/conpot",
        "sigrokproject/sigrok-cli",
    ],
    "10-blockchain": [
        "foundry-rs/foundry",
        "NomicFoundation/hardhat",
        "ethereum/go-ethereum",
        "crytic/echidna",
        "crytic/medusa",
        "fuzzland/ityfuzz",
        "Jon-Becker/heimdall-rs",
        "crytic/slither",
        "ConsenSys/mythril",
        "a16z/halmos",
        "trailofbits/manticore",
        "vyperlang/vyper",
        "ethereum/web3.py",
        "ethereum/py-evm",
    ],
}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; ctf-tool-probe/1.0)",
    "Accept-Language": "en-US,en;q=0.9",
}
TAG_RE = re.compile(r'/releases/tag/([^/?#"]+)')
ASSET_RE = re.compile(r'href="(/[^"]+/releases/download/[^"]+)"')


def fetch(url: str, timeout: int = 40) -> tuple[str, str]:
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace"), resp.geturl()


def probe(repo: str) -> dict:
    out = {"repo": repo}
    try:
        page, final_url = fetch(f"https://github.com/{repo}/releases/latest")
        tag = final_url.rstrip("/").rsplit("/", 1)[-1]
        if not tag or tag == "releases":
            out["error"] = "no release tag"
            return out
        out["tag"] = tag
        assets_html, _ = fetch(f"https://github.com/{repo}/releases/expanded_assets/{tag}")
        assets = []
        for href in dict.fromkeys(ASSET_RE.findall(assets_html)):
            name = href.rsplit("/", 1)[-1]
            assets.append({"name": urllib.parse.unquote(name),
                           "url": "https://github.com" + href})
        out["assets"] = assets
    except Exception as exc:  # noqa: BLE001 - probe must continue
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


def main() -> int:
    jobs = [(cat, repo) for cat, repos in REPOS.items() for repo in repos]
    results: dict[str, list[dict]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(probe, repo): (cat, repo) for cat, repo in jobs}
        for future in concurrent.futures.as_completed(futures):
            cat, repo = futures[future]
            data = future.result()
            results.setdefault(cat, []).append(data)
            state = data.get("tag", data.get("error", "?"))
            print(f"[{cat}] {repo}: {state}", flush=True)
    for cat in results:
        results[cat].sort(key=lambda item: item["repo"])
    OUT.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
