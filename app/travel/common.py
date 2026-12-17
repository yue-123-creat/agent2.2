"""travel 三个 agent（行程 / 路径 / 咨询）共用的小工具。

只放无状态、无业务分支的纯函数：知识库来源解析、景点字段读取、
坐标提取、高德地点定位与品类关键词。业务判断留在各自 agent。

`app.travel.service` 继续 re-export 这里的名字（含旧的私有别名），
所以既有调用方与测试不需要改 import。
"""

from __future__ import annotations

import logging
from typing import Any

from app.config import get_settings
from app.tools.broker import default_broker
from app.travel.knowledge import KnowledgeSource

logger = logging.getLogger(__name__)


def resolve_source(source: KnowledgeSource | None) -> KnowledgeSource:
    if source in {"legacy", "enriched"}:
        return source
    configured = (get_settings().travel_knowledge_source or "legacy").strip().lower()
    return "enriched" if configured == "enriched" else "legacy"


def intro_of(item: dict[str, Any]) -> str:
    content = item.get("content") if isinstance(item.get("content"), dict) else {}
    return str(item.get("summary") or item.get("intro") or content.get("intro") or "")


def tips_of(item: dict[str, Any]) -> str:
    content = item.get("content") if isinstance(item.get("content"), dict) else {}
    return str(item.get("tips") or content.get("tips") or "")


def opening_of(item: dict[str, Any]) -> str:
    visit = item.get("visit_info") if isinstance(item.get("visit_info"), dict) else {}
    return str(visit.get("opening_hours") or "")


def ticket_of(item: dict[str, Any]) -> str:
    visit = item.get("visit_info") if isinstance(item.get("visit_info"), dict) else {}
    ticket = visit.get("ticket") if isinstance(visit.get("ticket"), dict) else {}
    price = item.get("adult_price")
    if price is None:
        price = ticket.get("adult_price")
    if price is not None:
        currency = ticket.get("currency") or "CNY"
        return f"{price} {currency}"
    remark = ticket.get("remark")
    return str(remark or "")


def address_of(item: dict[str, Any]) -> str:
    """景点地址：顶层 address → location.address（两种库里都出现过）。"""
    loc = item.get("location") if isinstance(item.get("location"), dict) else {}
    return str(item.get("address") or loc.get("address") or "")


def transport_of(item: dict[str, Any]) -> str:
    """交通：顶层 transport → location.transport → visit_info.transport（str 或 dict）。

    visit_info.transport 可能是结构化 dict（地铁/公交/自驾…），按值拼接成一句。
    """
    visit = item.get("visit_info") if isinstance(item.get("visit_info"), dict) else {}
    loc = item.get("location") if isinstance(item.get("location"), dict) else {}
    t = item.get("transport") or loc.get("transport") or visit.get("transport")
    if isinstance(t, str) and t.strip():
        return t.strip()
    if isinstance(t, dict):
        bits = [str(v).strip() for v in t.values() if v]
        return "；".join(bits) if bits else ""
    return ""


def duration_of(item: dict[str, Any]) -> str:
    """建议游玩时长 →「约2小时」。visit_info 优先，其次顶层；非正数/脏值返回空串。"""
    visit = item.get("visit_info") if isinstance(item.get("visit_info"), dict) else {}
    hours = visit.get("duration_hours")
    if hours is None:
        hours = item.get("duration_hours")
    try:
        h = float(hours)
    except (TypeError, ValueError):
        return ""
    if h <= 0:
        return ""
    if abs(h - int(h)) < 1e-6:
        return f"约{int(h)}小时"
    return f"约{h:g}小时"


def item_lat_lng(item: dict[str, Any]) -> tuple[float | None, float | None]:
    loc = item.get("location") if isinstance(item.get("location"), dict) else {}
    lat = item.get("lat") if item.get("lat") is not None else loc.get("lat")
    lng = item.get("lng") if item.get("lng") is not None else loc.get("lng")
    if lng is None:
        lng = loc.get("lon")
    try:
        lat_f = float(lat) if lat is not None else None
    except (TypeError, ValueError):
        lat_f = None
    try:
        lng_f = float(lng) if lng is not None else None
    except (TypeError, ValueError):
        lng_f = None
    return lat_f, lng_f


def place_coords(name: str, *, city: str = "") -> dict[str, Any]:
    """地点名 → 高德快照（含 lng/lat）。拿不到就返回 ok=False，绝不编坐标。"""
    nm = str(name or "").strip()
    if not nm:
        return {"ok": False, "error": "empty_name"}
    try:
        return default_broker().call(
            "amap_snapshot_by_name", {"name": nm, "city": str(city or "").strip()}
        ) or {"ok": False}
    except Exception as e:  # pragma: no cover - broker 熔断等
        logger.info("amap_snapshot_by_name failed for %s: %s", nm, e)
        return {"ok": False, "error": str(e)[:120]}


# 周边找店：品类词 → 高德 keywords
CATEGORY_KEYWORD_MAP: tuple[tuple[str, str], ...] = (
    (r"好吃|美食|吃饭|餐饮|小吃|吃点|饭|面|粉|餐厅", "美食"),
    (r"酒店|住宿|过夜|民宿", "住宿"),
    (r"停车", "停车场"),
    (r"便利店", "便利店"),
    (r"超市", "超市"),
    (r"药店", "药店"),
    (r"咖啡", "咖啡"),
    (r"茶馆|茶楼", "茶馆"),
    (r"酒吧", "酒吧"),
    (r"医院", "医院"),
    (r"银行|ATM", "银行"),
    (r"购物|商场", "购物"),
    (r"景点|公园|好玩", "风景名胜"),
)

NEARBY_CATEGORY_WORDS = (
    "酒店|餐厅|吃饭|餐饮|美食|好吃|小吃|吃点|饭|面|粉|店|咖啡|茶馆|酒吧|"
    "便利店|超市|药店|医院|银行|ATM|购物|商场|停车|住宿|过夜|民宿|景点|公园"
)
