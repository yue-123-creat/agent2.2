# 向量库与块编号优化

> 范围：`aviation_rag`（航空域向量库）+ `airport_services.rag_links.guide_chunk_ids`（块编号）

## 一、为什么要改

### 1.1 旧编号的问题

旧格式 `chunk_{slug}_{nn}_{topic}`，例如 `chunk_ljg_32_lounge`：

- **`nn` 是跨分类的全局序号**。想知道 `32` 属于哪一类必须看尾部 `lounge`；
  一眼看去 `chunk_ljg_32_lounge` 和 `chunk_ljg_32_checkin` 长得几乎一样。
- **锚定粒度太粗**。`guide_chunk_ids` 是「某机场某分类下**全部**块」的列表，
  实测每个 `(机场, 分类)` 有 1–14 个 ID，单次请求要带一长串 `MatchAny`。
- **无法做硬过滤**。payload 里虽然有 `topic`，但当时**没建 payload index**，
  只能靠 chunk_id 字符串匹配。

### 1.2 性能真相（实测，容器内）

先纠正一个直觉：**块编号对检索延迟几乎没有影响**。

| 环节 | 耗时 | 说明 |
|---|---|---|
| Qdrant 向量检索 | **7 ms** | 过滤策略之间差异 < 2 ms |
| DashScope embed | **400–700 ms** | 网络往返，真正的瓶颈 |
| DashScope rerank | **270–670 ms** | 候选 ≥ 阈值时才发生 |

164 个点的 collection，即使没建向量索引，全量扫描也只要 7ms。
所以「换编号能不能更快」的答案是：**不能**。但换编号能解决另一个更重要的
问题——**答得对不对**。

## 二、新编号方案

### 2.1 格式

```
chunk_{CODE}_{topic}_{nn}
   │      │      │  └─ 该机场该分类内的序号（两位，从 01 开始）
   │      │      └──── 服务分类：transport / navigation / checkin / facility / lounge / emergency / policy
   │      └─────────── 机场 IATA 三字码（大写）
   └────────────────── 固定前缀
```

实例：`chunk_PVG_transport_01`、`chunk_LJG_checkin_11`、`chunk_WNZ_emergency_14`

定义位置：`app/rag/aviation_chunk_id.py`

```python
aviation_chunk_id("pvg", "transport", 1)   # → "chunk_PVG_transport_01"
parse_aviation_chunk_id("chunk_PVG_transport_01")
# → {"airport_code": "PVG", "topic": "transport", "seq": 1}
is_legacy_chunk_id("chunk_ljg_32_lounge")   # → True（旧格式判定）
```

**分类内独立编号**是关键：序号上限 = 该分类块数，粒度一眼可见
（`chunk_LJG_checkin_11` 说明 LJG 的 checkin 有 11 块）。

### 2.2 编号可解析 → 锚定改硬过滤

编号结构化后，**`topic` 可以从 chunk_id 直接反推**，于是锚定方式从
「按 chunk_id 列表 MatchAny」改成「`airport_code` + `topic` 双条件硬过滤」：

```python
# app/rag/search.py
topics = _topics_from_chunk_ids(ids)          # 从块编号反推分类
topic_f = _topic_filter(airport_code=code, topics=topics)
# → Filter(must=[airport_code == "PVG", topic == "transport"])
```

两个短值都命中 payload 索引，请求体不随块数增长。

## 三、容错能力对比（新方案的核心价值）

评测脚本：`scripts/eval_rag_robustness.py`
（query = 「浦东机场 机场巴士 地铁 出租车」，目标 = PVG/transport）

| 异常场景 | 旧（chunk_id MatchAny） | 新（airport_code + topic） |
|---|---|---|
| A. `guide_chunk_ids` 为空 | ⚠️ 退化为全库扫描，**混入其他机场** | ✅ 只出 PVG |
| B. `guide_chunk_ids` 含已删除块 | ❌ **0 命中，检索不到** | ✅ 5/5 全对 |
| C. `guide_chunk_ids` 维护错位 | ❌ **返回 LJG 的内容（答错机场）** | ✅ 自动纠正到 PVG |
| D. 正常 | ✅ | ✅ |

场景 C 是最危险的：`airport_services.rag_links` 手工维护出错时，
旧方案会静默返回**另一个机场**的内容；新方案因为 `airport_code` 是
硬过滤条件，天然免疫。

场景 B 也很实际：改块编号或重灌库后，PG 里的旧 ID 会失效，
旧方案直接检索不到内容。

