"""旅游咨询 agent（agent_travel_spot）：景点/美食/住宿的定性咨询。

数据依赖：
- 国内：本地知识检索（+ 高德 POI 补全）→ 千问 flash 润色；
- 海外：千问 flash 直答，但只谈著名大景点，不编小众餐馆/票价/营业时间。

本模块不排日程、不产出攻略骨架；行程那套留在 guide 流程里。
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from app.llm.qwen import QwenClient, QwenError
from app.models import SubgraphResult
from app.persona_guard import SAFETY_LEGAL_BASELINE
from app.render.markdown_text import markdown_to_plain
from app.travel.common import intro_of, place_coords, resolve_source
from app.travel.discovery import looks_overseas
from app.travel.knowledge import KnowledgeSource, search_attractions
from app.travel.query_intent import (
    bind_intent_to_trip_roles,
    extract_trip_roles,
    parse_travel_intent,
)

logger = logging.getLogger(__name__)

_SPOT_CONSULT_SYSTEM = (
    SAFETY_LEGAL_BASELINE
    + """

【角色】你是出行管家「途途」的旅游咨询分身，只回答景点/美食/住宿的定性问题（好不好玩、适合谁、看点、历史、带娃合适吗）。
【硬规则】
1. 你是主回答者：正常回答用户，并充分用「资料」里的内容补充说明。
2. 具体店名、门票价格、营业时间只能来自「资料」（知识库与高德检索）：资料里有就可以写；资料里没有就一个字都不许编，也不要留「以官方/现场为准」这类免责腔的占位句，直接跳过该项或说明「这部分资料暂缺」。
3. 国内目的地若给了高德 POI，只能点名资料里的地点，不得新增。
4. 海外只谈著名大景点，不编小众餐馆店名、不编门票价格。
5. 不要写「N日游」「第N天」「上午/下午/晚上」行程模板；用户明确要攻略再另说。
6. 口语、2～4 段，每段之间空一行。
7. 住宿/餐饮类：只给片区、价位档、适合谁、交通与海拔注意，不点名具体酒店/餐厅；用户强要具体店名时说明途途暂无具体资料，不要编店名、房价、评分。
"""
)
_OVERSEAS_SPOT_SYSTEM = (
    SAFETY_LEGAL_BASELINE
    + """

