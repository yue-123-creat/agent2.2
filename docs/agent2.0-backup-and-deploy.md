# agent2.0 备份、改动清单与上云替换说明

> **工作约定（必须遵守）**  
> 1. 目录 `D:\Projects\agent2.0` 为本阶段 **备份 + 开发树**。  
> 2. **后续所有代码改动只在 `agent2.0` 中完成**，在备份环境测试确认无误后，再覆盖原项目 `D:\Projects\airline_travel_agent` 对应文件。  
> 3. 未测通前，不要直接改原项目业务代码，也不要用未验证的文件直接上云。  
> 4. 覆盖原项目 / 上云时：按本文「替换文件清单」逐项复制，禁止整目录盲拷（避免误带 `.env` 到公开渠道、误删数据卷说明等）。

---

## 1. 备份信息

| 项 | 值 |
|---|---|
| 备份名 | `agent2.0` |
| 备份路径 | `D:\Projects\agent2.0` |
| 源项目 | `D:\Projects\airline_travel_agent` |
| 创建方式 | 源码复制（已排除 `.venv` / `__pycache__` / `.git` / `qdrant_storage.tgz` / `backup.sql`） |
| 备份内含 `.env` | 是（仅本机联调；**勿提交仓库、勿发公开群**） |

### 1.1 并排对比（两套 Compose）

| 栈 | Compose | 入口 | 说明 |
|---|---|---|---|
| 原项目 | `airline_travel_agent/docker-compose.prod.yml` | `http://127.0.0.1:8080` | 基线代码 |
| agent2 | `agent2.0/docker-compose.compare.yml` | `http://127.0.0.1:8081` | 优化代码；**共用**原栈 postgres/redis/qdrant |

```powershell
# 原栈
cd D:\Projects\airline_travel_agent
docker compose -f docker-compose.prod.yml up -d --build api

# agent2 单独挂起（Docker Desktop 里会看到项目名 agent2 / 容器 agent2-api）
cd D:\Projects\agent2.0
docker compose -f docker-compose.compare.yml up -d --build
```

从备份覆盖回原项目示例（测通后执行）：

```powershell
# 按清单逐个复制，勿整树覆盖
Copy-Item D:\Projects\agent2.0\app\intent_guards.py D:\Projects\airline_travel_agent\app\intent_guards.py -Force
```

上云前在原项目或服务器上再 `docker compose -f docker-compose.prod.yml up -d --build api`（视改动是否含镜像内代码而定）。

---

## 2. 已完成改动（Ingest 受限短路，对应方案中的路由短路收窄版）

> 说明：按约定只对「打招呼 / 明确单点查天气」跳过 Ingest；多轮省略主语（如「那怎么走？」）仍走 LLM Ingest。  
> 该步已在创建源项目**完成并已打进本备份。

| 文件 | 作用 |
|---|---|
| `app/intent_guards.py` | 新增 `is_standalone_weather_query`、`rule_ingest_shortcut`；收窄短路策略 |
| `app/graph/pipeline.py` | `_ingest_route` 使用 `rule_ingest_shortcut`；保留多轮 Ingest |
| `tests/test_intent_guards.py` | 天气短路 / 多轮不得短路 用例 |

Telemetry 标记：`ingest_skipped_greeting` / `ingest_skipped_weather`（出现时无 `ingest_route`）。

---

## 3. A2（短事实）— 决策：不跳过 travel_reply

> 仍用模板草稿 + **轻度润色**，不把「0 次收尾 LLM」作为优化项。无需为 A2 单独替换服务器文件。

---

## 4. A3（travel_reply evidence 瘦身）— 已在 agent2.0 实装

> 只瘦喂给 `travel_reply` 的要点；估算 token ≤ 1000。插图见 §4.1 占位符（优先）+ weave 兜底。

| 文件 | 改动 |
|---|---|
| `app/travel/service.py` | `_spot_evidence_card` 白名单；删除 `spots_mixed_md`；spots≤3；行程截断；`_cap_travel_evidence_payload`；compose 收紧 history/summary |
| `tests/test_travel_evidence_slim.py` | 无 URL / 无 mixed_md / 预算门禁 |
| 本文 | 记录清单与上云替换 |

**测通后覆盖原项目 / 上云最小集：**

```text
app/travel/service.py
```

```bash
docker compose -f docker-compose.prod.yml up -d --build api
```

---

## 4.1 占位符插图 — 已在 agent2.0 实装（与 A3 同文件）

