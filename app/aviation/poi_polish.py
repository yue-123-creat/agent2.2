"""Agent 4 模块一：第三方 POI 段的模型润色（口语化改写）+ 代码验收。

对应「模块化拼装」的模块一：**只把高德 POI 列表交给模型改写**，
官网细则（模块二）由代码硬拼。模型碰不到模块二 → 不可能弄丢 T4 标注，
也不需要动 `answer_verify` 的豁免逻辑。

三道防线（缺一不可）：
  1. **prompt 红线**（软约束）：尽量别犯。
  2. **代码验收**（硬约束）：强承诺 / 数字越界 / 完整性断言 / 幻觉地名，
     全部用正则 + 数字集合比对拦下 —— **不靠模型自觉**。
  3. **降级模板**（终局）：超时 / 异常 / 验收不过 → 回落确定性模板，
     标题结构保持一致，用户只觉得「这次生硬」，不会看到半成品。

为什么要代码验收：模型在长输出里把「大约455米」写成「455米」还算轻微，
写成「走500米」就是编造；说「就这5家」是编造完整性。只靠 prompt 拦不住。
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

# 模板回退时的正文标题（与润色成功后**完全一致**，避免认知断裂）
POI_BLOCK_TITLE = "机场周边可参考："

# 润色失败/被拒时的最小可用长度（低于此值直接回落模板）
_MIN_ACCEPT_CHARS = 30
# 润色结果的最大长度（超出在句号边界截断）
_MAX_ACCEPT_CHARS = 420

POI_POLISH_SYSTEM = (
    "你是机场服务助手，负责把给定的机场周边地点数据改写成一段口语化的中文说明，"
    "让旅客一眼看懂周边有什么去处。\n"
    "硬性要求：\n"
    "1. 只使用给定数据中的信息。不得新增地点，不得补充资料里没有的距离、"
    "营业时间、价格、评价或推荐理由。\n"
    "2. 距离、营业时间、人均消费必须**原样引用**（保留「大约」「周一至周日」"
    "这类限定词），不得取整、换算、省略或改写；也不要说步行时间、"
    "排队情况、是否需要预约这类资料里没有的信息。\n"
    "3. 不得声称这些是全部选择（不说「只有」「一共」「总共」「就这些」），"
    "不得给出排名或主观评价。\n"
    "4. 写成连贯的一段话，不要条目清单，不要 markdown 符号，不要小标题。\n"
    "5. 只输出正文本身，不要解释、不要客套、不要重复用户的问题。\n"
    "6. 篇幅 60-200 字。"
)


# --- 数字工具 -----------------------------------------------------------

_NUM_RE = re.compile(r"\d+(?:\.\d+)?")


def _norm_num(raw: str) -> str:
    """数字归一：'455' / '455.0' → '455'；'1.10' → '1.1'。"""
    try:
        f = float(str(raw))
    except (TypeError, ValueError):
        return str(raw)
    if f == int(f):
        return str(int(f))
    return f"{f:g}"


def _norm_nums_in(text: str) -> set[str]:
    return {_norm_num(m) for m in _NUM_RE.findall(str(text or ""))}


def _hour_aliases(hour: int) -> set[str]:
    """小时别名：22 点 ↔ 10 点（晚上十点）、9 点 ↔ 21 点。"""
    out: set[str] = set()
    if hour >= 12:
        out.add(_norm_num(hour - 12))
    else:
        out.add(_norm_num(hour + 12))
    return out


def _time_numbers(text: str) -> set[str]:
    """从营业时间文本里抽出可接受的数字（含 12 小时制别名）。"""
    out: set[str] = set()
    s = str(text or "")
    for hh, mm in re.findall(r"(\d{1,2}):(\d{2})", s):
        out.add(_norm_num(hh))
        out.add(_norm_num(mm))
        out |= _hour_aliases(int(hh))
    for h in re.findall(r"(\d{1,2})\s*点", s):
        out.add(_norm_num(h))
        out |= _hour_aliases(int(h))
    return out


def _collect_allowed_numbers(items: list[dict[str, Any]]) -> set[str]:
    """原始 POI 数据里出现过的全部数字（=模型输出允许出现的数字全集）。"""
    allowed: set[str] = set()
    for it in items:
        allowed |= _norm_nums_in(str(it.get("name") or ""))
        dist = str(it.get("approx_distance") or "")
        allowed |= _norm_nums_in(dist)
        # 公里 ↔ 米 的等价数字（模型换算单位不算编造）
        for km in re.findall(r"(\d+(?:\.\d+)?)\s*公里", dist):
            allowed.add(_norm_num(str(float(km) * 1000)))
        allowed |= _time_numbers(str(it.get("opening_hours") or ""))
        price = it.get("adult_price")
        if price not in (None, ""):
            allowed.add(_norm_num(str(price)))
        allowed |= _norm_nums_in(str(it.get("ticket_remark") or ""))
        allowed |= _norm_nums_in(str(it.get("is_free")))
    return allowed


# --- 违规模式 -----------------------------------------------------------

# 强承诺（POI 语境）：保证/绝对/肯定/一定 + 开放/营业/有房/可停 …
_STRONG_CLAIM_RE = re.compile(
    r"(?:保证|绝对|肯定|一定|必定|保准|包您|百分百)"
    r"[^。；;！!？?\n]{0,10}"
    r"(?:有房|营业|开放|开着|正常|可停|有空|停车|入店|可过夜)",
)

# 完整性断言：把「查到的几家」说成「全部」
_EXCLUSIVE_RE = re.compile(
    r"(?:只有|一共|总共|仅(?:有)?|就这(?:些|个|家)?|全部|所有)"
    r"[^。；;！!？?\n]{0,6}(?:家|个|处|条|是)",
)

# 营业时间的星期限定词（原始有、输出没有 → 丢了重要限定）
_WEEKDAY_RE = re.compile(r"周[一二三四五六日天]")
_WEEKDAY_ALT_RE = re.compile(r"周|每天|天天|全周|每天营业|每日")

_MD_BULLET_RE = re.compile(r"^\s*[-*+]\s+", re.M)
_MD_HEAD_RE = re.compile(r"^\s*#{1,6}\s+", re.M)
_QUOTED_TITLE_RE = re.compile(rf"^\s*{re.escape(POI_BLOCK_TITLE)}\s*")


def _split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[。！？!?\n])", str(text or ""))
    return [p for p in parts if p and p.strip()]


def _clean_model_text(text: str) -> str:
    """去掉模型可能带出的 markdown 痕迹和重复标题。"""
    body = str(text or "").strip()
    body = _MD_HEAD_RE.sub("", body)
    body = _MD_BULLET_RE.sub("", body)
    body = _QUOTED_TITLE_RE.sub("", body)
    # 多行拼接成连贯段落（模型按行输出时每行通常自成一句）
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    body = "".join(lines) if len(lines) > 1 else (lines[0] if lines else "")
    return body.strip()


def _truncate(text: str, limit: int = _MAX_ACCEPT_CHARS) -> str:
    if len(text) <= limit:
        return text
    cut = text.rfind("。", 0, limit)
    if cut > _MIN_ACCEPT_CHARS:
        return text[: cut + 1]
    return text[:limit].rstrip() + "…"


def validate_poi_polish(
    text: str,
    items: list[dict[str, Any]],
) -> tuple[str, list[str]]:
    """代码验收：返回 (清洗后正文, 违规标签)。

    违规处理一律是**删掉违规句**而不是整段丢弃 —— 这样即使模型只在一句
    上越界，其余内容仍然可用。删得太空（< _MIN_ACCEPT_CHARS）由调用方回落模板。

    标签：
      poi_polish_strong_claim   强承诺（「保证有房」「绝对营业」）
      poi_polish_number_drift   数字越界（编造距离/价格/营业时间）
      poi_polish_exclusive      完整性断言（「就这5家」「只有这些」）
      poi_polish_weekday_lost   丢了营业时间的星期限定词
      poi_polish_unknown_poi    提到了原始数据里没有的地点
    """
    body = _clean_model_text(text)
    if not body:
        return "", ["poi_polish_empty"]

    allowed = _collect_allowed_numbers(items)
    names = [str(it.get("name") or "").strip() for it in items]
    names = [n for n in names if n]
    had_weekday = any(
        _WEEKDAY_RE.search(str(it.get("opening_hours") or "")) for it in items
    )

    kept: list[str] = []
    flags: list[str] = []
    for sent in _split_sentences(body):
        if _STRONG_CLAIM_RE.search(sent):
            flags.append("poi_polish_strong_claim")
            continue
        if _EXCLUSIVE_RE.search(sent):
            flags.append("poi_polish_exclusive")
            continue
        out_nums = _norm_nums_in(sent)
        if not out_nums.issubset(allowed):
            flags.append("poi_polish_number_drift")
            continue
        if had_weekday and not _WEEKDAY_ALT_RE.search(sent) and _WEEKDAY_RE.search(
            " ".join(str(it.get("opening_hours") or "") for it in items)
        ):
            # 营业时间出现在句子里，却丢了星期限定 → 句子不可信
            if re.search(r"营业|开门|关门|周", sent):
                flags.append("poi_polish_weekday_lost")
                continue
        kept.append(sent)

    out = "".join(kept).strip()
    # 幻觉地名：正文里一个原始 POI 名都没提到 → 整段不可信
    if out and names and not any(n in out for n in names):
        flags.append("poi_polish_unknown_poi")
        return "", list(dict.fromkeys(flags))
    return out, list(dict.fromkeys(flags))


# --- 模板渲染（降级路径）------------------------------------------------


def render_poi_template_block(items: list[dict[str, Any]]) -> str:
    """确定性模板：润色不可用时的回退正文（结构与润色版一致）。

    格式沿用原有口径：`- 名称（大约455米，营业 周一至周日 09:00-22:00，人均 65.0）`
    """
    lines: list[str] = []
    for it in items[:5]:
        name = str(it.get("name") or "").strip()
        if not name:
            continue
        bits: list[str] = []
        dist = str(it.get("approx_distance") or "").strip()
        if dist:
            bits.append(dist)
        opening = str(it.get("opening_hours") or "").strip()
        bits.append(f"营业 {opening}" if opening else "营业时间未知")
        price = it.get("adult_price")
        if price:
            bits.append(f"人均 {price}")
        suffix = f"（{'，'.join(bits)}）" if bits else ""
        lines.append(f"- {name}{suffix}")
    if not lines:
        return ""
    return POI_BLOCK_TITLE + "\n" + "\n".join(lines)


def build_poi_polish_prompt(
    *,
    query: str,
    airport_label: str,
    items: list[dict[str, Any]],
) -> str:
    """喂给模型的数据块（只给名称/距离/营业/人均，不给任何废话）。"""
    rows: list[str] = []
    for it in items[:5]:
        name = str(it.get("name") or "").strip()
        if not name:
            continue
        bits = [f"名称：{name}"]
        dist = str(it.get("approx_distance") or "").strip()
        if dist:
            bits.append(f"距离：{dist}")
        opening = str(it.get("opening_hours") or "").strip()
        if opening:
            bits.append(f"营业：{opening}")
        price = it.get("adult_price")
        if price:
            bits.append(f"人均：{price}")
        rows.append("；".join(bits))
    payload = "\n".join(rows)
    label = str(airport_label or "").strip()
    return (
        f"周边地点数据（第三方地图数据）：\n{payload}\n\n"
        f"机场：{label}\n"
        f"旅客的问题：{query}\n\n"
        "请把上面的数据改写成一段口语化的中文说明。"
    )


async def polish_poi_block(
    *,
    qwen: Any,
    query: str,
    airport_label: str,
    items: list[dict[str, Any]],
    timeout_s: float = 3.0,
    max_tokens: int = 320,
    model: str | None = None,
) -> tuple[str | None, list[str]]:
    """模块一润色。返回 (正文 or None, 标签)。

    None = 不可用（超时 / 异常 / 验收不过），调用方回落模板。
    """
    tags: list[str] = []
    if qwen is None or not getattr(qwen, "configured", False) or not items:
        return None, ["poi_polish_skipped"]

    user = build_poi_polish_prompt(
        query=query, airport_label=airport_label, items=items
    )
    try:
        raw, _tin, _tout = await asyncio.wait_for(
            qwen.chat(
                system=POI_POLISH_SYSTEM,
                user=user,
                temperature=0.3,
                max_tokens=max_tokens,
                model=model,
            ),
            timeout=timeout_s,
        )
    except asyncio.TimeoutError:
        return None, ["poi_polish_timeout"]
    except Exception as exc:  # 网络/鉴权/模型异常一律降级
        tags.append(f"poi_polish_error:{type(exc).__name__}")
        return None, tags

    body, vflags = validate_poi_polish(str(raw or ""), items)
    if vflags:
        tags.extend(vflags)
    if len(body) < _MIN_ACCEPT_CHARS:
        tags.append("poi_polish_too_short")
        return None, tags
    return _truncate(body), ["poi_polish_llm"] + tags
