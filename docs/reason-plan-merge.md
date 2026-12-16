# 推理形态：Plan / Filter / Check / Merge Compose

> 状态：**agent2.2 已落地 Mixed merge**（`merge_compose.py` + `reason_mode.py` + pipeline/SSE）  
> 范围：全局契约已定；单路 travel/aviation 的 plan_exec 可后续复用同一套

## 共识

| 项 | 定案 |
|----|------|
| Mixed 终局 | **一次 merge compose**，禁止两侧各写再 `\n\n` 拼接 |
| 体验 | Filter 后立刻 **status**，检索/Rerank/检查期间垫场，终稿再真流式 |
| 门槛 | `plan_exec` **仅** hard mixed + 多跳；简单 mixed = 并行召回 + 一次 merge |
| 模型 | Filter/Plan/Check → flash；Merge → plus |

## reason_mode

| 值 | 何时 | LLM 预算 |
|----|------|----------|
| `fast` | chat / clarify / realtime deny / 单路短事实 | ingest + reply ≤2 |
| `fast_mixed` | 简单 mixed | Filter(已含于 ingest) + Merge = **2** |
| `plan_exec` | hard mixed / 多跳 | Filter⊕Plan + Check + Merge = **3** |

## 证据池（分桶，不做跨域裸 RRF）

```json
{
  "travel_spots": [],
  "aviation_facts": [],
  "notes": [],
  "must": {},
  "should": [],
  "coverage": {"travel_ok": true, "aviation_ok": true}
}
```

## Check（flash JSON）

```json
{"ok": true, "score": 8, "gaps": [], "conflicts": [], "revise_instructions": "", "status_hint": ""}
```

`score < 8` 时把 `revise_instructions` 注入 Merge，不另开第 4 次 LLM。

## Flag

- `reason_mode:fast_mixed` / `reason_mode:plan_exec`
- `mixed_merge_compose`
- `mixed_evidence_parallel`
- `mixed_check_llm` / `mixed_check_skip`
- `status_early`
- `branch_dual_write=0`（观测：不应再出现双写拼接）
