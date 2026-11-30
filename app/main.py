# -*- coding: utf-8 -*-
"""HTTP 服务：/chat /health /metrics /stats /tickets /session/{sid}"""
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from .config import LOG_PATH, MODEL, TOP_K
from .db import SessionLocal, Ticket, db_healthy, init_db
from .kb import FAQIndex
from .llm import chat
from .metrics import (
    ERRORS,
    INFLIGHT,
    count_rate_limited,
    count_tool,
    observe,
    observe_model,
    set_redis_up,
    render,
    stats as metrics_stats,
)
from .obs import log_event
from .ratelimit import TokenBucketLimiter
from .session import SessionStore

STARTED_AT = time.time()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    log_event("startup", model=MODEL, redis_session=sessions.backend,
              redis_ratelimit=limiter.backend, db="ok" if db_healthy() else "error")
    yield
    log_event("shutdown")


app = FastAPI(title="客服 Agent 服务", version="2.0", lifespan=lifespan)
kb = FAQIndex()
sessions = SessionStore()
limiter = TokenBucketLimiter()

_db_cache = {"ts": 0.0, "ok": True}


class ChatIn(BaseModel):
    session_id: str = Field(min_length=1, max_length=64)
    message: str = Field(min_length=1, max_length=500)


def _db_ok() -> bool:
    now = time.time()
    if now - _db_cache["ts"] > 5:
        _db_cache["ok"] = db_healthy()
        _db_cache["ts"] = now
    return _db_cache["ok"]


@app.middleware("http")
async def inflight_middleware(request: Request, call_next):
    is_chat = request.url.path == "/chat"
    if is_chat:
        INFLIGHT.inc()
    try:
        return await call_next(request)
    finally:
        if is_chat:
            INFLIGHT.dec()


@app.get("/health")
def health():
    return {
        "ok": True,
        "faq": len(kb.items),
        "redis": sessions.backend,
        "ratelimit": limiter.backend,
        "db": "ok" if _db_ok() else "error",
        "uptime_s": int(time.time() - STARTED_AT),
        "ts": datetime.now().isoformat(timespec="seconds"),
    }


@app.post("/chat")
def chat_endpoint(body: ChatIn):
    wall0 = time.perf_counter()
    request_id = uuid.uuid4().hex[:12]

    if not limiter.allow(body.session_id):
        wall = time.perf_counter() - wall0
        count_rate_limited("token_bucket")
        observe("/chat", 429, wall)
        log_event("rate_limited", level="warning", request_id=request_id, sid=body.session_id,
                  backend=limiter.backend, bucket=limiter.peek(body.session_id))
        raise HTTPException(status_code=429, detail="请求太频繁，请稍后再试")

    s = sessions.get(body.session_id)
    history = list(s["history"])
    hits = kb.search(body.message, TOP_K)

    try:
        answer, tools_log, meta = chat(body.session_id, history, body.message, hits)
    except Exception as e:  # noqa: BLE001
        wall = time.perf_counter() - wall0
        ERRORS.labels(kind="chat").inc()
        observe("/chat", 500, wall)
        log_event("chat_error", level="error", request_id=request_id, sid=body.session_id,
                  q=body.message, error=f"{type(e).__name__}: {e}",
                  wall_ms=int(wall * 1000))
        raise HTTPException(status_code=500, detail=f"服务异常：{type(e).__name__}") from e

    sessions.add_turn(body.session_id, body.message, answer)

    wall = time.perf_counter() - wall0
    observe("/chat", 200, wall)
    observe_model(meta["latency_ms"] / 1000.0, meta.get("in_tokens", 0), meta.get("out_tokens", 0))
    for t in tools_log:
        count_tool(t["name"])

    log_event(
        "chat", request_id=request_id, sid=body.session_id, q=body.message, a=answer,
        hits=[h["id"] for h in hits], tools=[t["name"] for t in tools_log],
        latency_ms=meta["latency_ms"], wall_ms=int(wall * 1000),
        in_tokens=meta.get("in_tokens", 0), out_tokens=meta.get("out_tokens", 0),
    )
    return {
        "answer": answer, "session_id": body.session_id, "request_id": request_id,
        "sources": [{"id": h["id"], "q": h["q"]} for h in hits],
        "tools": [t["name"] for t in tools_log],
        "latency_ms": meta["latency_ms"],
    }


@app.get("/metrics")
def metrics():
    set_redis_up(sessions.backend, limiter.backend)
    body, media_type = render()
    return Response(content=body, media_type=media_type)


@app.get("/stats")
def stats():
    data = metrics_stats()
    data.update({
        "redis": sessions.backend,
        "ratelimit": limiter.backend,
        "db": "ok" if _db_ok() else "error",
        "uptime_s": int(time.time() - STARTED_AT),
    })
    return data


@app.get("/tickets")
def tickets(limit: int = 100):
    with SessionLocal() as db:
        rows = db.execute(
            select(Ticket).order_by(Ticket.created_at.desc()).limit(max(1, min(limit, 500)))
        ).scalars().all()
        items = [r.to_dict() for r in rows]
    return {"items": items, "count": len(items)}


@app.get("/session/{sid}")
def session_debug(sid: str):
    """调试/验证用：会话落点（redis/memory）、剩余 TTL、历史条数"""
    snap = sessions.snapshot(sid)
    sess = snap.get("session") or {}
    return {
        "backend": snap["backend"], "key": snap["key"], "ttl": snap["ttl"],
        "turns": sess.get("turns", 0), "history_len": len(sess.get("history", [])),
        "history": [{"role": m["role"], "content": m["content"]} for m in sess.get("history", [])],
    }
