# 后端交接说明：airline_travel_agent 部署

> **面向：负责云服务器 / Nginx 的后端同事。读这一份就够，不需要了解项目历史。**
> 交接人：agent 侧开发　｜　目标：本周五前把线上 AI 问答后端从 dify 切到本服务
> 小程序已备案、已正式上线，「AI 生成」标识由小程序前端负责。

---

## 0. 一句话说明要做什么

把**已上线小程序**的 AI 问答后端，从原来的 dify 工作流替换为这个自建 agent。
**域名不变**，所以 request 合法域名白名单、证书、备案都不用动，也不需要重新审核。

你需要做的只有四件事：

1. 从私有库拉代码到云服务器；
2. 按 `.env.example` 生成 `.env` 并填入密钥（**密钥不走 GitHub**）；
3. `docker compose -f docker-compose.yml up -d --build` 起 4 个容器；
4. 在 Nginx 上**加一条 upstream 指向 `127.0.0.1:8089`**，dify 那条保留用于回滚。

> ⚠️ 概念澄清：**不是把代码「部署到小程序后端」**。微信小程序本身只是前端，
> 没有可上传后端代码的地方。本服务部署在**公司云服务器**上，由原有域名的 Nginx 转发。
> （若你指的是微信云托管，本项目不适用：Qdrant 需要持久化磁盘、Compose 四容器、
> `CallContainer` 15s 超时会打穿 LLM+RAG 链路。）

---

## 1. 请先回我这几条（不阻塞你先起服务）

| # | 问题 | 为什么需要 |
|---|---|---|
| 1 | 服务器系统 / Docker 与 Compose 版本 / 磁盘内存 / 能否访问 GitHub | 决定用 clone 还是镜像包 |
| 2 | 现在 AI 请求走**哪个域名、哪条 path**？Nginx 配置文件在哪 | 唯一需要动线上的地方 |
| 3 | 原 dify 是 **chatflow `/v1/chat-messages`（`query`）** 还是 **workflow `/v1/workflows/run`（`inputs`）** | 决定兼容层形状 |
| 4 | 前端调用时传的 `user` 是什么？前面**有没有统一登录网关**能注入可信 uid 请求头 | 决定正式版怎么拿用户 id |
| 5 | 小程序 AppID / AppSecret 由谁保管 | 若走 `wx.login` 换 openid 需要 |
| 6 | 线上 `msgSecCheck` 内容安全原来在哪一层做 | 换后端后不能丢 |

---

## 2. 拿到代码

仓库（私有）：`https://github.com/yue-123-creat/airline_travel_agent.git`

**方式 A：加协作者（推荐）**
GitHub 仓库 → `Settings` → `Collaborators` → `Add people` → 填你的 GitHub 账号。
接受邀请后：

```bash
git clone https://github.com/yue-123-creat/airline_travel_agent.git /opt/airline_travel_agent
cd /opt/airline_travel_agent
```

若服务器需要无人值守拉取，改用 **Deploy Key（只读）** 或 fine-grained PAT，
不要把个人账号密码写进服务器脚本。

**方式 B：服务器不能访问 GitHub**
由我在本地导出，你 `scp` 上去后加载，服务器完全不接触源码库：

```bash
# 我方执行
git archive --format=tar.gz -o airline_travel_agent.tar.gz main
# 或构建好镜像后导出（更规范，服务器只需 Docker）
docker compose -f docker-compose.yml build api
docker save airline_travel_agent-api:latest | gzip > agent-image.tar.gz
# 你方执行
docker load < agent-image.tar.gz
```

> 仓库里**故意没有 `.env`**（`.gitignore` 已排除），这是为了防止密钥进版本库。
> 所以 clone 完之后服务是起不来的，必须先做第 3 步。

---

## 3. 密钥交接（不要通过 GitHub / 微信明文传）

```bash
cp .env.example .env
chmod 600 .env
vim .env        # 或由运维平台注入环境变量
```

