# -*- coding: utf-8 -*-
"""配置：路径、模型、限流、Redis、数据库、轮数等"""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
LOGS = ROOT / "logs"
LOGS.mkdir(exist_ok=True)

FAQ_PATH = DATA / "faq.json"
ORDERS_DB = DATA / "orders.db"          # 旧 sqlite（迁移源，跑完迁移可留档）
TICKETS_PATH = DATA / "tickets.json"    # 旧工单 json（迁移源）
SESSIONS_PATH = DATA / "sessions.json"  # 旧会话文件（已改 Redis，留档）
APP_DB_PATH = DATA / "app.db"           # 新库默认路径
LOG_PATH = LOGS / "app.jsonl"

KEY_FILE = Path(os.getenv("CS_KEY_FILE", str(ROOT / "key.txt")))
API_URL = os.getenv("CS_API_URL", "https://api.deepseek.com/chat/completions")
MODEL = os.getenv("CS_MODEL", "deepseek-chat")
TEMPERATURE = float(os.getenv("CS_TEMPERATURE", "0.2"))
MAX_TOKENS = int(os.getenv("CS_MAX_TOKENS", "500"))

# 多轮：保留最近 8 条消息（4 轮）
HISTORY_KEEP = int(os.getenv("CS_HISTORY_KEEP", "8"))
# 同一轮里最多让模型调用几次工具
MAX_TOOL_ROUNDS = int(os.getenv("CS_MAX_TOOL_ROUNDS", "4"))
# 单会话限流：60 秒内最多 20 次（令牌桶：桶容量 20，按 20/60 每秒补充）
RATE_LIMIT = int(os.getenv("CS_RATE_LIMIT", "20"))
RATE_WINDOW = int(os.getenv("CS_RATE_WINDOW", "60"))
RATE_PREFIX = os.getenv("CS_RATE_PREFIX", "cs:rl:")

TOP_K = int(os.getenv("CS_TOP_K", "3"))

# ---------- Redis ----------
REDIS_URL = os.getenv("CS_REDIS_URL") or os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")
REDIS_TIMEOUT = float(os.getenv("CS_REDIS_TIMEOUT", "1.0"))
SESSION_PREFIX = os.getenv("CS_SESSION_PREFIX", "cs:sess:")
SESSION_TTL = int(os.getenv("CS_SESSION_TTL", "7200"))  # 秒；每次写入续期
# Redis 掉线后每隔多少秒重试连接
REDIS_RETRY_SEC = float(os.getenv("CS_REDIS_RETRY_SEC", "15"))

# ---------- 数据库 ----------
# 默认 sqlite:///data/app.db；用绝对路径，避免换工作目录后连到另一个库。
# MySQL 示例：mysql+pymysql://cs:cs@127.0.0.1:3306/cs_agent?charset=utf8mb4
DATABASE_URL = os.getenv("DATABASE_URL") or f"sqlite:///{APP_DB_PATH.as_posix()}"

# 压测/联调用：置 1 时不真调模型（默认关闭，正常跑仍走 DeepSeek）
MOCK_LLM = os.getenv("CS_MOCK_LLM", "0") == "1"

# 指标滚动窗口（秒）
QPS_WINDOW = float(os.getenv("CS_QPS_WINDOW", "10"))
ERROR_WINDOW = float(os.getenv("CS_ERROR_WINDOW", "60"))

SYSTEM_PROMPT = """你是一名企业在线客服，服务对象是下单用户。
你的知识只来自下面提供的【资料】和工具返回结果。

规则：
1. 资料里没有的内容，直接说「这个我不太确定」，不要编造政策、时效、金额。
2. 涉及订单进度、物流、退款状态，必须先调 order_lookup，不要凭用户说的单号推测结果。
3. 需要用户提供信息时，一次只问一件事。
4. 判断需要人工介入（投诉、赔付、要求上级、情绪激烈、工具连续失败），调用 handoff_human。
5. 回答控制在 120 字以内，短句，不要客套话，不要输出 markdown 和代码块。
6. 不要叫用户「亲」，不要用感叹号。
"""
