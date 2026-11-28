"""Benchmark + correctness harness for deluge's pure-Python modules.

Runs the same workload under CPython and under Luthon/LuaJIT and compares
results and timings.

Usage:
    python3 bench/deluge/bench_deluge.py cpython
    python3 bench/deluge/bench_deluge.py luthon
"""

import os
import sys
import time

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DELUGE_ROOT = os.path.join(_REPO_ROOT, "thirdparty-tests", "deluge-2.2.0")

if DELUGE_ROOT not in sys.path:
    sys.path.insert(0, DELUGE_ROOT)


def _load_modules():
    """Import deluge's bencode + common, stubbing gettext."""
    import builtins

    # deluge.common uses gettext's `_` at import time in some builds.
    if not hasattr(builtins, "_"):
        builtins._ = lambda s: s

    from deluge import bencode as bencode_mod
    from deluge import common as common_mod

    common_mod._ = lambda s: s
    return bencode_mod, common_mod


def _make_torrent():
    """A synthetic .torrent-shaped structure (no network needed)."""
    return {
        "announce": "http://tracker.example.org:6969/announce",
        "announce-list": [["http://a.example.org/announce"], ["http://b.example.org/announce"]],
        "comment": "luthon benchmark fixture",
        "created by": "bench_deluge.py",
        "creation date": 1700000000,
        "info": {
            "name": "ubuntu-24.04-desktop-amd64.iso",
            "length": 6116106240,
            "piece length": 262144,
            "pieces": bytes(range(256)) * 4,
            "private": 1,
            "files": [
                {"length": 1024, "path": ["a", "b", "c.bin"]},
                {"length": 2048, "path": ["d.bin"]},
            ],
        },
    }


def bench_bencode(bencode_mod, torrent, iters):
    t0 = time.perf_counter()
    out = None
    for _ in range(iters):
        out = bencode_mod.bencode(torrent)
    t1 = time.perf_counter()
    return out, t1 - t0


def bench_bdecode(bencode_mod, payload, iters):
    t0 = time.perf_counter()
    out = None
    for _ in range(iters):
        out = bencode_mod.bdecode(payload)
    t1 = time.perf_counter()
    return out, t1 - t0


def bench_common(common_mod, iters):
    text = "hello 1234 world 99.5 kb tail"
    urls = "see http://example.com/a and ftp://x.org/f plus (http://in.net/b)"
    t0 = time.perf_counter()
    acc = 0
    for _ in range(iters):
        acc ^= len(common_mod.tokenize(text))
        acc ^= common_mod.parse_human_size("1.5 GB")
        acc ^= len(common_mod.fsize(1234567))
        acc ^= len(common_mod.fpcnt(50))
        acc ^= (common_mod.is_url("http://example.com") and 1 or 0)
        acc ^= len(common_mod.anchorify_urls(urls))
    t1 = time.perf_counter()
    return acc, t1 - t0


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "cpython"
    iters = int(sys.argv[2]) if len(sys.argv) > 2 else 50

    bencode_mod, common_mod = _load_modules()
    torrent = _make_torrent()

    enc, t_bencode = bench_bencode(bencode_mod, torrent, iters)
    dec, t_bdecode = bench_bdecode(bencode_mod, enc, iters)
    acc, t_common = bench_common(common_mod, iters)

    print("BENAME_LEN %d" % len(enc))
    print("BDECODE_INFO_NAME %s" % dec[b"info"][b"name"].decode("utf8"))
    print("BDECODE_INFO_LEN %d" % dec[b"info"][b"length"])
    print("BDECODE_PIECES_LEN %d" % len(dec[b"info"][b"pieces"]))
    print("BDECODE_FILES %d" % len(dec[b"info"][b"files"]))
    print("COMMON_ACC %d" % acc)
    print("TIME_BENCODE %.6f" % t_bencode)
    print("TIME_BDECODE %.6f" % t_bdecode)
    print("TIME_COMMON %.6f" % t_common)


if __name__ == "__main__":
    main()
