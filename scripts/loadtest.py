# -*- coding: utf-8 -*-
"""并发压测：--n 总请求数 / --duration 持续秒数，--c 并发数。只问 FAQ 类问题，避免每次都走工具链。

用法：
    python scripts/loadtest.py --n 40 --c 5
    python scripts/loadtest.py --duration 30 --c 5 --base http://127.0.0.1:8099
"""
import argparse
import json
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = "http://127.0.0.1:8099"
QUESTIONS = ["退款多久到账", "发什么快递", "怎么开发票", "会员有什么权益", "多久发货"]

lock = threading.Lock()
lat = []
codes = []


def one(i: int, base: str = BASE):
    sid = f"load-{i % 20}"
    body = json.dumps({"session_id": sid, "message": QUESTIONS[i % len(QUESTIONS)]}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(base + "/chat", data=body,
                                 headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            codes.append(r.status)
            r.read()
    except urllib.error.HTTPError as e:
        codes.append(e.code)
    except Exception:
        codes.append(0)
    with lock:
        lat.append(int((time.time() - t0) * 1000))


def _worker_fixed(i: int, base: str):
    one(i, base)


def _worker_duration(idx: int, deadline: float, base: str):
    """每个线程在时间窗内循环发请求，序号全局递增以轮换 session/问题"""
    i = idx
    while time.time() < deadline:
        one(i, base)
        i += 5


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=40, help="总请求数（未给 --duration 时生效）")
    ap.add_argument("--c", type=int, default=5, help="并发数")
    ap.add_argument("--duration", type=float, default=0, help="按时间压测，单位秒；给定时忽略 --n")
    ap.add_argument("--base", default=BASE, help="服务地址")
    a = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=a.c) as pool:
        if a.duration > 0:
            deadline = t0 + a.duration
            list(pool.map(lambda i: _worker_duration(i, deadline, a.base), range(a.c)))
        else:
            list(pool.map(lambda i: _worker_fixed(i, a.base), range(a.n)))
    dur = time.time() - t0
    total = len(codes)
    ok = sum(1 for c in codes if c == 200)
    lat_sorted = sorted(lat)

    def pct(p):
        return lat_sorted[min(len(lat_sorted) - 1, int(len(lat_sorted) * p))]

    print(f"请求 {total} 条 / 并发 {a.c} / 用时 {dur:.1f}s / 吞吐 {total/dur:.2f} req/s")
    print(f"成功 {ok} / 失败 {total-ok}（状态码分布 {dict((c, codes.count(c)) for c in set(codes))}）")
    print(f"P50 {pct(0.5)}ms / P95 {pct(0.95)}ms / 最大 {lat_sorted[-1]}ms / 均值 {int(statistics.mean(lat))}ms")


if __name__ == "__main__":
    main()
