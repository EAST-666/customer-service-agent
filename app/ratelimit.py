# -*- coding: utf-8 -*-
"""分布式令牌桶限流（Redis + Lua 原子执行），Redis 不可用时降级到进程内存。

参数沿用旧配置：桶容量 = CS_RATE_LIMIT（20），补充速率 = 20 / CS_RATE_WINDOW（60s），
即长期平均 20 次/分钟、允许 20 次的瞬时突发。

为什么用令牌桶：旧实现是「进程内 deque 滑动窗口」，多进程各算各的；
令牌桶只要把 tokens/ts 放进 Redis 的一个 hash，用 Lua 原子地「补充→扣减→写回」，
任意进程/任意副本看到的是同一个桶，第 21 个并发请求必然被拒。
"""
import threading
import time

import redis

from .config import RATE_LIMIT, RATE_PREFIX, RATE_WINDOW, REDIS_RETRY_SEC, REDIS_TIMEOUT, REDIS_URL

# KEYS[1] = 桶 key；ARGV = capacity, rate(每秒令牌), ttl(秒)
# 时间用 Redis 自己的 TIME，避免多机时钟漂移。
_LUA = """
local key = KEYS[1]
local capacity = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])
local ttl = tonumber(ARGV[3])
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
local data = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(data[1])
local ts = tonumber(data[2])
if tokens == nil then tokens = capacity end
if ts == nil then ts = now end
local delta = now - ts
if delta > 0 then
  tokens = math.min(capacity, tokens + delta * rate)
end
local allowed = 0
if tokens >= 1 then
  tokens = tokens - 1
  allowed = 1
end
redis.call('HSET', key, 'tokens', string.format('%.6f', tokens), 'ts', string.format('%.6f', now))
redis.call('EXPIRE', key, ttl)
return allowed
"""


class _MemoryBucket:
    """进程内令牌桶（降级用），语义与 Redis 版一致"""

    def __init__(self, capacity: int, window: int):
        self.capacity = float(capacity)
        self.rate = self.capacity / float(window)
        self.data: dict[str, list[float]] = {}
        self.lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.time()
        with self.lock:
            tokens, ts = self.data.get(key, (self.capacity, now))
            tokens = min(self.capacity, tokens + max(0.0, now - ts) * self.rate)
            if tokens >= 1:
                tokens -= 1
                ok = True
            else:
                ok = False
            self.data[key] = [tokens, now]
            return ok

    def peek(self, key: str) -> dict:
        now = time.time()
        with self.lock:
            tokens, ts = self.data.get(key, (self.capacity, now))
            tokens = min(self.capacity, tokens + max(0.0, now - ts) * self.rate)
            return {"tokens": round(tokens, 3), "ts": ts}


class TokenBucketLimiter:
    def __init__(self, capacity: int = RATE_LIMIT, window: int = RATE_WINDOW,
                 url: str = REDIS_URL, prefix: str = RATE_PREFIX):
        self.capacity = capacity
        self.window = window
        self.rate = capacity / float(window)
        self.ttl = int(window * 2) + 1
        self.url = url
        self.prefix = prefix
        self.backend = "memory"
        self._client = None
        self._script = None
        self._next_try = 0.0
        self._mem = _MemoryBucket(capacity, window)
        self._connect()

    # ---------- 连接 / 降级 ----------
    def _connect(self) -> bool:
        try:
            client = redis.Redis.from_url(
                self.url,
                decode_responses=True,
                protocol=2,
                socket_connect_timeout=REDIS_TIMEOUT,
                socket_timeout=max(2.0, REDIS_TIMEOUT * 2),
            )
            client.ping()
            self._client = client
            self._script = client.register_script(_LUA)
            self.backend = "redis"
            return True
        except Exception:  # noqa: BLE001
            self._client = None
            self._script = None
            self.backend = "memory"
            return False

    def _redis(self):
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
        self._script = None
        self.backend = "memory"
        self._next_try = time.time() + REDIS_RETRY_SEC
        if exc is not None:
            try:
                from .obs import log_event

                log_event("ratelimit_degraded", level="warning", error=f"{type(exc).__name__}: {exc}")
            except Exception:  # noqa: BLE001
                pass

    # ---------- 对外的两个动作 ----------
    def allow(self, key: str) -> bool:
        client = self._redis()
        if client is not None and self._script is not None:
            try:
                got = self._script(keys=[self.prefix + key], args=[self.capacity, self.rate, self.ttl])
                return bool(int(got))
            except redis.RedisError as exc:
                self._degrade(exc)
        return self._mem.allow(key)

    def peek(self, key: str) -> dict:
        """调试/验证用：桶里还剩多少令牌"""
        client = self._redis()
        if client is not None:
            try:
                raw = client.hgetall(self.prefix + key)
                if raw:
                    return {
                        "backend": "redis",
                        "tokens": round(float(raw.get("tokens", self.capacity)), 3),
                        "ttl": client.ttl(self.prefix + key),
                    }
                return {"backend": "redis", "tokens": self.capacity, "ttl": -1}
            except redis.RedisError as exc:
                self._degrade(exc)
        info = self._mem.peek(key)
        info["backend"] = "memory"
        return info
