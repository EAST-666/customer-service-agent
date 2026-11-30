# -*- coding: utf-8 -*-
"""可观测性：prometheus_client 指标 + 滚动窗口统计

/metrics 是 Prometheus 文本格式（Counter / Histogram / Gauge）：
  cs_requests_total{path,status}      请求数（按状态码）
  cs_errors_total{kind}               5xx 错误数
  cs_rate_limited_total               被限流拒绝数
  cs_inflight_requests                正在处理的 /chat 数
  cs_request_latency_seconds          Histogram，/chat 端到端耗时（可算 histogram_quantile）
  cs_model_latency_seconds            Histogram，模型调用耗时
  cs_llm_tokens_total{direction}      模型 token 数
  cs_tool_calls_total{tool}           工具调用次数
  cs_qps                              最近 10 秒 QPS（Gauge，抓取时计算）
  cs_p50_latency_seconds              P50（Gauge）
  cs_p95_latency_seconds              P95（Gauge）
  cs_error_rate                       最近 60 秒 5xx 错误率（Gauge）
  cs_redis_up{x}                      Redis 可用性（1/0），按会话/限流两个组件标
"""
import threading
import time
from collections import deque

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    REGISTRY,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

from .config import ERROR_WINDOW, QPS_WINDOW

REQUESTS = Counter("cs_requests_total", "HTTP 请求数", ["path", "status"])
ERRORS = Counter("cs_errors_total", "服务端 5xx 错误数", ["kind"])
RATE_LIMITED = Counter("cs_rate_limited_total", "被令牌桶限流拒绝的请求数")
INFLIGHT = Gauge("cs_inflight_requests", "正在处理的 /chat 请求数")
LATENCY = Histogram(
    "cs_request_latency_seconds",
    "/chat 端到端耗时",
    buckets=(0.05, 0.1, 0.2, 0.3, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 5.0, 8.0, 13.0),
)
MODEL_LATENCY = Histogram(
    "cs_model_latency_seconds",
    "一次模型调用（含工具轮次）的耗时",
    buckets=(0.1, 0.2, 0.4, 0.8, 1.2, 2.0, 3.0, 5.0, 8.0, 13.0, 30.0),
)
TOKENS = Counter("cs_llm_tokens_total", "模型 token 使用量", ["direction"])
TOOL_CALLS = Counter("cs_tool_calls_total", "工具调用次数", ["tool"])

QPS = Gauge("cs_qps", "最近窗口内的 QPS")
P50 = Gauge("cs_p50_latency_seconds", "/chat 延迟 P50")
P95 = Gauge("cs_p95_latency_seconds", "/chat 延迟 P95")
MAX_MS = Gauge("cs_max_latency_seconds", "/chat 延迟最大值")
ERROR_RATE = Gauge("cs_error_rate", "最近窗口内 5xx 错误率")
REDIS_UP = Gauge("cs_redis_up", "Redis 组件可用性（1/0）", ["component"])

_lock = threading.Lock()
_events: deque[tuple[float, int, float]] = deque(maxlen=20000)  # (ts, status, seconds)
_tool_counts: dict[str, int] = {}
_tokens = {"in": 0, "out": 0}
_total = 0
_errors = 0
_rate_limited = 0


def observe(path: str, status: int, seconds: float):
    global _total, _errors
    REQUESTS.labels(path=path, status=str(status)).inc()
    with _lock:
        _total += 1
        if status >= 500:
            _errors += 1
        if status != 429:  # 429 没有进模型，不代表服务慢
            _events.append((time.time(), status, seconds))
            LATENCY.observe(seconds)


def observe_model(seconds: float, tokens_in: int = 0, tokens_out: int = 0):
    MODEL_LATENCY.observe(seconds)
    if tokens_in or tokens_out:
        TOKENS.labels(direction="in").inc(tokens_in)
        TOKENS.labels(direction="out").inc(tokens_out)
    with _lock:
        _tokens["in"] += tokens_in
        _tokens["out"] += tokens_out


def count_tool(name: str):
    TOOL_CALLS.labels(tool=name).inc()
    with _lock:
        _tool_counts[name] = _tool_counts.get(name, 0) + 1


def count_rate_limited(reason: str = "token_bucket"):
    global _rate_limited
    RATE_LIMITED.inc()
    with _lock:
        _rate_limited += 1


def set_redis_up(session_backend: str, limiter_backend: str):
    REDIS_UP.labels(component="session").set(1 if session_backend == "redis" else 0)
    REDIS_UP.labels(component="ratelimit").set(1 if limiter_backend == "redis" else 0)


def _pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    values = sorted(values)
    idx = min(len(values) - 1, int(round(len(values) * p)) - 1)
    return values[max(0, idx)]


def _window_stats():
    now = time.time()
    with _lock:
        recent_qps = [e for e in _events if now - e[0] <= QPS_WINDOW]
        recent_err = [e for e in _events if now - e[0] <= ERROR_WINDOW]
        lat = [e[2] for e in _events]
        total, errors, rl = _total, _errors, _rate_limited
        tools = dict(_tool_counts)
        tokens = dict(_tokens)
    qps = len(recent_qps) / QPS_WINDOW if QPS_WINDOW else 0.0
    err_rate = (sum(1 for e in recent_err if e[1] >= 500) / len(recent_err)) if recent_err else 0.0
    return {
        "qps": round(qps, 3),
        "error_rate": round(err_rate, 4),
        "p50_ms": round(_pct(lat, 0.50) * 1000, 1),
        "p95_ms": round(_pct(lat, 0.95) * 1000, 1),
        "max_ms": round(max(lat) * 1000, 1) if lat else 0.0,
        "avg_ms": round(sum(lat) / len(lat) * 1000, 1) if lat else 0.0,
        "requests": total,
        "errors": errors,
        "rate_limited": rl,
        "tool_calls": tools,
        "tokens_in": tokens["in"],
        "tokens_out": tokens["out"],
        "window_samples": len(lat),
    }


def stats() -> dict:
    return _window_stats()


def render() -> tuple[bytes, str]:
    s = _window_stats()
    QPS.set(s["qps"])
    ERROR_RATE.set(s["error_rate"])
    P50.set(s["p50_ms"] / 1000.0)
    P95.set(s["p95_ms"] / 1000.0)
    MAX_MS.set(s["max_ms"] / 1000.0)
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST
