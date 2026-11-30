# -*- coding: utf-8 -*-
"""结构化日志：一行一个 JSON，追加写 logs/app.jsonl

字段约定（尽量保持和旧版一致，便于已有日志分析脚本继续用）：
    ts / event / level / request_id / sid / q / a / hits / tools /
    latency_ms / wall_ms / in_tokens / out_tokens / error ...

event 取值：chat / rate_limited / chat_error / tool_call / ticket_created / refund_created
"""
import json
import threading
from datetime import datetime

from .config import LOG_PATH

_lock = threading.Lock()


def log_event(event: str, level: str = "info", **fields):
    row = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "event": event,
        "level": level,
    }
    row.update(fields)
    line = json.dumps(row, ensure_ascii=False, default=str)
    with _lock:
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    return row
