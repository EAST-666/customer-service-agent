# 升级报告：Redis 会话 · 跨进程限流 · 订单落库 · 可观测 · Docker

> 项目：电商售后客服 Agent（FastAPI 长驻服务）
> 升级时间：2026-11-30
> 原则：所有数字都是本机实测，没跑成的一律标「未完成/未验证」，不编。

## 0. 结论速览

| 项目 | 改前 | 改后（实测） |
|---|---|---|
| 冒烟 4 轮 | 4/4 通过 | 4/4 通过（工单 H261130004） |
| 会话存储 | 进程内 dict + 每轮全量写 `data/sessions.json`（14.7 KB，无 TTL） | Redis `cs:sess:*`，TTL 7200s；重启后历史完整（2 → 4 条） |
| 限流 | 进程内 deque 滑动窗口，多进程不共享 | Redis 令牌桶（Lua 原子），两个进程共享：20 并发 20×200，第 21/22 次跨进程 429 |
| 订单/工单 | sqlite3 直连 + `tickets.json` | SQLAlchemy 2.x（orders/tickets 表），索引 5 个，EXPLAIN 全部命中 |
| 压测（5 并发 30s） | 177 条 / 5.75 req/s / P50 855ms / P95 1198ms / 0 失败 | 188 条 / 6.17 req/s / P50 799ms / P95 1158ms / 0 失败 |
| 指标 | `/metrics` 返回自算 JSON | Prometheus 文本：QPS/P50/P95/错误率/token/工具调用 |
| Docker | 无 | 已写 `Dockerfile` + `docker-compose.yml`，**未验证（本机无 docker）** |

## 1. 动机

原版是「能跑的单进程 demo」：会话和限流都在进程内存、订单靠 sqlite3 裸 SQL、工单写 JSON 文件、指标是自己算的 JSON、部署靠 watchdog 单机重启。要往「能部署、能横向扩、能观测」上走，必须先把四个硬伤补掉：

1. **单进程即单点**：`data/sessions.json` 每轮全量重写，两个副本会互相覆盖；进程挂了内存态全丢（虽然文件在，但读的是进程内 dict）。
2. **限流失效于多进程**：内存 deque 每个进程各算各的，扩到 2 个 worker 就等于限流额度 ×2。
3. **数据层无法迁移**：sqlite3 裸 SQL 写死 SQLite，换成 MySQL 要重写全部查询；工单连事务和并发票号都没有。
4. **观测靠猜**：`/metrics` 只有 p50/p95/avg，QPS、错误率、token 成本、工具调用没有按路径/状态维度切分，Prometheus 抓不了。

## 2. 改了什么

### 2.1 Redis 会话（`app/session.py`、`app/config.py`）

- 新 `SessionStore`：key = `cs:sess:<session_id>`，值是 JSON `{history, pending, turns, updated_at}`，`TTL = 7200s`（`SESSION_TTL`）。
- 读改写走 `WATCH → MULTI → SET(ex=ttl)`，多进程并发改同一 session 不会丢更新；只保留最近 8 条历史（`HISTORY_KEEP`）。
- Redis 连不上：自动降级进程内 dict，每 15 秒（`REDIS_RETRY_SEC`）重试恢复；`/health` 暴露 `redis: redis|memory`。
- 强制 RESP2（`protocol=2`）：本机 Redis 5.0.14.1 不支持 RESP3 HELLO，不指定会刷警告。

### 2.2 分布式令牌桶限流（`app/ratelimit.py`）

- 算法：令牌桶，容量 20、每分钟补 20 个（等价原来的「60 秒 20 次」，但允许突发 20）；时间取 Redis `TIME`（不是各进程本地时钟），Lua 脚本内原子完成「读令牌/算补充/扣减/写回」。
- key = `cs:rl:<session_id>`，hash 字段 `tokens`、`ts`，TTL = 窗口 ×2 + 1。
- Redis 不可用 → 进程内同样语义的令牌桶兜底，`/health` 暴露 `ratelimit: redis|memory`。
- 新增 `CS_RATE_LIMIT` / `CS_RATE_WINDOW` 环境变量，方便压测和验证时调小。

