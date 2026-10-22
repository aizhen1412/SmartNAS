"""Isolated loopback benchmark; never uploads to an existing NAS instance."""
import argparse
import hashlib
import json
import math
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from test_core_api import CoreApiIntegrationTests


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", default="build/bin/SmartNAS")
    parser.add_argument("--size-mib", type=int, default=32)
    parser.add_argument("--files", type=int, default=10000)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--chunk-mib", type=int, default=8)
    args = parser.parse_args()
    if not (1 <= args.size_mib <= 512 and 1 <= args.files <= 100000 and
            1 <= args.concurrency <= 8 and 1 <= args.chunk_mib <= 32):
        parser.error("size 1..512 MiB, files 1..100000, concurrency 1..8, chunk 1..32 MiB")
    cls = CoreApiIntegrationTests
    previous = sys.argv
    sys.argv = [previous[0], str(Path(args.binary).resolve())]
    try:
        cls.start_core()
    finally:
        sys.argv = previous
    stop = threading.Event()
    peak_rss = [0]

    def sample():
        while not stop.wait(.02):
            try:
                for line in Path(f"/proc/{cls.process.pid}/status").read_text().splitlines():
                    if line.startswith("VmRSS:"):
                        peak_rss[0] = max(peak_rss[0], int(line.split()[1]))
            except OSError:
                pass

    monitor = threading.Thread(target=sample, daemon=True)
    monitor.start()
    try:
        case = cls()
        owner, auth = case.auth()
        # Unique data per run prevents cross-run dedup; chunk transport excludes client hash time.
        data = (owner.encode() * ((args.size_mib * 1048576 // len(owner)) + 1))[:args.size_mib * 1048576]
        start = time.perf_counter()
        file_hash = hashlib.sha256(data).hexdigest()
        hash_ms = (time.perf_counter() - start) * 1000
        size = args.chunk_mib * 1048576
        total = math.ceil(len(data) / size)
        start = time.perf_counter()
        status, _ = case.request_json("GET", f"/api/upload/init?hash={file_hash}&size={len(data)}&chunkSize={size}&total={total}", headers=auth)
        if status != 200:
            raise RuntimeError("Upload initialization failed")

        def chunk(i):
            result = case.request("POST", "/api/upload/chunk", data[i * size:(i + 1) * size],
                                  {**auth, "File-Hash": file_hash, "Chunk-Index": str(i)})
            if result[0] != 200:
                raise RuntimeError(f"Chunk upload failed: {result[0]}")

        with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            list(pool.map(chunk, range(total)))
        merge_start = time.perf_counter()
        status, _ = case.request("POST", "/api/upload/merge", headers={**auth, "File-Hash": file_hash,
                                "File-Size": str(len(data)), "Total-Chunks": str(total), "File-Name": "benchmark.bin"})
        merge_ms = (time.perf_counter() - merge_start) * 1000
        upload_seconds = time.perf_counter() - start
        if status != 200:
            raise RuntimeError("Merge failed")
        start = time.perf_counter()
        digest, received = hashlib.sha256(), 0
        with urlopen(Request(cls.base_url + f"/download?hash={file_hash}", headers=auth), timeout=60) as response:
            while block := response.read(1048576):
                digest.update(block)
                received += len(block)
        download_seconds = time.perf_counter() - start
        if received != len(data) or digest.hexdigest() != file_hash:
            raise RuntimeError("Downloaded bytes failed integrity verification")
        # Synthetic metadata belongs only to the temporary benchmark database.
        with sqlite3.connect(cls.root / "smartnas.db") as db:
            db.executemany("INSERT INTO files(file_hash,file_name,file_size,upload_time,owner,summary,directory) VALUES(?,?,?,?,?,?,?)",
                           ((f"{i:064x}", f"file-{i:07d}.txt", 1, i, owner, "s" * 1000, "/listing") for i in range(args.files)))
        times, payload_bytes = [], 0
        for _ in range(30):
            start = time.perf_counter()
            status, body = case.request("GET", "/api/list?dir=/listing&limit=100", headers=auth)
            times.append((time.perf_counter() - start) * 1000)
            if status != 200 or len(json.loads(body)["files"]) != min(100, args.files):
                raise RuntimeError("Listing failed")
            payload_bytes = len(body.encode())
        # Compare deep OFFSET and its equivalent cursor in the same warm DB.
        deep_offset = max(0, args.files * 9 // 10)
        params = {"dir": "/listing", "limit": 100, "offset": deep_offset}
        deep_cursor = None
        if deep_offset:
            _, anchor = case.request_json("GET", "/api/list?" + urlencode({**params, "limit": 1, "offset": deep_offset - 1}), headers=auth)
            deep_cursor = anchor.get("nextCursor")
        def timed_lists(parameters):
            elapsed = []
            for _ in range(20):
                begin = time.perf_counter()
                status, page = case.request_json("GET", "/api/list?" + urlencode(parameters), headers=auth)
                elapsed.append((time.perf_counter() - begin) * 1000)
                if status != 200:
                    raise RuntimeError("Deep listing failed")
            return sorted(elapsed)[math.ceil(.95 * len(elapsed)) - 1], [f["hash"] for f in page["files"]]
        offset_p95, expected = timed_lists(params)
        cursor_p95 = None
        if deep_cursor:
            cursor_p95, found = timed_lists({**params, "cursor": deep_cursor})
            if found != expected:
                raise RuntimeError("Cursor and offset pages disagree")
        search_p95, found = timed_lists({"dir": "/listing", "q": f"file-{args.files - 1:07d}.txt"})
        if len(found) != 1:
            raise RuntimeError("Substring search returned incorrect results")
        print(json.dumps({"scope": "isolated loopback; warm cache; not real NAS/network throughput",
                          "size_mib": args.size_mib, "files": args.files, "concurrency": args.concurrency,
                          "chunk_mib": args.chunk_mib, "client_hash_ms": hash_ms,
                          "upload_mib_s": args.size_mib / upload_seconds, "merge_ms": merge_ms,
                          "download_verified_mib_s": args.size_mib / download_seconds,
                          "listing_p95_ms": sorted(times)[math.ceil(.95 * len(times)) - 1],
                          "deep_offset": deep_offset, "deep_offset_p95_ms": offset_p95,
                          "deep_cursor_p95_ms": cursor_p95, "substring_search_p95_ms": search_p95,
                          "listing_bytes": payload_bytes, "sampled_core_peak_rss_kib": peak_rss[0]}, indent=2))
    finally:
        stop.set()
        monitor.join(timeout=1)
        cls.stop_core()


if __name__ == "__main__":
    main()
