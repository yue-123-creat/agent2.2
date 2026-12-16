# Agent 1 重构：机场静态知识 Agent（T1 官方静态承诺）

## 背景

航空域 5 层架构中，Agent 2 / 3 / 4 已完成重构，Agent 1 仍是 `service.py` 里的内联代码：
没有任务单、没有 `EvidenceCard`、不走规则仲裁、正文靠 Qwen 润色。

本次把 Agent 1 纳入 5 层契约，产出 `app/aviation/airport_static_agent.py`。

---

## 分层实现

| 层 | 实现 | 说明 |
|---|---|---|
| ① 入口分诊 | `coverage_gate.py`（既有） | 区分非业务 / 航空 / 旅游 |
| ② 分诊台 | `build_static_ticket()` | 定机场、定服务分类、标缺槽位 |
| ③ 执行层 | `collect_static_evidence()` | DB 结构化 + RAG 切片 → `EvidenceCard` |
| ④ 规则仲裁 | `arbitrate()` | `INTENT_AUTHORITY` 排序，不让模型选边 |
| ⑤ 输出层 | `build_static_text()` + `output_guard` | T1 强制「以官网为准」标注 + 后置校验 |

---

## 关键设计决策

### 1. Agent 1 与 Agent 4 分流（不是合并）

| 场景 | 走谁 | 承诺档位 | 措辞边界 |
|---|---|---|---|
| 值机截止时间、母婴室在哪、怎么去市区 | **Agent 1** | T1 官方静态 | 「以官网为准」 |
| 附近有什么好吃的、这个餐厅营业到几点 | **Agent 4** | T4 混合 | 「第三方数据，营业状态以现场为准」 |

**为什么不全部走 Agent 4**：Agent 4 默认会拉第三方 POI。「值机截止时间」这类问题
引入第三方数据会让 T1 降级成 T4，措辞被迫从「以官网为准」变成「以现场为准」，
反而削弱了确定性。Agent 1 保持纯官网通道。

### 2. 取证分层：DB 硬事实 vs 向量切片

同一分类下，DB 精准命中与 RAG 切片**分别成卡**：

- DB 精准命中 → `source.kind = "official"`（结构化硬事实）
- 仅 RAG 命中 → `source.kind = "vector"`（官方内容的切片表示）

两者在 ④ 仲裁里权重不同（`official > vector > external`）。
若混为一谈，规则仲裁就退化成摆设。

### 3. 分类邻接回退

主分类空结果时，按语义邻接重试：

```
facility → navigation, lounge      （便民设施 ↔ 楼层位置 / 商业）
navigation → facility, checkin      （乘机指引 ↔ 便民设施 / 值机）
checkin → navigation
lounge → facility
transport → navigation
emergency → policy, navigation
policy → emergency
```

依据：设施与位置常在同一份文档里；值机柜台位置与值机规定互引。

### 4. 周边类问句的分类细分

「附近有什么好吃的」用通用关键词表会落到 `navigation`（乘机指引），
召回一堆无关的航站楼指引。故复用 Agent 4 的 `pick_nearby_official_categories`：

- 餐饮/酒店/购物 → `lounge`（贵宾与商业）
- 停车/交通 → `transport`

### 5. 正文确定性生成

Agent 1 的正文**不经模型改写**（与 Agent 4 一致）。理由：官网硬事实里的
数字（45 分钟截载、20 元、几号门）经模型润色容易被改写口径。

清洗规则：
- 去内部小节标题（「机场基础信息」「数据库硬事实」「流程指引补充」）
- 去「检索模式：anchored:topic|rerank:dashscope」这类内部诊断行
- 「### 摘录 N」→「**官网指引摘录**」
- 去 details 的 jsonb 包装键（`- text: xxx` → `xxx`）
- 基础信息条目去重（多分类检索会重复）

### 6. 证据不足 → 边界话术

无证据时不硬凑答案，改为：

> 关于{机场}这一项我暂时没取到官网的明确说明，不想凭印象给您指路。
> 您方便说下具体要办的事和航站楼吗？

仍带「以官网为准」标注（output_guard 强制义务）。

---

## 改动文件

| 文件 | 改动 |
|---|---|
| `app/aviation/airport_static_agent.py` | **新增**：Agent 1 完整实现 |
| `app/aviation/airport_service_agent.py` | 官网侧取证改为复用 Agent 1 的 `collect_static_evidence`；`_card_from_official` 委托给 `card_from_static_payload` |
| `app/aviation/service.py` | 新增 Agent 1 / Agent 4 分流；Agent 1 路径挂载 chunk_id 到 sources |
| `tests/test_aviation_static_agent.py` | **新增**：21 项单元测试 |
| `scripts/verify_8082.py` | 新增 L1.5 集成验证层（3 项断言） |

---

## 验证结果

- 单元测试：**371 passed**（新增 21 项）
- 集成验证：**26/26 全部通过**（新增 3 项 Agent 1 断言）
- 端到端：T1 答案带「以官网为准」，无第三方口径，无「检索模式」「摘录」等内部字段泄漏

### 端到端样例

```
Q: 浦东机场值机截止时间
A: 名称：上海浦东国际机场
   城市：上海
   别名：浦东机场
   运营规则：24小时运营

   值机截止时间
   位置：各航司值机柜台
   详情：
     国内航班起飞前45分钟截载，东航、上航、南航、国航、联航为起飞前40分钟；
     国际及港澳台起飞前60分钟截载…

   （上海浦东国际机场官网信息，以官网为准）
```

---

## 遗留与后续

1. ~~**`airport_kb.updated_at` 大多为 NULL**（仅 LJG 有值）~~ → **已解决**（2026-12-07）。
   `updated_at` 改为**知识库入库时间**（从 `airport_services.created_at` 推断），
   8 个有服务数据的机场已全部回填；官网文档自身的版本日期拆到新列 `doc_version`。
   脚本：`scripts/backfill_airport_kb_updated_at.py`。
2. **SYX（三亚）等机场 `rag_links` 为空**，其向量检索走的是无锚点路径，
   召回质量弱于其他机场。补 ingest 脚本可解决。
3. ~~**旧单源路径保留**为兜底（Agent 1 / Agent 4 证据全空时），
   该路径仍带 Qwen 润色，与新的确定性生成并存。后续可统一收口。~~
   → **已收口**（2026-12-07）。旧单源路径（`legacy_single_source_used`）改为
   **100% 确定性生成**：不再调模型，改用「代码模板兜底 + 语气词软包装」
   （`app/reply_templates.py::build_aviation_legacy_draft`）。

   - 硬事实（值机时间、柜台、票价、班车时刻）从清洗后的工具正文**原样带出**，
     不经模型改写 —— 模型改写过的数字不可追溯。
   - KB 元信息行（`- 名称：` / `- 城市：` / `- 别名：` / `- 运营规则：`）剥掉；
     条目结构（`### N. 标题` + `- 位置：` + `- 详情：`）保留。
   - 语气部分用固定模板拼装（承接句 + 免责与下一步）。
   - 出处标注由兜底路径**自己写**（含机场名与入库时间），
     不依赖收口器事后补干巴巴的「（以官网为准）」。
   - 无可用条目时走边界话术，与 Agent 1 同口径。
   - 新增观测 tag `aviation_legacy_deterministic`。
   - 收口器的时效豁免口径从「看 legacy flag」改为「**看正文有没有时效说明**」
     （`has_known_date_note` / `has_unknown_date_note`）——
     否则「正文已标入库时间」和「正文真缺时效」两种情况会被同一个 flag 混同。
