# scripts/ 用途说明

按用途分类。带 ✅ 的是日常维护会反复跑的；其余是特定场景触发或历史遗留。

---

## 一、验证 / 冒烟（日常用）

| 文件 | 用途 |
|---|---|
| ✅ `verify_8082.py` | agent2.2 (8082) 全能力回归：健康 / 官网静态 / 航班动态 / 中转风险 / 证据契约。**改代码后必跑** |
| ✅ `smoke_transfer_risk.py` | 中转风险单链路冒烟（直连本地，不依赖容器） |
| ✅ `dump_tool_registry.py` | 打印工具注册表 + broker 状态（容器内跑：`docker exec agent22-api python scripts/dump_tool_registry.py`） |
| `p1_smoke_kb_tools.py` | 旅游侧 P1 冒烟（SQL 检索 / 高德路径 / 行程结构） |
| `p0_accept_quota.py` | P0 验收：并发不超卖 |
| `p0_accept_restart.py` | P0 验收：重启后会话仍在 |
| `p0_accept_sessions.py` | P0 验收：session 隔离 / LTM 注入 |

## 二、飞常准（Variflight）诊断

| 文件 | 用途 |
|---|---|
| `probe_variflight_http.py` | 走本地 API 的紧凑边界报告（34 用例，读 `data/variflight_probe_cases.json`） |
| `show_variflight_fields.py` | 逐工具字段结构 dump（走本地 API） |
| `probe_variflight_boundaries.py` | 直连 MCP 的参数边界探测（缺参/空/格式错/越界），需 `.env` 里的 key |
| `verify_variflight_registry.py` | 本地 ToolSpec vs 远端 schema 快照一致性校验 |
| `dump_variflight_schemas.py` | **刷新**远端 schema 快照 `data/variflight_mcp_tools.json`（改工具后跑） |

## 三、数据库初始化

| 文件 | 用途 |
|---|---|
| ✅ `init_db.sql` | P0 sessions + STM + 配额流水。**compose 首次启动自动执行** |
| ✅ `init_aviation_kb.sql` | `airport_kb` / `airport_services` / `airline_kb` DDL（可重复执行） |
| `init_attraction_kb.sql` | `attraction_kb` DDL（旅游侧） |
| `create_attraction_kb_browse_view.sql` | `attraction_kb` 浏览视图 |

## 四、机场数据入库（航空域）

每个机场一套：`airport_services`（结构化服务表）由 `*_airport_services.sql` 灌库；
`aviation_rag`（向量库）由 `ingest_*_airport_rag.py` 灌。

| 机场 | 结构化 SQL | RAG 灌库 |
|---|---|---|
| 丽江 LJG | `airports_service.sql` | `ingest_ljg_airport_rag.py` |
| 浦东 PVG | `pvg_airport_services.sql` | `ingest_pvg_airport_rag.py` |
| 西双版纳 JHG | `jhg_airport_services.sql` | `ingest_jhg_airport_rag.py` |
| 温州 WNZ | `wnz_airport_services.sql` | `ingest_wnz_airport_rag.py` |
| 洛阳 LYA | `lya_airport_services.sql` | `ingest_lya_airport_rag.py` |
| 三亚 SYX | `syx_airport_services.sql` | `ingest_airport_rag_new.py` |
| 甘孜康定 KGT | `kgt_airport_services.sql` | `ingest_airport_rag_new.py` |
| 西宁 XNN | `xnn_airport_services.sql` | `ingest_airport_rag_new.py` |

通用：`ingest_airport_rag_fine.py`（细粒度切块 + 结构化编号，支持 `--airports LJG`）、
`ingest_airport_rag_new.py`（按章节语义分类切块，支持 `--airports SYX,KGT,XNN`）、
`sync_airport_services_from_xlsx.py`（**通用**：从 Excel 生成 `*_airport_services.sql` 并灌库，
支持 `--airports KGT,XNN --apply`、`--backfill-rag` 回填 `rag_links`）、
`sync_ljg_airport_services_from_xlsx.py`（LJG 专用旧脚本，已被上面通用版覆盖）

**块编号规范**：`chunk_{CODE}_{topic}_{nn}`（如 `chunk_PVG_transport_01`）
- `{CODE}` 机场三字码大写；`{topic}` 服务分类；`{nn}` **该机场该分类内**的序号
- 定义在 `app/rag/aviation_chunk_id.py`，改编号规则要同步重跑灌库
- 旧编号 `chunk_{slug}_{nn}_{topic}`（slug 小写、序号跨分类全局递增）已废弃

## 五、RAG / 向量库

| 文件 | 用途 |
|---|---|
| ✅ `ensure_qdrant_collections.py` | 一键确保 `travel_rag` / `aviation_rag` 两个 Collection 存在且维度正确 |
| ✅ `ingest_travel_rag.py` | 回填 PG + 可选 upsert Qdrant（`--pg-only` / `--upsert-qdrant`） |
| ✅ `eval_rag_rerank.py` | rerank 开/关对比：MRR / nDCG@k / p95 延迟 |
| ✅ `eval_rag_recall.py` | 锚定质量评测：旧（chunk_id MatchAny）vs 新（airport_code + topic）的命中率/污染率 |
| ✅ `eval_rag_robustness.py` | 新锚定的容错验证：IDs 缺失/失效/错位三种异常下的表现 |
| ✅ `eval_rag_latency.py` | 检索链路端到端延迟实测（冷启动 / 热缓存 / 换 query 三档） |
| ✅ `show_airport_chunk_ids.py` | 打印 PG 里各机场 `guide_chunk_ids` 的实际形态与总量 |

## 六、旅游侧景点数据（attraction_kb）

| 文件 | 用途 |
|---|---|
| `import_attraction_kb.py` | 导入景点库 |
| `import_untitled_attraction_kb.py` | 从 `untitled-1.json` 去重后导入，产出 `attraction_kb.sql` |
| `match_dest_attractions.py` | 目的地 × 景点匹配，产出未入库清单 |
| `export_unmatched_spots_md.py` | 导出未匹配景点 Markdown 清单 |
| `check_province_attractions_coverage.py` | 省级景点名单 vs 库内覆盖率（只读） |
| `phase_a_lingxi_to_kb.py` | 灵犀文案补空/追加 + 字段补全 |
| `phase_b_amap_fill_kb.py` | 高德补 `open` / `nearby` |
| `phase_c_national5a_to_kb.py` | 国家级 5A 景区补全 |
| `enrich_attractions_pilot.py` | 批量 enrichment（按省/市，支持 `--resume`） |
| `attraction_kb.sql` | 自动生成的景点库 SQL（由 `import_untitled_attraction_kb.py` 产出） |

## 七、环境

| 文件 | 用途 |
|---|---|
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
