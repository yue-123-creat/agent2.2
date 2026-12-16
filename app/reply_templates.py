"""短事实草稿模板：先填字段，再交千问轻度润色（不跳过 compose/organize）。

另有 `build_aviation_legacy_draft` —— 兜底路径的**确定性**正文生成器
（不经模型），见该函数 docstring。
"""

from __future__ import annotations

import re
from typing import Any

_TRAVEL_FACT_RE = re.compile(
    r"门票|票价|开放|几点|营业时间|地址|在哪|位置|怎么去|如何到达|交通"
)
_AVIATION_FACT_RE = re.compile(
    r"在哪|位置|怎么去|如何去|有没有|开放|费用|多少钱|分布|接驳|值机|休息室|安检"
)


def is_travel_short_fact(
    query: str,
    *,
    spot_detail: bool,
    guide_mode: bool,
) -> bool:
    """单点事实问（门票/开放/地址/交通），非攻略列表。"""
    if guide_mode or not spot_detail:
        return False
    q = (query or "").strip()
    if not q or len(q) > 64:
        return False
    return bool(_TRAVEL_FACT_RE.search(q))


def is_aviation_short_fact(query: str, *, materials: str) -> bool:
    """机场事实问，或资料较短可走短事实润色。"""
    q = (query or "").strip()
    if not q:
        return False
    if _AVIATION_FACT_RE.search(q) and len(q) <= 72:
        return True
    # 资料本身不长时，也用短事实结构润色
    return 0 < len((materials or "").strip()) <= 800 and len(q) <= 48


def build_travel_short_fact_draft(
    item: dict[str, Any],
    *,
    transport_note: str = "",
    opening: str = "",
    ticket: str = "",
    address: str = "",
    transport: str = "",
) -> str:
    name = str(item.get("name") or "").strip() or "景点"
    city = str(item.get("city_norm") or item.get("city") or "").strip()
    open_v = (opening or "").strip() or "暂未收录，建议以景区当日公告为准"
    ticket_v = (ticket or "").strip() or "暂未收录具体票价，建议通过官方渠道查询"
    addr_v = (address or "").strip() or "暂无详细地址"
    trans_v = (transport or transport_note or "").strip() or "建议在地图App导航至景区入口"
    city_bit = f"（{city}）" if city else ""
    return (
        f"📍 {name}{city_bit}\n\n"
        f"🕒 开放时间：{open_v}\n"
        f"🎫 门票信息：{ticket_v}\n"
        f"🏠 详细地址：{addr_v}\n"
        f"🚗 交通指引：{trans_v}\n\n"
        "💡 以上信息来自景点基础资料。想了解景点简介、游玩建议或附近美食，可以随时问我哦！"
    )


# 短事实草稿的润色要求：**只给模型看，不进用户正文**。
# 早期版本把它拼在草稿末尾，Qwen 不可用时整段（含「【润色要求】…300 字…」）
# 会原样发给用户。调用方（app/aviation/service.py）需在拼 user 时另行附上。
AVIATION_SHORT_FACT_POLISH_INSTRUCTION = (
    "【润色要求】请将上文资料提炼为核心要点并分条列出，总篇幅约不超过 300 字；"
    "保留✈️与💡结构，语气亲切，勿扩写成无关攻略。"
)


def build_aviation_short_fact_draft(
    *,
    airport_name_or_code: str,
    materials: str,
) -> str:
    """短事实正文草稿。

    返回值**直接面向用户**（Qwen 不可用时即为最终答复），因此：
      - 不含任何给模型的指令（润色要求见 AVIATION_SHORT_FACT_POLISH_INSTRUCTION）；
      - materials 必须是已清洗过的正文，不得含内部小节标题 / 检索模式行。
    """
    label = (airport_name_or_code or "该机场").strip() or "该机场"
    body = (materials or "").strip()
    # 给模型的原料：保留原资料，由模型提炼为≤300字条目
    if len(body) > 1200:
        body = body[:1200].rstrip() + "…"
    return (
        f"✈️ 根据 {label} 的相关指引：\n\n"
        f"{body}\n\n"
        "💡 提示：如需了解更细的「值机岛分布、交通接驳费用、贵宾休息室」，"
        "请告诉我具体想查哪一类哦。"
    )


