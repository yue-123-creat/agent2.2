# 新增机场指引切块入库（SYX / KGT / XNN）

> 2026-12-04 · 三亚凤凰（SYX）、甘孜康定（KGT）、西宁曹家堡（XNN）

## 一句话

新增 3 个机场的官网指引，从 docx 提取原文 → 按章节语义分 7 类 → 细切 → 灌 Qdrant → 回填 PG `rag_links`，
共 **140 个块**，编号沿用 `chunk_{CODE}_{topic}_{nn}` 规范，检索侧可用 `airport_code + topic` 双条件硬过滤。

## 数据源

| 机场 | 码 | 源文档 | 提取产物 |
|---|---|---|---|
| 三亚凤凰国际机场 | SYX | `三亚凤凰国际机场官网信息汇编-1111.docx` | `data/knowledge/_syx_01_raw.txt` |
| 甘孜康定机场 | KGT | `甘孜康定机场旅客服务信息汇编2.docx` | `data/knowledge/_kgt_01_raw.txt` |
| 西宁曹家堡国际机场 | XNN | `西宁曹家堡国际机场旅客服务信息汇编2.docx` | `data/knowledge/_xnn_01_raw.txt` |

## 两步走

### 第 1 步：docx → 保留层级的纯文本

```bash
python scripts/docx_to_text.py "D:/Projects/三亚凤凰国际机场官网信息汇编-1111.docx" \
    -o data/knowledge/_syx_01_raw.txt
```

`scripts/docx_to_text.py` 是**通用提取器**（之前没有，现补上）：

- 段落 → 一行一段；表格 → markdown 行（首行当表头）
- 标题层级：优先用 Word 自己的 `outlineLvl` / 样式名；兜底才看文本形态
- **标题判定不能只看「中文序号开头」**——正文里的编号条款（「1. 确认行李领取的位置；」）会误判。
  兜底规则加了三条：句末是分号/逗号句号 → 正文；长度 > 30 字 → 正文；纯数字行 → 正文。

产出形如：

```
# 乘机指南
## 国内出发
## 国际出发
# 旅客服务
## 值机服务
## 安检服务
```

### 第 2 步：切块入库

```bash
# 预览（不写库）
python scripts/ingest_airport_rag_new.py --dry-run

# 正式入库
python scripts/ingest_airport_rag_new.py --airports SYX,KGT,XNN

# 只回填 PG rag_links / 只灌 Qdrant
python scripts/ingest_airport_rag_new.py --airports SYX --pg-only
python scripts/ingest_airport_rag_new.py --airports SYX --qdrant-only

# 查看入库分布
python scripts/show_new_airport_chunks.py
```

## 切分策略：按章节语义，不按行号

已有 5 个机场（LJG/WNZ/LYA/PVG/JHG）的脚本用「起止标题」硬切原文。这 3 个新文档的章节名
与它们**同构但不完全一致**（SYX 用「乘机指南 / 旅客服务 / 贵宾服务 / 机场设施」，
KGT/XNN 用「一、机场概况 / 二、乘机指引 / 旅客服务 / 四、贵宾、货运与商业服务」），
硬编码行号很脆。所以改成**关键字映射**：

| 分类 | 命中的章节关键字（节选） |
|---|---|
| `transport` | 机场交通、交通换乘、机场巴士、自驾、停车、出租车、网约车、高铁 |
| `navigation` | 乘机指引、乘机指南、机场地图、楼内指引、问询、机场概况 |
| `checkin` | 值机服务、值机、安检服务、特殊旅客、首乘服务、国际通关、行李服务 |
| `facility` | 机场设施、便民设施、延伸服务、母婴、休息区、无障碍、寄存 |
| `lounge` | 贵宾服务、商业服务、免税店、餐饮、航站楼商铺、玩转机场、机场酒店 |
| `emergency` | 异常与保障、应急、延误、失物、投诉、货运服务 |
| `policy` | 机场规定、净空、禁飞、携带、锐器、钝器、限制物品 |

### 关键：容器章节下沉

「乘机指南」「旅客服务」「四、贵宾、货运与商业服务」这类是**容器章节**——本身不承载事实，
内容在子章节里（「国内出发」「值机服务」「免税店」）。若按容器章节切，子章节会被孤立丢弃。

处理方式：

1. 识别容器章节 → 不单独产出条目，正文暂存；
2. 子章节出现时**继承容器正文 + 容器名做上下文**；
3. 子章节自身判不出分类时，用**容器名**兜底判定
   （如「乘机指南 > 国内出发」→ navigation，「旅客服务 > 值机服务」→ checkin）；
4. 容器有正文但无子章节 → 单独成条。

效果：未归类章节从 26 个 → 0（SYX）。

### 元信息章节要排除

「十、信息来源与核验网址」只是出处链接，没有可回答的事实，不该进向量库
→ `SKIP_KEYWORDS` 直接跳过。

## 编号规范

沿用 `app/rag/aviation_chunk_id.py` 的结构化编号：

```
chunk_{CODE}_{topic}_{nn}      # nn 在分类内独立计数，从 01 开始
```

| 机场 | checkin | transport | navigation | facility | lounge | emergency | policy | 合计 |
|---|---|---|---|---|---|---|---|---|
| SYX | 13 | 12 | 5 | 6 | 20 | 5 | 4 | **65** |
| KGT | 5 | 4 | 9 | 5 | 5 | 2 | 0 | **30** |
| XNN | 6 | 8 | 19 | 4 | 6 | 2 | 0 | **45** |

