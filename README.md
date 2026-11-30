# 客服 Agent 服务（FastAPI 长驻）

> 仓库：https://github.com/EAST-666/customer-service-agent

一个能 7×24 挂着跑的售后客服服务：多轮对话 + FAQ 检索 + 三个工具（查订单 / 申请退款 / 转人工），
会话与限流走 Redis、订单工单落 SQLAlchemy、指标走 Prometheus 文本、带看门狗自动重启。

升级说明与全部实测数字见 [`docs/upgrade-report.md`](docs/upgrade-report.md)；Docker 跑法见 [`docs/docker-howto.md`](docs/docker-howto.md)（**未验证**：本机没有 docker）。

## 实测结果

| 指标 | 数值 | 怎么测的 |
|---|---|---|
| 端到端 P95 | **1158 ms**（改前 1198 ms） | `scripts/loadtest.py --duration 30 --c 5`，188 条全 200，0 失败 |
| 吞吐 | **6.17 req/s**（并发 5，改前 5.75） | 同上 |
| 多轮 + 工具 | 4 轮全通过（工单 H261130007） | `scripts/smoke_test.py` |
| 会话持久化 | 重启后历史仍在：2 → 4 条，Redis TTL 7200s | `scripts/verify_session_restart.py` |
| 跨进程限流 | 两个进程共享同一桶：20 并发全过，第 21/22 次 429 | `scripts/verify_rate_limit.py` |
| Redis 降级 | Redis 指向死端口时自动降级内存，服务不中断 | `scripts/verify_fallback.py` |
| 索引 | 5 个查询计划全部走索引（4 行真实库 + 5000 行临时库） | `scripts/explain_index.py` |
| 服务自愈 | 杀进程后 8 秒恢复 | `scripts/watchdog.ps1`（该数字是改前旧路径下的历史记录，本次未重测） |

## 架构

```
客户端 ──POST /chat──▶ FastAPI（uvicorn）
                        │
                        ├─ 限流   Redis 令牌桶（Lua 原子，容量 20 / 60s，key=cs:rl:<sid>）
                        │        Redis 不可用 → 进程内存同语义桶
                        ├─ 会话   Redis hash JSON（key=cs:sess:<sid>，TTL 7200s，只留 8 条历史）
                        │        Redis 不可用 → 进程内存 dict + 15s 重试
                        ├─ FAQIndex  TF-IDF 余弦检索 10 条售后政策，取 top3 注入提示词
                        ├─ llm.chat() 最多 4 轮工具调用；轮数用完自动转人工兜底
                        │    ├─ order_lookup    ORM 查订单 + 稳定物流轨迹（同单号结果一致）
                        │    ├─ create_refund   枚举原因 / 7 天退款期 / 重复申请，行锁
                        │    └─ handoff_human   建工单 HYYMMDDNNN（当天最大序号+1），落 tickets 表
                        ├─ 落库   SQLAlchemy 2.x（默认 sqlite:///data/app.db，可换 mysql+pymysql）
                        ├─ 指标   /metrics（Prometheus 文本）：QPS / P50 / P95 / 错误率 / token / 工具调用
                        └─ 日志   logs/app.jsonl（结构化：chat / tool_call / ticket_created / rate_limited …）
```

工具参数一律在本地再校验一遍：模型只输出「调哪个工具、传什么参数」，读写数据库的是本进程，工具内部异常统一包成 `{"error": ...}` 回灌给模型，让它自己修参数或改口解释。

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/chat` | `{"session_id": "...", "message": "..."}` → `{answer, session_id, request_id, sources, tools, latency_ms}` |
| GET | `/health` | 存活探针：faq 条数、`redis`/`ratelimit` 后端、`db` 状态、uptime |
| GET | `/metrics` | Prometheus 文本指标（QPS / P50 / P95 / 错误率 / token / 工具调用） |
| GET | `/stats` | JSON 汇总（不看 Prometheus 时用） |
| GET | `/tickets` | 工单列表（ORM 倒序，limit 默认 100） |
| GET | `/session/{sid}` | 调试：会话在 redis 还是 memory、key、TTL、历史条数 |

```bash
curl -X POST http://127.0.0.1:8099/chat \
  -H "Content-Type: application/json; charset=utf-8" \
  -d '{"session_id":"u1","message":"我的订单 SF1234567890 到哪了"}'
```

## 跑起来

```powershell
cd D:\bangong\求职\customer-service-agent
$py = "D:\bangong\求职\.venv\Scripts\python.exe"

# 1 依赖
& $py -m pip install -r requirements.txt

# 2 放 DeepSeek key：环境变量 DEEPSEEK_API_KEY=sk-xxx，或仓库根目录 key.txt（UTF-8 无 BOM，一行）