| 变量 | 用途 | 谁提供 | 必须 |
|---|---|---|---|
| `DASHSCOPE_API_KEY` | 阿里云百炼，通义千问 / embedding | 我方交接（安全渠道） | ✅ |
| `AMAP_API_KEY` / `TENCENT_MAP_KEY` | 地图 POI / 路径 | 我方交接 | ✅ |
| `QWEATHER_API_KEY` + `QWEATHER_BASE_URL` | 天气（控制台自定义 Host） | 我方交接 | ✅ |
| `ADMIN_TOKEN` | `/v1/admin/*` 管理端点口令 | **你自己生成随机长串** | ✅ |
| `POSTGRES_PASSWORD` | 数据库口令 | **你自己生成**；compose 会自动派生 `DATABASE_URL`，**不要再手改连接串** | ✅ |
| `AUTH_MODE` | 身份模式，见 `contracts/v0.1/auth.md` | 双方确认后定 | ✅ |
| `WX_APPID` / `WX_APP_SECRET` | 仅模式 A（code2session）需要 | 你方保管，**不要发给我** | 视模式 |

密钥请走公司密码管理器 / 运维密钥平台 / 加密文件等渠道，不要用聊天工具明文发。
填完自检：

```bash
grep -cE '^[A-Z_]+=' .env            # 应看到完整键列表，不应出现 <必填> 占位符残留
git status --short                     # 不应出现 .env
```

---

## 4. 服务器准备

| 项 | 要求 |
|---|---|
| 系统 | Linux（Ubuntu 22.04 / Debian 12 / 同等），Docker Engine ≥ 24，Compose v2+ |
| 规格 | ≥ 2 vCPU / 4 GB 内存 / 20 GB 可用磁盘（PG + Qdrant 向量 + 镜像） |
| 端口 | api 只绑 `127.0.0.1:8089`；redis / postgres / qdrant **不映射宿主机端口** |
| 安全组 | 只放行 22（SSH）、443；**不要放行 8089 / 6379 / 5432 / 6333 / 6334** |
| 与 Nginx 关系 | 同机最简单；不同机则把 compose 里的 `127.0.0.1:8089` 改为内网 IP 绑定 |

```bash
docker --version && docker compose version
ss -lntp | grep -E ':(8089|6379|5432|6333)\b' || echo "端口无冲突"
```

---

## 5. 部署与验收命令

```bash
cd /opt/airline_travel_agent

# 1) 起服务（首次会 build 镜像，约几分钟）
docker compose -f docker-compose.yml up -d --build

# 2) 四个容器都要 Up，api / redis / postgres 应 healthy
docker compose -f docker-compose.yml ps

# 3) 健康检查（四项都应为 true）
curl -s http://127.0.0.1:8089/health
# {"ok":true,"redis":true,"qwen_configured":true,"postgres_saver":true,...}
# qwen_configured=false → .env 的 DASHSCOPE_API_KEY 没读到，检查键名 / BOM / 占位符

# 4) 首次部署需灌 RAG 向量数据（否则 travel_rag / aviation_rag 为空集合）
docker compose -f docker-compose.yml exec api python scripts/ensure_qdrant_collections.py
docker compose -f docker-compose.yml exec api python scripts/ingest_travel_rag.py
docker compose -f docker-compose.yml exec api python scripts/ingest_airport_rag_fine.py --airports PVG
#    其余机场按需：ingest_airport_rag_fine.py --airports LJG / ingest_airport_rag_new.py --airports SYX,KGT,XNN

# 5) 本机冒烟（仅验证链路，不对外）
SID=$(curl -s -X POST http://127.0.0.1:8089/v1/sessions \
  -H 'Content-Type: application/json' \
  -d '{"user_token":"uid:smoke_test_001"}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["session_id"])')
curl -s -X POST http://127.0.0.1:8089/v1/chat \
  -H 'Content-Type: application/json' \
  -d "{\"user_token\":\"uid:smoke_test_001\",\"session_id\":\"$SID\",\"message\":\"上海有哪些好玩的\"}"
#    期望 200 + answer + request_id；data/logs/<今天>.jsonl 有 telemetry
```

> 若第 4 步脚本报缺文件，说明用的是精简包，请找我补 `data/knowledge/` 全量目录。

