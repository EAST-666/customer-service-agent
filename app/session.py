# -*- coding: utf-8 -*-
"""会话状态：Redis 优先（key 前缀 cs:sess:，带 TTL），Redis 不可用时降级到进程内存。

为什么换 Redis：旧版把 sessions.json 整个读进内存、每条对话全量写盘，只能单进程；
多副本/重启都会丢在途会话。现在每个 session 一个 key，读改写走 WATCH/MULTI，
服务重启后会话仍在（只要 TTL 没过期），多进程共享同一份。
"""
import json
import threading
import time

import redis

from .config import (
    HISTORY_KEEP,
    REDIS_RETRY_SEC,
    REDIS_TIMEOUT,
    REDIS_URL,
    SESSION_PREFIX,
    SESSION_TTL,
)


def _new_session() -> dict:
    return {"history": [], "pending": None, "turns": 0, "created": time.time()}


def _trim(s: dict) -> dict:
    s["history"] = s["history"][-HISTORY_KEEP:]
    return s


class SessionStore:
    def __init__(self, url: str = REDIS_URL, ttl: int = SESSION_TTL, prefix: str = SESSION_PREFIX):
        self.url = url
        self.ttl = ttl
        self.prefix = prefix
        self.backend = "memory"
        self._client = None
        self._next_try = 0.0
        self._mem: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._connect()

    # ---------- 连接 / 降级 ----------
    def _connect(self) -> bool:
        try:
            client = redis.Redis.from_url(
                self.url,
                decode_responses=True,
                protocol=2,  # 老 Redis（5.0）不支持 RESP3 HELLO
                socket_connect_timeout=REDIS_TIMEOUT,
                socket_timeout=max(2.0, REDIS_TIMEOUT * 2),
            )
            client.ping()
            self._client = client
            self.backend = "redis"
            return True
        except Exception:  # noqa: BLE001
            self._client = None
            self.backend = "memory"
            return False

    def _redis(self):
        """返回可用 client；掉线后按 REDIS_RETRY_SEC 重试"""
        if self._client is not None:
            return self._client
        now = time.time()
        if now >= self._next_try:
            self._next_try = now + REDIS_RETRY_SEC
            if self._connect():
                return self._client
        return None

    def _degrade(self, exc: Exception | None = None):
        self._client = None
        self.backend = "memory"
        self._next_try = time.time() + REDIS_RETRY_SEC
        if exc is not None:
            try:
                from .obs import log_event

                log_event("redis_degraded", level="warning", error=f"{type(exc).__name__}: {exc}")
            except Exception:  # noqa: BLE001
                pass

    # ---------- 读 ----------
    def get(self, sid: str) -> dict:
        client = self._redis()
        if client is not None:
            try:
                raw = client.get(self.prefix + sid)
                return json.loads(raw) if raw else _new_session()
            except redis.RedisError as exc:
                self._degrade(exc)
        with self._lock:
            return self._mem.setdefault(sid, _new_session())

    def snapshot(self, sid: str) -> dict:
        """调试用：返回会话内容 + Redis 剩余 TTL"""
        client = self._redis()
        if client is not None:
            try:
                key = self.prefix + sid
                raw = client.get(key)
                return {
                    "backend": "redis",
                    "key": key,
                    "ttl": client.ttl(key),
                    "session": json.loads(raw) if raw else None,
                }
            except redis.RedisError as exc:
                self._degrade(exc)
        with self._lock:
            s = self._mem.get(sid)
        return {"backend": "memory", "key": self.prefix + sid, "ttl": -1, "session": s}

    # ---------- 写 ----------
    def _mutate(self, sid: str, fn) -> dict:
        """原子读改写：WATCH key → 改 → MULTI SET（带 TTL），冲突重试"""
        client = self._redis()
        if client is None:
            with self._lock:
                s = self._mem.setdefault(sid, _new_session())
                fn(s)
                return _trim(s)
        key = self.prefix + sid
        last_exc = None
        for attempt in range(5):
            try:
                with client.pipeline() as pipe:
                    pipe.watch(key)
                    raw = pipe.get(key)
                    s = json.loads(raw) if raw else _new_session()
                    fn(s)
                    _trim(s)
                    pipe.multi()
                    pipe.set(key, json.dumps(s, ensure_ascii=False), ex=self.ttl)
                    pipe.execute()
                    return s
            except redis.WatchError as exc:  # 同一会话并发写，重读再来
                last_exc = exc
                time.sleep(0.005 * (attempt + 1))
            except redis.RedisError as exc:
                self._degrade(exc)
                with self._lock:
                    s = self._mem.setdefault(sid, _new_session())
                    fn(s)
                    return _trim(s)
        raise redis.RedisError(f"session 写冲突重试耗尽：{last_exc}")

    def append(self, sid: str, role: str, content: str):
        def _fn(s):
            s["history"].append({"role": role, "content": content})
            if role == "user":
                s["turns"] = s.get("turns", 0) + 1

        return self._mutate(sid, _fn)

    def add_turn(self, sid: str, user_text: str, answer: str):
        """一轮问答一次写完，少一次 Redis 往返"""

        def _fn(s):
            s["history"].append({"role": "user", "content": user_text})
            s["history"].append({"role": "assistant", "content": answer})
            s["turns"] = s.get("turns", 0) + 1

        return self._mutate(sid, _fn)

    def set_pending(self, sid: str, pending):
        def _fn(s):
            s["pending"] = pending

        return self._mutate(sid, _fn)

    def save(self):
        """Redis 模式每条写完即持久；保留空实现兼容旧调用方"""
        return None
