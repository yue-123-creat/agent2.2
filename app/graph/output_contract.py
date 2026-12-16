"""⑤ 输出契约的跨层辅助（无重依赖，可独立测试）。

供 `app/graph/pipeline.py` 在 verify 改写正文后做契约复检：
  - `aviation_commit_tier`        读 `SubgraphResult.commit_tier`（契约字段）
  - `aviation_answer_contributes` 判断航空段是否真的进了最终正文

为什么单独成文件：`pipeline.py` 依赖 langgraph，本机环境不一定装得上；
把纯函数放这里才能单测。

注意：`SubgraphResult.commit_tier`（正文承诺档位）与 `domain_flags` 里的
`commit_tier:` tag（任务单档位，仅观测）**不是一回事** —— 后者在追问
场景也会带 `T3_derived`，不能用来判断正文是否做了承诺。
"""

from __future__ import annotations

from typing import Any

from app.render.markdown_text import markdown_to_plain

# ⑤ 输出契约：commit_tier 的合法取值
COMMIT_TIERS = frozenset(
    {"T1_static_official", "T2_realtime", "T3_derived", "T4_mixed"}
)


def aviation_commit_tier(branches: dict[str, Any]) -> str | None:
    """取航空分支的承诺档位；无承诺 → None。

    读的是 `SubgraphResult.commit_tier`（⑤层的**契约字段**：正文做了什么
    承诺），而不是 `domain_flags` 里的 `commit_tier:` tag（任务单档位，
    仅观测用，追问场景也会带 T3）。
    """
    av = branches.get("aviation") or {}
    if not isinstance(av, dict):
        return None
    tier = str(av.get("commit_tier") or "").strip()
    return tier if tier in COMMIT_TIERS else None


def aviation_answer_contributes(branches: dict[str, Any], answer: str) -> bool:
    """最终正文里是否**确实包含**航空分支的内容。

    mixed 路由可能把航空段整个丢掉（降级到 travel / 选 soothe），
    这时航空的档位契约**不适用**于最终正文 —— 否则会给一段纯旅游
    答复硬加「（…以官网为准。）」。

    两侧都过 `markdown_to_plain`：分支答案是原始 markdown，最终正文是
    纯文本，不归一化的话永远匹配不上。
    """
    av = branches.get("aviation") or {}
    if not isinstance(av, dict):
        return False
    av_ans = markdown_to_plain(str(av.get("answer") or "")).strip()
    if not av_ans:
        return False
    body = markdown_to_plain(answer or "")
    # 取航空正文里最长的一段有辨识度的片段做包含判断
    for part in sorted(
        (p.strip() for p in av_ans.split("\n\n")),
        key=len,
        reverse=True,
    ):
        if len(part) >= 12 and part in body:
            return True
    return False
