# -*- coding: utf-8 -*-
"""证明限流是「Redis 跨进程共享」的：两个 uvicorn 进程共用同一个 Redis 桶。

A 组（快）：CS_MOCK_LLM=1，容量 20 —— 两个客户端并发 20 个请求，全部 200；紧接着
   第 21、22 个请求打到两个不同进程，都必须 429。
B 组（真）：真实模型、CS_RATE_LIMIT=4 —— 两个进程各发 2 个（共 4 个 200），
   第 5、6 个分别打两个进程，都必须 429。
"""
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
LOG = ROOT / "logs" / "verify_rate_limit.txt"
PY = sys.executable
P1, P2 = 8095, 8096
B1, B2 = f"http://127.0.0.1:{P1}", f"http://127.0.0.1:{P2}"
procses = []


def log(msg=""):
    line = str(msg)
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def start(port, extra_env, tag):
    out = open(ROOT / "logs" / f"verify_rl_server_{tag}.log", "a", encoding="utf-8")
    p = subprocess.Popen(
        [PY, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT), stdout=out, stderr=subprocess.STDOUT,
        env={**os.environ, "PYTHONIOENCODING": "utf-8", **extra_env},
    )
    procses.append(p)
    for _ in range(120):
        try:
            if requests.get(f"http://127.0.0.1:{port}/health", timeout=1).status_code == 200:
                return p
        except requests.RequestException:
            pass
        time.sleep(0.25)
    raise RuntimeError(f"服务 {port} 没起来")


def stop_all():
    for p in procses:
        if p.poll() is None:
            p.terminate()
    for p in procses:
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()


def post(base, sid, msg="测试限流"):
    try:
        r = requests.post(base + "/chat", json={"session_id": sid, "message": msg}, timeout=60)
        return r.status_code
    except requests.RequestException as e:
        return f"ERR {type(e).__name__}"


def run_parallel(sid, n, bases):
    with ThreadPoolExecutor(max_workers=n) as ex:
        futs = [ex.submit(post, bases[i % len(bases)], sid) for i in range(n)]
        return [f.result() for f in futs]


def redis_bucket(sid):
    try:
        import redis
        from app.config import RATE_PREFIX, REDIS_URL
        c = redis.Redis.from_url(REDIS_URL, decode_responses=True, protocol=2, socket_timeout=1)
        k = RATE_PREFIX + sid
        return k, c.exists(k), c.hgetall(k), c.ttl(k)
    except Exception as e:  # noqa: BLE001
        return None, None, str(e), None


def main():
    LOG.unlink(missing_ok=True)
    ok = True
    log(f"== 跨进程限流验证 {time.strftime('%Y-%m-%d %H:%M:%S')} ==")

    log("\n【A 组】mock 模型、容量 20，两个 uvicorn 进程共享 Redis")
    start(P1, {"CS_MOCK_LLM": "1", "CS_RATE_LIMIT": "20", "CS_RATE_WINDOW": "60"}, "a1")
    start(P2, {"CS_MOCK_LLM": "1", "CS_RATE_LIMIT": "20", "CS_RATE_WINDOW": "60"}, "a2")
    sid_a = f"rl-mock-{int(time.time())}"
    codes = run_parallel(sid_a, 20, [B1, B2])
    c200 = codes.count(200)
    log(f"    20 个并发（10 打 {P1}、10 打 {P2}）→ 200={c200} 其它={[c for c in codes if c != 200]}")
    k, exists, fields, ttl = redis_bucket(sid_a)
    log(f"    Redis 桶 {k} EXISTS={exists} keys={list(fields) if isinstance(fields, dict) else fields} TTL={ttl}s（证明两个进程读写同一个 key）")
    c21 = post(B1, sid_a)
    c22 = post(B2, sid_a)
    log(f"    第 21 个打到 {P1} → {c21}；第 22 个打到 {P2} → {c22}")
    a_ok = (c200 == 20 and c21 == 429 and c22 == 429)
    log(f"    A 组结论：{'PASS' if a_ok else 'FAIL'}（20 放行 + 跨进程第 21 次起 429）")
    ok = ok and a_ok
    stop_all()
    procses.clear()
    time.sleep(1)

    log("\n【B 组】真实模型、容量 4（CS_RATE_LIMIT=4），两个进程共享 Redis")
    start(P1, {"CS_RATE_LIMIT": "4", "CS_RATE_WINDOW": "60"}, "b1")
    start(P2, {"CS_RATE_LIMIT": "4", "CS_RATE_WINDOW": "60"}, "b2")
    sid_b = f"rl-real-{int(time.time())}"
    seq = []
    for base in (B1, B1, B2, B2):
        r = requests.post(base + "/chat", json={"session_id": sid_b, "message": "我的订单 SF1234567890 到哪了"}, timeout=120)
        seq.append(r.status_code)
        log(f"    {base} → {r.status_code}：{(r.json().get('answer','')[:40] if r.status_code == 200 else r.text[:60])}")
    c5 = post(B1, sid_b)
    c6 = post(B2, sid_b)
    log(f"    第 5 个打到 {P1} → {c5}；第 6 个打到 {P2} → {c6}")
    b_ok = seq == [200, 200, 200, 200] and c5 == 429 and c6 == 429
    log(f"    B 组结论：{'PASS' if b_ok else 'FAIL'}（4 个真模型请求全 200，两个进程各收到 429）")
    ok = ok and b_ok
    stop_all()

    # 清理验证用桶
    try:
        import redis
        from app.config import RATE_PREFIX, REDIS_URL
        c = redis.Redis.from_url(REDIS_URL, decode_responses=True, protocol=2, socket_timeout=1)
        c.delete(RATE_PREFIX + sid_a, RATE_PREFIX + sid_b)
    except Exception:  # noqa: BLE001
        pass

    log("\n总结论：" + ("PASS 限流跨进程共享（Redis 令牌桶）" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        stop_all()
