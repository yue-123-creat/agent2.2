"""Agent 4：机场服务 Agent（官网 + 第三方 POI 双源，T4 混合承诺）。

对应用户框架：
  ② 分诊台  → build_service_ticket（子任务拆分 + 候选工具 + 缺失槽位）
  ③ 执行层  → 双源取证（官网库/向量 + 高德 POI），统一包成 EvidenceCard
  ④ 汇总层  → arbitration.arbitrate（子任务意图参与选边）
  ⑤ 输出层  → build_service_text（T4 标注义务）+ output_guard 校验

设计要点：
  - **双源才升级 T4**：只有官网证据 → T1（以官网为准）；
    掺入第三方 POI 证据 → T4（第三方数据，营业状态以现场为准）。
  - **周边 POI 只在需要时拉**：官网已能回答的「规定/位置」类问题不查高德。
  - **坐标两级取**：airport_kb.lng/lat 优先；缺失时用高德 place/text 兜底定位。
  - **不编造**：高德查不到就是查不到，不拿官网数据冒充第三方。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from app.aviation.arbitration import (
    ArbitrationResult,
    SubtaskIntent,
    arbitrate,
    detect_subtask_intent,
)
from app.core.evidence import EvidenceCard, SourceRef
from app.tools.broker import default_broker
from app.aviation.output_guard import (
    build_official_attribution,
    find_structural_cut,
    strip_orphan_tail,
)
from app.aviation.poi_polish import (
    POI_BLOCK_TITLE,
    polish_poi_block,
    render_poi_template_block,
)

# 复用 Agent 1 的取证通道（Agent 1 不依赖 Agent 4，无循环导入风险）
from app.aviation.airport_static_agent import collect_static_evidence

logger = logging.getLogger(__name__)
# --- ② 分诊台 -----------------------------------------------------------

# 周边 POI 类关键词 → 高德 keywords
_NEARBY_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("吃饭", "美食"),
    ("餐厅", "美食"),
    ("小吃", "美食"),
    ("美食", "美食"),
    ("好吃", "美食"),
    ("喝", "美食"),
    ("咖啡", "咖啡"),
    ("酒店", "住宿"),
    ("住宿", "住宿"),
    ("过夜", "住宿"),
    ("停车", "停车场"),
    ("停车场", "停车场"),
    ("购物", "购物"),
    ("免税", "购物"),
    ("商场", "购物中心"),
    ("购物中心", "购物中心"),
    ("逛街", "购物中心"),
    ("商圈", "购物中心"),
    ("景点", "风景名胜"),
    ("公园", "风景名胜"),
    # 便利店 / 超市 / 药店 这类「落地马上要用」的点。
    # 缺了这一档，问「附近有便利店吗」会掉进默认的「美食」，
    # 答出一堆餐厅 —— 答非所问。
    ("便利店", "便利店"),
    ("超市", "超市"),
    ("药店", "药店"),
    ("医院", "医院"),
    ("银行", "银行"),
    ("atm", "ATM"),
    ("取款", "ATM"),
)


# 附近/餐饮类问题里，官网库中相关的两类
_NEARBY_OFFICIAL_CATEGORIES: tuple[str, ...] = ("transport", "lounge")

# 周边类问题 → 官网分类的细分（按关键词）。
# 餐饮/酒店属「贵宾与商业」（lounge）；停车/交通属「交通接驳」（transport）。
# 混着查会召回不相关的整块文档（问「附近吃什么」却返回机场摆渡巴士）。
_NEARBY_CATEGORY_RULES: tuple[tuple[str, str], ...] = (
    ("吃", "lounge"),
    ("餐", "lounge"),
    ("美食", "lounge"),
    ("小吃", "lounge"),
    ("喝", "lounge"),
    ("咖啡", "lounge"),
    ("店", "lounge"),
    ("购物", "lounge"),
    ("免税", "lounge"),
    ("酒店", "lounge"),
    ("住宿", "lounge"),
    ("过夜", "lounge"),
    ("停车", "transport"),
    ("泊车", "transport"),
    ("公交", "transport"),
    ("地铁", "transport"),
    ("磁浮", "transport"),
    ("巴士", "transport"),
    ("打车", "transport"),
    ("出租", "transport"),
    ("怎么去", "transport"),
)


def pick_nearby_official_categories(query: str) -> list[str]:
    """周边类问题的官网分类（按关键词细分，避免召回无关整块文档）。

    与 `detect_nearby_intent` 保持同一口径：**只有真正的周边问句**
    （含空间外部限定词）才走这套细分；其余问句由 Agent 1 的
    `infer_category` 处理（「过夜」→ facility 精准命中）。

    为什么「过夜」在这里映射到 lounge 而 Agent 1 映射到 facility：
      - 「附近能过夜吗」→ 周边有没有酒店 → lounge（航站楼内商业）
      - 「可以过夜吗」    → 航站楼内能不能过夜 → facility（睡眠舱/淋浴）
    两者语义不同，分类必须跟着「是不是周边」走。
    """
    q = str(query or "")
    cats: list[str] = []
    for token, cat in _NEARBY_CATEGORY_RULES:
        if token in q and cat not in cats:
            cats.append(cat)
    if not cats:
        # 没命中具体关键词 → 只查商业（餐饮住宿更贴近「附近有什么」）
        cats = ["lounge"]
    return cats


def pick_nearby_keywords(query: str) -> str:
    """从问句推高德检索关键词。"""
    q = str(query or "")
    for token, kw in _NEARBY_KEYWORDS:
        if token in q:
            return kw
    return "美食"


# 官网侧默认分类（问句推断不出时用这个）
_DEFAULT_CATEGORY = "navigation"


@dataclass
class SubTask:
    """子任务。"""

    intent: SubtaskIntent
    goal: str
    candidate_tools: list[str] = field(default_factory=list)
    args: dict[str, Any] = field(default_factory=dict)
    needs_external: bool = False


@dataclass
class ServiceTicket:
    """Agent 4 任务单。"""

    domain: str = "aviation"
    airport_code: str = ""
    airport_label: str = ""
    intent: SubtaskIntent = "general"
    subtasks: list[SubTask] = field(default_factory=list)
    missing_slots: list[str] = field(default_factory=list)
    commit_tier: str = "T1_static_official"
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "airport_code": self.airport_code,
            "airport_label": self.airport_label,
            "intent": self.intent,
            "subtasks": [
                {
                    "intent": s.intent,
                    "goal": s.goal,
                    "candidate_tools": list(s.candidate_tools),
                    "args": dict(s.args),
                    "needs_external": s.needs_external,
                }
                for s in self.subtasks
            ],
            "missing_slots": list(self.missing_slots),
            "commit_tier": self.commit_tier,
            "notes": list(self.notes),
        }


def build_service_ticket(
    query: str,
    *,
    airport_code: str = "",
    airport_label: str = "",
    category: str = "",
) -> ServiceTicket:
    """② 分诊台：拆子任务、定候选工具、标缺失槽位。"""
    intent = detect_subtask_intent(query)
    ticket = ServiceTicket(
        airport_code=airport_code,
        airport_label=airport_label,
        intent=intent,
    )
    if not airport_code:
        ticket.missing_slots.append("机场（可点名或提供三字码）")

    # 官网侧子任务：几乎所有机场服务问题都要
    # category 必须有值（工具要求必填）；nearby 场景下查两类相关的。
    official_cats: list[str] = []
    if category:
        official_cats.append(category)
    if intent == "nearby":
        for c in pick_nearby_official_categories(query):
            if c not in official_cats:
                official_cats.append(c)
    if not official_cats:
        official_cats.append(_DEFAULT_CATEGORY)

    ticket.subtasks.append(
        SubTask(
            intent=intent if intent != "nearby" else "general",
            goal="取机场官网服务指引（规定/位置/流程）",
            candidate_tools=["search_airport_service"],
            args={
                "airport_code": airport_code,
                "categories": official_cats,
                "query": query,
            },
        )
    )

    # 第三方侧子任务：仅「周边/营业状态」类意图需要拉高德 POI
    if intent in {"nearby", "open_status"}:
        ticket.subtasks.append(
            SubTask(
                intent=intent,
                goal="取机场周边第三方 POI（商户/设施位置与距离）",
                candidate_tools=["amap_nearby_by_coords"],
                args={"keywords": pick_nearby_keywords(query), "radius_m": 3000},
                needs_external=True,
            )
        )
        if not airport_code:
            ticket.missing_slots.append("机场坐标（用于周边检索）")

    ticket.commit_tier = (
        "T4_mixed" if any(s.needs_external for s in ticket.subtasks) else "T1_static_official"
    )
    return ticket


# --- ③ 执行层：取证 -----------------------------------------------------


def _card_from_official(tool: str, payload: dict[str, Any]) -> EvidenceCard:
    """官网侧卡片：复用 Agent 1 的构造（DB 精准命中=official，纯 RAG=vector）。"""
    from app.aviation.airport_static_agent import card_from_static_payload

    return card_from_static_payload(tool, payload)


def _card_from_external(tool: str, payload: dict[str, Any]) -> EvidenceCard:
    """第三方侧卡片：高德 POI（external / estimated）。"""
    return EvidenceCard(
        tool=tool,
        ok=bool(payload.get("ok")),
        data=payload,
        source=SourceRef(kind="external", name="高德地图"),
        commit_level="estimated",
        error=(str(payload.get("error")) if payload.get("error") else None),
    )


def resolve_airport_coords(airport_code: str) -> tuple[float | None, float | None, str]:
    """取机场坐标：airport_kb 优先，缺失时用高德 place/text 兜底定位。

    返回 (lng, lat, 来源说明)。取不到返回 (None, None, "")。
    """
    code = str(airport_code or "").strip().upper()
    if not code:
        return None, None, ""

    try:
        import psycopg
        from psycopg.rows import dict_row

        from app.config import get_settings

        with psycopg.connect(
            get_settings().database_url, row_factory=dict_row
        ) as conn:
            row = conn.execute(
                "SELECT lng, lat, name, city, coord_source FROM airport_kb "
                "WHERE airport_code = %s",
                (code,),
            ).fetchone()
        if row:
            lng, lat = row["lng"], row["lat"]
            if lng is not None and lat is not None:
                src = str(row["coord_source"] or "db")
                return float(lng), float(lat), f"db:{src}"
            name = str(row["name"] or "")
            city = str(row["city"] or "")
    except Exception as exc:
        logger.warning("airport coord db lookup failed: %s", exc)
        name = city = ""

    # 兜底：高德 place/text 定位
    try:
        from app.tools.amap import amap_poi_snapshot_by_name

        r = amap_poi_snapshot_by_name(name=name, city=city)
        lng, lat = r.get("lng"), r.get("lat")
        if lng is not None and lat is not None and "机场" in str(r.get("name") or ""):
            return float(lng), float(lat), "amap:place_text"
    except Exception as exc:
        logger.warning("airport coord amap lookup failed: %s", exc)
    return None, None, ""


def fetch_nearby_pois(
    *,
    airport_code: str,
    keywords: str = "美食",
    radius_m: int = 3000,
    limit: int = 5,
) -> tuple[dict[str, Any], list[str]]:
    """③ 取机场周边第三方 POI。返回 (payload, flags)。

    具体关键词搜不到时按大类降级（餐饮 → 美食 → 美食广场），
    只给真实存在的物理位置；全部为空 → ok=False，由输出层给固定兜底话术。
    """
    flags: list[str] = []
    lng, lat, coord_src = resolve_airport_coords(airport_code)
    if lng is None or lat is None:
        flags.append("service_agent_no_coords")
        return {"ok": False, "error": "airport_coords_unavailable", "items": []}, flags
    flags.append(f"service_agent_coords:{coord_src}")

    from app.tools.amap import amap_nearby_by_coords

    # 大类降级链：具体词（如「海南鸡饭」）为空时逐级放宽
    chain: list[str] = []
    for kw in (keywords, "餐饮", "美食", "美食广场"):
        k = (kw or "").strip()
        if k and k not in chain:
            chain.append(k)

    last_error = ""
    for idx, kw in enumerate(chain):
        try:
            payload = amap_nearby_by_coords(
                lng=lng,
                lat=lat,
                self_name="",
                radius_m=radius_m,
                keywords=kw,
            )
        except Exception as exc:
            logger.warning("nearby poi fetch failed: %s", exc)
            last_error = "nearby_failed"
            continue
        items = payload.get("items") or []
        if payload.get("ok") and items:
            if isinstance(items, list) and len(items) > limit:
                payload = {**payload, "items": items[:limit]}
            if idx > 0:
                flags.append(f"service_agent_nearby_fallback_kw:{kw}")
            flags.append("service_agent_external_ok")
            return payload, flags
        if not payload.get("ok"):
            last_error = str(payload.get("error") or "nearby_failed")

    flags.append("service_agent_external_empty")
    return {
        "ok": False,
        "error": last_error or "nearby_empty",
        "items": [],
        "keywords_tried": chain,
    }, flags


def _has_usable_evidence(
    official: EvidenceCard | None, external: EvidenceCard | None
) -> bool:
    """官网或第三方任一侧有可用内容即为「有证据」。"""
    for c in (official, external):
        if c is None or not c.ok or c.error:
            continue
        if c.source.kind == "external":
            if (c.data or {}).get("items"):
                return True
            continue
        payload = c.data if isinstance(c.data, dict) else {}
        if payload.get("db_precise_hit") or payload.get("rag_hit_count"):
            return True
        if str(payload.get("markdown") or "").strip():
            return True
    return False


async def _noop_coro() -> None:
    """占位协程：让 gather 的两个分支类型一致。"""
    return None


def _collect_official_side(
    *,
    airport_code: str,
    official_cats: list[str],
    query: str,
) -> tuple[EvidenceCard | None, list[str], list[str], list[dict[str, Any]], list[str]]:
    """官网侧取证（独立成函数，便于与 POI 侧并行）。

    返回 (卡片, markdown 片段, 命中服务名, 各分类原始载荷, flags)。
    """
    official_card: EvidenceCard | None = None
    official_md_parts: list[str] = []
    official_md_payloads: list[dict[str, Any]] = []
    matched_names: list[str] = []
    flags: list[str] = []
    for cat in official_cats:
        # 复用 Agent 1 的取证通道：同一套卡片构造逻辑，
        # 避免 Agent 1 / Agent 4 各自封装一套导致口径漂移。
        card, payload = collect_static_evidence(
            airport_code=airport_code,
            category=cat,
            query=query,
        )
        if official_card is None:
            official_card = card
        else:
            # 多分类合并：任一分类命中即算命中
            official_card.ok = official_card.ok or card.ok
            if card.ok:
                official_card.commit_level = card.commit_level
        md = str(payload.get("markdown") or "").strip()
        if md:
            official_md_parts.append(md)
        official_md_payloads.append(dict(payload or {}))
        for n in payload.get("matched_service_names") or []:
            if n and n not in matched_names:
                matched_names.append(str(n))
        flags.append(
            f"service_official_{cat}:"
            + ("precise_hit" if payload.get("db_precise_hit") else "rag_or_empty")
        )
    return official_card, official_md_parts, matched_names, official_md_payloads, flags


async def run_airport_service(
    query: str,
    *,
    airport_code: str = "",
    airport_label: str = "",
    category: str = "",
    search_query: str = "",
    qwen: Any = None,
    allow_polish: bool = True,
) -> tuple[str, dict[str, Any]]:
    """Agent 4 完整编排：② → ③ → ④ → ⑤。

    search_query: 实际用于检索的问句（可含机场名，助 DB service_name 匹配）；
                   缺省用 query。
    qwen: 可选。传入时对**模块一（第三方 POI 段）**做模型润色；
          不传 / 润色不合格 → 自动回落确定性模板。
    allow_polish: 是否允许调用模型润色模块一。默认 True；
                  可在测试或降级场景显式关闭。

    返回 (结论文本, 诊断信息)。

    **模块化拼装**：
      - 模块一（第三方 POI 段）：模型润色 + 代码验收，不合格回落模板；
      - 模块二（官网细则）：代码硬拼，**模型碰不到** → 不会弄丢 T4 标注；
      - 模块三（引导句 + 档位标注）：代码硬拼。
    """
    diag: dict[str, Any] = {"flags": []}
    flags: list[str] = diag["flags"]
    q = search_query or query

    ticket = build_service_ticket(
        query,
        airport_code=airport_code,
        airport_label=airport_label,
        category=category,
    )
    diag["ticket"] = ticket.to_dict()
    flags.append(f"service_agent_intent:{ticket.intent}")

    if not airport_code:
        return (
            "要查机场服务信息，我需要知道是哪个机场。"
            "您可以点名机场（比如「浦东机场」）或给我三字码（如 PVG）。",
            diag,
        )

    # ---- ③ 官网侧取证（可能多分类）----
    official_cats: list[str] = []
    for st in ticket.subtasks:
        if st.needs_external:
            continue
        for c in st.args.get("categories") or []:
            if c and c not in official_cats:
                official_cats.append(c)

    # 官网取证与 POI 取证**并行**（方案 A）：两者互不依赖，
    # 官网是慢路径（DB + RAG），POI 是快路径（高德 HTTP），
    # 并行后耗时取二者最大值而非之和。
    import asyncio

    official_task = asyncio.to_thread(
        _collect_official_side,
        airport_code=airport_code,
        official_cats=official_cats,
        query=q,
    )
    poi_task: Any = None
    if ticket.intent in {"nearby", "open_status"}:
        poi_task = asyncio.to_thread(
            fetch_nearby_pois,
            airport_code=airport_code,
            keywords=pick_nearby_keywords(query),
        )

    official_result, poi_result = await asyncio.gather(
        official_task, poi_task if poi_task is not None else _noop_coro()
    )
    (
        official_card,
        official_md_parts,
        matched_names,
        official_md_payloads,
        official_flags,
    ) = official_result
    flags.extend(official_flags)

    if official_card is None:
        official_card = _card_from_official(
            "search_airport_service", {"ok": False, "error": "no_category"}
        )
    official_payload = dict(official_card.data or {})
    official_payload["markdown"] = "\n\n".join(official_md_parts)
    official_payload["matched_service_names"] = matched_names
    # 多分类合并时，updated_at / doc_version 取自任一分类的机场行（同一机场同值）
    if not official_payload.get("updated_at"):
        for cat_payload in official_md_payloads:
            if cat_payload.get("updated_at"):
                official_payload["updated_at"] = cat_payload["updated_at"]
                break
    if not official_payload.get("doc_version"):
        for cat_payload in official_md_payloads:
            if cat_payload.get("doc_version"):
                official_payload["doc_version"] = cat_payload["doc_version"]
                break
    official_card.data = official_payload
    diag["official"] = official_card.to_dict()

    # ---- ③ 第三方侧取证（仅周边/营业状态类）----
    external_card: EvidenceCard | None = None
    if ticket.intent in {"nearby", "open_status"} and poi_result is not None:
        ext_payload, eflags = poi_result
        flags.extend(eflags)
        external_card = _card_from_external("amap_nearby_by_coords", ext_payload)
        diag["external"] = external_card.to_dict()

    # ---- ④ 规则仲裁（子任务意图参与选边）----
    cards = [c for c in (official_card, external_card) if c is not None]
    sub_map: dict[str, list[EvidenceCard]] = {}
    for st in ticket.subtasks:
        if st.needs_external:
            if external_card is not None:
                sub_map[st.intent] = [external_card]
        else:
            sub_map[st.intent] = [official_card]

    arb: ArbitrationResult = arbitrate(
        cards,
        intent=ticket.intent,
        subtasks=sub_map,
    )
    diag["arbitration"] = arb.to_dict()
    flags.extend(arb.flags)

    # ---- ⑤ 输出 ----
    # 模块一：第三方 POI 段（模型润色 → 代码验收 → 回落模板）
    poi_block = ""
    ext_items: list[dict[str, Any]] = []
    if external_card is not None and isinstance(external_card.data, dict):
        raw = external_card.data.get("items")
        if isinstance(raw, list):
            ext_items = [x for x in raw if isinstance(x, dict)]

    if ext_items and allow_polish and qwen is not None:
        from app.graph.reason_policy import flash_model_name

        polished, pflags = await polish_poi_block(
            qwen=qwen,
            query=query,
            airport_label=airport_label or ticket.airport_label,
            items=ext_items,
            model=flash_model_name(),
        )
        flags.extend(pflags)
        if polished:
            poi_block = POI_BLOCK_TITLE + "\n" + polished
            flags.append("poi_polish_applied")
        else:
            poi_block = render_poi_template_block(ext_items)
            flags.append("poi_polish_fallback_template")
    elif ext_items:
        poi_block = render_poi_template_block(ext_items)
        flags.append("poi_polish_disabled")

    # 模块二：官网细则段（代码清洗 → LLM 轻润色 → 不过则回落清洗后原文）
    official_block = ""
    official_md = str(official_payload.get("markdown") or "")
    if official_md.strip():
        from app.aviation.official_polish import (
            clean_official_markdown,
            polish_official_body,
        )

        body_limit = _INTENT_BODY_LIMIT.get(ticket.intent, 1600)
        raw_official = extract_official_body(
            official_md,
            limit=body_limit,
            drop_base_info=ticket.intent == "nearby",
        )
        cleaned_official = clean_official_markdown(raw_official)
        if cleaned_official.strip():
            if allow_polish and qwen is not None:
                from app.graph.reason_policy import flash_model_name

                polished_official, oflags = await polish_official_body(
                    qwen=qwen,
                    query=query,
                    airport_label=airport_label or ticket.airport_label,
                    body=cleaned_official,
                    model=flash_model_name(),
                )
                flags.extend(oflags)
                if polished_official:
                    official_block = polished_official
                    flags.append("official_polish_applied")
                else:
                    official_block = cleaned_official
                    flags.append("official_polish_fallback_cleaned")
            else:
                official_block = cleaned_official
                flags.append("official_polish_disabled")
        else:
            official_block = raw_official
            flags.append("official_polish_clean_empty")

    text = build_service_text(
        query=query,
        ticket=ticket,
        official_payload=official_payload,
        external_payload=(external_card.data if external_card else None),
        arbitration=arb,
        poi_block=poi_block,
        official_override=official_block,
    )
    # 证据全空 → 交回 service.py 的单源路径（含未入库安抚/共情兜底）
    if not _has_usable_evidence(official_card, external_card):
        diag["fallback_to_single_source"] = True
        flags.append("service_agent_no_evidence")

    from app.aviation.output_guard import validate_output

    # 时效未知 → 放行，但强制一句「未标注明确更新日期」
    # 官网侧时效：取自官网卡片的 updated_at（知识库入库时间；缺失 → 未知）
    official_updated_at = str(official_card.updated_at or "").strip()
    if not official_updated_at:
        official_updated_at = str(official_card.source.updated_at or "").strip()
    if not official_updated_at:
        official_updated_at = str((official_payload or {}).get("updated_at") or "").strip()
    official_doc_version = str((official_payload or {}).get("doc_version") or "").strip()
    unknown_date = not official_updated_at
    diag["updated_at"] = official_updated_at or None
    diag["doc_version"] = official_doc_version or None
    if unknown_date:
        flags.append("service_updated_at_unknown")

    vflags = validate_output(  # type: ignore[arg-type]
        text, tier=arb.commit_tier, updated_at_unknown=unknown_date
    )
    diag["output_flags"] = vflags
    flags.extend(f"service_output:{f}" for f in vflags)
    if vflags:
        from app.aviation.output_guard import sanitize_output

        text, sflags = sanitize_output(  # type: ignore[arg-type]
            text, tier=arb.commit_tier, updated_at_unknown=unknown_date
        )
        flags.extend(f"service_sanitized:{f}" for f in sflags)
        diag["sanitize_flags"] = sflags

    return text, diag


# --- ⑤ 输出层：文本生成 -------------------------------------------------

# 工具 markdown 里的内部小节标题（不应出现在给用户的正文里）
_INTERNAL_SECTION_RE = re.compile(
    r"^#{1,6}\s*(?:机场基础信息|数据库硬事实|知识库切片|向量|RAG).*$",
    re.M,
)
_NO_HIT_MARK = "（本问未精准命中库表服务行）"
# 机场基础信息的条目行（多分类时会重复出现，按内容去重）
# 三字码也算基础信息：业务 agent 已单独给出机场名/码，
# 官网段落再带一遍会变成「三字码：HGH」重复两行。
_BASE_INFO_ITEM_RE = re.compile(
    r"^-\s*(?:三字码|名称|城市|别名|运营规则)\s*[:：].*$",
    re.M,
)
# details 的 jsonb 包装键（渲染时会带出字段名，内部结构不应给用户看）
_DETAIL_WRAPPER_KEY_RE = re.compile(r"^\s*-\s*(?:text|content|body|value)\s*[:：]\s*(.*)$")
# RAG 摘录小节
_RAG_SNIPPET_HEAD_RE = re.compile(r"^#{1,6}\s*摘录\s*\d+\s*$")
# 内部标题「### 摘录 N」替换成的可读标题（与 Agent 1 同口径）
_RAG_SNIPPET_TITLE = "**官网指引摘录**"
_RAG_MODE_RE = re.compile(r"^-\s*检索模式\s*[:：].*$")
_RAG_SECTION_HEAD_RE = re.compile(
    r"^#{1,6}\s*流程指引补充.*$",
    re.M,
)

# 不同意图的官网正文篇幅上限（字符）。超了就截断并提示。
# - nearby：主答案是第三方 POI，官网只做背景补充 → 短
# - regulation/location：官网是主答案 → 宽
_INTENT_BODY_LIMIT: dict[str, int] = {
    "nearby": 400,
    "open_status": 400,
    "regulation": 2400,
    "location": 1600,
    "general": 1600,
}


def extract_official_body(
    markdown: str, *, limit: int = 0, drop_base_info: bool = False
) -> str:
    """从工具 markdown 里抽出可直接给用户的正文。

    剔除：内部小节标题、「未命中」占位行、重复的机场基础信息条目、
    details 包装键名（text:/content: 等）、RAG 检索模式等内部信息、空的分隔。
    保留：服务条目（位置/详情）与向量切片正文。

    limit > 0 时按篇幅预算截断（nearby 场景官网只做背景补充）。
    drop_base_info=True 时机场名片条目（三字码/名称/城市/别名）整体丢弃：
    nearby 场景的主答案是第三方 POI，官网侧若只剩名片，
    贴出来就是「三字码：HGH」这种与问题无关的噪音。
    """
    text = str(markdown or "").strip()
    if not text:
        return ""
    # 去掉内部小节标题行
    text = _INTERNAL_SECTION_RE.sub("", text)
    text = _RAG_SECTION_HEAD_RE.sub("", text)

    lines: list[str] = []
    seen_base_items: set[str] = set()
    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped:
            lines.append("")
            continue
        if stripped == _NO_HIT_MARK:
            continue
        # 「## 数据库硬事实（绝对权威） · 交通接驳（transport）」这类标题整体去掉
        if stripped.startswith("#") and (
            "数据库硬事实" in stripped or "机场基础信息" in stripped
        ):
            continue
        # 检索模式是内部信息，不给用户看
        if _RAG_MODE_RE.match(stripped):
            continue
        # RAG 摘录小节：「### 摘录 N」是内部诊断标题，换成可读标题。
        # 与 Agent 1 的 clean_tool_markdown 保持一致口径 —— 否则这条内部
        # 标题会直接漏进用户可见正文（nearby 场景尤其明显）。
        if _RAG_SNIPPET_HEAD_RE.match(stripped):
            lines.append(_RAG_SNIPPET_TITLE)
            continue
        # details 包装键：`- text: P1约2535位…` → `P1约2535位…`
        m = _DETAIL_WRAPPER_KEY_RE.match(line)
        if m:
            lines.append("  " + m.group(1).strip())
            continue
        # 机场基础信息条目：多分类查询会重复输出，按内容去重
        if _BASE_INFO_ITEM_RE.match(stripped):
            if drop_base_info:
                continue
            if stripped in seen_base_items:
                continue
            seen_base_items.add(stripped)
        lines.append(line)

    out = "\n".join(lines)
    # 折叠 3 行以上空行
    out = re.sub(r"\n{3,}", "\n\n", out).strip()

    if limit > 0 and len(out) > limit:
        out = _truncate_to_budget(out, limit)
    return out


def _truncate_to_budget(text: str, limit: int) -> str:
    """按篇幅预算截断，尽量在**结构完整**的位置断开。

    断开优先级见 `output_guard.find_structural_cut`：
    小节标题边界 > 段落边界 > 句号 > 硬切。

    关键点：官网切片的正文是「### 店名 / 位置: / 电话: / 营业时间: / *」
    这种**条目列表**，条目间只有单个换行。在段落边界断开常常落在
    「## 机场综合体」这类小节标题之后 —— 会留下半个条目或空标题。
    停在完整条目之后，用户拿到的才是完整信息。
    """
    if len(text) <= limit:
        return text
    cut = find_structural_cut(text, limit)
    head = text[:cut].rstrip() if cut > 0 else text[:limit].rstrip() + "…"
    head = strip_orphan_tail(head).rstrip()
    return head + "\n\n（官网细则较长，此处仅摘录要点，可再问具体项目。）"


def build_service_text(
    *,
    query: str,
    ticket: ServiceTicket,
    official_payload: dict[str, Any],
    external_payload: dict[str, Any] | None,
    arbitration: ArbitrationResult,
    poi_block: str = "",
    official_override: str = "",
) -> str:
    """生成 Agent 4 结论文本。

    T1：官网数据 → 「以官网为准」
    T4：掺入第三方 → 「第三方地图数据，营业状态以现场为准」
    冲突：不选边，明确「两处不一致，以现场为准」

    poi_block: **模块一**（第三方 POI 段）的最终正文。
                传入 = 已润色（或已回落模板）；留空 = 内部按模板生成。
                标题与模板格式由 `poi_polish` 模块统一维护，
                保证「润色版」与「回落版」结构一致（无认知断裂）。

    official_override: **模块二**（官网细则段）的最终正文。
                       传入 = 已润色（或已回落清洗后的原文）；
                       留空 = 内部按 `extract_official_body` 生成。
                       ⚠️ 模块二与模块一**分别润色** —— 两段来源不同
                       （官网 vs 第三方），事实边界也不同。
    """
    parts: list[str] = []
    tier = arbitration.commit_tier
    label = ticket.airport_label or ticket.airport_code

    # 官网侧正文（按意图控制篇幅：nearby 场景官网只做背景补充）
    body_limit = _INTENT_BODY_LIMIT.get(ticket.intent, 1600)
    md = extract_official_body(
        str((official_payload or {}).get("markdown") or ""),
        limit=body_limit,
        drop_base_info=ticket.intent == "nearby",
    )
    official_has = bool(md) or bool((official_payload or {}).get("db_precise_hit"))

    # 第三方侧正文
    ext_items: list[dict[str, Any]] = []
    if isinstance(external_payload, dict):
        raw = external_payload.get("items")
        if isinstance(raw, list):
            ext_items = [x for x in raw if isinstance(x, dict)]

    block = poi_block.strip()
    if not block and ext_items:
        block = render_poi_template_block(ext_items)
    if block:
        parts.append(block)

    if ticket.intent == "nearby" and not ext_items:
        # nearby 场景**周边检索没结果** → 固定兜底话术（不拿官网正文顶替，不让模型发挥）。
        # 官网在 nearby 问句下命中的是机场自身介绍，与「附近有什么好吃的」无关。
        parts.append(
            f"抱歉，在{label}周边未搜索到符合条件的结果。"
            "建议您扩大搜索范围，或者到市区后再搜索。"
        )
        parts.append(
            f"如果您是想在机场里解决（餐饮区、便利店、充电、母婴室这类），"
            "跟我说具体哪一项，我按官网指引查。"
        )
    elif official_has and md:
        parts.append(official_override.strip() or md)

    if not parts:
        parts.append(
            f"关于{label}这一点我暂时没取到可靠资料，"
            "不想凭印象给您指路。您方便说下具体要办的事和航站楼吗？"
        )

    # 冲突提示：不选边
    if arbitration.conflicts:
        parts.append(
            "另外有两处信息不一致，营业状态这类内容变化快，"
            "请以现场实际为准。"
        )

    # T4 / T1 标注义务（极简尾注）
    parts.append(
        build_official_attribution(
            str((official_payload or {}).get("updated_at") or ""),
            doc_version=str((official_payload or {}).get("doc_version") or ""),
            tier=tier,
        )
    )

    # 引导句（加一句，不反问）：
    # 「附近有什么好吃的」这类问句在「近」= attribute 与「求推荐」= recommend
    # 之间天然歧义。这里默认给真实 POI（距离 + 营业时间），
    # 再用一句话把「想看值得专程去的地方」的出口留给用户，
    # 避免整轮反问（clarify_only 会拦掉整个回答）。
    # 用户本来就在问逛街/商场时不再补这句（否则是答完又问同一件事）。
    _already_asked = bool(
        re.search(r"逛|商场|购物|商圈|百货|免税", str(query or ""))
    )
    if ext_items and not _already_asked:
        parts.append(
            f"想看{label}周边值得专门去的地方（景区、逛街那种），"
            "也可以说一声，我按这个再帮您挑。"
        )

    return "\n\n".join(p for p in parts if p).strip()