---

## 6. Nginx 变更（唯一动线上的地方）

**只新增一个 upstream，不要改原有 dify 配置，也不要动域名 / 证书 / 合法域名白名单。**

```nginx
upstream ai_agent {
    server 127.0.0.1:8089;      # 与 Nginx 同机；不同机填内网 IP
    keepalive 32;
}
# 原有 dify upstream 保持不动，用于回滚

location /agent/ {
    proxy_pass         http://ai_agent/;
    proxy_http_version 1.1;
    proxy_set_header   Host              $host;
    proxy_set_header   X-Real-IP         $remote_addr;
    proxy_set_header   X-Forwarded-For   $proxy_add_x_forwarded_for;
    proxy_set_header   Connection        "";
    proxy_read_timeout 70s;       # 略高于 wx.request 默认 60s
    proxy_buffering    off;       # 二期若上 SSE 必须关
}

# 管理端点不要对外暴露：/docs /redoc /chat /static /v1/admin/*
```

若原域名下已有业务 API 路径，把 agent 挂到其子路径（如 `/agent/v1/*`）即可。
改完 `nginx -t && nginx -s reload`。

> ⚠️ 上面这段 `location /agent/` 属于**阶段 ③（放流量）**，身份改造完成前**不要加到生产 Nginx**。
> 上云联调阶段只需把容器跑起来，见 §8.1 阶段门。

**灰度**：先按 uid 白名单或 1% 流量切到 agent，观察 30 分钟
（`/health`、`data/logs` 错误率、Qwen 耗时、配额 429 比例）。
**回滚**：注释掉 `location /agent/` 的 `proxy_pass` 或切回 dify upstream，秒级生效；
dify 服务在观察期内不要下线。

---

## 7. 验收清单（切流量前逐条确认）

- [ ] 四个容器 `Up (healthy)`，`restart: unless-stopped` 生效
- [ ] `/health` 四项全 true；冒烟 chat 返回 200
- [ ] RAG 灌库完成，检索能命中
- [ ] **阶段 ③ 放流量前 `AUTH_MODE` 已不是 `mock`**（阶段 ① 上云联调允许 mock，见 §8.1）
- [ ] 数据库 / Redis / Qdrant 端口未暴露公网；`ADMIN_TOKEN`、`POSTGRES_PASSWORD` 为强口令
- [ ] Nginx 已屏蔽 `/docs` `/redoc` `/chat` `/static` `/v1/admin/*`
- [ ] 域名 / 证书 / 合法域名沿用原配置，未新增域名
- [ ] `data/` 与三个命名卷（`_pgdata` / `_qdrant` / `_redisdata`）纳入备份
- [ ] 回滚开关验证过，能切回 dify
- [ ] `msgSecCheck` 内容安全链路未因替换后端而丢失

---

## 8. 安全红线与当前未完成项

### 8.1 可以先上云、后补改造（三阶段门）

| 阶段 | 能做什么 | `AUTH_MODE` | 公网可达 |
|---|---|---|---|
| ① 上云联调（周一–周三） | clone、起 4 容器、灌 RAG、`/health`、内网冒烟、压测、验证镜像与网络链路 | `mock` ✅ 允许 | **否**：8089 只绑 127.0.0.1，Nginx 不挂 agent location |
| ② 身份改造（周三–周四） | 落地登录接口 / 网关注入、切换 `AUTH_MODE`、清理 mock 期测试数据、重建镜像 | 必须已改 | 否 |
| ③ 灰度→正式（周四–周五） | 加 `location /agent/`、按 uid 1% 灰度、逐步放大 | 必须已改 | 是 |

**唯一红线是「阶段 ③ 之前必须完成 ②」，不是「上云之前」。**
阶段 ① 服务对公网不可见，mock 没有可被利用的入口，因此完全可以先把环境跑起来。