### 2.3 订单/工单落库（`app/db.py`、`app/tools.py`、`scripts/migrate_db.py`）

- SQLAlchemy 2.x 声明式模型：
  - `orders(order_id PK, user_id, status, carrier, tracking_no, amount, refund_state, created_at)`
  - `tickets(ticket_no PK, session_id, order_id, reason, summary, status, created_at)`
- 只使用通用列类型（String/Float/Text/DateTime），`DATABASE_URL` 换成 `mysql+pymysql://...` 可直接跑；`with_for_update()` 在 MySQL 下是行锁，SQLite 下由写事务串行化。
- 索引：`orders.user_id`、`orders.created_at`、`tickets.order_id`、`tickets.session_id`、`tickets.created_at`；`orders.order_id` 走主键索引。
- 迁移脚本 `scripts/migrate_db.py`：读旧 `data/orders.db`（sqlite3）与 `data/tickets.json`，`merge` 进新库（可重复执行）。旧库没有 `user_id` 字段 → 迁移后置 NULL，不编造归属。
- 启动时 `init_db()` 幂等建表建索引；`/tickets` 改为 ORM 查询。

**实测迁移结果**：4 条订单 + 3 条工单 → `data/app.db`（`orders=4`、`tickets=4`，第 4 条是冒烟新工单）。

**踩坑（已修）**：工单号原来用「当天 count + 1」，迁移来的历史票号不连续（有 H261130002/003，没有 001），count=2 → 生成 003 → 主键冲突，冒烟第 4 轮的「转人工」直接失败（日志 `tool_exception: 工单号连续冲突，建单失败`）。改成「取当天已有最大序号 + 1」后正常出号 H261130004。

### 2.4 可观测（`app/metrics.py`、`app/obs.py`、`app/main.py`）

- Prometheus 指标（`/metrics` 输出文本，Content-Type 由 prometheus_client 生成）：
  - Counter：`cs_requests_total{path,status}`、`cs_errors_total{kind}`、`cs_rate_limited_total`、`cs_llm_tokens_total{direction}`、`cs_tool_calls_total{tool}`
  - Gauge：`cs_inflight_requests`、`cs_qps`、`cs_p50_latency_seconds`、`cs_p95_latency_seconds`、`cs_max_latency_seconds`、`cs_error_rate`、`cs_redis_up{component}`
  - Histogram：`cs_request_latency_seconds`（0.05–13s 共 10 桶）、`cs_model_latency_seconds`
- P50/P95 用 Histogram 的桶计数在抓取时算（`prometheus_client` 0.26 的 `Summary` 已不输出分位数，实测确认），`cs_qps`/`cs_error_rate` 是 10s/60s 滚动窗口。
- `/stats` 保留 JSON 汇总（给不看 Prometheus 的场景）；`/health` 增加 `redis`、`ratelimit`、`db`、`uptime_s`。
- 日志仍是 `logs/app.jsonl`，但统一成结构化事件：`startup`、`chat`（含 request_id/sid/q/a/hits/tools/latency_ms/in_tokens/out_tokens）、`tool_call`、`ticket_created`、`refund_created`、`rate_limited`、`chat_error`、`shutdown`。

### 2.5 基础设施与脚本

