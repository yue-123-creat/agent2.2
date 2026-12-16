# 旅游检索：RetrievalFilter 字段表 + Flag 命名

> 状态：**agent2.2 已实现**（`retrieval_filter.py` + `parallel_retriever.py` + `answer_travel` 接线）  
> 范围：仅旅游支线并行检索；航空仍用 `airport_code` / 服务大类，不复用本 tags 模型。

## 1. 约束分层（产品语义）

| 层级 | 含义 | 召回 | 排序 / Rerank | 空结果策略 |
|------|------|------|---------------|------------|
| **must** | 不满足则不应进入可用候选 | SQL / Qdrant **硬过滤** | 误入则丢弃或垫底 | 澄清或沿用 STM；**禁止**为凑结果跨城 |
| **should** | 希望满足；不满足可保留 | **禁止**作前置强过滤 | 渐进降权 + 命中加分 + 第二排序键 `hit_n` | 仍出同城结果，文案说明未标到的标签 |

定稿示例：

- `city` → **must**
- 明确景点名 `spot` → **must**（有则滤；无则不加）
- `tags`（含「免费」「夜游」等）→ **should**
- `type` / 品类 → 默认 **should**（词表不齐时勿升 must）

多 tag：**软 AND 加分，非硬 AND**（命中越多越好，缺一不淘汰）。

---

## 2. 核心对象：`RetrievalFilter`

建议挂在旅游检索入参 / `stm_slots` 旁路键（实现时可放 `slots["retrieval_filter"]`，**不必**整份写回长期 STM；观测用 flag 即可）。

### 2.1 字段表

| 字段 | 类型 | 层级 | 说明 | 来源（优先级） |
|------|------|------|------|----------------|
| `city` | `string` | must | 展示用城市名 | Ingest `city`/`destination` → 规范化 |
| `city_norm` | `string` | must | SQL / 向量过滤键 | `kb_normalize` / 同现有 PG 检索 |
| `spot` | `string \| null` | must* | 明确景点时硬滤 | Ingest `spot`/`attraction`；*仅非空时生效 |
| `spot_norm` | `string \| null` | must* | 规范化景点名 | 同上 |
| `type` | `string \| null` | should | 品类：景点/美食/… | Ingest 或规则；未识别则 null |
| `should_tags` | `string[]` | should | 已对齐词表的标签 | 路由线索 + `TAG_VOCAB` / 映射表 |
| `should_raw` | `string[]` | — | 用户原词（免费/夜游） | 抽取原文，便于标注与话术 |
| `must_ok` | `bool` | — | 是否具备可执行 must（至少有 city_norm 或 spot） | 代码计算 |
| `version` | `int` | — | schema 版本，当前 `1` | 常量 |

### 2.2 「免费」等特殊映射

| `should_raw` | 规范化 | PG 匹配 | 向量 / 正文弱命中 |
|--------------|--------|---------|-------------------|
| 免费、免票、不收门票 | `免费` ∈ `should_tags` | `is_free=true` **或** tags 含「免费」 | 正文含免票/免费开放等（分低于结构化） |
| 夜游、夜景、晚上好看 | `夜景`（或词表等价） | tags 命中 | 正文「夜景/夜游」 |
| 亲子、带娃 | `亲子游` | tags 命中 | 正文弱命中 |

未进入 `TAG_VOCAB` 的 raw：**保留在 `should_raw`**，可参与 rerank Prompt / 主答标注，但不进 SQL tag 数组硬匹配。

### 2.3 JSON 示例

```json
{
  "version": 1,
  "city": "成都",
  "city_norm": "成都",
  "spot": null,
  "spot_norm": null,
  "type": "景点",
  "should_tags": ["免费", "夜景"],
  "should_raw": ["免费", "夜游"],
  "must_ok": true
}
```

---

## 3. 通道行为（带同一 Filter）