| 文件 | 改动 |
|---|---|
| `app/travel/service.py` | `build_photo_placeholders` / `resolve_photo_placeholders` / `_apply_travel_photo_pipeline`；evidence 只带 `[图片N]`；compose 后替换为 `![](url)`，失败则 weave 兜底 |
| `tests/test_photo_placeholders.py` | 替换 / 全局编号 / evidence 无 http |

## 4.2 Python 算完 / travel_reply 只写 — 已在 agent2.0 实装

| 文件 | 改动 |
|---|---|
| `app/travel/service.py` | `prefetch_travel_conclusions`（天气+相邻驾车并行）；evidence.`conclusions`；卡字段加 `duration`；`travel_reply` **不再** `chat_with_tools` |
| `app/tools/weather.py` | `format_weather_conclusion_tag` |
| `tests/test_travel_conclusions.py` | 天气标签 / evidence 无坐标 / 驾车预取 mock |

**上云最小集（测通并覆盖原项目后再传）：**

```text
app/travel/service.py
app/tools/weather.py
```

---

## 5. 其它已在源项目存在、备份中一并带上的运维相关改动

| 文件 | 说明 |
|---|---|
| `docker-compose.prod.yml` | Qdrant `QDRANT__SERVICE__API_KEY`；本机调试用 `127.0.0.1:5432` 映射 |
| `.gitignore` | 忽略 `qdrant_storage.tgz`、`backup.sql` |
| `.env` | 生产项：`POSTGRES_*`、`ADMIN_TOKEN`、`QDRANT_API_KEY`（**仅私发**） |

---

## 6. 上传云服务器：要替换哪些

### 6.1 原则

- 服务器上已有完整仓库 / 目录时：**只替换变更文件**，然后重建 **api** 镜像（代码在镜像内，见 `docker-compose.prod.yml`）。  
- **不要**把本机 `.venv`、`data/logs`、向量包误当日常热更。  
- `.env` 与代码分开：密钥私发；若服务器 `.env` 已配齐，不必每次覆盖。

### 6.2 当前（仅 Ingest 短路）上云最小替换集

```text
app/intent_guards.py
app/graph/pipeline.py
```

（测试文件可选，服务器可不传。）

然后在服务器项目根目录：

```bash
docker compose -f docker-compose.prod.yml up -d --build api
```

### 6.3 A3 合并后上云增量

```text
app/travel/service.py
```

再 `--build api`。

### 6.4 占位符合并后上云增量

```text
app/travel/service.py
app/travel/photo_policy.py          # 若有改
docs/travel-reply-images-protocol.md  # 文档可选
```

再 `--build api`。

### 6.5 若 compose / 环境也有变更

```text
docker-compose.prod.yml
.env          # 私发，勿进公开渠道
```

```bash
docker compose -f docker-compose.prod.yml up -d
# 若仅 api 代码变：up -d --build api
# 若 qdrant 环境变量变：up -d qdrant api
```

### 6.6 数据类（与代码替换分开）

| 产物 | 用途 |
|---|---|
| `backup.sql` | Postgres 恢复 |
| `qdrant_storage.tgz` | 向量库恢复 |
| 不通过「替换 py 文件」完成 | 见既有交接说明 |

---

## 7. 推荐工作流（之后每一阶段）

```text
① 在 D:\Projects\agent2.0 改代码
② 本地 pytest / 会话页冒烟
③ 更新本文「已完成 / 上云替换清单」
④ 测通后：Copy-Item 覆盖到 airline_travel_agent 对应文件
⑤ 原项目再打镜像验证（可选）
⑥ 按 §6 清单 scp/rsync 到云服务器并 compose build
```

---

## 8. 修订记录

| 日期 | 内容 |
|---|---|
| 2026-11-25 | 创建 `agent2.0` 备份；记录 Ingest 受限短路已改文件；列出 A2 / 占位符计划文件与上云替换原则 |
| 2026-11-25 | A2 定为不跳过润色；A3 evidence 瘦身已在 `agent2.0` 实装（`app/travel/service.py`） |
| 2026-11-25 | 占位符插图已在 `agent2.0` 实装（同 `app/travel/service.py`）；全链路调通后再上云覆盖 |
| 2026-11-25 | 「Python 算完，大模型只写」：天气/驾车结论预取写入 evidence；travel_reply 去掉 weather tool；短事实仍轻润色（B） |