## 四、速度优化

按「先质量后速度」推进，瓶颈定位后针对性处理。

### 4.1 embedding 缓存（`app/rag/embed_cache.py`）

DashScope embed 单次 400–700ms，是检索链路的最大固定开销。
同一句 query 在短时间内反复出现非常常见（多轮追问、同一意图重试、
agent 编排里同一 query 调多次）。

两级缓存：
1. **进程内 LRU**（默认开启，512 条，零依赖，命中最快）
2. **Redis**（跨副本共享，key `emb:{sha256}`）

```python
from app.rag.embed import embed_query   # 已内置缓存，调用方无需改动
```

配置：`RAG_EMBED_CACHE_ENABLED=true` / `RAG_EMBED_CACHE_TTL_SEC=1800`

### 4.2 rerank 阈值下调 + 结果缓存

结构化锚定后候选池天然收窄（= 该机场该分类的块数），多数场景不足 8 条，
此时 rerank 的收益有限而成本固定（270–670ms）。

- `RAG_RERANK_MIN_CANDIDATES`：`3` → **`8`**（候选不足直接跳过精排）
- 新增 `RAG_RERANK_CACHE_TTL_SEC=600`：相同 `(query, 候选集)` 直接复用排序结果

### 4.3 实测效果

容器内实测（`scripts/_probe_rag_latency.py`）：

| 场景 | 优化前 | 优化后 |
|---|---|---|
| 冷启动（候选 < 8，rerank 跳过） | 500–1100 ms | **366–572 ms** |
| 冷启动（候选 ≥ 12，rerank 保留） | ~1100 ms | ~1120 ms |
| **热缓存** | — | **28–33 ms**（约 20–35× 提速） |
| 换 query、同候选 | — | 490–600 ms（仅 embed 成本） |

5 个真实用例中 4 个因候选不足 8 直接跳过 rerank。

### 4.4 payload index 补建

`ensure_collections` 原来只在 collection **不存在**时建索引，
已存在的 collection 永远补不上。现在改为：
- 新建时全建
- 已存在时**补建缺失的索引**（含 `topic`）

索引清单：`chunk_id` / `city` / `spot_name` / `airport_code` / `domain` / `topic` / `tags`

## 五、影响面

### 5.1 数据迁移

新编号 → 新 point_id（`uuid5(chunk_id)`）→ 旧点位必须删除，否则残留。
`ingest_airport_rag_fine.py` 已内置 `delete_airport_points()`，
灌库时按 `airport_code` 先删后插，并回填 PG 的 `rag_links`。

```bash
docker exec agent22-api python scripts/ingest_airport_rag_fine.py --airports LJG,WNZ,LYA,PVG,JHG
```

现状：5 个机场 164 点 → **192 点**（LYA 从 18 → 46，因重建了丢失的 ingest 脚本）

### 5.2 LYA 灌库脚本重建

`ingest_lya_airport_rag.py` 此前丢失，只剩原始文本
`data/knowledge/_lya_airport_raw.txt`。已重建：
- LYA 原文章节用中文序号（「一、机场概览」），与其他机场结构不同
- 按关键词规则把原文行归入 7 个分类（一行可命中多分类 → 复制）
- `commercial`（商业/免税/餐饮）经 `CAT_ALIAS` 并入 `lounge`
- 未归类行兜底进 `emergency`，不丢事实

### 5.3 兼容性

- `search_aviation_rag` 保留 `_anchored_filter`（chunk_id MatchAny）作为
  **精确指定块**的路径；常规锚定走 topic 过滤。
- 旧编号（`chunk_ljg_32_lounge`）的 topic 仍可从尾部反推，
  `_topics_from_chunk_ids` 兼容两种格式。

## 六、配置项

```bash
# .env
RAG_RERANK_MIN_CANDIDATES=8      # was 3
RAG_RERANK_CACHE_TTL_SEC=600      # new
RAG_EMBED_CACHE_ENABLED=true      # new
RAG_EMBED_CACHE_TTL_SEC=1800      # new
```

## 七、验证

```bash
python -m pytest tests/ -q                          # 350 passed
python scripts/verify_8082.py                       # 23/23 集成回归
docker exec agent22-api python scripts/eval_rag_recall.py
docker exec agent22-api python scripts/eval_rag_robustness.py
```

相关测试：`tests/test_rag_chunk_id_and_cache.py`（20 个用例）