| 通道 | must | should | 超时 / 失败 |
|------|------|--------|-------------|
| **SQL（attraction_kb）** | `city_norm`（+ 可选 spot）WHERE | 召回后加分排序；**不用** `WHERE tags @> 全部 should` | 超时则仅用向量侧 |
| **Qdrant（travel_rag）** | payload `city`（+ 可选 `spot_name`）Filter | **不进** must-filter；payload.tags 供加分/观测 | 超时则仅用 SQL |
| **Rerank** | Prompt：非同城靠后/忽略 | Prompt 偏好 + 后处理阶梯分 | 失败则用召回序 + 本地加分 |
| **主答上下文** | 标注 must✓/✗ | 标注每个 tag hit/miss | — |

并行总预算与分通道超时（实现期配置，名称见 §5）：不因 should 全 miss 而去掉 city must。

---

## 4. 计分与排序（定稿参数名）

### 4.1 命中统计（每个候选）

| 符号 | 含义 |
|------|------|
| `should_n` | `len(should_tags)`；为 0 则跳过降权/加分 |
| `hit_n` | 命中的 should_tags 数（免费可用 is_free 或 tag） |
| `miss_n` | `should_n - hit_n` |

### 4.2 渐进降权（未命中）

`score_after_miss = score_base * MISS_FACTOR[miss_n]`

| 配置键（建议） | miss_n | 默认值 |
|----------------|--------|--------|
| `TRAVEL_SHOULD_MISS_FACTOR_0` | 0 | `1.00` |
| `TRAVEL_SHOULD_MISS_FACTOR_1` | 1 | `0.85` |
| `TRAVEL_SHOULD_MISS_FACTOR_2` | 2 | `0.70` |
| `TRAVEL_SHOULD_MISS_FACTOR_3` | ≥3 | `0.60`（地板） |

**禁止**固定统一 ×0.5。

### 4.3 命中加分（软 AND）

`score_final = score_after_miss * (1 + HIT_BONUS_PER_TAG * hit_n)`，封顶 `HIT_BONUS_CAP`。

| 配置键 | 默认 | 含义 |
|--------|------|------|
| `TRAVEL_SHOULD_HIT_BONUS_PER_TAG` | `0.10` | 每命中 1 个 tag +10% |
| `TRAVEL_SHOULD_HIT_BONUS_CAP` | `0.30` | 最多 +30% |

### 4.4 最终排序键

1. `score_final`（或 Rerank 分经上述处理后）  
2. `hit_n` **降序**  
3. 可选：SQL/向量原始分  

Rerank 若走 Prompt 偏好：可减弱 4.2/4.3 的幅度，但 **第二键 `hit_n` 建议保留** 作稳定兜底。

---

## 5. Flag / Tag 命名

命名约定：

- 路由 / 图状态异常 → `abnormal_tags`（与现网一致）  
- 旅游支线结果 → `domain_flags`  
- 前缀：`travel_filter_*`（过滤对象）、`travel_retr_*`（并行检索）、`travel_should_*`（should 计分）

### 5.1 过滤构建（ingest / normalize）

| flag | 含义 |
|------|------|
| `travel_filter_built` | 已生成 `RetrievalFilter` |
| `travel_filter_must_city` | must 含 city |
| `travel_filter_must_spot` | must 含 spot |
| `travel_filter_must_missing` | `must_ok=false`（无城无景点，不宜广搜） |
| `travel_filter_should_tags` | `should_tags` 非空 |
| `travel_filter_should_mapped_free` | raw「免费」已映射到 is_free/tag |
| `travel_filter_type_should` | 写入了 type（should） |

### 5.2 并行检索

| flag | 含义 |
|------|------|
| `travel_retr_parallel` | 本轮启用 SQL∥向量 |
| `travel_retr_sql_ok` | SQL 通道成功 |
| `travel_retr_sql_empty` | SQL 同城无命中 |
| `travel_retr_sql_timeout` | SQL 超时 |
| `travel_retr_rag_ok` | Qdrant 成功 |
| `travel_retr_rag_empty` | 向量无命中 |
| `travel_retr_rag_timeout` | 向量超时 |
| `travel_retr_rag_city_filter` | 向量使用了 city must filter |
| `travel_retr_rag_spot_filter` | 向量使用了 spot must filter |
| `travel_retr_partial` | 仅一路有结果（另一路空/超时） |
| `travel_retr_budget_hit` | 触达总超时预算，用已完成通道 |

