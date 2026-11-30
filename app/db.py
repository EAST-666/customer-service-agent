# -*- coding: utf-8 -*-
"""数据库层：SQLAlchemy 2.x 模型 + 引擎

orders  —— 订单（迁移自 data/orders.db，主键 order_id）
tickets —— 人工工单（迁移自 data/tickets.json，主键 ticket_no）

只用了跨库通用的列类型（String / Float / Text / DateTime / Integer），
没有 SQLite 专有语法，DATABASE_URL 换 MySQL（mysql+pymysql://...）即可跑。

索引：orders.user_id、orders.created_at、tickets.order_id、tickets.created_at、
tickets.session_id；orders.order_id 是主键索引。
"""
from datetime import datetime
from pathlib import Path

from sqlalchemy import DateTime, Float, String, Text, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from .config import DATABASE_URL


class Base(DeclarativeBase):
    pass


class Order(Base):
    __tablename__ = "orders"

    order_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="待发货")
    carrier: Mapped[str | None] = mapped_column(String(32), nullable=True)
    tracking_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    refund_state: Mapped[str] = mapped_column(String(16), nullable=False, default="无")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)

    def to_dict(self) -> dict:
        return {
            "order_id": self.order_id,
            "user_id": self.user_id,
            "status": self.status,
            "carrier": self.carrier,
            "tracking_no": self.tracking_no,
            "amount": self.amount,
            "refund_state": self.refund_state,
            "created_at": self.created_at.isoformat(sep=" ", timespec="seconds"),
            "created_ts": self.created_at.timestamp(),
        }


class Ticket(Base):
    __tablename__ = "tickets"

    ticket_no: Mapped[str] = mapped_column(String(16), primary_key=True)
    session_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    order_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="待接单")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True, default=datetime.now)

    def to_dict(self) -> dict:
        return {
            "ticket_no": self.ticket_no,
            "session_id": self.session_id,
            "order_id": self.order_id,
            "reason": self.reason,
            "summary": self.summary,
            "status": self.status,
            "at": self.created_at.strftime("%Y-%m-%d %H:%M:%S"),
        }


def _make_engine(url: str):
    u = make_url(url)
    if u.get_backend_name() == "sqlite":
        db_path = u.database
        if db_path and db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        return create_engine(url, future=True, connect_args={"check_same_thread": False})
    # MySQL 等：连接池断线自愈
    return create_engine(url, future=True, pool_pre_ping=True, pool_recycle=1800)


engine = _make_engine(DATABASE_URL)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, future=True)


def init_db():
    """建表 + 索引（幂等）"""
    Base.metadata.create_all(engine)
    return True


def db_healthy() -> bool:
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception:  # noqa: BLE001
        return False


def db_info() -> dict:
    return {"url": DATABASE_URL.split("@")[-1], "dialect": engine.dialect.name}
