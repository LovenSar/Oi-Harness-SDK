#!/usr/bin/env python3
"""Download the offline CTF toolkit artifacts declared in toolkit.json.

Usage:
    python fetch_tools.py                 # download everything
    python fetch_tools.py --category 05-reverse
    python fetch_tools.py --only Ghidra,jadx
    python fetch_tools.py --check         # verify files against MANIFEST.json
    python fetch_tools.py --force         # re-download existing files

The script is idempotent.  Existing non-empty files are kept unless
--force is given.  Every downloaded file is hashed and recorded in
MANIFEST.json next to this script.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TOOLKIT = ROOT / "toolkit.json"
MANIFEST = ROOT / "MANIFEST.json"
CHUNK = 1024 * 1024
USER_AGENT = "Mozilla/5.0 (compatible; ctf-toolkit-fetch/1.0)"


def load_entries() -> list[dict]:
    data = json.loads(TOOLKIT.read_text(encoding="utf-8"))
    return data["entries"]


def load_manifest() -> dict:
    if MANIFEST.exists():
        return json.loads(MANIFEST.read_text(encoding="utf-8"))
    return {"schema": 1, "target": "Ubuntu 22.04 x86_64", "entries": {}}


def save_manifest(manifest: dict) -> None:
    MANIFEST.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def download(entry: dict, force: bool = False) -> tuple[dict, str, str | None]:
    dest = ROOT / entry["category"] / entry["file"]
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0 and not force:
        return entry, "skip", None
    part = dest.with_suffix(dest.suffix + ".part")
    last_error = None
    for attempt in range(1, 5):
        try:
            request = urllib.request.Request(entry["url"], headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=120) as response, part.open("wb") as out:
                expected = response.headers.get("Content-Length")
                written = 0
                for block in iter(lambda: response.read(CHUNK), b""):
                    out.write(block)
                    written += len(block)
                if expected and written != int(expected):
                    raise IOError(f"short read {written}/{expected}")
            os.replace(part, dest)
            return entry, "downloaded", None
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code}"
            if exc.code == 429:
                wait = int(exc.headers.get("Retry-After") or 30)
                time.sleep(min(wait, 90))
            else:
                time.sleep(3 * attempt)
        except Exception as exc:  # noqa: BLE001 - retry any transport error
            last_error = f"{type(exc).__name__}: {exc}"
            time.sleep(3 * attempt)
    if part.exists():
        part.unlink(missing_ok=True)
    return entry, "failed", last_error


def run(args: argparse.Namespace) -> int:
    entries = load_entries()
    if args.category:
        wanted = {c.strip() for c in args.category.split(",")}
        entries = [e for e in entries if e["category"] in wanted]
    if args.only:
        wanted = {n.strip().lower() for n in args.only.split(",")}
        entries = [e for e in entries if e["name"].lower() in wanted or e["file"].lower() in wanted]
    if not entries:
        print("no entries matched")
        return 1

    manifest = load_manifest()
    completed: dict[str, dict] = manifest.setdefault("entries", {})
    if not args.check:
        results = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
            futures = [pool.submit(download, entry, args.force) for entry in entries]
            for future in concurrent.futures.as_completed(futures):
                entry, state, error = future.result()
                label = f"{entry['category']}/{entry['name']}"
                if state == "failed":
                    print(f"FAIL {label}: {error}", flush=True)
                else:
                    print(f"{state.upper():10} {label}", flush=True)
                results.append((entry, state))
        for entry, state in results:
            if state == "failed":
                continue
            dest = ROOT / entry["category"] / entry["file"]
            if not dest.exists():
                continue
            completed[entry["file"]] = {
                "category": entry["category"],
                "name": entry["name"],
                "version": entry["version"],
                "file": entry["file"],
                "url": entry["url"],
                "size": dest.stat().st_size,
                "sha256": sha256_file(dest),
                "install": entry["install"],
                "note": entry["note"],
            }
        save_manifest(manifest)
        failures = [entry for entry, state in results if state == "failed"]
        print(f"\n{len(results) - len(failures)}/{len(results)} artifacts ready")
        if failures:
            print("failed:", ", ".join(f"{e['category']}/{e['name']}" for e in failures))
            return 1
        return 0

    failures = []
    for entry in entries:
        dest = ROOT / entry["category"] / entry["file"]
        record = completed.get(entry["file"])
        if not dest.exists() or not record:
            failures.append(f"{entry['category']}/{entry['name']}: missing")
            continue
        if dest.stat().st_size != record["size"]:
            failures.append(f"{entry['category']}/{entry['name']}: size mismatch")
            continue
        if sha256_file(dest) != record["sha256"]:
            failures.append(f"{entry['category']}/{entry['name']}: sha256 mismatch")
    if failures:
        print("CHECK FAILED")
        for line in failures:
            print(" ", line)
        return 1
    print(f"CHECK OK ({len(entries)} artifacts)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--category", help="comma separated categories")
    parser.add_argument("--only", help="comma separated artifact names or files")
    parser.add_argument("--jobs", type=int, default=3, help="parallel downloads (default 3)")
    parser.add_argument("--force", action="store_true", help="re-download existing files")
    parser.add_argument("--check", action="store_true", help="verify files against MANIFEST.json")
    return run(parser.parse_args())


if __name__ == "__main__":
    sys.exit(main())
