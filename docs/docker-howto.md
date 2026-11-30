# Docker 跑法（api + redis + mysql）

> ⚠️ **未验证**：仓库里的 `Dockerfile` / `docker-compose.yml` 是在一台**没有 docker** 的 Windows 机器上静态编写的，从未 build / up 过。文件头都标了 `# UNVERIFIED: 本机没有 docker，仅静态编写，未执行过`。第一次在你机器上跑，遇到报错属于正常，按下面的「常见问题」排查后把结论补回 `docs/upgrade-report.md`。

## 1. 前置

- Docker Desktop（Windows）或 Linux 上的 docker + compose 插件（`docker compose version` 能输出版本即可，需要 v2）。
- 能访问 Docker Hub（拉 `python:3.12-slim`、`redis:7-alpine`、`mysql:8.0`）。
- DeepSeek API key。

## 2. 三个服务

| 服务 | 镜像/构建 | 端口 | 作用 |
|---|---|---|---|
| `api` | 本仓库 `Dockerfile` | 8099 | FastAPI 服务，`/chat /health /metrics /stats /tickets` |
| `redis` | `redis:7-alpine` | 6379 | 会话（`cs:sess:*`）+ 限流（`cs:rl:*`） |
| `mysql` | `mysql:8.0` | 3306 | 订单/工单（`cs_after_sale` 库，用户 `cs`） |

依赖关系：`api` 的 `depends_on` 用的是 `condition: service_healthy`，redis / mysql 的 healthcheck 通过后才启动 api；api 自己也带 healthcheck（探 `/health`）。

## 3. 跑起来

```powershell
cd 到仓库根目录（有 docker-compose.yml 的地方）

# 3.1 给 key：二选一
#   a) 环境变量（推荐）：建 .env 文件，内容一行
#      DEEPSEEK_API_KEY=sk-xxxx
#   b) key 文件：把 key.txt 放仓库根目录（compose 会只读挂到 /app/key.txt）

# 3.2 构建并启动
docker compose up -d --build

# 3.3 看状态（等 mysql healthy，首次约 30s）
docker compose ps

# 3.4 看日志
docker compose logs -f api
```

第一次 `api` 启动时会自动 `init_db()` 建表建索引（`app/main.py` 的 lifespan 里），所以**不需要**手动执行建表 SQL。

## 4. 验证

```powershell
# 健康检查（应看到 redis=redis、ratelimit=redis、db=ok）
curl.exe http://127.0.0.1:8099/health

# 对话
curl.exe -X POST http://127.0.0.1:8099/chat `
  -H "Content-Type: application/json; charset=utf-8" `
  -d '{\"session_id\":\"u1\",\"message\":\"我的订单 SF1234567890 到哪了\"}'

# Prometheus 指标
curl.exe http://127.0.0.1:8099/metrics

# MySQL 里确认表和索引
docker compose exec mysql mysql -ucs -pcs_pass cs_after_sale -e "SHOW TABLES; SHOW INDEX FROM orders; SHOW INDEX FROM tickets;"

# Redis 里确认会话/限流 key（聊一句之后再执行）
docker compose exec redis redis-cli keys 'cs:*'
docker compose exec redis redis-cli ttl cs:sess:u1
```

## 5. 迁旧数据到 MySQL（可选）

镜像里**没有** `scripts/`（`.dockerignore` 排除了），所以迁移脚本在宿主机跑，连 compose 暴露出来的 3306：

```powershell
$env:DATABASE_URL = "mysql+pymysql://cs:cs_pass@127.0.0.1:3306/cs_after_sale?charset=utf8mb4"
D:\bangong\求职\.venv\Scripts\python.exe scripts\migrate_db.py
```

旧 sqlite（`data/orders.db`）和 `data/tickets.json` 必须在本机仓库里，脚本是幂等的（按主键 merge）。

> 本机未装 MySQL，这段也**没有实测过**；MySQL 分支的 `EXPLAIN` 用 `scripts/explain_index.py`（把 `DATABASE_URL` 指向 MySQL 即可）。

## 6. Prometheus 抓取配置（示例）

```yaml
scrape_configs:
  - job_name: cs-agent
    metrics_path: /metrics
    static_configs:
      - targets: ["宿主机IP:8099"]
```

常用指标：`cs_requests_total`、`cs_qps`、`cs_p50_latency_seconds`、`cs_p95_latency_seconds`、`cs_error_rate`、`cs_llm_tokens_total`、`cs_tool_calls_total`、`cs_redis_up`。

## 7. 停 / 清

```powershell
docker compose stop            # 停止
docker compose down            # 停止并删容器（数据卷保留）
docker compose down -v         # 连 redis/mysql 数据卷一起删（会丢历史和订单！）
```

## 8. 常见问题

| 现象 | 原因 / 处理 |
|---|---|
| `port is already allocated` | 8099/6379/3306 被占用：本机已有 Redis（本次开发就是 6379 跑着 Redis 5.0），或 MySQL 装了。改 `docker-compose.yml` 左边端口，如 `"18099:8099"`，再改 `curl` 地址 |
| api 起来就退出，日志报缺 key | `.env` 没建或变量名不是 `DEEPSEEK_API_KEY`；或者 `key.txt` 挂载成了目录（见下一条） |
| `./key.txt` 被创建成**目录** | 宿主机没有 `key.txt` 时，Docker 会把它建成空目录。要么先 `ni key.txt` 填好内容，要么改用 `.env` 方式并删掉 `volumes` 里 `./key.txt:...` 那一行 |
| api 一直 unhealthy，日志连不上 mysql | mysql 首次初始化要 30s 左右，`start_period: 30s` 就是给它留的；`docker compose ps` 等 mysql healthy。仍失败就看 `docker compose logs mysql`（常见：端口冲突、镜像拉取失败） |
| `pip install` 很慢 | Dockerfile 里 `RUN pip install` 可以加国内源：`RUN pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt` |
| compose 报 `version is obsolete` | 本文件没写 `version:` 字段，按 v2 规范写的，这是正常提示可忽略 |
| 中文乱码 | mysql 服务端已指定 `utf8mb4`；api 容器 `TZ=Asia/Shanghai`、`PYTHONUNBUFFERED=1`。仍乱码检查 `DATABASE_URL` 里的 `charset=utf8mb4` |
| 前端/网关超时 | 单次对话要调 1–2 次 DeepSeek（0.7–2.4s），网关超时给到 ≥10s |