payload 带 `airport_code` + `topic` + `chunk_id` + `domain`，检索侧可做硬过滤。

## 检索侧改动：无锚点也能收紧

**问题**：KGT/XNN 在 `airport_services` 里**没有服务行**（只有 `airport_kb` 基础信息），
所以 `rag_links` 是空的 → 检索走**无锚点路径** → 只能按 `airport_code` 过滤，候选集偏大。

**改动**：`search_aviation_rag` 新增 `topics` 参数，工具层按当前分类传入：

```python
rag = search_aviation_rag(
    rag_q,
    guide_chunk_ids=guide_ids or None,
    airport_code=code,
    topics=[cat] if cat else None,   # 无锚点时用分类硬过滤
)
```

无锚点分支优先用 `airport_code + topic` 硬过滤；该分类无块时回退到仅 `airport_code`。

**效果**（KGT 候选集）：20 → 4（transport）、20 → 5（checkin），且全部命中不串机场。

## 出处溯源补强

无锚点时 `guide_chunk_ids` 为空 → `sources` 挂不上出处。工具层新增 `hit_chunk_ids`
（本次 RAG 实际命中的块），Agent 1 采集出处时 `guide_chunk_ids` 为空则回退到它。

## 时效标注（updated_at 语义）

> ⚠️ **2026-12-07 语义变更**：`airport_kb.updated_at` 的含义从「官网文档版本日期」
> 改为「**知识库入库时间**」，官网文档自己的版本日期拆到新列 `doc_version`。
> 详见 `scripts/README.md` 的「`airport_kb` 的两个日期字段」。

当前口径：

- `updated_at` = 这条机场知识**进我们知识库**的时间（从 `airport_services.created_at` 推断）
  → 正文措辞「本条知识入库于 X」
- `doc_version` = 官网文档**自身**的版本日期（只有 LJG 有：「2026年4月」）
  → 正文措辞「官网文档版本 Y」
- 两者都无 → 时效未知，强制标注「本条信息未标注明确更新日期，具体以官网最新公示为准。」

为什么措辞要改：入库时间**不等于**官网更新时间。官网可能早就更新过，只是我们最近才入库。
正文写「官网信息更新于 X」是**假陈述**。

实现落在四处：

| 层 | 位置 | 作用 |
|---|---|---|
| DDL | `scripts/init_aviation_kb.sql` | 新增 `doc_version TEXT`；`updated_at` 注释改为「入库时间」 |
| ③ 工具层 | `app/tools/airport_service.py` | 查 `updated_at` + `doc_version`，一并返回 |
| ⑤ 输出层 | `app/aviation/output_guard.py` | `build_time_note()` 统一生成时效说明句 |
| ⑤ 输出层 | `app/aviation/airport_static_agent.py` | `build_static_text(updated_at=..., doc_version=...)` |
| ⑤ 输出层 | `app/aviation/airport_service_agent.py` | Agent 4 **原来完全没有**时效说明，现在补上 |
| Prompt | `app/aviation/service.py` | 【时效标注·强制】段改为「入库时间」口径 |

实测输出：

```
（康定机场官网信息，以官网为准。本条知识入库于 2026-12-07，具体以官网最新公示为准。）
（丽江机场官网信息，以官网为准。官网文档版本 2026年4月，本条知识入库于 2026-11-19。）
```

回填脚本：`scripts/backfill_airport_kb_updated_at.py --apply`
（`import_airport_city_kb.py` 与 `backfill_airport_coords.py` 已改为**不写**这两个字段，避免冲掉回填结果）

## 顺带修的问题

1. **`details` 的 jsonb 包装键漏给用户**：SYX 的 markdown 里出现 `- text: 分段计费：…`。
   `_fmt_details` 对单键包装（`{"text": …}` / `{"content": …}` 等）改为直接输出内容。
2. **PG 回填**：`airport_services.rag_links` 按机场+分类整类回填 `guide_chunk_ids`
   （SYX 52 行全部回填；KGT/XNN 无服务行，无可回填对象）。

## 相关文件

| 文件 | 说明 |
|---|---|
| `scripts/docx_to_text.py` | 通用 docx → 带层级纯文本提取器（新增） |
| `scripts/ingest_airport_rag_new.py` | 3 个新机场的切块入库脚本（新增，按章节语义分类） |
| `scripts/show_new_airport_chunks.py` | 查看入库块分布（新增） |
| `scripts/sync_airport_services_from_xlsx.py` | 通用 xlsx → `*_airport_services.sql` + 灌库 + 回填 rag_links（新增） |
| `scripts/backfill_airport_kb_updated_at.py` | 回填 `updated_at`（入库时间）与 `doc_version`（新增） |
| `app/rag/search.py` | `search_aviation_rag` 新增 `topics` 参数 + 无锚点硬过滤与回退 |
| `app/tools/airport_service.py` | 传 `topics`；新增 `hit_chunk_ids`；修 `_fmt_details` 包装键；返回 `updated_at` / `doc_version` |
| `app/aviation/output_guard.py` | 时效未知标注（validate + sanitize）；`build_time_note()` |
| `app/aviation/airport_static_agent.py` | `build_static_text` 带 `updated_at`；出处回退 `hit_chunk_ids` |
| `app/aviation/service.py` | Prompt 加时效标注强制条款；`_organize_with_qwen` 传 `updated_at` |