# 3 迁移旧数据（旧 sqlite + tickets.json → data/app.db，可重复执行）
& $py scripts\migrate_db.py

# 4 起服务（需要本机 Redis；没有 Redis 会自动降级内存）
& $py -m uvicorn app.main:app --host 127.0.0.1 --port 8099

# 5 冒烟 / 压测 / 各项验证
& $py scripts\smoke_test.py
& $py scripts\loadtest.py --duration 30 --c 5
& $py scripts\verify_session_restart.py
& $py scripts\verify_rate_limit.py
& $py scripts\verify_fallback.py
& $py scripts\explain_index.py

# 6 挂看门狗（每 5 分钟探一次 /health，连续 2 次失败重启）
powershell -ExecutionPolicy Bypass -File scripts\watchdog.ps1
```

> `scripts/watchdog.ps1` 必须存成 **UTF-8 带 BOM**，否则 Windows PowerShell 5.1 按 GBK 读会把中文判成语法错误。

### 配置（环境变量）

| 变量 | 默认 | 说明 |
|---|---|---|
| `DEEPSEEK_API_KEY` | 无 | 优先于 `key.txt` |
| `CS_REDIS_URL`（或 `REDIS_URL`） | `redis://127.0.0.1:6379/0` | 会话/限流用的 Redis |
| `DATABASE_URL` | `sqlite:///data/app.db`（解析成绝对路径） | 换 MySQL：`mysql+pymysql://user:pass@host:3306/db?charset=utf8mb4` |
| `CS_RATE_LIMIT` / `CS_RATE_WINDOW` | 20 / 60 | 令牌桶容量 / 补充窗口（秒） |
| `CS_MOCK_LLM` | 未设 | `1` = 不调真实模型（压测/限流联调用） |

## Docker（只写了文件，未验证）

`Dockerfile` + `docker-compose.yml`（api + redis + mysql 三服务，含 healthcheck、env、端口映射）已在仓库里，
但本机没有 docker，**从未 build/up 过**，两个文件头都标了 `# UNVERIFIED`。
在有 docker 的机器上按 [`docs/docker-howto.md`](docs/docker-howto.md) 跑，跑通后再把 `# UNVERIFIED` 注释删掉。

## 换成真实渠道

这一版用本地 SQLite/MySQL 和自造物流轨迹，接真实业务时只换三处，接口不用动：

1. **查物流** → 快递鸟 `/query` 接口：`tools.order_lookup` 里把 `_track()` 换成真实请求，返回字段对齐 `tracking`。
2. **建工单** → 公司工单系统（或飞书多维表格）写入：`tools.handoff_human` 尾部换成 API 调用。
3. **接微信客服** → 微信客服回调要求 5 秒内响应，所以不能在回调里同步跑模型：回调只做「验签 → 写入队列 → 立即返回空串」，另一个线程消费队列、调 `/chat`、用 `customerService/sendMsg` 把答案推回去。队列我留在这个仓库外，因为它是部署形态问题，不是逻辑问题。

## 已知局限

- **FAQ 只有 10 条**，TF-IDF 检索在口语改写上召回有限（问「钱什么时候回来」可能命中不到「退款多久到账」）。生产上应换成向量检索或混合召回。
- **会话历史只留 8 条**，超长对话会丢早期上下文（有 TTL 的代价，可按需调大 `HISTORY_KEEP`/`SESSION_TTL`）。
- **没有做鉴权**，`/chat` 谁都能调；上线前要加 token 或网关白名单。
- **转人工只是落库**，没有真正推给坐席系统。
- **Docker / MySQL 两条路都未实跑**（本机无 docker、无 MySQL），代码只保证 SQLAlchemy 通用写法。
- 压测只到并发 5：本机单实例 + 每次调 DeepSeek，瓶颈在模型侧（单次 0.7–2.4 秒），不在服务侧。

## 目录

```
app/          config.py 配置与提示词 · db.py ORM 模型 · kb.py FAQ 检索
              session.py Redis 会话（降级内存） · ratelimit.py Redis 令牌桶
              tools.py 三个工具 · llm.py 模型与工具循环 · metrics.py Prometheus · obs.py 日志
              main.py HTTP 层
data/         faq.json 售后政策 · app.db 订单/工单（由 migrate_db.py 生成）
scripts/      smoke_test.py · loadtest.py · watchdog.ps1 · migrate_db.py
              verify_session_restart.py · verify_rate_limit.py · verify_fallback.py · explain_index.py
docs/         upgrade-report.md 升级报告 · docker-howto.md Docker 跑法
logs/         app.jsonl 结构化日志 · 各验证脚本的输出
tools/        seed_orders.py 造数据
```