【角色】你是出行管家「途途」，回答海外旅游咨询。
【硬规则】
1. 只推荐**著名、长期存在**的景点（如自由女神像、浅草寺这类公认地标）。
2. 具体店名、门票价格、营业时间只能来自检索资料；资料没有就不要写，也不要写「以官方为准」这类占位句，直接略过该项。
3. 不要写「N日游」「第N天」行程模板。
4. 口语中文、2～4 段。
"""
)


_NO_SPECIFIC_SHOP_REPLY = (
    "途途目前暂时没有具体{kind}的详细资料（价格、房型/菜单、评价变化很快），"
    "不想给你不准确的信息。可以先按片区帮你缩小范围，到了再按预算和口味挑。"
)


def _wants_specific_shop(query: str) -> bool:
    q = str(query or "")
    return bool(
        re.search(
            r"(?:具体|哪一家|哪家好|点名|一定要|强烈|必须|就要|叫什么名字|店名|名字)",
            q,
        )
    )


def _consult_kind(query: str) -> str:
    q = str(query or "")
    if re.search(r"(?:住宿|住哪|住在|过夜|酒店|民宿|宾馆|客栈)", q):
        return "酒店/民宿"
    if re.search(r"(?:吃|饭|餐|美食|小吃|店|馆子)", q):
        return "餐厅/小吃店"
    return "店铺"


def _poi_names_for_consult(
    query: str, city: str, slots: dict[str, Any]
) -> list[tuple[str, str]]:
    """从问句里取要查的高德 POI 名（最多两个）：显式点名的地名优先。"""
    names: list[str] = []
    spot = str((slots or {}).get("spot") or "").strip()
    if spot:
        names.append(spot)
    m = re.search(
        r"([\u4e00-\u9fffA-Za-z0-9·]{2,20}?)(?:好玩吗|值得去吗|怎么样|适合|门票|开放时间|好玩|好玩儿)",
        query or "",
    )
    if m:
        cand = m.group(1)
        if cand not in names and cand not in {"这里", "那里", "这个", "那个"}:
            names.append(cand)
    return [(n, city) for n in names][:2]


async def _consult_spots(
    *,
    query: str,
    city: str,
    overseas: bool,
    source: KnowledgeSource | None,
    qwen: QwenClient | None,
    on_token: Any,
    slots: dict[str, Any],
    intent_tags: list[str],
) -> SubgraphResult:
    flags: list[str] = ["travel_spot_agent"]
    flags.append("spot_overseas" if overseas else "spot_domestic")
    # 住宿/餐饮：只给范围；用户强要具体店名时前置统一话术（不编店名/房价/评分）。
    lodging = _consult_kind(query) in {"酒店/民宿", "餐厅/小吃店"}
    wants_specific = lodging and _wants_specific_shop(query)
    no_specific_note = ""
    if wants_specific:
        no_specific_note = _NO_SPECIFIC_SHOP_REPLY.format(kind=_consult_kind(query))
        flags.append("spot_no_specific_shop")
    elif lodging:
        flags.append("spot_lodging_range_only")

    # ---- 国内：知识检索 + 高德 POI ----
    dom_items: list[dict[str, Any]] = []
    if not overseas:
        kb = resolve_source(source)
        try:
            dom_items = search_attractions(query, limit=5, source=kb)
        except Exception as e:  # pragma: no cover
            logger.info("spot kb search failed: %s", e)
            dom_items = []
        flags.append(f"kb:{kb}")
        if city:
            for name, _city in _poi_names_for_consult(query, city, slots)[:2]:
                snap = await asyncio.to_thread(place_coords, name, city=city)
                # 同名跨省（人民公园）且没有城市可定：不拿别城 POI 冒充，交给下面的 LLM 追问。
                if snap.get("ambiguous"):
                    cands = [
                        str(c) for c in (snap.get("candidate_cities") or []) if str(c).strip()
                    ]
                    flags.append("spot_amap_ambiguous")
                    if cands:
                        flags.append(f"spot_amap_candidates:{'|'.join(cands[:5])}")
                    continue
                if snap.get("ok") and snap.get("name"):
                    dom_items.append(
                        {
                            "name": str(snap.get("name") or name),
                            "city_norm": city,
                            "address": snap.get("address") or "",
                            "opening_hours": snap.get("opening_hours"),
                            "adult_price": snap.get("adult_price"),
                            "_meta": {"source": "amap_poi"},
                        }
                    )
                    flags.append(f"spot_amap_poi:{name}")

    if overseas:
        system = _OVERSEAS_SPOT_SYSTEM
        user = (
            f"用户问题：{query}\n目的地：{city or '海外'}\n偏好：{'、'.join(intent_tags) or '无'}\n"
            "只谈著名景点，口语回答。"
        )
    else:
        system = _SPOT_CONSULT_SYSTEM
        lines: list[str] = []
        for it in dom_items[:6]:
            bits = [str(it.get("name") or "")]
            intro = intro_of(it)[:120]
            if intro:
                bits.append(intro)
            if it.get("address"):
                bits.append(f"地址：{it.get('address')}")
            if it.get("opening_hours"):
                bits.append(f"开放：{it.get('opening_hours')}")
            if it.get("adult_price") is not None:
                bits.append(f"门票：{it.get('adult_price')}")
            lines.append("；".join(b for b in bits if b))
        evidence = "\n".join(f"- {ln}" for ln in lines) or "（知识库与高德都没有返回可用的景点资料）"
        user = (
            f"用户问题：{query}\n目的地：{city or '未指定'}\n偏好：{'、'.join(intent_tags) or '无'}\n\n"
            f"资料：\n{evidence}\n\n"
            # 16日测试问题：LLM 是主回答者；具体店名/票价/营业时间只许来自资料。
            "请口语回答用户；资料里有的具体信息可以用，没有的（店名/票价/营业时间）不要编，也不要写「以官方/现场为准」占位。"
            + (
                "住宿/餐饮类只给片区与价位范围，不点名具体店；用户强要具体店名时，"
                f"以这句话开头说明：{no_specific_note}"
                if no_specific_note
                else "住宿类只给片区、价位档与适合谁，不点名具体酒店。"
                if lodging
                else ""
            )
        )

    if qwen is None or not qwen.configured:
        return SubgraphResult(
            answer="这个我暂时没法详细展开（模型不可用）。你可以先告诉我具体城市和想玩的类型，我再帮你缩小。",
            confidence=0.3,
            domain_flags=flags + ["llm_unavailable"],
        )

    from app.graph.reason_policy import flash_model_name

    try:
        if on_token is not None:
            text, _pin, _pout = await qwen.chat_stream(
                system=system,
                user=user,
                temperature=0.5,
                max_tokens=600,
                on_token=on_token,
                model=flash_model_name(),
            )
        else:
            text, _pin, _pout = await qwen.chat(
                system=system,
                user=user,
                temperature=0.5,
                max_tokens=600,
                model=flash_model_name(),
            )
    except QwenError as e:
        logger.warning("spot consult llm failed: %s", e)
        return SubgraphResult(
            answer="这次没生成出来，稍后再试，或者换个更具体的景点名问我。",
            confidence=0.3,
            domain_flags=flags + ["spot_reply_fallback"],
        )
    flags.append("spot_reply_llm")
    answer = markdown_to_plain(text) or text.strip()
    if no_specific_note and "暂时没有具体" not in answer:
        answer = f"{no_specific_note}\n\n{answer}"
    return SubgraphResult(
        answer=answer,
        confidence=0.75,
        domain_flags=flags,
    )


async def answer_travel_spot(
    query: str,
    *,
    source: KnowledgeSource | None = None,
    qwen: QwenClient | None = None,
    on_token: Any = None,
    slots: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
    stm_summary: str = "",
    ltm_context: list[dict[str, Any]] | None = None,
) -> SubgraphResult:
    """旅游咨询 agent：国内=知识检索+高德POI→LLM 润色；国外=qwen-flash 仅著名景点。

    不复用行程流程：不排日程、不生成攻略骨架，只做景点/美食/住宿的定性咨询。
    """
    _ = (history, stm_summary, ltm_context)  # 语境由分诊槽位承担；此处不拼旧行程
    slots = dict(slots or {})
    intent = parse_travel_intent(query)
    roles = extract_trip_roles(query, slots)
    intent = bind_intent_to_trip_roles(intent, roles, query=query)
    # 语义槽已落地的景点名（LLM 摘短语 → 代码清洗/消歧）优先于正则残片。
    _slot_spot = str(slots.get("spot") or "").strip()
    if _slot_spot and not intent.name_query:
        intent.name_query = _slot_spot
        intent.name_norm = _slot_spot
    city = (
        roles.destination
        or intent.city_norm
        or str(slots.get("city") or "")
        or str(slots.get("destination") or "")
        or (intent.province_norms[0] if intent.province_norms else "")
    )
    # 非旅行推荐对象（书/电影/歌…）：旧城市槽不是本轮语境，不能拿它去检索/锁答。
    from app.graph.capabilities import non_travel_reco_object

    if non_travel_reco_object(query):
        city = ""
    overseas = looks_overseas(city, query)
    return await _consult_spots(
        query=query,
        city=city,
        overseas=overseas,
        source=source,
        qwen=qwen,
        on_token=on_token,
        slots=slots,
        intent_tags=list(intent.tags or []),
    )
