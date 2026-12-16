# 会话质量分析：兜底回答与上下文继承

> 只写不跑：本文只做分析与建议，不含任何代码改动。
> 分析日期：2026-12-14 · 项目：agent2.2

## 1. 数据来源

| 来源 | 位置 | 用途 |
|---|---|---|
| 运行日志 | `data/logs/2026-12-14.jsonl` | 每轮 route / llm_calls / abnormal_tags / latency |
| 会话消息 | Postgres `travel_qa.messages` | 用户原话与最终回复全文 |
| 会话状态 | Postgres `checkpoints` / `checkpoint_writes`（LangGraph PostgresSaver，thread_id=session_id） | 每轮的 `stm_slots`、`task_frame`、`triage_ticket`、`caps`、`pending_task_entry` |
| 代码 | `app/graph/{pipeline,capabilities,triage,task_frame,topic_gate}.py` 等 | 定位判定链路 |

注意：`sessions.stm_state` 这三个会话都是空的，真正的多轮状态（`stm_slots`、`task_frame`、`triage_ticket` 等）存在 LangGraph checkpoint 里，排查时不能只看 `sessions` 表。

## 2. 三个会话逐轮还原

### 2.1 s_0aa317db381d4ab4（14:25）

| # | 用户 | 结果 | tags |
|---|---|---|---|
| 1 | 你在干嘛 | 正常闲聊回复 | cap:cap_chat, triage_primary:cap_chat |
| 2 | 我想去九寨沟玩 | 兜底澄清 | cap_clarify, llm_calls=0 |
| 3 | 我想去九寨沟玩（重复） | 兜底澄清 | cap_clarify, llm_calls=0 |

- 第 2/3 轮完全相同，说明没有任何「上一轮失败 → 换策略」的自愈。
- 用当前代码复跑 `capability_scores("我想去九寨沟玩")` → `{}`：规则表里「想去…玩」不命中任何能力（`景区/景点/推荐/攻略` 等词都不在句子里），于是 `primary_capability` 返回 `cap_clarify`。
- 上一轮已出现过「九寨沟」这个实体，但澄清路径没有继承任何上下文（`llm_calls=0`，不调模型也不看 STM）。

### 2.2 s_7c09a2fcfdb04a41（10:30 / 10:52）

| # | 用户 | 结果 | tags |
|---|---|---|---|
| 1 | CA4503 07:30→10:15 成都双流 飞上海浦东的飞机型号是多少，有娱乐设施吗 | route=aviation，但回兜底 | cap_multi_task, anchor:airport, triage_clarify, answer_branch_missing_clarify, task_frame_inherited |
| 2 | 我叫小月，你要记住哦 | 兜底澄清 | cap_clarify |
| 3 | 你知道我叫什么吗 | 正常闲聊，叫出了「小月」 | cap:cap_chat, topic_switch_unstick, task_frame_reset |

第 1 轮：

- 规则层 `capability_scores` 对本句给出 `cap_flight_status: 92`，`extract_flight_no` 也能抽出 `CA4503`。
- 但持久化的 `triage_ticket` 里主任务 `cap_flight_status` 的 `missing_slots` 是 `["flight_no"]`，同时还生成了第二个任务 `cap_flight_search`，参数被抽歪成 `dep="飞上海浦东的"`, `arr="机型号是多少"`（`_args_for` → `extract_fly_pair` 对含「飞」的长句误切）。
- 结果：主任务缺槽 → `ticket.clarify="要继续处理，我还需要：航班号"` → 汇总阶段 route=aviation 找不到 aviation 分支 → `answer_branch_missing_clarify` → 输出通用兜底。
- ⚠️ 用当前工作区的代码复跑同一句（即使带上当时的 slots），ticket 是 `cap_flight_status`、`missing_slots=[]`、无 clarify。持久化行为与当前代码不一致，**说明当时运行的服务进程很可能不是当前工作区的构建**。排查时应先确认线上构建版本，否则会对着已经修过的代码找问题。

第 2 轮：`我叫小月，你要记住哦` 无任何 cap 命中。「记住」这个需求本身也不落在任何能力里，且名字没有写入 LTM（LTM 是 mock 文件），第 3 轮能答上来完全依赖 STM 原始消息被塞进 chat 上下文。