| 文件 | 变更 |
|---|---|
| `app/config.py` | 新增 REDIS_URL/TTL/前缀、DATABASE_URL、MOCK_LLM、RATE_PREFIX 等 |
| `app/obs.py`（新） | 线程安全 JSONL 日志 |
| `app/main.py` | 4 个接口 `/chat /health /metrics /stats /tickets` + 调试接口 `/session/{sid}`，限流→会话→检索→模型→落库全链路打点 |
| `app/llm.py` | `DEEPSEEK_API_KEY` 环境变量优先（容器友好）；`CS_MOCK_LLM=1` 时不打真实模型（压测/限流验证用） |
| `app/tools.py` | 订单/工单全部走 ORM，`handoff_human` 支持可选 `order_id` |
| `scripts/loadtest.py` | 新增 `--duration 30`（按时长循环）、`--base`；保留 `--n/--c` |
| `scripts/migrate_db.py`（新） | 旧 sqlite + JSON → 新库 |
| `scripts/verify_session_restart.py`（新） | 起服务→对话→杀进程→重启→续聊，比对 Redis key/TTL |
| `scripts/verify_rate_limit.py`（新） | 两个 uvicorn 进程共享一个 Redis 桶，A 组 mock 20 并发、B 组真模型容量 4 |
| `scripts/verify_fallback.py`（新） | 把 Redis 指向不存在的端口，验证降级到内存 |
| `scripts/explain_index.py`（新） | EXPLAIN QUERY PLAN（真实库 + 5000 行临时库）/ MySQL 分支 |
| `tools/seed_orders.py` | 改为 ORM 造数（写 `data/app.db`，带 user_id） |
| `scripts/watchdog.ps1` | 默认 Python 路径改为本机 venv |
| `requirements.txt` | 补 redis / SQLAlchemy / PyMySQL / prometheus-client |
| `Dockerfile`、`docker-compose.yml`、`.dockerignore`、`docs/docker-howto.md` | Docker 化（**未验证**，见第 5 节） |
| `.gitignore` | 增加 `data/app.db`、`.env` |

## 3. 实测数字（改前 → 改后）

所有命令均在本机 `D:\bangong\求职\customer-service-agent` 执行，Python 为 `D:\bangong\求职\.venv\Scripts\python.exe`，Redis 127.0.0.1:6379。证据文件在 `logs/`（该目录被 gitignore）。

### 3.1 冒烟（`scripts/smoke_test.py`，真实 DeepSeek）

| | 改前 | 改后（最终代码复跑） |
|---|---|---|
| 结果 | 4/4 通过 | **4/4 通过** |
| 第 1 轮 查物流 | order_lookup，1981ms | order_lookup，2071ms |
| 第 2 轮 质量问题退款 | 先查订单，说明需先签收 | order_lookup，1519ms |
| 第 3 轮 退款时效 | 1-3 个工作日 | 1-3 个工作日，794ms |
| 第 4 轮 转人工 | 工单 H261130002 | **工单 H261130007，排队第 7 位**（2091ms） |

证据：`logs/baseline_smoke.txt`（改前）、`logs/after_smoke.txt`（改后，最终代码）。
> 改后第一次跑冒烟时第 4 轮失败，原因是上面 2.3 的票号 count 冲突；修复后重跑 4/4 通过。
> 工单号到 007 是因为中间还跑过限流验证（B 组真模型 4 次里有 1 次转人工）和压测（1 次转人工），库里现在共 7 条工单。

### 3.2 会话重启连续性（`scripts/verify_session_restart.py`）

| 检查项 | 实测 |
|---|---|
| 第一次起服务 | PID 8620，`/health` → redis=redis，db=ok |
| 写完 1 轮后 | `backend=redis`，`key=cs:sess:restart-demo-1796027828`，`ttl=7200s`，`turns=1`，`history_len=2` |
| Redis 里 | `EXISTS=1`，`TTL=7200s`，`type=string` |
| 杀进程重启 | PID 11524（与 8620 不同） |
| 重启后读会话 | `turns=1`，`history_len=2`，历史原文两条都在 |
| 续聊 1 轮 | 200，`turns=2`，`history_len=4` |

结论：**PASS**。改前是进程内 dict + 全量写文件（14.7 KB，无 TTL），没做过重启验证；改后每次对话结束只写一次 Redis，重启后状态由 Redis 提供，且多副本可共享。
证据：`logs/verify_session_restart.log`。

### 3.3 跨进程限流（`scripts/verify_rate_limit.py`）

两个 uvicorn 进程（8095 / 8096）共用同一个 Redis：

