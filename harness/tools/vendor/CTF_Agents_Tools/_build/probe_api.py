#!/usr/bin/env python3
"""Probe GitHub releases through the REST API and cache name/size/url."""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "api_releases.json"
HEADERS = {
    "User-Agent": "ctf-tool-probe/1.0",
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}

REPOS = [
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
    "dnSpyEx/dnSpyEx",
    "icsharpcode/ILSpy",
    "avast/retdec",
    "frida/frida",
    "pwndbg/pwndbg",
    "io12/pwninit",
    "hashcat/hashcat",
    "bbuhrow/yafu",
    "ggml-org/llama.cpp",
    "foundry-rs/foundry",
    "ethereum/go-ethereum",
    "crytic/echidna",
    "crytic/medusa",
    "fuzzland/ityfuzz",
    "Jon-Becker/heimdall-rs",
    "epsilonrt/mbpoll",
    "mz-automation/libiec61850",
    "sigrokproject/sigrok-cli",
    "ethereum/solidity",
]


def get(url: str) -> object | None:
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=40) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        print(f"HTTP {exc.code} {url}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001
        print(f"ERR {type(exc).__name__} {url}: {exc}", file=sys.stderr)
    return None


def pick_release(repo: str) -> dict | None:
    latest = get(f"https://api.github.com/repos/{repo}/releases/latest")
    if isinstance(latest, dict) and latest.get("assets") is not None:
        return latest
    releases = get(f"https://api.github.com/repos/{repo}/releases?per_page=5")
    if isinstance(releases, list) and releases:
        for rel in releases:
            if rel.get("assets"):
                return rel
        return releases[0]
    return None


def main() -> int:
    cache: dict[str, dict] = {}
    if OUT.exists():
        cache = json.loads(OUT.read_text(encoding="utf-8"))
    for repo in REPOS:
        if repo in cache and cache[repo].get("assets") is not None:
            print("cached", repo)
            continue
        rel = pick_release(repo)
        if not rel:
            cache[repo] = {"error": "no release"}
            print("missing", repo)
            continue
        assets = [
            {
                "name": asset["name"],
                "size": asset["size"],
                "url": asset["browser_download_url"],
            }
            for asset in rel.get("assets", [])
        ]
        cache[repo] = {"tag": rel.get("tag_name"), "assets": assets}
        print(f"{repo} {rel.get('tag_name')} ({len(assets)} assets)")
        time.sleep(0.8)
    OUT.write_text(json.dumps(cache, indent=2, ensure_ascii=False), encoding="utf-8")
    print("wrote", OUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
