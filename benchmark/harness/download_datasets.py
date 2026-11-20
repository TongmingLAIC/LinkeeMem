"""Download benchmark datasets from hf-mirror.com (HF blocked on this network).

Rate-limit aware: /api endpoints share a ~10-request/5-min anonymous quota on
the mirror, so metadata fetches are cached to disk and spaced out. File
downloads use /resolve (CDN-backed, separate quota) with resume + retry.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from urllib.parse import quote

import urllib.request

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
MIRROR = "https://hf-mirror.com"

# dataset id -> (local dir, preferred file keywords in priority order)
DATASETS: dict[str, tuple[str, list[str]]] = {
    "Aman279/Locomo": ("locomo", ["locomo", ".jsonl", ".json", ".csv", ".parquet"]),
    "xiaowu0162/longmemeval-cleaned": ("longmemeval", ["longmemeval_s_oracle", "longmemeval_s", "longmemeval_m"]),
    "ai-hyz/MemoryAgentBench": ("memoryagentbench", ["data", ".jsonl", ".json", ".parquet"]),
    "mteb/MemBench": ("membench", ["corpus", "queries", "qrels"]),
    "siyanzhao/prefeval_explicit": ("prefeval", ["prefeval", ".jsonl", ".json", ".parquet"]),
    "meme-benchmark/MEME": ("meme", ["meme_nofiller", "meme_filler32k", ".jsonl", ".json", ".parquet"]),
    "kimperyang/GroupMemBench": ("groupmembench", ["data/final", ".jsonl", ".json", ".parquet"]),
    "THUIR/MemoryBench": ("memorybench_thuir", ["corpus", "DialSim-friends", "DialSim-bigbang", ".jsonl", ".arrow"]),
    "scottgeng00/realtalk": ("realtalk", ["realtalk", ".parquet", ".jsonl", ".json"]),
}

DATA_EXTS = {".json", ".jsonl", ".parquet", ".csv", ".arrow"}


def http_get(url: str, dest: Path | None = None, timeout: int = 240) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (benchmark-downloader)"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if dest is None:
            return resp.read()
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "wb") as f:
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
        return b""


def cached_meta(ds_id: str, cache: Path, max_age_s: int = 3600) -> dict:
    f = cache / f"meta_{ds_id.replace('/', '__')}.json"
    if f.exists() and time.time() - f.stat().st_mtime < max_age_s:
        return json.loads(f.read_text(encoding="utf-8"))
    raw = http_get(f"{MIRROR}/api/datasets/{ds_id}")
    d = json.loads(raw)
    f.write_text(raw.decode("utf-8"), encoding="utf-8")
    return d


def pick_files(ds_id: str, siblings: list[str], keywords: list[str], limit: int = 6) -> list[str]:
    """Choose data files, prioritising keyword matches, skipping junk."""
    def is_data(p: str) -> bool:
        lower = p.lower()
        if Path(p).suffix.lower() not in DATA_EXTS:
            return False
        skip = (
            "readme", "license", "card", "citation", ".github",
            "croissant", "dataset_dict", "dataset_info", "state.json",
        )
        return not any(s in lower for s in skip)

    files = [s for s in siblings if is_data(s)]
    # mteb/MemBench: keep corpus/queries/qrels for a few subconfigs
    if ds_id == "mteb/MemBench":
        want_sub = ("aggregative", "comparative", "multi-hop", "temporal", "update")
        got_sub: set[str] = set()
        sel = []
        for sub in want_sub:
            for kind in ("corpus", "queries", "qrels"):
                match = [f for f in files if f.startswith(f"{sub}-{kind}/")]
                if match:
                    sel.append(match[0])
                    got_sub.add(sub)
            if len(got_sub) >= 3:
                break
        return sel[:9]
    # THUIR: corpus + paired DialSim task arrow files
    if ds_id == "THUIR/MemoryBench":
        sel = [f for f in files if f.startswith("corpus/DialSim-")]
        for pair in ("dataset/DialSim-friends", "dataset/DialSim-bigbang"):
            sel += [f for f in files if f.startswith(pair) and f.endswith(".arrow") and "test" in f]
        return sel
    scored: list[tuple[int, int, str]] = []
    for f in files:
        lower = f.lower()
        prio = len(keywords)
        for i, kw in enumerate(keywords):
            if kw.lower() in lower:
                prio = i
                break
        scored.append((prio, len(files), f))
    scored.sort()
    # keep all files of the top priority tier, capped
    if not scored:
        return []
    top = scored[0][0]
    sel = [f for prio, _, f in scored if prio == top][:limit]
    return sel


def _valid_file(dest: Path) -> bool:
    """Cheap integrity check: JSON must parse; parquet/csv must have a magic header."""
    if not dest.exists() or dest.stat().st_size == 0:
        return False
    suf = dest.suffix.lower()
    try:
        if suf == ".json":
            json.loads(dest.read_text(encoding="utf-8"))
        elif suf == ".jsonl":
            with dest.open(encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        json.loads(line)
        elif suf == ".parquet":
            head = dest.open("rb").read(4)
            if head != b"PAR1":
                return False
        elif suf == ".arrow":
            head = dest.open("rb").read(6)
            # Arrow IPC file format ("ARROW1") or stream format (0xFF*4)
            if not (head == b"ARROW1" or head[:4] == b"\xff\xff\xff\xff"):
                return False
        elif suf == ".csv":
            head = dest.open("rb").read(200)
            if not head:
                return False
    except Exception:  # noqa: BLE001
        return False
    return True


def download_file(ds_id: str, rfile: str, dest: Path, tries: int = 15) -> bool:
    url = f"{MIRROR}/datasets/{ds_id}/resolve/main/{quote(rfile)}"
    for i in range(tries):
        try:
            # resume: keep partial bytes and continue range request
            start = dest.stat().st_size if dest.exists() else 0
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (benchmark-downloader)"})
            if start:
                req.add_header("Range", f"bytes={start}-")
                with urllib.request.urlopen(req, timeout=240) as resp, open(dest, "ab") as f:
                    while True:
                        chunk = resp.read(1 << 20)
                        if not chunk:
                            break
                        f.write(chunk)
            else:
                http_get(url, dest)
            if _valid_file(dest):
                return True
            # invalid content (maybe HTML error page) — restart clean
            dest.unlink(missing_ok=True)
        except Exception as exc:  # noqa: BLE001
            print(f"    retry {i+1} {rfile}: {exc}", flush=True)
            time.sleep(4 + min(i, 6) * 3)
    return _valid_file(dest)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default=None, help="comma-separated dataset ids")
    ap.add_argument("--list-only", action="store_true")
    args = ap.parse_args()

    cache = DATA_DIR / "_meta"
    cache.mkdir(parents=True, exist_ok=True)
    targets = DATASETS if not args.only else {k: v for k, v in DATASETS.items() if k in args.only.split(",")}

    rc = 0
    for n, (ds_id, (folder, kws)) in enumerate(targets.items()):
        print(f"[{n+1}/{len(targets)}] {ds_id}", flush=True)
        try:
            meta = cached_meta(ds_id, cache)
        except Exception as exc:  # noqa: BLE001
            print(f"  META FAIL: {exc} (rate-limited? wait 5min)", flush=True)
            rc = 1
            time.sleep(20)
            continue
        sib = [s["rfilename"] for s in meta.get("siblings", [])]
        print(f"  dl={meta.get('downloads')} likes={meta.get('likes')} files={len(sib)}", flush=True)
        files = pick_files(ds_id, sib, kws)
        for f in files:
            print("   pick:", f, flush=True)
        if args.list_only:
            continue
        outdir = DATA_DIR / folder
        for f in files:
            rel = Path(f)
            # keep sub-config dirs (e.g. mteb/MemBench "aggregative-corpus/...")
            sub = rel.parent if str(rel.parent) != "." else Path("")
            dest = outdir / sub / rel.name
            if _valid_file(dest):
                print(f"    skip (valid): {dest.name} {dest.stat().st_size}B", flush=True)
                continue
            ok = download_file(ds_id, f, dest)
            size = dest.stat().st_size if dest.exists() else 0
            print(f"    {'OK' if ok else 'FAIL'} {dest.name} {size}B", flush=True)
            if not ok:
                rc = 1
        time.sleep(3)
    return rc


if __name__ == "__main__":
    sys.exit(main())