| 组 | 场景 | 实测 |
|---|---|---|
| A | `CS_MOCK_LLM=1`，容量 20，两进程各 10 并发 | 200 × **20**，无其它状态码 |
| A | 第 21 个打 8095 / 第 22 个打 8096 | **429 / 429** |
| A | Redis 桶 | `cs:rl:rl-mock-1796027836`，`EXISTS=1`，字段 `tokens`/`ts`，TTL 121s |
| B | 真实 DeepSeek，容量 4，两进程各 2 个请求 | 200 × **4**（答案都正常） |
| B | 第 5 个打 8095 / 第 6 个打 8096 | **429 / 429** |

结论：**PASS**。改前是进程内 deque，跨进程不可能共享（未做改前实测，因为多进程各算各的是实现事实）；改后同一个 Redis key 覆盖两个进程。
证据：`logs/verify_rate_limit.txt`。

### 3.4 降级（`scripts/verify_fallback.py`）

把 `CS_REDIS_URL` 指向没开的 `redis://127.0.0.1:6390/0`：

- `/health` → `redis=memory`、`ratelimit=memory`、`db=ok`
- `/chat` → 200（`[mock]` 模式，验证链路不中断）
- `/session` → `backend=memory`，`key=cs:sess:fb-1796027857`
- 已用 1 次额度后再连打 21 次 → 200 × 19 + 429 × 2（容量 20，符合预期）

结论：**PASS**。证据：`logs/verify_fallback.txt`。

### 3.5 落库与索引（`scripts/explain_index.py`，SQLite）

真实库 `data/app.db`：`orders=4`、`tickets=4`。5000 行临时库用同一套模型建表，灌 5000 订单 / 2000 工单。

| 查询 | 真实库（4 行） | 5000 行临时库 |
|---|---|---|
| `orders WHERE order_id = ?` | SEARCH … `sqlite_autoindex_orders_1` | 同左 |
| `orders WHERE user_id = ?` | SEARCH … `ix_orders_user_id` | 同左 |
| `orders WHERE created_at >= ?` | SEARCH … `ix_orders_created_at` | 同左 |
| `tickets WHERE order_id = ?` | SEARCH … `ix_tickets_order_id` | 同左 |
| `tickets WHERE created_at >= ?` | SEARCH … `ix_tickets_created_at` | 同左 |

结论：5 个查询在两种数据量下都走索引（不是全表扫）。
证据：`logs/explain_index.txt`。
> MySQL 分支（`SHOW INDEX` + `EXPLAIN`）写在脚本里，但本机没装 MySQL，**未执行**。

### 3.6 压测（5 并发 × 30 秒，真实 DeepSeek）

用 `scripts/loadtest.py --duration 30 --c 5`（改前也用同一脚本对旧服务跑过；该脚本改动只在客户端，不影响服务端数字）。

| 指标 | 改前（旧实现） | 改后（Redis+ORM+Prometheus） |
|---|---|---|
| 总请求 / 用时 | 177 / 30.8s | **188 / 30.5s** |
| 吞吐 | 5.75 req/s | **6.17 req/s** |
| 成功/失败 | 177 / 0 | **188 / 0** |
| P50 | 855 ms | **799 ms** |
| P95 | 1198 ms | **1158 ms** |
| 最大 | 2621 ms | **2015 ms** |
| 均值 | 862 ms | **803 ms** |

服务端 `/metrics`（压测后立即抓取）：

- `cs_requests_total{path="/chat",status="200"} = 188`
- `cs_qps = 6.3`、`cs_p50_latency_seconds = 0.7833`、`cs_p95_latency_seconds = 1.1323`、`cs_error_rate = 0`
- `cs_request_latency_seconds_count = 188`，`_sum = 147.66s`（服务端均值 785ms）
- token：`in = 169881`、`out = 6110`（约 903 in / 请求）
- 工具调用：`handoff_human = 1`；限流拒绝 `cs_rate_limited_total = 0`

结论：吞吐 +7%、P95 -3%，差异在模型侧波动范围内；新增的 Redis 会话读写 + Prometheus 打点没有带来可测的延迟退化（服务端均值 785ms，与压测客户端看到的 803ms 差 ~18ms 为网络/排队）。
证据：`logs/baseline_load.txt`、`logs/after_load.txt`、`logs/metrics_after.txt`。