# --- 兜底路径：确定性正文生成器 -----------------------------------------
#
# 服务条目的小节标题：``### 1. 值机截止时间`` / ``### 值机截止时间``
_ENTRY_HEAD_RE = re.compile(r"^\s*#{1,6}\s*(?:\d+[.、)]\s*)?(.+?)\s*$")
# 条目内字段：``- 位置：xxx`` / ``- 详情：``
_FIELD_RE = re.compile(r"^\s*-\s*(位置|详情)\s*[:：]\s*(.*)$")
# 详情里的子项（``  - 具体内容``）
_SUBITEM_RE = re.compile(r"^\s{2,}-\s*(.+)$")
# KB 元信息行（机场基础信息块）—— 不是给用户看的事实
_BASE_INFO_RE = re.compile(
    r"^\s*-\s*(?:名称|城市|别名|运营规则)\s*[:：].*$",
)
# 非条目正文（如「**官网指引摘录**」下的 RAG 长文）
_PROSE_LINE_RE = re.compile(r"^\s*[*_#>]?\s*(.+?)\s*$")

# 「**官网指引摘录**」这类小节标签 —— 是**段落标记**，不是条目标题
_SECTION_LABEL_RE = re.compile(r"^\s*[*_]{1,2}\s*(.+?)\s*[*_]{1,2}\s*$")
# markdown 表格行：`| a | b |` / `| --- | --- |` / 表头分隔行
_TABLE_ROW_RE = re.compile(r"^\s*\|.*\|\s*$")
# 表格分隔行（`|---|---|`）→ 无信息，跳过
_TABLE_SEP_RE = re.compile(r"^\s*\|[\s:|-]+\|\s*$")


def _clean_prose_line(text: str) -> str:
    """把一行正文压成单行可读文本（去掉 markdown 强调/标题符号）。"""
    t = str(text or "").strip()
    if not t:
        return ""
    # 表格行 → 用「 / 」连接单元格，比竖线可读
    if _TABLE_ROW_RE.match(t):
        if _TABLE_SEP_RE.match(t):
            return ""
        cells = [c.strip() for c in t.strip().strip("|").split("|")]
        cells = [c for c in cells if c]
        if not cells:
            return ""
        return " / ".join(cells)
    # 去掉行内 markdown 强调符号（**x** → x）
    t = re.sub(r"\*{1,2}([^*]+)\*{1,2}", r"\1", t)
    t = t.lstrip("#> ").strip()
    return t


def _extract_service_entries(materials: str) -> list[dict[str, str]]:
    """从清洗后的材料里抽出服务条目。

    识别两种结构：

    1. ``### 1. 值机截止时间`` + ``- 位置：…`` + ``- 详情：`` + 子项
       → 条目型（DB 硬事实）
    2. 没有小节标题的散文段落（RAG 摘录）
       → 整段作为一个「条目」保留

    返回 ``[{"name": ..., "location": ..., "detail": ...}, ...]``。
    """
    body = str(materials or "")
    if not body.strip():
        return []

    entries: list[dict[str, str]] = []
    cur: dict[str, str] | None = None
    prose: list[str] = []

    def _flush_prose() -> None:
        nonlocal prose
        if prose:
            text = " ".join(p for p in prose if p).strip()
            if text:
                entries.append({"name": "", "location": "", "detail": text})
            prose = []

    for raw in body.splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        # KB 元信息行 → 跳过
        if _BASE_INFO_RE.match(line):
            continue
        # 「**官网指引摘录**」这类小节标签 → 是段落标记，不是条目标题
        if line.lstrip().startswith("**") and line.rstrip().endswith("**"):
            label = _SECTION_LABEL_RE.match(line)
            if label and "：" not in label.group(1) and "，" not in label.group(1):
                _flush_prose()
                if cur:
                    entries.append(cur)
                    cur = None
                continue
        head = _ENTRY_HEAD_RE.match(line)
        if head and line.lstrip().startswith("#"):
            # 新小节：先把之前的散文收掉
            _flush_prose()
            if cur:
                entries.append(cur)
            title = head.group(1).strip()
            cur = {"name": title, "location": "", "detail": ""}
            continue
        if cur is not None:
            field = _FIELD_RE.match(line)
            if field:
                key, val = field.group(1), field.group(2).strip()
                if key == "位置":
                    cur["location"] = val
                else:
                    cur["detail"] = (cur["detail"] + " " + val).strip() if val else cur["detail"]
                continue
            sub = _SUBITEM_RE.match(line)
            if sub:
                piece = _clean_prose_line(sub.group(1))
                if piece:
                    cur["detail"] = (cur["detail"] + " " + piece).strip()
                continue
            # 标题下方的普通行 → 当作详情续行
            piece = _clean_prose_line(line)
            if piece:
                cur["detail"] = (cur["detail"] + " " + piece).strip()
            continue
        # 不在任何条目里 → 散文
        piece = _clean_prose_line(line)
        if piece:
            prose.append(piece)

    _flush_prose()
    if cur:
        entries.append(cur)
    return [e for e in entries if e["name"] or e["detail"]]


