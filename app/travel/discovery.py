"""世界知识候选层：千问提候选 → 高德验证存在 → 转成与 KB 景点同形的 dict。

原则：
- 千问只出**名称/城市/理由**，禁止任何数字（票价、距离、时长）；
- 国内候选必须经高德验证（存在 + 坐标），验证不过直接丢弃；
- 海外候选高德不覆盖 → 标 `world_kb_only`，不附距离；
- 输出结构与 KB 景点一致，下游（证据卡、图片、行程草案）零改动复用。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from app.llm.qwen import QwenClient, QwenError
from app.tools.broker import default_broker
from app.travel.kb_normalize import OVERSEAS_CITY_BASES

logger = logging.getLogger(__name__)

# 每轮最多验证几条（高德每次调用计费 1）
MAX_VERIFY = 4

WORLD_CANDIDATE_SYSTEM = """你是资深全球旅游向导，只负责**提名景点候选**。

硬性要求：
1. 只推荐知名、长期存在、真实可查的景点（例：亚龙湾、蜈支洲岛、南山寺）。
2. 不推荐餐厅、酒店、商店的具体店名；需要时只说「某类美食」。
3. 禁止写任何数字：不写票价、门票、距离、公里、分钟、年份、评分。
4. 每条候选给出：name（景点官方常用名）、city（所在城市）、category（如 自然风光/历史人文/亲子游）、reason（一句话推荐理由，不含数字）、best_for（适合人群短语）。
5. 必须输出 JSON：{"candidates":[{"name":...,"city":...,"category":...,"reason":...,"best_for":...}]}
"""

_JSON_BLOCK = re.compile(r"\{[\s\S]*\}")
# 明确的外国国家/地区名；城市（东京等）由 OVERSEAS_CITY_BASES 词表兜住
_OVERSEAS_HINT = re.compile(
    r"[A-Za-z]{3,}|日本|韩国|泰国|越南|新加坡|马来西亚|印尼|印度尼西亚|菲律宾|美国|英国|法国|德国|"
    r"意大利|西班牙|葡萄牙|荷兰|瑞士|澳大利亚|新西兰|加拿大|墨西哥|迪拜|阿联酋|埃及|土耳其|"
    r"俄罗斯|印度|柬埔寨|老挝|缅甸|斯里兰卡|马尔代夫|巴厘|夏威夷|欧洲|东南亚|北美|境外|国外|海外"
)


def _parse_candidates(text: str) -> list[dict[str, str]]:
    raw = (text or "").strip()
    data: Any = None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        m = _JSON_BLOCK.search(raw)
        if m:
            try:
                data = json.loads(m.group(0))
            except json.JSONDecodeError:
                data = None
    if isinstance(data, dict):
        items = data.get("candidates")
    elif isinstance(data, list):
        items = data
    else:
        items = None
    out: list[dict[str, str]] = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        name = str(it.get("name") or "").strip()
        if not name:
            continue
        out.append(
            {
                "name": name[:40],
                "city": str(it.get("city") or "").strip()[:20],
                "category": str(it.get("category") or "").strip()[:20],
                "reason": str(it.get("reason") or "").strip()[:80],
                "best_for": str(it.get("best_for") or "").strip()[:20],
            }
        )
    return out[:MAX_VERIFY]


def looks_overseas(*hints: str) -> bool:
    blob = " ".join(h for h in hints if h)
    if not blob:
        return False
    if _OVERSEAS_HINT.search(blob):
        return True
    return any(c in blob for c in OVERSEAS_CITY_BASES)


async def propose_candidates(
    qwen: QwenClient,
    *,
    query: str,
    city: str = "",
    tags: list[str] | None = None,
    limit: int = MAX_VERIFY,
) -> tuple[list[dict[str, str]], list[str]]:
    """千问提名候选（纯知识，无任何数字）。"""
    flags: list[str] = []
    if qwen is None or not qwen.configured:
        return [], ["world_kb_skipped:no_qwen"]
    prefs = "、".join([t for t in (tags or []) if t]) or "无特别偏好"
    user = (
        f"用户需求：{query}\n"
        f"目的地：{city or '用户未指定，请按问句理解'}\n"
        f"偏好：{prefs}\n"
        f"请给出最多 {max(1, min(limit, MAX_VERIFY))} 个候选景点。"
    )
    try:
        content, _pin, _pout = await qwen.chat(
            system=WORLD_CANDIDATE_SYSTEM,
            user=user,
            temperature=0.4,
            max_tokens=420,
            json_mode=True,
        )
    except QwenError as e:
        logger.warning("world candidate qwen failed: %s", e)
        return [], ["world_kb_skipped:qwen_error"]
    cands = _parse_candidates(content)
    if not cands:
        flags.append("world_kb_empty")
    return cands, flags


def _to_attraction(spot: dict[str, Any], *, source: str) -> dict[str, Any]:
    """转成与 KB 景点同形（含 location.lat/lng、intro、_meta.source）。"""
    name = str(spot.get("name") or "")
    lng, lat = spot.get("lng"), spot.get("lat")
    item: dict[str, Any] = {
        "name": name,
        "city": str(spot.get("cityname") or spot.get("city") or "").rstrip("市"),
        "region": str(spot.get("pname") or "").rstrip("省"),
        "category": str(spot.get("category") or ""),
        "tags": [t for t in [str(spot.get("category") or ""), str(spot.get("best_for") or "")] if t],
        "intro": str(spot.get("reason") or ""),
        "location": {
            "address": str(spot.get("address") or ""),
            "lat": lat,
            "lng": lng,
        },
        "lat": lat,
        "lng": lng,
        "_meta": {"source": source, "fact_status": str(spot.get("fact_status") or "")},
    }
    item["city_norm"] = item["city"]
    return item


def verify_candidates(
    cands: list[dict[str, str]],
    *,
    default_city: str = "",
    overseas: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    """高德逐条验证；海外不验证，只保留知识内容（无距离）。"""
    flags: list[str] = []
    kept: list[dict[str, Any]] = []
    broker = None
    for cand in cands:
        name = cand["name"]
        city = cand.get("city") or default_city
        if overseas or looks_overseas(name, city):
            kept.append(_to_attraction({**cand, "fact_status": "world_kb_only"}, source="world_kb"))
            flags.append(f"world_candidate_overseas:{name}")
            continue
        if broker is None:
            broker = default_broker()
        try:
            res = broker.call("amap_verify_poi", {"name": name, "city": city})
        except Exception as e:  # pragma: no cover - broker 熔断等
            logger.info("amap_verify_poi failed for %s: %s", name, e)
            res = {"ok": False}
        if not (res or {}).get("ok"):
            flags.append(f"world_candidate_dropped:{name}")
            continue
        kept.append(
            _to_attraction(
                {
                    **cand,
                    **{
                        "name": res.get("name") or name,
                        "cityname": res.get("cityname") or city,
                        "pname": res.get("pname") or "",
                        "address": res.get("address") or "",
                        "lng": res.get("lng"),
                        "lat": res.get("lat"),
                        "fact_status": "verified",
                    },
                },
                source="world_kb_verified",
            )
        )
        flags.append(f"world_candidate_verified:{name}")
    return kept, flags


async def discover_and_verify(
    qwen: QwenClient,
    *,
    query: str,
    city: str = "",
    tags: list[str] | None = None,
    limit: int = MAX_VERIFY,
) -> tuple[list[dict[str, Any]], list[str]]:
    """完整流程：千问候选 → 高德验证 → 同形景点列表。"""
    cands, flags = await propose_candidates(
        qwen, query=query, city=city, tags=tags, limit=limit
    )
    if not cands:
        return [], flags
    overseas = looks_overseas(city)
    items, vflags = verify_candidates(cands, default_city=city, overseas=overseas)
    return items, flags + vflags