### 2.3 s_ed2248af4bc74ae1（14:29–14:32）

| # | 用户 | 结果 | tags |
|---|---|---|---|
| 1 | 你在干嘛 | 正常闲聊 | cap:cap_chat |
| 2 | 我想去九寨沟玩，你有什么推荐的吗 | travel 泛泛介绍，无具体景点 | cap:cap_travel_spots |
| 3 | 你有九寨沟的图片吗 | 兜底澄清 | cap_clarify |
| 4 | 川西怎么样啊 | travel 泛泛介绍 | cap:cap_travel_spots |
| 5 | 帮我安排一个川西和九寨沟的4天三晚的旅游计划 | 出了攻略（21.5s，带 2 图），但川西只当出发地 | cap:cap_travel_guide, travel_guide_frame_saved |
| 6 | 你这个计划里都没有安排川西呢，安排一天或者两天川西的活动呢 | **兜底澄清** | topic_switch_unstick, dispatch_topic_mismatch_retry, triage_clarify, answer_branch_missing_clarify, task_frame_inherited |

- 第 3 轮：「图片」不匹配任何能力规则；`topic_gate._PLACE_STOP` 里「图片/照片」还被当作口语残留过滤掉。而 travel 支线本来就能返回图片（`reply_images`），这是一个纯规则缺口。
- 第 5 轮：把「川西和九寨沟」解析成 `trip_legs=[{from:川西,to:九寨沟}]`，city=川西、destination=九寨沟；生成时川西只是起点，用户的原始意图（两地都要玩）没有体现在正文里。

## 3. 深挖：s_ed2248af4bc74ae1 第 6 轮为什么主业务没拉起

上一轮攻略已成功，STM 里有一个可继承的攻略帧：

```
task_frame: intent=cap_travel_guide, status=READY,
  slots: destination=九寨沟, city=川西, play_nodes=[川西,九寨沟,九寨沟景区], trip_legs=[{川西→九寨沟}]
```

本轮本应续办，实际链路：

1. **能力规则其实识别对了**：对原话单独打分 `cap_travel_guide=88`，tags 里也有 `cap:cap_travel_guide`。
2. **被判成换题**：`task_frame.is_explicit_topic_switch()` 依赖 `topic_gate.places_from_text()` 抽本轮地点。对「你这个计划里都没有安排川西呢…」它只抽出了 `你这个计划里都没有`（`parse_travel_intent` 的 `name_query` 是宽松匹配），**没识别出「川西」**。本轮地点与旧游玩城（川西、九寨沟）零重叠 → 判为换题。
3. **换题清空槽位**：`apply_sticky_travel_guide()` 走换题分支，`topic_switch_reset_patch` 清掉 destination/city/waypoints 等，只保留本轮 patch 里的值（`trip_legs`、`task_goal`）。Ingest 输出的 `slots_patch` 里 destination/city 都是 `None`。
4. **续办入口被置空**：`pipeline.py` 中「topic_switch_unstick → pending_task_entry=None」。
5. **分诊缺槽 → 澄清**：`build_triage_ticket` 判 `cap_travel_guide` 缺 `destination` → `triage_clarify`，正文是「要继续处理，我还需要：目的地」。
6. **澄清被 route 吞掉**：分诊把澄清写进 `branch_results.chat`，但本轮 route=travel。`_finalize` 里 travel 分支找不到答案，走 `answer_branch_missing_clarify` 分支，输出 `CLARIFY_NOT_UNDERSTOOD`（通用兜底）。用户看到的不是「还需要目的地」，而是最没有信息量的那句。

补充观察：

- Ingest 本轮其实已经把意图整理成「帮我安排一个川西和九寨沟的4天三晚的旅游计划，增加川西的活动」（checkpoint 中间态可见），说明模型理解是好的，问题在换题判定与继承逻辑。
- 持久化的 `cap_id` 是 `cap_clarify`，而 `triage_ticket.primary` 是 `cap_travel_guide`。这是因为分诊澄清分支里 `cap_id` 直接透传了 Ingest 阶段的值。诊断时看 `cap_id` 会误以为「完全没识别」，实际不是。

## 4. 共性根因（按影响排序）

