"""Dispatch 硬门控：本轮原话 / 新槽位 vs 工具参数（城市·景点·机场）一致性。"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any

from app.travel.photo_policy import _spots_fuzzy_match

_TOPIC_PLACE_KEYS = (
    "spot",
    "attraction",
    "poi",
    "place",
    "destination",
    "origin",
    "city",
    "city_norm",
    "province",
)
_TRIP_ROLE_KEYS = ("origin", "waypoints", "destination", "trip_legs", "city")
_AIRPORT_KEYS = ("airport_code", "airport_name", "airport", "iata", "code")
_IATA_RE = re.compile(r"\b([A-Za-z]{3})\b")
# 纯动作短语（「逛一逛」「去看看」）：不是地名，槽位落地时直接丢弃。
_ACTION_PHRASE_RE = re.compile(
    r"(?:去|来|在)?(?:随便)?(?:逛|玩|看|走|转|溜达|溜|游|吃|喝|住|买|睡|歇)"
    r"(?:一|两|几)?(?:逛|下|圈|转|看|走|会儿|会|个)?"
)
# parse_travel_intent 残留词，不能当换题锚点
_PLACE_STOP = frozenset(
    {
        "多少",
        "怎么样",
        "怎样",
        "什么",
        "哪里",
        "怎么",
        "如何",
        "介绍",
        "推荐",
        "图片",
        "照片",
        "门票",
        "开放",
        "时间",
        "好玩",
        "值得",
        "附近",
        "美食",
    }
)


def _norm_place(v: Any) -> str:
    return str(v or "").strip()


# 省份简称 + 方位 = 区域名（川西、陕北、甘南、滇西…）
_GEO_DIRECTION = frozenset({"东", "西", "南", "北", "中"})
# 词典匹配时剥掉的景点/景区通用后缀
_SPOT_SUFFIX_RE = re.compile(
    r"(?:风景名胜区|风景旅游区|旅游区|风景区|景区|国家森林公园|森林公园|"
    r"遗址公园|公园|古城|古镇|博物院|博物馆|大草原|草原|雪山|寺|湖|山)$"
)


@lru_cache(maxsize=1)
def _known_place_names() -> tuple[str, ...]:
    """已知地名表：城市/省/海外目的地 + 知识库里的地区、别名、景点、城市。

    长名优先，便于前缀匹配（九寨沟 ⊂ 九寨沟景区）。
    """
    names: set[str] = set()
    try:
        from app.travel.kb_normalize import (
            CITY_BASES,
            OVERSEAS_CITY_BASES,
            PROVINCE_BASES,
            PROVINCE_SHORT_TO_NAME,
        )

        names.update(CITY_BASES)
        names.update(PROVINCE_BASES)
        names.update(OVERSEAS_CITY_BASES)
        names.update(PROVINCE_SHORT_TO_NAME.values())
    except Exception:  # pragma: no cover - 词表不可用时退化为空表
        pass
    try:
        from app.travel.knowledge import load_legacy_knowledge

        data = load_legacy_knowledge()
        for r in data.get("regions") or []:
            if not isinstance(r, dict):
                continue
            names.add(_norm_place(r.get("region")))
            names.update(_norm_place(a) for a in (r.get("aliases") or []))
            for a in r.get("attractions") or []:
                if isinstance(a, dict):
                    names.add(_norm_place(a.get("name")))
                    names.add(_norm_place(a.get("city")))
        for a in data.get("attractions") or []:
            if isinstance(a, dict):
                names.add(_norm_place(a.get("name")))
                names.add(_norm_place(a.get("city")))
    except Exception:  # pragma: no cover - 知识库不可用时只用语表
        pass
    # 景点名去后缀的核心名（九寨沟景区 → 九寨沟；天坛公园 → 天坛）：
    # 用户口语通常只说核心名。
    for n in list(names):
        core = _SPOT_SUFFIX_RE.sub("", n).strip()
        if len(core) >= 2 and core != n:
            names.add(core)
    names.discard("")
    return tuple(sorted(names, key=len, reverse=True))


def _province_short_region(token: str) -> bool:
    """「川西」「陕北」这类省份简称 + 方位的区域名。"""
    from app.travel.kb_normalize import PROVINCE_SHORT_TO_NAME

    s = _norm_place(token)
    if len(s) != 2:
        return False
    return s[0] in PROVINCE_SHORT_TO_NAME and s[1] in _GEO_DIRECTION


def _canonical_place(name: Any) -> str:
    """词典校验并归一化候选地名；不通过返回空串。

    - 整句残片（你这个计划里都没有）没有已知地名做前缀/后缀 → 丢弃
    - 已知地名的前缀（九寨沟 ⊂ 九寨沟景区）→ 保留候选本身
    - 已知地名 + 口语尾巴（成都的安排）→ 截到已知地名
    """
    s = _norm_place(name)
    if not s or s in _PLACE_STOP or len(s) < 2:
        return ""
    if re.search(r"[\s，。！？、,.!?；;：:]", s):
        return ""
    known = _known_place_names()
    if s in known:
        return s
    if any(k.startswith(s) for k in known):
        return s
    for k in known:
        if len(k) >= 2 and s.startswith(k):
            return k
    if _province_short_region(s):
        return s
    # 词典校验失败的最后一步：封闭词典内同音唯一纠正（九寨勾 → 九寨沟）。
    # 此处已在换题判定分支里，不再做出行语境门控。
    from app.text.entity_fix import analyze_entities, vocab_from_names

    fixed = analyze_entities(s, vocab=vocab_from_names(known), strict_context=False)
    if fixed.changed:
        for c in fixed.corrections:
            if c.fixed in known:
                return c.fixed
    return ""


def _scan_text_places(text: str) -> list[str]:
    """按已知地名表扫描原文（按出现位置），补 parse 漏掉的地名。"""
    t = text or ""
    if not t:
        return []
    hits: list[tuple[int, int, str]] = []
    for k in _known_place_names():
        if len(k) < 2:
            continue
        idx = t.find(k)
        if idx >= 0:
            hits.append((idx, -len(k), k))
    try:
        from app.travel.kb_normalize import PROVINCE_SHORT_TO_NAME

        shorts = "".join(PROVINCE_SHORT_TO_NAME.keys())
        for m in re.finditer(f"[{re.escape(shorts)}][东南西北中]", t):
            hits.append((m.start(), -2, m.group(0)))
    except Exception:  # pragma: no cover
        pass
    hits.sort()
    out: list[str] = []
    seen: set[str] = set()
    for _idx, _neg, name in hits:
        if name in seen:
            continue
        seen.add(name)
        out.append(name)
    return out


def places_from_text(text: str) -> list[str]:
    """从本轮原话抽出城市/景点/省（词典校验后；抽不出返回空列表）。

    空列表是保守默认：调用方（换题判定）据此「不换题」，
    宁可续办错，不要清帧错。
    """
    from app.travel.query_intent import parse_travel_intent

    intent = parse_travel_intent(text or "")
    out: list[str] = []
    seen: set[str] = set()

    def add(p: Any) -> None:
        canon = _canonical_place(p)
        if not canon or canon in seen:
            return
        seen.add(canon)
        out.append(canon)

    add(intent.city_norm)
    add(intent.province_norm)
    for p in intent.province_norms or []:
        add(p)
    add(intent.name_query)
    add(intent.name_norm)
    for p in _scan_text_places(text or ""):
        add(p)
    return out


def _has_valid_place(text: str) -> bool:
    """本轮原话是否能抽出至少一个通过词典校验的地点。"""
    return bool(places_from_text(text))


def places_from_slots(slots: dict[str, Any] | None) -> list[str]:
    if not isinstance(slots, dict):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for k in _TOPIC_PLACE_KEYS:
        v = slots.get(k)
        if v is None:
            continue
        parts = (
            [_norm_place(x) for x in v]
            if isinstance(v, (list, tuple))
            else [_norm_place(v)]
        )
        for p in parts:
            if p and p not in seen:
                seen.add(p)
                out.append(p)
    return out


def _place_in_text(place: str, text: str) -> bool:
    p = _norm_place(place)
    t = (text or "").strip()
    if not p or not t:
        return False
    if p in t:
        return True
    # 短码/别名模糊：双方互含且长度≥2
    return any(_spots_fuzzy_match(p, tok) for tok in re.findall(r"[\u4e00-\u9fffA-Za-z]{2,16}", t))


def _overlaps_any(place: str, anchors: list[str]) -> bool:
    p = _norm_place(place)
    if not p:
        return False
    for a in anchors:
        if _spots_fuzzy_match(p, a):
            return True
    return False


def airport_bits_from_slots(slots: dict[str, Any] | None) -> list[str]:
    if not isinstance(slots, dict):
        return []
    out: list[str] = []
    for k in _AIRPORT_KEYS:
        s = _norm_place(slots.get(k))
        if s:
            out.append(s.upper() if len(s) == 3 and s.isalpha() else s)
    return out


def airport_bits_from_text(text: str) -> list[str]:
    t = text or ""
    bits: list[str] = []
    for m in _IATA_RE.finditer(t):
        bits.append(m.group(1).upper())
    if "机场" in t:
        for m in re.finditer(r"([\u4e00-\u9fff]{2,12}机场)", t):
            bits.append(m.group(1))
    return bits


def dispatch_params_mismatch(
    *,
    raw_message: str,
    normalized_query: str,
    slots: dict[str, Any] | None,
) -> bool:
    """
    True = 工具/槽位参数与本轮原话锚点冲突，应拦截重试。
    短追问（原话未点名地点）不拦截，允许沿用槽位。
    判定重点：normalized_query 是否夹带原话没有的旧城/景点，或机场槽位与本轮冲突。
    """
    raw = (raw_message or "").strip()
    norm = (normalized_query or "").strip()
    turn_places = places_from_text(raw)
    turn_airports = airport_bits_from_text(raw)

    # 原话已点名地点：normalized 不得额外塞入无关旧主题
    if turn_places and norm:
        for p in places_from_text(norm):
            if _place_in_text(p, raw) or _overlaps_any(p, turn_places):
                continue
            return True
        # slots 旧城/景若被写进 normalized，同样拦截
        for p in places_from_slots(slots):
            if not p or p not in norm:
                continue
            if _place_in_text(p, raw) or _overlaps_any(p, turn_places):
                continue
            return True

    # 原话已点名机场：slots 机场不得与本轮冲突
    if turn_airports:
        for a in airport_bits_from_slots(slots):
            a_up = a.upper() if len(a) == 3 and a.isalpha() else a
            if any(a_up == t or a_up in t or t in a_up for t in turn_airports):
                continue
            if _place_in_text(a, raw):
                continue
            return True

    return False


def _is_action_phrase(value: str) -> bool:
    """「逛一逛」「去看看」「随便转转」这类动作短语不是地名（LLM 偶尔把动词抽进 city）。"""
    v = _norm_place(value)
    if not v or v in _PLACE_STOP or v in _GEO_DIRECTION:
        return False
    return bool(_ACTION_PHRASE_RE.fullmatch(v))


def sanitize_slots_for_turn(
    raw_message: str,
    slots: dict[str, Any] | None,
) -> dict[str, Any]:
    """丢弃与本轮原话不符的主题槽位，保留 photos_shown 等非主题键。"""
    raw = (raw_message or "").strip()
    base = dict(slots or {})
    turn_places = places_from_text(raw)
    turn_airports = airport_bits_from_text(raw)

    if turn_places:
        for k in _TOPIC_PLACE_KEYS:
            if k not in base:
                continue
            v = base.get(k)
            parts = (
                [_norm_place(x) for x in v]
                if isinstance(v, (list, tuple))
                else [_norm_place(v)]
            )
            keep = [
                p
                for p in parts
                if p
                and not _is_action_phrase(p)
                and (_place_in_text(p, raw) or _overlaps_any(p, turn_places))
            ]
            if not keep:
                base.pop(k, None)
            elif isinstance(v, (list, tuple)):
                base[k] = keep
            else:
                base[k] = keep[0]

    if turn_airports:
        for k in _AIRPORT_KEYS:
            if k not in base:
                continue
            a = _norm_place(base.get(k))
            if not a:
                base.pop(k, None)
                continue
            a_up = a.upper() if len(a) == 3 and a.isalpha() else a
            ok = any(a_up == t or a_up in t or t in a_up for t in turn_airports) or _place_in_text(
                a, raw
            )
            if not ok:
                base.pop(k, None)

    return base


# 业务主题槽位：只有「本轮确实是业务轮」才允许跨轮保留。
_TOPIC_SLOT_KEYS = (
    "city",
    "city_norm",
    "spot",
    "attraction",
    "poi",
    "place",
    "destination",
    "origin",
    "province",
    "waypoints",
    "trip_legs",
    "geo_feature",
    "airport_code",
    "airport_name",
    "airport",
    "iata",
)
# 机场类槽位：闲聊轮也要清掉（「讲个笑话」却带 anchor:airport 的根因）。
_AIRPORT_TOPIC_KEYS = (
    "airport_code",
    "airport_name",
    "airport",
    "iata",
    "code",
)


def travel_context_for_turn(
    query: str,
    slots: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
) -> bool:
    """本轮是否有「真旅行语境」：用于槽位保留，弱线索单独命中不算。

    判据：句中有旅行名词/已知地名/强景点线索/攻略规则词；或指代式追问且
    上文有 travel 帧。与 `capability_scores` 的弱线索门控同一套语言。
    """
    q = str(query or "")
    if not q:
        return False
    from app.graph.capabilities import (
        _GUIDE_RULE_RE,
        _SPOT_CONTEXT_RE,
        _SPOT_STRONG_RE,
        _has_spot_context,
        match_known_place,
        non_travel_reco_object,
    )

    if (
        _SPOT_CONTEXT_RE.search(q)
        or _SPOT_STRONG_RE.search(q)
        or _GUIDE_RULE_RE.search(q)
        or match_known_place(q)
    ):
        return True
    if non_travel_reco_object(q):
        return False
    return _has_spot_context(q, slots, history)


def prune_topic_slots(
    slots: dict[str, Any] | None,
    *,
    caps: list[str] | tuple[str, ...] | None,
    keep_pending: bool = False,
) -> dict[str, Any]:
    """本轮无业务能力时，丢弃上一轮遗留的主题槽位。

    背景：STM 槽位是跨轮累积的，纯闲聊轮（「讲个笑话」）也会带着上一轮的
    `airport_code/city/destination`，导致锚点判定把闲聊拉进业务、提示词里塞入
    无关地点。这里按本轮 caps 做一次清理：

    - 机场槽位：只有本轮命中机场/航班类能力才保留（天气/闲聊都不需要）。
    - 地点槽位：本轮命中 travel / aviation / poi / 天气（要城市）才保留。
    - 纯闲聊轮清掉 `pending_cap_id/pending_missing_slots`（有挂起帧时保留）。
      `user_facts`、`task_frame` 等非主题键永不清。
    """
    base = dict(slots or {})
    cap_set = {str(c) for c in (caps or [])}
    airport_business = any(
        c.startswith(("cap_airport", "cap_flight", "cap_transfer")) for c in cap_set
    )
    place_business = airport_business or any(
        c.startswith(("cap_travel", "cap_poi")) or c == "cap_weather" for c in cap_set
    )
    if not airport_business:
        for k in _AIRPORT_TOPIC_KEYS:
            base.pop(k, None)
    if not place_business:
        for k in _TOPIC_SLOT_KEYS:
            base.pop(k, None)
    if not keep_pending:
        for k in ("pending_cap_id", "pending_missing_slots"):
            base.pop(k, None)
    return base


PATCH_CLEAR_KEY = "$clear"
PATCH_MERGE_KEY = "$merge"


def _is_empty_patch_value(v: Any) -> bool:
    """None / 空串 / 空列表 / 空字典：新语义下表示「本轮没提到」= keep。"""
    if v is None:
        return True
    if isinstance(v, str):
        return not v.strip()
    if isinstance(v, (list, tuple)):
        return not any(str(x).strip() for x in v)
    if isinstance(v, dict):
        return not v
    return False


def _merge_slot_value(old: Any, new: Any) -> Any:
    """merge 语义：列表并集保序、字典浅合并、标量覆盖。"""
    if isinstance(old, (list, tuple)) and isinstance(new, (list, tuple)):
        out = list(old)
        for x in new:
            if x not in out:
                out.append(x)
        return out
    if isinstance(old, dict) and isinstance(new, dict):
        merged = dict(old)
        merged.update(new)
        return merged
    return new


def apply_slots_patch(
    slots: dict[str, Any],
    slots_patch: dict[str, Any] | None,
) -> dict[str, Any]:
    """合并 patch：set / merge / keep；清空必须显式 ``$clear``。

    - 缺省键、None、空串/空列表/空字典：keep（不动本轮未提到的键）
    - 普通值：set（替换）
    - ``"$merge": {...}``：列表并集保序、字典浅合并、标量覆盖
    - ``"$clear": [k, ...]``：显式清空（优先于同键的 set/merge）
    """
    out = dict(slots or {})
    if not isinstance(slots_patch, dict):
        return out
    merge = slots_patch.get(PATCH_MERGE_KEY)
    if isinstance(merge, dict):
        for k, v in merge.items():
            if _is_empty_patch_value(v):
                continue
            out[k] = _merge_slot_value(out.get(k), v)
    clear = slots_patch.get(PATCH_CLEAR_KEY)
    clear_keys = (
        [str(k) for k in clear] if isinstance(clear, (list, tuple, set)) else []
    )
    for k, v in slots_patch.items():
        if k in {PATCH_CLEAR_KEY, PATCH_MERGE_KEY}:
            continue
        if _is_empty_patch_value(v):
            continue
        out[k] = v
    for k in clear_keys:
        out.pop(k, None)
    return out


def merge_slots_patches(
    base: dict[str, Any] | None,
    extra: dict[str, Any] | None,
) -> dict[str, Any]:
    """把两个 patch 合并成一个 patch（extra 视为后发生的一轮）。

    set 值覆盖；``$merge`` 逐键合并；``$clear`` 并集，且后发生的
    set/merge 会把同键从 clear 里去掉，后发生的 clear 会把同键从 set/merge 里去掉。
    """
    out = {
        k: v
        for k, v in dict(base or {}).items()
        if k not in {PATCH_CLEAR_KEY, PATCH_MERGE_KEY}
    }
    clear = list(dict.fromkeys(list((base or {}).get(PATCH_CLEAR_KEY) or [])))
    merge = dict((base or {}).get(PATCH_MERGE_KEY) or {})
    ex = dict(extra or {})
    for k in ex.get(PATCH_CLEAR_KEY) or []:
        out.pop(k, None)
        merge.pop(k, None)
        if k not in clear:
            clear.append(k)
    for k, v in (ex.get(PATCH_MERGE_KEY) or {}).items():
        if k in clear or _is_empty_patch_value(v):
            continue
        base_v = out.pop(k, None)
        seed = _merge_slot_value(merge[k], base_v) if k in merge and base_v is not None else (
            merge[k] if k in merge else base_v
        )
        merge[k] = _merge_slot_value(seed, v) if seed is not None else v
    for k, v in ex.items():
        if k in {PATCH_CLEAR_KEY, PATCH_MERGE_KEY} or _is_empty_patch_value(v):
            continue
        out[k] = v
        if k in clear:
            clear.remove(k)
        merge.pop(k, None)
    if merge:
        out[PATCH_MERGE_KEY] = merge
    if clear:
        out[PATCH_CLEAR_KEY] = clear
    return out


def finalize_patch(patch: dict[str, Any] | None) -> dict[str, Any]:
    """内部生产者的旧语义收口：None / 空值 = 清空，转成显式 ``$clear``。

    只在内部代码边界使用；LLM 输出边界用 ``drop_empty_patch_values``（空值 = keep）。
    """
    out: dict[str, Any] = {}
    nones: list[str] = []
    for k, v in dict(patch or {}).items():
        if k == PATCH_CLEAR_KEY:
            for x in v or []:
                if x not in nones:
                    nones.append(x)
            continue
        if k == PATCH_MERGE_KEY:
            if isinstance(v, dict) and v:
                out[k] = dict(v)
            continue
        if _is_empty_patch_value(v):
            nones.append(k)
            continue
        out[k] = v
    if nones:
        out[PATCH_CLEAR_KEY] = list(
            dict.fromkeys(list(out.get(PATCH_CLEAR_KEY) or []) + nones)
        )
    return out


def drop_empty_patch_values(patch: dict[str, Any] | None) -> dict[str, Any]:
    """LLM 边界：空值一律视为 keep 丢弃；只保留 set / ``$merge`` / ``$clear``。"""
    out: dict[str, Any] = {}
    for k, v in dict(patch or {}).items():
        if k == PATCH_CLEAR_KEY:
            if isinstance(v, (list, tuple)):
                keys = [str(x) for x in v if str(x).strip()]
                if keys:
                    out[k] = keys
            continue
        if k == PATCH_MERGE_KEY:
            if isinstance(v, dict) and v:
                out[k] = dict(v)
            continue
        if _is_empty_patch_value(v):
            continue
        out[k] = v
    return out


def _slot_place_str(v: Any) -> str:
    return str(v or "").strip()


# 地名右边界截断：疑问/路程/语气/虚词词前停，避免「上海浦东的飞机型号是多少」整段成地名
_PLACE_TAIL_STOP_RE = re.compile(
    r"(?:的|要|得|需要|有没有|有没|有|是否|大概|大约|多久|多远|几公里|多少公里|"
    r"多长时间|怎么走|怎么去|开车|驾车|打车|地铁|步行|路程|耗时|呢|啊|呀|吗|吧|"
    r"型号|设施|航班|机票|飞机|价格|多少钱|几点|什么时候)"
)


def _trim_place_phrase(tok: str) -> str:
    """在第一个右边界词前截断，返回干净地名前缀。"""
    s = (tok or "").strip()
    if not s:
        return ""
    m = _PLACE_TAIL_STOP_RE.search(s)
    if m and m.start() > 0:
        s = s[: m.start()].strip()
    return s


# 句首连接词/序数词：不是地名的一部分（「再从东京飞」→ 东京）
_CONNECTOR_PREFIX_RE = re.compile(
    r"^(?:再|又|那|然后|接着|之后|回到|说回|另外)+"
    r"|^我"
)
# 回程到达词：「飞回来/飞回去/返回」不是目的地
_RETURN_ARRIVAL_RE = re.compile(r"^(?:回来|回去|返回|回程|返程)")


def _strip_connector_prefix(tok: str) -> str:
    s = (tok or "").strip()
    if not s:
        return ""
    return _CONNECTOR_PREFIX_RE.sub("", s).strip() or s


# 太粗的出发表述，不能当具体城市 origin（需追问具体城）
_VAGUE_ORIGINS = frozenset({"国内", "国外", "本地", "外地", "中国", "境外", "内地"})

# 「从国内上海出发」→ 捕获上海；「从国内出发」→ 国内（vague）
_DEPART_RE = re.compile(
    r"从\s*(?:国内|国外|内地|境外)?\s*([\u4e00-\u9fffA-Za-z]{2,12})\s*出发"
)
# 仅用于遮罩，禁止从否定片段挖出地点写入
_NEGATION_MASK_RE = re.compile(
    r"(?:"
    r"不是(?:从)?\s*[\u4e00-\u9fffA-Za-z]{2,12}\s*出发|"
    r"不是在\s*[\u4e00-\u9fffA-Za-z]{2,12}\s*(?:玩|游览|观光|游玩)?|"
    r"不是(?:去|到|至)\s*[\u4e00-\u9fffA-Za-z]{2,12}|"
    r"^不是[\u4e00-\u9fffA-Za-z到至、，,\s]{2,40}?(?=(?:从|$|\s{2,}))"
    r")"
)
# 否定值：否定的是槽里某个具体地点值（槽本身仍在，需清错值或等替换）
_NEGATE_VALUE_ORIGIN_RE = re.compile(
    r"不是(?:从)?\s*([\u4e00-\u9fffA-Za-z]{2,12})\s*出发"
)
_NEGATE_VALUE_PLAY_RE = re.compile(
    r"不是在\s*([\u4e00-\u9fffA-Za-z]{2,12})\s*(?:玩|游览|观光|游玩)?"
)
_NEGATE_VALUE_DEST_RE = re.compile(
    r"不是(?:去|到|至)\s*([\u4e00-\u9fffA-Za-z]{2,12})"
)
# 否定槽本身：不要这个约束（非否定某个城名）
_NEGATE_SLOT_ORIGIN_RE = re.compile(
    r"(?:不要|不用|别|无需|不设|取消)?\s*限定?\s*(?:出发地|起点)|"
    r"(?:不要|不用|别管|不设|取消)\s*(?:出发地|起点)|"
    r"(?:出发地|起点)\s*(?:不用|不要|别管|无所谓)"
)
_NEGATE_SLOT_DEST_RE = re.compile(
    r"(?:不要|不用|别管|不设|取消)?\s*限定?\s*(?:终点|目的地|到达地)|"
    r"(?:不要|不用|别管|不设|取消)\s*(?:终点|目的地|到达地)|"
    r"(?:终点|目的地)\s*(?:不用|不要|别管|无所谓)"
)
_NEGATE_SLOT_VIA_RE = re.compile(
    r"(?:中途|途中)?(?:不用|不要|别)(?:经停|途经|中转)(?!\s*[\u4e00-\u9fffA-Za-z]{2})|"
    r"(?:取消|不要|不用)\s*(?:经停|途经|中转)(?!\s*[\u4e00-\u9fffA-Za-z]{2})"
)
# 歧义：裸「不是X」无角色线索（不得吞掉「…出发/飞/到」等后缀）
_AMBIGUOUS_NEGATE_RE = re.compile(
    r"不是(?!(?:从|在|去|到|至))"
    r"\s*([\u4e00-\u9fffA-Za-z]{2,12})"
    r"(?!\s*(?:出发|飞|到|至|去|在|玩|游览|观光|游玩))"
    r"(?![出发飞到至去在玩])"
)
# 明确移除指令才删旧节点（带地名）
_EXPLICIT_REMOVE_RE = re.compile(
    r"(?:去掉|删除|移除|取消(?:经停|途经|中转)?|别去|不要去|别经停|不要经停|"
    r"不要途经|别途经|不用去)\s*"
    r"([\u4e00-\u9fffA-Za-z]{2,12})"
)
# 「上海飞胡志明再到芽庄」/「是上海飞胡志明，再到芽庄」
# 各段非贪婪 + 右边界（疑问/路程/语气词前截断），避免「…飞上海浦东的飞机型号是多少」
# 把整句吞进地名。
_FLY_CHAIN_RE = re.compile(
    r"(?:是|从)?\s*([\u4e00-\u9fffA-Za-z]{2,12}?)\s*飞\s*"
    r"([\u4e00-\u9fffA-Za-z]{2,12}?)"
    r"(?:\s*[，,、]?\s*再?\s*(?:到|至)\s*([\u4e00-\u9fffA-Za-z]{2,12}?))?"
    r"(?="
    r"要|得|需要|有没有|有没|有|是否|大概|大约|多久|多远|几公里|多少公里|多长时间|怎么走|怎么去|"
    r"开车|驾车|打车|地铁|步行|路程|耗时|呢|啊|呀|吗|吧|的|，|,|。|；|;|！|!|？|\?|\s|$"
    r")"
)
# 到达地捕获的右边界：在疑问/语气/路程词前截断，避免「到迪士尼要多久啊」
# 把「要多久啊」一起当成地名（会污染 destination/city 槽）。
_ARRIVAL_TAIL_STOP = (
    r"(?=要|得|需要|有没有|有没|有|是否|大概|大约|多久|多远|几公里|多少公里|多长时间|怎么走|怎么去|"
    r"开车|驾车|打车|地铁|步行|路程|耗时|呢|啊|呀|吗|吧|的|，|,|。|；|;|！|!|？|\?|\s|$)"
)
_DAY_TITLE_NODES_RE = re.compile(
    r"第\s*\d+\s*天\s*([^\n，,。；;]{2,80})"
)


def _mask_negation_spans(raw_message: str) -> str:
    """遮罩否定片段，避免误匹配；不从否定中抽取地点写入。"""
    return _NEGATION_MASK_RE.sub(" ", raw_message or "")


def _is_vague_origin(name: str) -> bool:
    s = (name or "").strip()
    return bool(s) and s in _VAGUE_ORIGINS


def _place_matches(a: str, b: str) -> bool:
    if not a or not b:
        return False
    return bool(_spots_fuzzy_match(a, b) or a in b or b in a)


def play_cities_from_slots(slots: dict[str, Any] | None) -> list[str]:
    """游玩城序列：waypoints + destination（不含 origin）。"""
    s = slots if isinstance(slots, dict) else {}
    out: list[str] = []
    seen: set[str] = set()
    wps = s.get("waypoints")
    if isinstance(wps, (list, tuple)):
        for x in wps:
            p = _slot_place_str(x)
            if p and p not in seen:
                seen.add(p)
                out.append(p)
    dest = _slot_place_str(s.get("destination") or s.get("city"))
    if dest and dest not in seen:
        out.append(dest)
    return out


def extract_play_nodes_from_itinerary(text: str) -> list[str]:
    """从「第N天 A → B → C」标题抽出游玩节点序列（景点名顺序）。"""
    known = _known_place_names()
    nodes: list[str] = []
    seen: set[str] = set()
    for m in _DAY_TITLE_NODES_RE.finditer(text or ""):
        chunk = (m.group(1) or "").strip()
        parts = re.split(r"\s*(?:→|->|➝|➜|—+|～+|/+)\s*", chunk)
        for part in parts:
            name = re.sub(r"^[（(].*?[）)]\s*", "", part.strip())
            name = re.sub(r"\s*[（(].*$", "", name).strip(" ：:·•-")
            # 日标题分隔符残留（「】杭州」「：千岛湖」）：剥掉标点后再判断
            name = name.strip("】】】」』)）】、，,。；;：: ")
            if len(name) < 2 or name in seen or name in _PLACE_STOP:
                continue
            if re.fullmatch(r"\d+", name):
                continue
            # 纯城市名不是「游玩节点」（出发/到达城市由 trip_roles 管），
            # 但「杭州西湖」这类城市+景点仍保留。
            if name in known:
                continue
            seen.add(name)
            nodes.append(name)
    return nodes


def explicit_remove_places(raw_message: str) -> list[str]:
    """仅明确移除指令中的地点（去掉/删除/取消经停…）。"""
    found: list[str] = []
    seen: set[str] = set()
    for m in _EXPLICIT_REMOVE_RE.finditer(raw_message or ""):
        name = (m.group(1) or "").strip()
        if not name or name in _PLACE_STOP or name in seen:
            continue
        seen.add(name)
        found.append(name)
    return found


def _negate_slot_roles(raw_message: str) -> set[str]:
    """否定槽本身：返回要清空的角色键。"""
    raw = raw_message or ""
    roles: set[str] = set()
    if _NEGATE_SLOT_ORIGIN_RE.search(raw):
        roles.add("origin")
    if _NEGATE_SLOT_DEST_RE.search(raw):
        roles.add("destination")
        roles.add("city")
    if _NEGATE_SLOT_VIA_RE.search(raw):
        roles.add("waypoints")
    return roles


def _negate_value_hits(raw_message: str) -> list[tuple[str, str]]:
    """
    否定值：(role, place)。
    role ∈ origin|destination|waypoint|play|ambiguous
    """
    raw = raw_message or ""
    hits: list[tuple[str, str]] = []
    for m in _NEGATE_VALUE_ORIGIN_RE.finditer(raw):
        name = (m.group(1) or "").strip()
        if name and name not in _PLACE_STOP:
            hits.append(("origin", name))
    for m in _NEGATE_VALUE_PLAY_RE.finditer(raw):
        name = (m.group(1) or "").strip()
        if name and name not in _PLACE_STOP:
            hits.append(("play", name))
    for m in _NEGATE_VALUE_DEST_RE.finditer(raw):
        name = (m.group(1) or "").strip()
        if name and name not in _PLACE_STOP:
            hits.append(("destination", name))
    # 已被角色否定覆盖的「不是X」不再算歧义
    covered = {p for _, p in hits}
    for m in _AMBIGUOUS_NEGATE_RE.finditer(raw):
        name = (m.group(1) or "").strip()
        if not name or name in _PLACE_STOP:
            continue
        if name in covered or any(name.startswith(c) or c.startswith(name) for c in covered):
            continue
        # 角色型否定已覆盖整句时跳过
        if re.search(
            rf"不是(?:从)?\s*{re.escape(name)}\s*出发|"
            rf"不是在\s*{re.escape(name)}|"
            rf"不是(?:去|到|至)\s*{re.escape(name)}",
            raw,
        ):
            continue
        hits.append(("ambiguous", name))
    return hits


def _apply_negate_value_clear(
    slots: dict[str, Any],
    role: str,
    place: str,
) -> dict[str, Any]:
    """否定值：仅当 prior 槽值匹配被否定地点时清掉该值。"""
    patch: dict[str, Any] = {}
    origin = _slot_place_str(slots.get("origin"))
    dest = _slot_place_str(slots.get("destination"))
    city = _slot_place_str(slots.get("city"))
    wps = slots.get("waypoints")
    waypoints = (
        [_slot_place_str(x) for x in wps if _slot_place_str(x)]
        if isinstance(wps, (list, tuple))
        else []
    )

    if role == "origin":
        if origin and _place_matches(origin, place):
            patch["origin"] = None
    elif role == "destination":
        if dest and _place_matches(dest, place):
            patch["destination"] = None
            dest = ""
        if city and _place_matches(city, place):
            patch["city"] = None
        kept = [w for w in waypoints if not _place_matches(w, place)]
        if len(kept) != len(waypoints):
            patch["waypoints"] = kept
    elif role == "play":
        if dest and _place_matches(dest, place):
            patch["destination"] = None
        if city and _place_matches(city, place):
            patch["city"] = None
        kept = [w for w in waypoints if not _place_matches(w, place)]
        if len(kept) != len(waypoints):
            patch["waypoints"] = kept
    elif role == "waypoint":
        kept = [w for w in waypoints if not _place_matches(w, place)]
        if len(kept) != len(waypoints):
            patch["waypoints"] = kept

    if patch and ("origin" in patch or "destination" in patch or "waypoints" in patch):
        new_origin = "" if patch.get("origin") is None else _slot_place_str(
            patch.get("origin") if "origin" in patch else slots.get("origin")
        )
        new_dest = "" if patch.get("destination") is None else _slot_place_str(
            patch.get("destination") if "destination" in patch else slots.get("destination")
        )
        new_wps = patch["waypoints"] if "waypoints" in patch else waypoints
        legs = _rebuild_trip_legs(new_origin, new_wps, new_dest)
        patch["trip_legs"] = legs or None
    return patch


def trip_slot_contradictions(
    slots: dict[str, Any] | None,
    *,
    raw_message: str = "",
) -> list[str]:
    """
    检查行程角色槽自洽性。返回矛盾标签列表（空=通过）。
    不根据否定句挖槽报错；只校验结构 + 肯定出发短语一致性。
    """
    s = slots if isinstance(slots, dict) else {}
    errors: list[str] = []
    origin = _slot_place_str(s.get("origin"))
    dest = _slot_place_str(s.get("destination") or s.get("city"))
    city = _slot_place_str(s.get("city"))

    if origin and dest and origin == dest:
        errors.append("origin_eq_destination")

    # city 兼容字段必须指向游玩主城，不能单独锁在出发地
    if origin and city and city == origin and dest and dest != origin:
        errors.append("city_locked_to_origin")
    if origin and city and city == origin and not dest:
        # 本轮有肯定「从X出发」却把 city 锁在出发地 → 易触发出发地一日游
        if _departure_city_from_raw(raw_message):
            errors.append("city_locked_to_origin")

    # 「从A出发」以肯定出发为准（否定段已遮罩），勿用否定句挖槽
    expected = _departure_city_from_raw(raw_message)
    if expected and origin and not _is_vague_origin(expected):
        if not _place_matches(origin, expected):
            errors.append("origin_mismatch_departure_phrase")
    if origin and _is_vague_origin(origin):
        errors.append("origin_vague")
    # 回程占位词不能当出发地/目的地（「再从东京飞回来」曾被写成 origin=再从东京, destination=回来）
    if origin and _RETURN_ARRIVAL_RE.match(origin):
        errors.append("origin_is_return_placeholder")
    if dest and _RETURN_ARRIVAL_RE.match(dest):
        errors.append("destination_is_return_placeholder")

    legs = s.get("trip_legs")
    if isinstance(legs, list) and legs:
        for i, leg in enumerate(legs):
            if not isinstance(leg, dict):
                errors.append(f"trip_leg_{i}_invalid")
                continue
            a = _slot_place_str(leg.get("from"))
            b = _slot_place_str(leg.get("to"))
            if not a or not b:
                errors.append(f"trip_leg_{i}_incomplete")
            elif a == b:
                errors.append(f"trip_leg_{i}_same_endpoints")

    return list(dict.fromkeys(errors))


def validate_trip_slots_or_raise(
    slots: dict[str, Any] | None,
    *,
    raw_message: str = "",
) -> None:
    """矛盾则抛 ValueError（消息含标签）；通过则静默。"""
    errs = trip_slot_contradictions(slots, raw_message=raw_message)
    if errs:
        raise ValueError("trip_slot_contradiction:" + ",".join(errs))


def _departure_city_from_raw(raw_message: str) -> str:
    """
    只从肯定句抽出发地。否定段遮罩后取最后一次「从X出发」或「A飞B」的 A。
    """
    from app.graph.capabilities import _FLY_TIME_ADVERB_RE

    t = _mask_negation_spans(raw_message or "")
    matches = list(_DEPART_RE.finditer(t))
    if matches:
        return _strip_connector_prefix(matches[-1].group(1))
    fly = _FLY_CHAIN_RE.search(t)
    if fly:
        # 回程（「再从东京飞回来」）不写主行程槽：由航班反向续问逻辑处理。
        if _RETURN_ARRIVAL_RE.match((fly.group(2) or "").strip()):
            return ""
        # 「明天上海飞成都」：时间副词不是地名
        return _trim_place_phrase(
            _FLY_TIME_ADVERB_RE.sub(" ", _strip_connector_prefix(fly.group(1)))
        )
    return ""


def _fly_chain_cities(raw_message: str) -> tuple[str, list[str]]:
    """解析肯定「A飞B再到C」→ (origin, [B, C, ...])。

    回程说法（「再从东京飞回来」）不返回航线：它是反向续问，
    由 flight_search 的反向逻辑处理，不能把「东京」写成 origin、
    把「回来」写成 destination。
    """
    t = _mask_negation_spans(raw_message or "")
    m = _FLY_CHAIN_RE.search(t)
    if not m:
        return "", []
    raw_origin = (m.group(1) or "").strip()
    raw_arr = (m.group(2) or "").strip()
    if _RETURN_ARRIVAL_RE.match(raw_arr):
        return "", []
    origin = _trim_place_phrase(_strip_connector_prefix(raw_origin))
    from app.graph.capabilities import _FLY_TIME_ADVERB_RE

    origin = _trim_place_phrase(_FLY_TIME_ADVERB_RE.sub(" ", origin))
    stops = [_trim_place_phrase(raw_arr)]
    if m.group(3):
        stops.append(_trim_place_phrase(m.group(3).strip()))
    stops = [s for s in stops if s and s not in _PLACE_STOP]
    return origin, stops


def _affirmative_arrival_cities(raw_message: str) -> list[str]:
    """只从肯定句抽到达地（遮罩否定后）。"""
    t = _mask_negation_spans(raw_message or "")
    found: list[str] = []
    seen: set[str] = set()

    # 问句里的「有」只是语气词（「人民公园有吗」），不是地名的一部分：
    # 先在这里去掉，避免截成「人民公园有」。
    t = re.sub(
        r"(?<=[\u4e00-\u9fffA-Za-z])(?:有没有|有没|有|是否)(?=\s*(?:吗|呢|啊|呀|？|\?|$))",
        " ",
        t,
    )

    def add(name: str) -> None:
        name = _trim_place_phrase((name or "").strip())
        if not name or name in seen or name in _PLACE_STOP:
            return
        seen.add(name)
        found.append(name)

    _fly_o, fly_stops = _fly_chain_cities(t)
    for s in fly_stops:
        add(s)
    # 遮罩「去掉/不要去X」等，避免把移除指令当成到达地
    t_arr = _EXPLICIT_REMOVE_RE.sub(" ", t)
    # 两点路径问句（A 到 B 要多久/多远/怎么走）的 B 是 POI，不是游玩城市：
    # 写进 destination/city 会污染 STM（「人民公园」被当成城市去查高德）。
    # 只把 B 换成逗号占位（真去掉后「到 B 要多久」会重新匹配出 B），且仅限带路程词的问句。
    from app.graph.capabilities import _ROUTE_WORD_RE, extract_poi_pair

    pair_origin, pair_dest = extract_poi_pair(t_arr)
    if pair_origin and pair_dest and _ROUTE_WORD_RE.search(t_arr):
        t_arr = t_arr.replace(pair_dest, "，", 1)
    for m in re.finditer(
        r"(?:到|至|(?<![别不])去(?![掉除]))\s*([\u4e00-\u9fffA-Za-z]{2,20}?)"
        + _ARRIVAL_TAIL_STOP,
        t_arr,
    ):
        add(m.group(1))
    return found


def _rebuild_trip_legs(
    origin: str,
    waypoints: list[str],
    destination: str,
) -> list[dict[str, str]]:
    stops = [*(waypoints or []), destination] if destination else list(waypoints or [])
    stops = [s for s in stops if s]
    if not origin or not stops:
        return []
    legs: list[dict[str, str]] = []
    cursor = origin
    for stop in stops:
        legs.append({"from": cursor, "to": stop})
        cursor = stop
    return legs


def _apply_explicit_removes(
    slots: dict[str, Any],
    removes: list[str],
) -> dict[str, Any]:
    """按明确移除指令删节点；返回 patch（含 null 清键）。"""
    if not removes:
        return {}
    patch: dict[str, Any] = {}
    origin = _slot_place_str(slots.get("origin"))
    dest = _slot_place_str(slots.get("destination"))
    city = _slot_place_str(slots.get("city"))
    wps = slots.get("waypoints")
    waypoints = (
        [_slot_place_str(x) for x in wps if _slot_place_str(x)]
        if isinstance(wps, (list, tuple))
        else []
    )

    for bad in removes:
        if origin and _place_matches(origin, bad):
            patch["origin"] = None
            origin = ""
        if dest and _place_matches(dest, bad):
            patch["destination"] = None
            dest = ""
        if city and _place_matches(city, bad):
            patch["city"] = None
            city = ""
        kept = [w for w in waypoints if not _place_matches(w, bad)]
        if len(kept) != len(waypoints):
            waypoints = kept
            patch["waypoints"] = waypoints

    new_origin = origin if "origin" not in patch else ""
    new_dest = dest if "destination" not in patch else ""
    if "origin" in patch or "destination" in patch or "waypoints" in patch:
        patch["trip_legs"] = _rebuild_trip_legs(
            new_origin,
            waypoints if "waypoints" in patch else (
                [_slot_place_str(x) for x in (slots.get("waypoints") or []) if _slot_place_str(x)]
                if isinstance(slots.get("waypoints"), (list, tuple))
                else []
            ),
            new_dest,
        ) or None
    return patch


def analyze_trip_slot_turn(
    raw_message: str,
    *,
    prior_slots: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    增量行程槽分析。
    返回:
      patch, clarify_question, tags, location_slots_only
    语义:
      - 否定值：清匹配的错值；同轮有肯定替换则不必追问
      - 否定槽本身：清空该角色约束
      - 禁止从否定句挖地点写入
      - 仅改地点槽且游玩城序列不变 → location_slots_only
    """
    prior = dict(prior_slots or {})
    raw = (raw_message or "").strip()
    patch: dict[str, Any] = {}
    tags: list[str] = []
    clarify_question = ""
    play_before = play_cities_from_slots(prior)

    # 1) 明确移除（带地名）
    removes = explicit_remove_places(raw)
    if removes:
        patch.update(_apply_explicit_removes(prior, removes))
        prior = apply_slots_patch(prior, patch)
        tags.append("trip_slot_explicit_remove")

    # 2) 否定槽本身（不要出发地/终点/经停约束）
    slot_roles = _negate_slot_roles(raw)
    if slot_roles:
        tags.append("trip_slot_negate_slot")
        if "origin" in slot_roles:
            patch["origin"] = None
        if "destination" in slot_roles:
            patch["destination"] = None
            patch["city"] = None
        if "waypoints" in slot_roles:
            patch["waypoints"] = []
        prior = apply_slots_patch(prior, patch)
        new_origin = _slot_place_str(prior.get("origin"))
        new_dest = _slot_place_str(prior.get("destination"))
        new_wps = (
            [_slot_place_str(x) for x in prior.get("waypoints") or [] if _slot_place_str(x)]
            if isinstance(prior.get("waypoints"), (list, tuple))
            else []
        )
        patch["trip_legs"] = _rebuild_trip_legs(new_origin, new_wps, new_dest) or None
        prior = apply_slots_patch(prior, {"trip_legs": patch.get("trip_legs")})

    # 3) 否定值（不是从X出发 / 不是去Y）→ 清匹配值，不从否定挖写入
    value_hits = _negate_value_hits(raw)
    cleared_roles: set[str] = set()
    ambiguous_places: list[str] = []
    if value_hits:
        tags.append("trip_slot_negate_value")
    for role, place in value_hits:
        if role == "ambiguous":
            # 裸「不是X」：若唯一命中某一角色则按否定值处理，多命中才追问
            matched_roles: list[str] = []
            if _place_matches(place, _slot_place_str(prior.get("origin"))):
                matched_roles.append("origin")
            if _place_matches(place, _slot_place_str(prior.get("destination"))) or _place_matches(
                place, _slot_place_str(prior.get("city"))
            ):
                matched_roles.append("destination")
            wps = prior.get("waypoints")
            if isinstance(wps, (list, tuple)) and any(
                _place_matches(place, _slot_place_str(x)) for x in wps
            ):
                matched_roles.append("waypoint")
            matched_roles = list(dict.fromkeys(matched_roles))
            if len(matched_roles) == 1:
                role = matched_roles[0]
            elif len(matched_roles) > 1:
                ambiguous_places.append(place)
                continue
            else:
                continue
        clear_patch = _apply_negate_value_clear(prior, role, place)
        if clear_patch:
            patch.update(clear_patch)
            prior = apply_slots_patch(prior, clear_patch)
            cleared_roles.add("origin" if role == "origin" else role)

    # 4) 肯定出发 / 飞链 / 到达
    origin = _departure_city_from_raw(raw)
    arrivals = _affirmative_arrival_cities(raw)
    fly_o, fly_stops = _fly_chain_cities(raw)
    if not origin and fly_o and not _is_vague_origin(fly_o):
        origin = fly_o
    if fly_stops and not arrivals:
        arrivals = list(fly_stops)

    concrete_origin = origin if (origin and not _is_vague_origin(origin)) else ""
    vague_depart = bool(
        re.search(r"从\s*(?:国内|国外|内地|境外)\s*出发", raw) and not concrete_origin
    )

    if concrete_origin:
        patch["origin"] = concrete_origin
        cleared_roles.discard("origin")
    # 模糊出发不写入

    if arrivals:
        dest = arrivals[-1]
        vias = arrivals[:-1]
        patch["destination"] = dest
        patch["city"] = dest
        patch["waypoints"] = vias
        cleared_roles.discard("destination")
        cleared_roles.discard("play")
        eff_origin = str(patch.get("origin") or prior.get("origin") or "").strip()
        if _is_vague_origin(eff_origin):
            eff_origin = ""
        patch["trip_legs"] = _rebuild_trip_legs(eff_origin, vias, dest)
    elif "origin" in patch and patch.get("origin"):
        # 只改出发：重算 legs，不改游玩城
        eff_dest = _slot_place_str(prior.get("destination"))
        eff_wps = (
            [_slot_place_str(x) for x in prior.get("waypoints") or [] if _slot_place_str(x)]
            if isinstance(prior.get("waypoints"), (list, tuple))
            else []
        )
        legs = _rebuild_trip_legs(str(patch["origin"]), eff_wps, eff_dest)
        if legs:
            patch["trip_legs"] = legs

    merged = apply_slots_patch(dict(prior_slots or {}), patch)
    play_after = play_cities_from_slots(merged)
    location_keys = {"origin", "destination", "waypoints", "trip_legs", "city"}
    touched_loc = bool(location_keys & set(patch.keys()))
    play_unchanged = play_before == play_after
    # 换玩法 / 游玩城变化 → 丢弃旧 play_nodes，禁止 location_only 保序
    from app.graph.task_frame import is_play_style_reset

    play_reset = is_play_style_reset(raw)
    if play_reset or (play_before and not play_unchanged):
        patch["play_nodes"] = None
        location_slots_only = False
        if play_reset:
            tags.append("play_style_reset")
        else:
            tags.append("play_cities_changed_clear_nodes")
    else:
        location_slots_only = bool(touched_loc and play_unchanged and play_before)
        if location_slots_only:
            tags.append("location_slots_only")
            prior_nodes = (prior_slots or {}).get("play_nodes")
            if isinstance(prior_nodes, list) and prior_nodes and "play_nodes" not in patch:
                tags.append("preserve_play_nodes")

    # 5) 追问：否定值已清且无替换 / 模糊出发 / 歧义否定
    if ambiguous_places and not concrete_origin and not arrivals:
        clarify_question = (
            "你提到「不是"
            + "、".join(ambiguous_places[:2])
            + "」，想改的是出发地、终点还是中途经停？请具体说一下。"
        )
        tags.append("trip_slot_clarify_ambiguous")
    elif vague_depart:
        clarify_question = "你说从国内出发，请问具体从哪座城市出发？"
        tags.append("trip_slot_clarify_vague_origin")
    elif "origin" in cleared_roles and not concrete_origin:
        clarify_question = "你否定了原先的出发地，请问新的出发城市是哪里？"
        tags.append("trip_slot_clarify_origin")
    elif ("destination" in cleared_roles or "play" in cleared_roles) and not arrivals:
        clarify_question = "你否定了原先的目的地/游玩地，请问想改成哪里？"
        tags.append("trip_slot_clarify_destination")

    return {
        "patch": finalize_patch(patch),
        "clarify_question": clarify_question,
        "tags": list(dict.fromkeys(tags)),
        "location_slots_only": location_slots_only,
    }