## 4. 踩过的坑（都已修）

1. **工单号 count 冲突**：迁移来的票号不连续，`count+1` 撞主键 → 转人工全失败；改「取当天最大序号 +1」。
2. **prometheus_client Summary 不输分位数**：0.26 版 `Summary` 构造器没有 `quantiles` 参数，输出里没有 quantile 行；改用 Histogram 桶 + Gauge 在抓取时算 P50/P95。
3. **Redis 5.0 + redis-py 8.x 的 RESP3 警告**：`HELLO` 不被支持，显式 `protocol=2`。
4. **SQLite 小表可能全扫**：4 行订单下优化器本来可能选全表扫，所以额外用 5000 行临时库证明索引能被选中；实测两种规模都命中索引。
5. **验证脚本的 `sqlite3.connect` 不随 `with` 关闭**：Windows 下临时库删不掉（WinError 32），改为显式 `close()`。

## 5. 没做成的 / 未验证的

| 项 | 状态 | 原因 |
|---|---|---|
| Docker 构建与运行 | **未验证** | 本机没有 docker，`Dockerfile`/`docker-compose.yml` 只做了静态编写；文件头已标 `# UNVERIFIED`，文档里也写明 |
| MySQL 实跑 + `EXPLAIN`（MySQL 分支） | **未验证** | 本机 MySQL 未安装；代码只保证 SQLAlchemy 通用写法 + PyMySQL 驱动在 requirements 里 |
| watchdog 重启演练（改后） | **未重测** | 本次只把默认 Python 路径改成新 venv；脚本逻辑未改，改前 README 记录的「杀进程 8 秒恢复」是旧路径下的历史数字，不作改后结论 |
| 50+ 并发 / 长时间稳定性 | **未做** | 任务只要求 5 并发 30 秒；单实例瓶颈在 DeepSeek 调用侧（单次 0.7–2s） |
| 多副本共享会话的真实压测 | 未做 | 已用「两个进程共享同一 Redis」的限流验证代为证明 key 空间共享；会话侧只做了重启验证 |

## 6. 复跑命令清单

```powershell
# 0) 进目录，统一用这个 Python
cd D:\bangong\求职\customer-service-agent
$py = "D:\bangong\求职\.venv\Scripts\python.exe"

# 1) 迁移旧数据（可重复执行）
& $py scripts\migrate_db.py

# 2) 起服务（另开一个窗口）
& $py -m uvicorn app.main:app --host 127.0.0.1 --port 8099

# 3) 冒烟（真实模型，4 轮）
& $py scripts\smoke_test.py

# 4) 会话重启连续性
& $py scripts\verify_session_restart.py

# 5) 跨进程限流（会自己起 8095/8096 两个进程，跑完自动关）
& $py scripts\verify_rate_limit.py

# 6) Redis 降级
& $py scripts\verify_fallback.py

# 7) 索引 EXPLAIN
& $py scripts\explain_index.py

# 8) 压测 5 并发 30 秒
& $py scripts\loadtest.py --duration 30 --c 5

# 9) 指标
Invoke-WebRequest http://127.0.0.1:8099/metrics -UseBasicParsing
Invoke-RestMethod  http://127.0.0.1:8099/stats
Invoke-RestMethod  http://127.0.0.1:8099/health
```

## 7. 局限与下一步

- **Docker 必须先在本机装好 docker 再跑一遍**，`docs/docker-howto.md` 里给了步骤和常见坑；跑通后应把 `# UNVERIFIED` 注释删掉并补实测记录。
- MySQL 上线前要在容器里跑一次 `scripts/migrate_db.py`（把 `DATABASE_URL` 指向 MySQL），并确认 `ALTER` 后的表字符集是 `utf8mb4`。
- 会话历史只有 8 条、FAQ 只有 10 条，检索用 TF-IDF，口语改写召回有限——这是下一阶段（向量检索/混合召回）的事。
- 没有鉴权，`/chat` 谁都能调；上线前应加网关白名单或 token。
- 转人工仍只落库，没有推送到坐席系统。
