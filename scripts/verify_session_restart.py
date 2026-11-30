# -*- coding: utf-8 -*-
"""证明「会话在 Redis 里，服务重启后仍连续」。

流程：起服务 A → 对话 1 轮 → 杀进程 → 起服务 B（新 PID）→ 读 /session 看历史还在
→ 继续追问 1 轮 → 再读 /session 看历史叠加。Redis 不可用时本脚本会如实报错（不降级通过）。
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
SID = f"restart-demo-{int(time.time())}"
PORT = int(os.environ.get("VERIFY_PORT", "8097"))
BASE = f"http://127.0.0.1:{PORT}"
LOG = ROOT / "logs" / "verify_session_restart.log"
PY = sys.executable


def log(msg=""):
    line = str(msg)
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def start():
    out = open(ROOT / "logs" / "verify_session_server.log", "a", encoding="utf-8")
    p = subprocess.Popen(
        [PY, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=str(ROOT), stdout=out, stderr=subprocess.STDOUT,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    for _ in range(120):
        try:
            r = requests.get(BASE + "/health", timeout=1)
            if r.status_code == 200:
                return p, r.json()
        except requests.RequestException:
            pass
        time.sleep(0.25)
    raise RuntimeError("服务没起来")


def stop(p):
    p.terminate()
    try:
        p.wait(timeout=15)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait(timeout=10)


def chat(msg):
    r = requests.post(BASE + "/chat", json={"session_id": SID, "message": msg}, timeout=120)
    r.raise_for_status()
    return r.json()


def snap():
    return requests.get(f"{BASE}/session/{SID}", timeout=10).json()


def redis_ttl():
    try:
        import redis
        from app.config import REDIS_URL, SESSION_PREFIX
        c = redis.Redis.from_url(REDIS_URL, decode_responses=True, protocol=2, socket_timeout=1)
        key = SESSION_PREFIX + SID
        return key, c.exists(key), c.ttl(key), c.type(key)
    except Exception as e:  # noqa: BLE001
        return None, None, None, f"redis 不可用：{e}"


def main():
    if LOG.exists():
        LOG.unlink()
    log(f"== 会话重启连续性验证 {time.strftime('%Y-%m-%d %H:%M:%S')}，sid={SID} ==")

    log("\n[1] 第一次起服务")
    p, health = start()
    pid1 = p.pid
    log(f"    PID={pid1} health={json.dumps(health, ensure_ascii=False)}")
    if health.get("redis") != "redis":
        log("    !! 会话后端不是 redis，按 Redis 不可用处理，验证失败")
        stop(p)
        return 1

    r1 = chat("我的订单 SF1234567890 到哪了")
    log(f"\n[2] 第 1 轮对话：{r1['answer'][:60]}...（latency {r1['latency_ms']}ms）")
    s1 = snap()
    log(f"    /session → backend={s1['backend']} key={s1['key']} ttl={s1['ttl']}s turns={s1['turns']} history_len={s1['history_len']}")
    key, exists, ttl, typ = redis_ttl()
    log(f"    redis EXISTS({key})={exists} TTL={ttl}s type={typ}")

    log("\n[3] 杀掉进程（模拟重启）")
    stop(p)
    log(f"    PID {pid1} 已退出，端口释放")
    time.sleep(0.5)

    log("\n[4] 重新起服务（新进程）")
    p2, health2 = start()
    pid2 = p2.pid
    log(f"    PID={pid2}（与旧 PID 不同：{pid1 != pid2}）health.redis={health2.get('redis')}")

    s2 = snap()
    log(f"    重启后 /session → backend={s2['backend']} turns={s2['turns']} history_len={s2['history_len']}")
    for m in s2["history"]:
        log(f"      - {m['role']}: {m['content'][:50]}")

    r2 = chat("那退款多久到账")
    log(f"\n[5] 第 2 轮对话（跨进程续聊）：{r2['answer'][:60]}...（latency {r2['latency_ms']}ms）")
    s3 = snap()
    log(f"    最终 /session → turns={s3['turns']} history_len={s3['history_len']}")

    ok = (
        s2["history_len"] == 2 and s3["history_len"] == 4
        and s3["turns"] == 2 and pid1 != pid2
        and r1["answer"] and r2["answer"]
    )
    log("\n结论：" + ("PASS 会话在 Redis，重启后历史完整连续" if ok else "FAIL 重启后历史丢失"))
    stop(p2)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
