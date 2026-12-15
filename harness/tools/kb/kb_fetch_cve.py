#!/usr/bin/env python3
"""Fetch public CVE records (OSV details + NVD metrics) for the local KB."""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SOURCE_ROOT = ROOT / "harness" / "src"
if SOURCE_ROOT.is_dir() and str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from oi_core.transport import get_client, loads, request_bytes  # noqa: E402
EXTRA = ["CVE-2021-41773", "CVE-2017-12615", "CVE-2014-6271",
         "CVE-2017-9841", "CVE-2018-18778"]


def cve_ids(case_root: Path) -> list[str]:
    ids = set(EXTRA)
    meta_path = ROOT / "harness" / "knowledge" / "ctf_cases" / "_meta.json"
    if meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        for item in meta.values():
            for tag in item.get("tags") or []:
                match = re.fullmatch(r"cve_(\d{4})_(\d+)", str(tag), re.I)
                if match:
                    ids.add(f"CVE-{match.group(1)}-{match.group(2)}")
    for path in (case_root / "SlowDatabase_AB").glob("A-CVE-*"):
        ids.add(path.name[2:])
    return sorted(ids)


def fetch_json(url: str, timeout: int = 30):
    client = get_client(timeout=timeout, follow_redirects=True, verify=False)
    status, _headers, raw = request_bytes(
        "GET",
        url,
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=timeout,
        follow_redirects=True,
        client=client,
    )
    if status >= 400:
        raise RuntimeError(f"HTTP {status} fetching {url}")
    return loads(raw)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--case-root", type=Path,
                        default=ROOT / "harness" / "knowledge" / "knowledge_base" / "_source" / "0xCCAgent_CTFCase")
    parser.add_argument("--out", type=Path, default=ROOT / "knowledge_local" / "sources" / "cve")
    parser.add_argument("--no-nvd", action="store_true")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    ids = cve_ids(args.case_root)
    print("CVEs:", len(ids))
    for cve_id in ids:
        target = args.out / f"{cve_id}.json"
        if target.exists():
            print("cached", cve_id)
            continue
        record = {"id": cve_id, "osv": None, "nvd": None}
        try:
            record["osv"] = fetch_json(f"https://api.osv.dev/v1/vulns/{cve_id}")
        except Exception as exc:
            print("osv miss", cve_id, exc)
        if not args.no_nvd:
            try:
                data = fetch_json(
                    f"https://services.nvd.nist.gov/rest/json/cves/2.0?cveId={cve_id}",
                    timeout=60)
                vulns = data.get("vulnerabilities") or []
                if vulns:
                    record["nvd"] = vulns[0].get("cve")
            except Exception as exc:
                print("nvd miss", cve_id, exc)
            time.sleep(6)
        target.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
        print("saved", cve_id, "osv" if record["osv"] else "-",
              "nvd" if record["nvd"] else "-")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
