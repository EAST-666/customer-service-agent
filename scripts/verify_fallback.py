# -*- coding: utf-8 -*-
"""验证 Redis 不可用时的降级：把 CS_REDIS_URL 指向一个没开的端口，
服务必须照常对话、会话落到进程内内存、限流仍在（内存令牌桶）。"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
PORT = 8094
BASE = f"http://127.0.0.1:{PORT}"
LOG = ROOT / "logs" / "verify_fallback.txt"
PY = sys.executable


def log(msg=""):
    line = str(msg)
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def main():
    LOG.unlink(missing_ok=True)
    log(f"== Redis 降级验证 {time.strftime('%Y-%m-%d %H:%M:%S')} ==")
    log("把 CS_REDIS_URL 指向 redis://127.0.0.1:6390/0（该端口没开），模拟 Redis 挂掉")
    out = open(ROOT / "logs" / "verify_fallback_server.log", "a", encoding="utf-8")
    p = subprocess.Popen(
        [PY, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=str(ROOT), stdout=out, stderr=subprocess.STDOUT,
        env={**os.environ, "PYTHONIOENCODING": "utf-8",
             "CS_REDIS_URL": "redis://127.0.0.1:6390/0", "CS_MOCK_LLM": "1"},
    )
    try:
        for _ in range(120):
            try:
                h = requests.get(BASE + "/health", timeout=1).json()
                break
            except requests.RequestException:
                time.sleep(0.25)
        log(f"    /health → {json.dumps(h, ensure_ascii=False)}")
        sid = f"fb-{int(time.time())}"
        r = requests.post(BASE + "/chat", json={"session_id": sid, "message": "我的订单 SF1234567890 到哪了"}, timeout=30)
        log(f"    /chat → {r.status_code}：{r.json().get('answer', '')[:60]}")
        s = requests.get(f"{BASE}/session/{sid}", timeout=5).json()
        log(f"    /session → backend={s['backend']} key={s['key']} turns={s['turns']}")

        codes = []
        for _ in range(21):  # 该 session 已经用掉 1 个额度，这里再打 21 次，第 21 次应 429
            codes.append(requests.post(BASE + "/chat", json={"session_id": sid, "message": "hi"}, timeout=30).status_code)
        log(f"    连续 21 次（已用 1 次额度，容量 20）→ 200={codes.count(200)} 429={codes.count(429)} 其它={[c for c in codes if c not in (200, 429)]}")
        ok = (h.get("redis") == "memory" and h.get("ratelimit") == "memory"
              and s["backend"] == "memory" and r.status_code == 200
              and codes.count(429) >= 1 and codes[-1] == 429)
        log("\n结论：" + ("PASS Redis 不可用 → 会话与限流都降级到进程内存，服务不中断" if ok else "FAIL"))
        return 0 if ok else 1
    finally:
        p.terminate()
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()


if __name__ == "__main__":
    sys.exit(main())