def build_aviation_legacy_draft(
    *,
    airport_name_or_code: str,
    materials: str,
    attribution: str = "",
    limit: int = 6,
    detail_budget: int = 400,
    body_budget: int = 1400,
    body_override: str = "",
) -> str:
    """兜底路径的**确定性**正文（默认不经模型改写）。

    方案：代码模板兜底 + 语气词软包装。

    - 硬事实部分：来自 ``materials``（已清洗的 DB 硬事实 / RAG 摘录），
      抽成条目列表逐条呈现，**不做模型改写** —— 数字、柜台、费用、时间
      一律原样带出，模型改写过的数字是不可追溯的。
    - 语气部分：固定模板拼装（承接句 + 免责与下一步），
      让答复读起来是「答复」而不是「数据库倒出」。

    为什么默认不用模型润色：兜底路径的定位就是「模型不可用/证据不足时的最后一道」，
    模型在这里既可能不可用、又正是最容易把硬事实改错的地方。
    —— 但**可选**润色：调用方可以用 ``body_override`` 传入润色后的正文；
      润色失败时仍走本函数的确定性版本，兜底性质不破。

    参数：
      body_override  已润色的正文（LLM 轻润色结果）。
                      传入则**直接采用**，不再走条目模板；
                      留空则按原逻辑由代码拼装（确定性路径）。
      limit         最多呈现几个条目。
      detail_budget 单条详情的字符预算 —— RAG 长段落必须有上限，
                    否则一条切片就能把答复撑到几千字。
    body_budget   正文总预算（字符）。超了就在条目边界收尾。
    """
    label = (airport_name_or_code or "该机场").strip() or "该机场"

    # 已润色的正文 → 直接用（包装照旧）
    polished = str(body_override or "").strip()
    if polished:
        parts: list[str] = [f"收到，{label}这一项的官方信息如下。\n\n{polished}"]
        parts.append(
            "以上为官网指引整理，出发前请以机场与航司最新公告为准。"
            "想再查交通接驳、休息室或母婴室这类具体项，跟我说一声就行。"
        )
        if attribution:
            parts.append(attribution)
        return "\n\n".join(p for p in parts if p).strip()

    entries = _extract_service_entries(materials)

    if not entries:
        # 无可用条目 → 边界话术（与 Agent 1 的边界话术同口径，
        # 避免同一问题在两个路径下说法不一致）
        body = (
            f"关于{label}这一项我暂时没取到官网的明确说明，"
            "不想凭印象给您指路。您方便说下具体要办的事和航站楼吗？"
        )
        tail = ""
    else:
        lines: list[str] = []
        used = 0
        truncated = False
        for e in entries[:limit]:
            name = e["name"]
            detail = e["detail"]
            loc = e["location"]
            if len(detail) > detail_budget:
                detail = detail[:detail_budget].rstrip() + "…"
            if name:
                head = f"- **{name}**"
                if loc:
                    head += f"（{loc}）"
                if detail:
                    head += f"：{detail}"
                elif not loc:
                    head += "："
            elif detail:
                # 无标题的散文（RAG 摘录）→ 原样保留为一段
                head = f"- {detail}"
            else:
                continue
            # 正文总预算：到了就在**条目边界**收尾，不切进条目中间
            if used + len(head) > body_budget:
                truncated = True
                break
            used += len(head)
            lines.append(head)
        body = "\n".join(lines)

        if truncated:
            body += "\n\n（内容较长，此处仅摘录要点，可再问具体项目。）"
        elif len(entries) > limit:
            body += f"\n\n（同类指引较多，此处仅列前 {limit} 项，可再问具体项目。）"

        tail = (
            "以上为官网指引整理，出发前请以机场与航司最新公告为准。"
            "想再查交通接驳、休息室或母婴室这类具体项，跟我说一声就行。"
        )

    parts: list[str] = []
    if body:
        parts.append(f"收到，{label}这一项的官方信息如下。\n\n{body}")
        if tail:
            parts.append(tail)
    else:
        parts.append(body)

    if attribution:
        parts.append(attribution)

    return "\n\n".join(p for p in parts if p).strip()