后补改造的成本很低：只改 `app/auth.py` 的 `parse_user_token` + 新增一个登录路由 +
`config.py` 补几个字段，然后 `docker compose -f docker-compose.yml up -d --build` 重建一次镜像。
**不换服务器、不换域名、不动 `/v1/*` 契约、不动容器拓扑**（`user_token` 已设计为对前端不透明）。
唯一例外：若选模式 B（网关注入可信 uid 头），Nginx 那条变更需与身份改造一起做，管理员要配合两次。

⚠️ **mock 期数据视为可丢弃**：切到真实 uid 后，老会话 / 配额 / LTM 会因 uid 变化而失效。
切换前清一次测试卷，或明确告知灰度用户「历史会话不保留」。

§1 的 6 问也不需要全部答完才能上云：阶段 ① 只要第 1 条（服务器可得）；
第 2 条（域名 / Nginx 位置）在阶段 ③ 前确认；第 3–6 条服务于兼容层与身份改造（阶段 ②）。
但请**今天就发出去并行等待**——管理员排期与前端提审才是真瓶颈，不能等代码写完再问。

阶段 ① 若确实需要从公司外网联调，用仅限公司 IP 的临时 location，**不要用于真实用户**：

```nginx
location /agent-internal/ {
    allow  <公司出口IP/网段>;
    deny   all;
    proxy_pass http://ai_agent/;
    proxy_read_timeout 70s;
}
```

### 8.2 红线

🔴 **`AUTH_MODE=mock` 不得伴随公网流量。**
当前 `app/auth.py` 只校验 `user_token` 是否以 `uid:` 开头，无任何验签。
只要有真实请求能到达，任何人构造 `uid:别人的id` 就能读 / 删他人会话、刷配额；
已有线上用户时 uid 可从抓包直接获得，不是理论风险。
**身份改造（模式 A `wechat` 或模式 B 网关注入可信 uid）由我方在阶段 ③ 前完成，尚未实现。**
详见 `contracts/v0.1/auth.md`。本机冒烟用 `uid:smoke_test_001` 仅限内网验证。

其它未完成项（不阻塞阶段 ① 上云，阻塞阶段 ③ 放流量）：

| 项 | 状态 |
|---|---|
| `/v1/auth/login` 登录接口 | 待实现（取决于 §1 第 4、5 条） |
| `Authorization` header 解析 | `gateway-api.md` 声明支持但 `routes.py` 未实现，按文档传必 401 |
| dify 兼容路由（免前端发版） | 待实现，形状取决于 §1 第 3 条 |
| 外部调用统一超时预算 | 待加（Qwen + Qdrant + 地图 + 天气串行可能顶穿 60s） |

---

## 9. 故障速查

| 现象 | 排查 |
|---|---|
| `qwen_configured=false` | `.env` 键名 / BOM / 占位符；`env_file_encoding` 已用 `utf-8-sig` |
| compose 报 `POSTGRES_PASSWORD` 必填 | `.env` 未设置强口令，这是有意设置的护栏 |
| api 起不来、Postgres 连接失败 | `docker compose -f docker-compose.yml logs postgres`；卷里残留旧密码时需对齐或清卷 |
| 重启后配额 / 预占丢失 | 必须用 `docker-compose.yml`（Redis 已开 AOF + 独立卷），别用开发版 `docker-compose.yml` |
| RAG 检索为空 | 未灌库，执行 §5 第 4 步；确认 `QDRANT_URL=http://qdrant:6333` |
| 改代码后不生效 | prod 已去掉源码热挂载，必须 `up -d --build` 重新构建 |
| chat 超 60s 断开 | 一期走同步 `/v1/chat` + 超时兜底；二期上 SSE / 异步任务轮询 |

---

## 10. 附：仓库里其余文档

| 文件 | 用途 |
|---|---|
| `docs/deploy-runbook.md` | 我方内部部署手册（含倒排与待办，你不必读） |
| `contracts/v0.1/auth.md` | 身份与鉴权契约 |
| `contracts/v0.1/gateway-api.md` | `/v1/*` 接口契约 |
| `docs/miniprog-session-contract.md` | 小程序会话三态契约（方案 A） |
| `.env.example` | 完整环境变量模板（UTF-8 无 BOM） |
| `docker-compose.yml` | 生产编排（本文件使用的就是它） |