def incremental_trip_slot_patch(
    raw_message: str,
    *,
    prior_slots: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    增量修正：肯定写入 + 否定值清错值 + 否定槽清空约束 + 明确移除；
    禁止从否定句挖地点写入。旧游玩节点默认保留。
    """
    return dict(
        analyze_trip_slot_turn(raw_message, prior_slots=prior_slots).get("patch") or {}
    )


def repair_trip_slots_from_raw(raw_message: str) -> dict[str, Any]:
    """兼容旧名：无上文时的增量补丁（等价于 prior 为空）。"""
    return incremental_trip_slot_patch(raw_message, prior_slots={})


def _is_place_phrase(tok: str) -> bool:
    """地点级 token 判定：已知地名，或「地名 + 短区名」；拒绝长句残片。"""
    tok = (tok or "").strip()
    if not (2 <= len(tok) <= 10):
        return False
    if re.search(r"[的了吗呢啊呀是把被给]", tok):
        return False
    if re.search(r"多久|多长时间|几小时|型号|设施|航班|机票|飞机|价格|多少钱", tok):
        return False
    names = _known_place_names()
    if not names:
        return True  # 词表不可用时不做硬拦，保持原行为
    if tok in names:
        return True
    for n in names:
        if len(n) < 2 or not tok.startswith(n):
            continue
        rest = tok[len(n):]
        if 0 < len(rest) <= 4 and not re.search(r"[的了吗呢啊呀是把被给]", rest):
            return True
    return False


def sanitize_contradictory_trip_slots(
    slots: dict[str, Any] | None,
    *,
    raw_message: str = "",
) -> tuple[dict[str, Any], list[str]]:
    """
    增量修复：肯定写入 + 明确移除；不因否定句删节点。
    结构矛盾（origin==destination 等）在无新到达时清掉与 origin 撞车的游玩主城。
    trip_legs 的端点必须是地点级 token：长句残片整段丢弃（不让「的飞机型号是多少」进帧）。
    """
    out = dict(slots or {})
    _legs = out.get("trip_legs")
    if isinstance(_legs, list) and _legs:
        kept_legs = []
        for leg in _legs:
            if not isinstance(leg, dict):
                continue
            a = _trim_place_phrase(_slot_place_str(leg.get("from")))
            b = _trim_place_phrase(_slot_place_str(leg.get("to")))
            if not a or not b or a == b:
                continue
            if not _is_place_phrase(a) or not _is_place_phrase(b):
                continue
            kept_legs.append({**leg, "from": a, "to": b})
        if len(kept_legs) != len(_legs) or kept_legs:
            if kept_legs:
                out["trip_legs"] = kept_legs
            else:
                out.pop("trip_legs", None)
    errs = trip_slot_contradictions(out, raw_message=raw_message)
    patch = incremental_trip_slot_patch(raw_message, prior_slots=out)
    if patch:
        out = apply_slots_patch(out, patch)

    # 模糊 origin 不得保留
    if _is_vague_origin(_slot_place_str(out.get("origin"))):
        out.pop("origin", None)

    # 结构：本轮肯定写入的 origin 与游玩主城撞车且无新到达 → 清游玩主城
    # （不因否定句、也不因历史上 origin==dest 的旧态误删目的地）
    origin = _slot_place_str(out.get("origin"))
    dest = _slot_place_str(out.get("destination"))
    city = _slot_place_str(out.get("city"))
    arrivals = _affirmative_arrival_cities(raw_message)
    aff_origin = _departure_city_from_raw(raw_message)
    if (
        origin
        and not arrivals
        and aff_origin
        and not _is_vague_origin(aff_origin)
        and _place_matches(origin, aff_origin)
    ):
        if dest and _place_matches(dest, origin):
            out.pop("destination", None)
            dest = ""
        if city and _place_matches(city, origin):
            out.pop("city", None)
            city = ""
        if "spot" in out and _place_matches(_slot_place_str(out.get("spot")), origin):
            out.pop("spot", None)
        if "attraction" in out and _place_matches(
            _slot_place_str(out.get("attraction")), origin
        ):
            out.pop("attraction", None)

    # city 与 destination 对齐
    dest = _slot_place_str(out.get("destination"))
    if dest:
        out["city"] = dest

    # 有 origin+dest 时重算 legs（增量后可能缺）
    origin = _slot_place_str(out.get("origin"))
    wps = out.get("waypoints")
    waypoints = (
        [_slot_place_str(x) for x in wps if _slot_place_str(x)]
        if isinstance(wps, (list, tuple))
        else []
    )
    if origin and dest and (
        not out.get("trip_legs") or "origin" in patch or "destination" in patch
    ):
        out["trip_legs"] = _rebuild_trip_legs(origin, waypoints, dest)

    left = trip_slot_contradictions(out, raw_message=raw_message)
    # 无矛盾时也返回（调用方可在无 errs 时跳过）；保留接口
    if not errs and not patch and not left:
        return out, []
    return out, left
