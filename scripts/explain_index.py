# -*- coding: utf-8 -*-
"""用 EXPLAIN QUERY PLAN(SQLite) / EXPLAIN(MySQL) 佐证索引被查询计划选中。

当前线上库是 SQLite（data/app.db），但只有 4 条订单，小表下 SQLite 可能直接全表扫，
所以脚本分两部分：
  ① 对真实库跑 EXPLAIN（如实打印，选不选索引都照抄）
  ② 用同一套 SQLAlchemy 模型另建一个临时库，灌 5000 订单 / 2000 工单，再 EXPLAIN
     —— 这才是「数据量上来以后索引有没有被用上」的可靠证据
DATABASE_URL 指向 MySQL 时则走 SHOW INDEX + EXPLAIN。
"""
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import DATABASE_URL  # noqa: E402

LOG = ROOT / "logs" / "explain_index.txt"


def log(msg=""):
    line = str(msg)
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def eqp(sqlite_path: str, sql: str, params: tuple = ()):
    c = sqlite3.connect(sqlite_path)
    try:
        rows = c.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    finally:
        c.close()
    return [r[-1] for r in rows]


def show(title: str, details: list):
    log(f"\n-- {title}")
    for d in details:
        log(f"     {d}")


def explain_sqlite(path: str, label: str, with_data_note: str = ""):
    log(f"\n===== {label}（{path}）{with_data_note} =====")
    now = datetime.now()
    cases = [
        ("订单按主键查（order_id = ?）",
         "SELECT * FROM orders WHERE order_id = ?", ("SF1234567890",), "sqlite_autoindex_orders_1"),
        ("订单按用户查（user_id = ?）",
         "SELECT * FROM orders WHERE user_id = ?", ("u1001",), "ix_orders_user_id"),
        ("订单按创建时间范围（created_at >= ?）",
         "SELECT * FROM orders WHERE created_at >= ?", ((now - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"),), "ix_orders_created_at"),
        ("工单按订单号查（order_id = ?）",
         "SELECT * FROM tickets WHERE order_id = ?", ("SF1234567890",), "ix_tickets_order_id"),
        ("工单按创建时间范围（created_at >= ?）",
         "SELECT * FROM tickets WHERE created_at >= ?", ((now - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"),), "ix_tickets_created_at"),
    ]
    verdicts = []
    for title, sql, params, idx in cases:
        details = eqp(path, sql, params)
        show(title, details)
        used = any(idx in d for d in details)
        verdicts.append(used)
        log(f"     索引 {idx} 是否被用上：{'是' if used else '否'}")
    return verdicts


def build_temp_db(dir_path: str) -> str:
    """用真实模型建表 + 灌数据，得到 5000 订单 / 2000 工单的库"""
    from sqlalchemy import create_engine

    from app.db import Base  # noqa: E402

    path = str(Path(dir_path) / "big.db")
    eng = create_engine(f"sqlite:///{path}", future=True)
    Base.metadata.create_all(eng)
    eng.dispose()
    now = datetime.now()
    c = sqlite3.connect(path)
    try:
        c.executemany(
            "INSERT INTO orders (order_id,user_id,status,carrier,tracking_no,amount,refund_state,created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            [(f"SF{i:010d}", f"u{i % 500}", "已完成", "顺丰速运", f"SF{i:010d}", 99.0, "无",
              (now - timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")) for i in range(5000)],
        )
        c.executemany(
            "INSERT INTO tickets (ticket_no,session_id,order_id,reason,summary,status,created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            [(f"H26{i:09d}", f"s{i % 300}", f"SF{i:010d}", "投诉转人工", "压测数据", "待接单",
              (now - timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")) for i in range(2000)],
        )
        c.commit()
    finally:
        c.close()
    return path


def explain_mysql(url):
    from app.db import engine
    with engine.connect() as conn:
        for t in ("orders", "tickets"):
            rows = conn.execute(text(f"SHOW INDEX FROM {t}")).fetchall()
            log(f"\n-- SHOW INDEX FROM {t}：{len(rows)} 行")
            for r in rows:
                log(f"     {r[2]}（列 {r[4]}）")
        cases = [
            ("订单按主键查", "SELECT * FROM orders WHERE order_id = 'SF1234567890'"),
            ("订单按用户查", "SELECT * FROM orders WHERE user_id = 'u1001'"),
            ("工单按创建时间范围", "SELECT * FROM tickets WHERE created_at >= NOW() - INTERVAL 1 DAY"),
        ]
        for title, sql in cases:
            rows = conn.execute(text("EXPLAIN " + sql)).fetchall()
            log(f"\n-- {title}: {sql}")
            for r in rows:
                log("     " + " | ".join(str(x) for x in r))


def main():
    LOG.unlink(missing_ok=True)
    url = make_url(DATABASE_URL)
    backend = url.get_backend_name()
    log(f"== 索引 EXPLAIN 验证 {datetime.now():%Y-%m-%d %H:%M:%S} ==")
    log(f"DATABASE_URL = {DATABASE_URL}（backend={backend}）")

    if backend != "sqlite":
        explain_mysql(url)
        log("\n（MySQL 分支未在本机执行：本机未安装 MySQL，见 docs/upgrade-report.md）")
        return

    real = url.database
    c = sqlite3.connect(real)
    try:
        no = c.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        nt = c.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
    finally:
        c.close()
    log(f"\n真实库行数：orders={no}，tickets={nt}")
    if no < 20:
        log("注意：真实库订单只有几行，若选择全表扫描属小表正常选择；本次仍给出两种规模的实测计划")
    real_verdicts = explain_sqlite(real, "真实库", f"（{no} 订单 / {nt} 工单）")

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        big = build_temp_db(d)
        log("\n临时库：用真实 SQLAlchemy 模型建表，插 5000 订单 / 2000 工单（目录 " + d + "）")
        big_verdicts = explain_sqlite(big, "5000 行临时库", "")

    log("\n===== 结论 =====")
    log(f"真实库（小表）：{[ '用索引' if v else '全表扫' for v in real_verdicts]}")
    log(f"5000 行库：     {[ '用索引' if v else '全表扫' for v in big_verdicts]}")
    log("判定标准：5000 行库下 user_id / order_id / created_at 查询计划均出现 USING INDEX / SEARCH ... INDEX")


if __name__ == "__main__":
    main()