1. **上下文继承缺位**：判定只看本轮原话。上一轮的实体（九寨沟）、任务帧、用户已表达过的意图都没有参与本轮能力判定。「我想去九寨沟玩」重复两次仍失败是最直接的证据。
2. **换题判定不可靠**：`places_from_text` 是宽松正则式的景点名抽取，会产出 `你这个计划里都没有` 这种假地点；真正的地点（川西）反而抽不到。一个判定决定「清不清帧」，代价太大。
3. **续办语义没有优先级**：「计划里没有 X / 再加 X / 改一下」这类修正语在语义上明确是续办，但流程先过换题判定，换题一命中，续办入口就被清掉。
4. **澄清正文可能被 route 丢弃**：只要最终是澄清，无论分支名叫 chat 还是 travel，都应该把澄清正文返回给用户。现在会退化成通用兜底（`answer_branch_missing_clarify`）。
5. **能力规则覆盖面窄**：`想去 X 玩`、`X 的图片/照片`、自报名字/记忆类闲聊，这些高频表达没有对应规则或能力。
6. **槽位抽取双轨不一致**：规则层能抽出 CA4503，分诊却判缺 `flight_no`；`extract_fly_pair` 还会把长句切成假航线。抽取结果应单一来源。

## 5. 关于「兜底回答再加一层大模型处理」

- **能改善的**：兜底措辞更贴合上下文（例如「你想在九寨沟玩，我可以介绍景点或帮你排行程，你想要哪种？」），以及「没听懂」时的引导质量。
- **不能改善的**：上面 1–3、5–6 都是判定与继承问题。主业务没拉起时，加一层模型只会把兜底话说得更自然，用户依然得不到业务答案，而且多一次延迟与 token。
- **合适的位置**：在进入 `cap_clarify` **之前**加一次「上下文重判意图」：输入是上一轮 `task_frame` + 本轮原话 + STM 窗口，输出候选 cap 与「续办/换题」判断，再由确定性规则校验（cap 必须在枚举内、槽位必须来自原话或帧）。这样模型只做灰区判别，规则仍掌最终权力。
- **不建议的位置**：在兜底文案生成之后再加一层润色，收益低、掩盖问题，且会让日志里的失败原因更难定位。

## 6. 改进建议（分级，供决策）

### P0（直接导致本轮答非所问）

1. 换题判定改用「本轮原话中的实体 ∩ 已有帧槽位」做重叠，且实体抽取不得使用会产出整句残片的宽松匹配；抽不出实体时默认**不换题**。
2. 攻略帧有效且本轮带修正线索（`没有/再加/改/调整/不是…而是`）时，续办优先于澄清：继承 destination/city，不要求用户重复目的地。
3. 澄清正文与 route 解耦：finalize 时若本轮是澄清（`clarification` 非空或分诊已给出 `ticket.clarify`），直接把澄清正文作为答案，不再走 `answer_branch_missing_clarify`。
4. 分诊澄清时 `cap_id` 应写 `ticket.primary` 或标注两者不一致，避免日志误导。

### P1（能力覆盖）

5. 补规则：`想去/要去/喜欢 X`、`X 的图片/照片`、`记住我叫…/我叫什么`。或在 `cap_clarify` 前先做一次轻量上下文重判（见第 5 节）。
6. 统一航班号/航线的抽取来源，`extract_fly_pair` 增加「必须是城市/机场级 token」的约束。

### P2（可观测性与体验）

7. 每轮记录 `triage_ticket.primary`、`cap_id`、`topic_switch` 判定依据（命中哪条规则、抽出了哪些地点），现在只能从 checkpoint 反推。
8. 对「连续两轮相同输入且都失败」加告警 tag，便于发现自愈缺失。
9. 名字等长期信息考虑写入 LTM，而不是只靠 STM 原始消息。

## 7. 结论

三个会话共 12 轮，6 轮只回兜底（s_0aa3 两轮、s_7c09 两轮、s_ed22 两轮）。根因是**上下文继承与换题判定**，不是生成模型的能力。`s_ed2248af4bc74ae1` 第 6 轮最典型：能力识别正确、模型理解正确，但一个基于错误地点抽取的换题判定清空了攻略帧，续办入口失效，最后的澄清又被 route 丢弃，用户只看到通用兜底。先修判定与继承（P0），再考虑「兜底加一层模型」这类体验优化。
