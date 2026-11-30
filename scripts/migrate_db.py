# -*- coding: utf-8 -*-
"""一次性迁移：旧 sqlite(data/orders.db) + data/tickets.json → 新库（默认 data/app.db）

可重复执行（按主键 merge，已存在的覆盖，不产生重复行）。
旧库没有 user_id 字段，迁移后 user_id 留空（不编造归属）。
"""
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import APP_DB_PATH, DATABASE_URL, TICKETS_PATH  # noqa: E402
from app.db import Order, SessionLocal, Ticket, init_db  # noqa: E402

LEGACY_ORDERS_DB = ROOT / "data" / "orders.db"


def migrate_orders(db) -> int:
    if not LEGACY_ORDERS_DB.exists():
        print(f"[skip] 旧订单库不存在：{LEGACY_ORDERS_DB}")
        return 0
    n = 0
    with sqlite3.connect(LEGACY_ORDERS_DB) as c:
        for oid, status, carrier, tracking_no, amount, created_ts, refund_state in c.execute(
            "SELECT order_id, status, carrier, tracking_no, amount, created_ts, refund_state FROM orders"
        ):
            created_at = datetime.fromtimestamp(created_ts) if created_ts else datetime.now()
            db.merge(Order(
                order_id=oid, user_id=None, status=status, carrier=carrier or "",
                tracking_no=tracking_no or "-", amount=float(amount or 0),
                refund_state=refund_state or "无", created_at=created_at,
            ))
            n += 1
    return n


def migrate_tickets(db) -> int:
    if not TICKETS_PATH.exists():
        print(f"[skip] 旧工单文件不存在：{TICKETS_PATH}")
        return 0
    items = json.loads(TICKETS_PATH.read_text(encoding="utf-8"))
    n = 0
    for it in items:
        try:
            created_at = datetime.strptime(it["at"], "%Y-%m-%d %H:%M:%S")
        except (KeyError, ValueError):
            created_at = datetime.now()
        db.merge(Ticket(
            ticket_no=it["ticket_no"], session_id=it.get("session_id", ""),
            order_id=it.get("order_id"), reason=it.get("reason", ""),
            summary=it.get("summary", ""), status=it.get("status", "待接单"),
            created_at=created_at,
        ))
        n += 1
    return n


def main():
    init_db()
    print(f"目标库：{DATABASE_URL}")
    print(f"        （sqlite 文件：{APP_DB_PATH}）")
    with SessionLocal() as db:
        no = migrate_orders(db)
        db.commit()
        nt = migrate_tickets(db)
        db.commit()
    from sqlalchemy import func, select
    with SessionLocal() as db:
        total_o = db.execute(select(func.count()).select_from(Order)).scalar()
        total_t = db.execute(select(func.count()).select_from(Ticket)).scalar()
    print(f"迁移完成：订单 {no} 条（库内 {total_o}），工单 {nt} 条（库内 {total_t}）")


if __name__ == "__main__":
    main()