### 5.3 Should 计分 / Rerank

| flag | 含义 |
|------|------|
| `travel_should_rescore` | 应用了 miss 降权或 hit 加分 |
| `travel_should_all_hit` | 入选 top 中存在 `hit_n==should_n` |
| `travel_should_all_miss` | 全部候选 `hit_n==0`（仍可能同城有结果） |
| `travel_should_prompt_rerank` | Rerank Prompt 写入了 should 偏好 |
| `travel_should_score_rerank` | 对 Rerank 分做了数值后处理 |

### 5.4 主答上下文

| flag | 含义 |
|------|------|
| `travel_constraints_annotated` | evidence 已写入 hit/miss 标注 |
| `travel_should_explained` | 模型被要求根据 miss 做说明（prompt 侧） |

### 5.5 与现有 flag 并存（勿改名）

| 现有 | 关系 |
|------|------|
| `travel_llm_rerank` | 景点卡列表 LLM 重排（非 Qdrant chunk） |
| `low_rag` | 名片/检索空 |
| `travel_pref_llm` / soft tags | 无 city 的偏好引导；有 `must_ok` 后走本 Filter，不走 soft 短路 |

---

## 6. 主答上下文标注格式

每个入选景点或 chunk 附带（短、可 JSON）：

```json
{
  "name": "某某公园",
  "must": {"city": "成都", "ok": true},
  "should_hit": ["免费"],
  "should_miss": ["夜景"]
}
```

对用户话术约束（写进 travel reply system 或 evidence note）：

- 不得把 `should_miss` 说成已满足  
- 可说明「库内未明确标注夜游，但同城且免费/更合适」  
- 不得为凑标签推荐外地

---

## 7. 配置键一览（实现期）

| 键 | 默认 | 说明 |
|----|------|------|
| `TRAVEL_RETR_PARALLEL_ENABLED` | `true` | 旅游并行检索总开关 |
| `TRAVEL_RETR_TOTAL_TIMEOUT_MS` | `800` | 并行总预算 |
| `TRAVEL_RETR_SQL_TIMEOUT_MS` | `300` | SQL 单通道 |
| `TRAVEL_RETR_RAG_TIMEOUT_MS` | `600` | 向量单通道 |
| `TRAVEL_SHOULD_MISS_FACTOR_1` | `0.85` | 未命中 1 |
| `TRAVEL_SHOULD_MISS_FACTOR_2` | `0.70` | 未命中 2 |
| `TRAVEL_SHOULD_MISS_FACTOR_3` | `0.60` | 未命中 ≥3 |
| `TRAVEL_SHOULD_HIT_BONUS_PER_TAG` | `0.10` | 每命中 +10% |
| `TRAVEL_SHOULD_HIT_BONUS_CAP` | `0.30` | 加分上限 |

---

## 8. 非目标（本页明确不做）

- 航空支线 tags 过滤  
- should tags 作为 Qdrant/SQL 前置强过滤  
- 固定 ×0.5 降权  
- 硬 AND（缺一标签即丢弃）  
- 为凑 should 而跨 `must.city` 召回  

---

## 9. 实现顺序建议（备忘）

1. `build_retrieval_filter` + flags（`travel_filter_*`）  
2. SQL 同城 + should 加分排序  
3. Qdrant city must 并行 + 超时  
4. Rerank Prompt + 后处理（miss/hit）+ `hit_n` 第二键  
5. evidence 标注（`travel_constraints_annotated`）  
6. upsert 补 `tags`/`is_free` 到 chunk payload（加分用，仍非 must-filter）
