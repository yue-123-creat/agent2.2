# scripts/ 用途说明

只保留项目运行维护中实际会用到的脚本。日常维护反复跑的一律标 ✅。

---

## 一、数据库初始化

| 文件 | 用途 |
|---|---|
| ✅ `init_db.sql` | P0 sessions + STM + 配额流水。**compose 首次启动自动执行** |
| ✅ `init_aviation_kb.sql` | `airport_kb` / `airport_services` / `airline_kb` DDL（可重复执行） |
| ✅ `init_attraction_kb.sql` | `attraction_kb` DDL（旅游侧） |

## 二、数据入库

### 机场服务（航空域）

`airport_services`（结构化服务表）由 `*_airport_services.sql` 灌库；
`aviation_rag`（向量库）由 `ingest_airport_rag_*.py` 灌。

| 机场 | 结构化 SQL |
|---|---|
| 丽江 LJG | `airports_service.sql` |
| 浦东 PVG | `pvg_airport_services.sql` |
| 西双版纳 JHG | `jhg_airport_services.sql` |
| 温州 WNZ | `wnz_airport_services.sql` |
| 洛阳 LYA | `lya_airport_services.sql` |
| 三亚 SYX | `syx_airport_services.sql` |
| 甘孜康定 KGT | `kgt_airport_services.sql` |
| 西宁 XNN | `xnn_airport_services.sql` |

RAG 灌库：

- `ingest_airport_rag_fine.py`：细粒度切块 + 结构化编号（`--airports LJG`）
- `ingest_airport_rag_new.py`：按章节语义分类切块（`--airports SYX,KGT,XNN`）
- `sync_airport_services_from_xlsx.py`：**通用**地从 Excel 生成 `*_airport_services.sql` 并灌库
  （`--airports KGT,XNN --apply`、`--backfill-rag` 回填 `rag_links`）
- `docx_to_text.py`：机场指引 docx → 带层级标记的纯文本（切块入库的前置步骤）

**块编号规范**：`chunk_{CODE}_{topic}_{nn}`（如 `chunk_PVG_transport_01`）

- `{CODE}` 机场三字码大写；`{topic}` 服务分类；`{nn}` **该机场该分类内**的序号
- 定义在 `app/rag/aviation_chunk_id.py`，改编号规则要同步重跑灌库

### 基础数据

| 文件 | 用途 |
|---|---|
| ✅ `import_airport_city_kb.py` | 机场 / 城市基础表入库 |
| ✅ `import_attraction_kb.py` | 景点库入库（`data/knowledge/attractions_enriched.json`） |
| ✅ `ingest_general_aviation_rules.py` | 通用航空规则入库（源：`docs/general-aviation-rules.md`） |

### RAG / 向量库

| 文件 | 用途 |
|---|---|
| ✅ `ensure_qdrant_collections.py` | 一键确保 `travel_rag` / `aviation_rag` 两个 Collection 存在且维度正确 |
| ✅ `ingest_travel_rag.py` | 回填 PG + 可选 upsert Qdrant（`--pg-only` / `--upsert-qdrant`） |

## 三、维护 / 回填

| 文件 | 用途 |
|---|---|
| ✅ `backfill_airport_kb_updated_at.py` | 回填 `airport_kb.updated_at`（`--apply` 才写库） |
| ✅ `backfill_airport_coords.py` | 回填机场坐标 |
| ✅ `dump_tool_registry.py` | 打印工具注册表 + broker 状态（容器内：`docker exec agent22-api python scripts/dump_tool_registry.py`） |
| ✅ `verify_8082.py` | 全能力回归：健康 / 官网静态 / 航班动态 / 中转风险 / 证据契约。**改代码后必跑**（`--port 8089` 指向当前端口） |
| `pull-images.ps1` | 用 DaoCloud 国内源拉镜像并 tag 成官方名（compose 与上云保持一致） |

---

## 约定

- `*_airport_services.sql` 里 `details` 是 `{"text": "..."}` 包装，空值存 `{}`
- `location` 存原文 `applicable_scene`，空值存 `NULL`
- `rag_links.guide_chunk_ids` 先留空，细粒度切块后再回填
- 航空域脚本统一遵守 T1~T4 承诺级别

### `airport_kb` 的两个日期字段（别搞混）

| 字段 | 语义 | 来源 | 正文措辞 |
|---|---|---|---|
| `updated_at` | **知识库入库时间**（这条知识什么时候进我们库） | `airport_services.created_at` 推断 | 「本条知识入库于 X」 |
| `doc_version` | **官网文档自身的版本日期**（印在文档标题页上的） | 人工登记（目前只有 LJG 有） | 「官网文档版本 Y」 |

⚠️ `updated_at` **不是**官网更新日期。官网可能早就更新过，只是我们最近才入库 ——
正文写成「官网信息更新于 X」是假陈述。两个都有时正文会说：
「官网文档版本 Y，本条知识入库于 X。」

- 回填：`python scripts/backfill_airport_kb_updated_at.py --apply`
- ⚠️ `import_airport_city_kb.py` 与 `backfill_airport_coords.py` **不再写**这两个字段
  （会冲掉回填结果）
