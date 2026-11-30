# -*- coding: utf-8 -*-
"""造 4 条示例订单写进新库（默认 data/app.db，可重复执行，先清空 orders 表）"""
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import delete  # noqa: E402

from app.db import Order, SessionLocal, init_db  # noqa: E402

ORDERS = [
    # order_id, user_id, 状态, 承运商, 运单号, 金额, 创建于几天前, 退款状态
    ("SF1234567890", "u1001", "运输中", "顺丰速运", "SF1234567890", 199.0, 1, "无"),
    ("SF9876543210", "u1002", "已签收", "中通快递", "ZT7788990011", 89.9, 3, "无"),
    ("202401150001", "u1003", "待发货", "圆通速递", "-", 45.5, 0, "无"),
    ("SF5555666677", "u1004", "已完成", "顺丰速运", "SF5555666677", 129.0, 20, "无"),
]


def main():
    init_db()
    now = datetime.now()
    with SessionLocal() as db:
        db.execute(delete(Order))
        for oid, uid, st, ca, tn, amt, days, rs in ORDERS:
            db.add(Order(
                order_id=oid, user_id=uid, status=st, carrier=ca, tracking_no=tn,
                amount=amt, refund_state=rs, created_at=now - timedelta(days=days),
            ))
        db.commit()
        n = db.query(Order).count()
    print(f"app.db 就绪：{n} 条订单")
    for oid, *_ in ORDERS:
        print(" ", oid)


if __name__ == "__main__":
    main()
