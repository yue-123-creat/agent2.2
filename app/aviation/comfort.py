"""航班舒适度查询（飞常准 `flightHappinessIndex`）。

为什么需要
----------
飞常准把**航班体验**放在一个独立工具里：准点率、机型、客舱布局、
座位舒适度、餐食、娱乐、行李额、舒适度评分（`Comfort`）。

实测 `MU5867 / 2026-12-09` 返回：

    Comfort      = 7.6            舒适度评分
    FtypeDetail  = B737-800       机型
    Seatlayout   = 2-2            座位布局
    SeatSpace    = 舒适           座椅空间
    SeatWidth    = 舒适           座椅宽度
    SeatTilt     = 标准           座椅倾角
    Media        = 天花板式电视   娱乐设施
    Socket/WiFi  = 有             电源 / 网络
    Food         = 无餐食         餐饮
    Luggage      = 手提10KG/托运20KG
    AirService   = 三星           服务星级
    DepBridge    = 100.00%        准点率

这个工具**注册在工具表里但从未被任何 agent 调用** —— 所以用户问
「航班舒适度高一点」时，一个指标都拿不到。

成本控制
--------
一次调用 = 一班。用户问「明天上海飞成都下午的航班」可能返回 9 班。

限量由 `app/aviation/comfort_quota.py`（Redis 计数器）把关：
    - 每会话每天最多 `flight_comfort_max_per_day` 班
    - ⚠️ **不限制单轮次数** —— 一轮 9 班就查 9 班（用户问了都给）
    - 同一班的结果缓存 `flight_comfort_cache_ttl_sec` 秒，命中不重复计费

超出额度 → **不查**，列表里不给舒适度列（其余字段照常给）。
"""

from __future__ import annotations

import logging
from typing import Any

from app.aviation.comfort_quota import ComfortQuota

logger = logging.getLogger(__name__)

# 触发舒适度查询的关键词（用户明确提到才查，避免无谓计费）
COMFORT_TRIGGER_WORDS: tuple[str, ...] = (
    "舒适",
    "舒服",
    "体验",
    "座椅",
    "座位",
    "餐食",
    "餐饭",
    "餐饮",
    "娱乐",
    "电视",
    "wifi",
    "WiFi",
    "行李额",
    "机型",
    "宽体",
    "窄体",
    "大飞机",
    "评分",
    "星级",
)


def query_mentions_comfort(query: str) -> bool:
    """问句是否明确提到舒适度/体验相关。

    「舒适度高一点」是**筛选条件**，不是展示项 ——
    所以只在用户提到相关词时才值得花调用额度去查。
    """
    q = str(query or "").lower()
    return any(w.lower() in q for w in COMFORT_TRIGGER_WORDS)


def _first_record(data: Any) -> dict[str, Any]:
    """从工具返回里取出唯一一条记录。"""
    if isinstance(data, list):
        return next((x for x in data if isinstance(x, dict)), {})
    if isinstance(data, dict):
        inner = data.get("data")
        if isinstance(inner, list):
            return next((x for x in inner if isinstance(x, dict)), {})
        if isinstance(inner, dict):
            inner = inner.get("data")
            if isinstance(inner, list):
                return next((x for x in inner if isinstance(x, dict)), {})
            if isinstance(inner, dict):
                return inner
        return data
    return {}


def normalize_comfort(rec: dict[str, Any]) -> dict[str, Any]:
    """把飞常准的原始舒适度载荷压成**只含可展示字段**的精简结构。

    为什么压：原始返回里有 `Anti-epidemic`（防疫长文）、`aircraftDescribe`
    （机型科普几百字）、`FlightPics`（图片 URL）等一大堆东西。
    全塞进正文会把答复撑爆，而且对「这班舒不舒服」这个问题毫无帮助。

    保留的字段（都是回答「舒不舒服/坐得怎样」真正需要的）：
    """
    if not rec:
        return {}

    def s(*keys: str) -> str:
        for k in keys:
            v = rec.get(k)
            if v not in (None, "", []):
                return str(v).strip()
        return ""

    out: dict[str, Any] = {}
    comfort = s("Comfort")
    if comfort:
        out["score"] = comfort
    aircraft = s("FtypeDetail", "GenericNew", "Generic")
    if aircraft:
        out["aircraft"] = aircraft
    layout = s("Seatlayout")
    if layout:
        out["layout"] = layout
    cabin = s("Cabin")
    if cabin:
        out["cabin"] = cabin

    # 座位 / 娱乐 / 网络 / 餐饮 —— 逐项带上（空值不占位）
    extras: dict[str, str] = {}
    for label, keys in (
        ("space", ("SeatSpace",)),
        ("width", ("SeatWidth",)),
        ("tilt", ("SeatTilt",)),
        ("media", ("Media",)),
        ("socket", ("Socket",)),
        ("wifi", ("WiFi",)),
        ("food", ("Food",)),
    ):
        v = s(*keys)
        if v:
            extras[label] = v
    if extras:
        out["extras"] = extras

    service = s("AirService", "ArrService", "DepService")
    if service:
        out["service"] = service
    flytime = s("PlanAvgFlytime")
    if flytime:
        out["flytime"] = flytime
    ontime = s("DepBridge", "OntimeRate")
    if ontime:
        out["ontime"] = ontime
    return out


def _classify_failure(res: dict[str, Any]) -> tuple[str, str]:
    """把远端失败分成两类。返回 (标签, 用户可见说明)。

    为什么必须分开：
      - **服务不可用**（余额不足 / 超时 / 鉴权失败）→ 用户需要知道「查不到」
        的**原因**，否则表格里一列「—」会被误解成「这班没这个指标」。
      - **远端无数据**（这一班本来就没有舒适度统计）→ 「—」就是事实，不需要解释。

    之前两者都记成 `comfort_empty` → 用户看到「—」完全不知道发生了什么，
    这是把「系统故障」静默成「数据缺失」。
    """
    text = str(res.get("text") or res.get("remote_error") or "").lower()
    err = str(res.get("error") or "").lower()

    # 余额不足 —— 飞常准控制台的账户余额用完了（当天标记后不再请求远端）
    if "insufficient balance" in text or "余额不足" in text or "balance" in text:
        from app.tools import variflight_quota

        variflight_quota.mark_balance_exhausted()
        return (
            "comfort_service_unavailable",
            "舒适度数据暂时查不到（飞常准账户余额已用完，明天恢复后再补）",
        )
    # 鉴权 / 权限
    if "401" in text or "403" in text and "balance" not in text:
        return (
            "comfort_service_unavailable",
            "舒适度数据暂时查不到（数据源鉴权异常）",
        )
    # 超时 / 网络
    if "timeout" in text or "timed out" in text or "connection" in text:
        return (
            "comfort_service_unavailable",
            "舒适度数据暂时查不到（数据源响应超时）",
        )
    # 远端说「没有这个航班」→ 事实性缺失，不是故障
    # ⚠️ 这条必须排在「服务不可用」兜底**之前** —— 远端对「查无此航班」
    # 也可能回 variflight_unavailable，不能一律当故障。
    if (
        "not found" in text
        or "no flight" in text
        or "no data" in text
        or "无此航班" in text
        or "没有查询到" in text
        or "查无此航班" in text
    ):
        return ("comfort_no_data", "")
    if err == "variflight_unavailable":
        return (
            "comfort_service_unavailable",
            "舒适度数据暂时查不到（数据源当前不可用）",
        )
    return ("comfort_empty", "")


def fetch_comfort(
    flight_no: str,
    date: str,
    *,
    quota: ComfortQuota | None = None,
    session_id: str = "",
) -> tuple[dict[str, Any], list[str]]:
    """查单班舒适度。返回 (精简结构, 标签)。

    标签（供观测）：
        comfort_hit                查到并归一化成功
        comfort_cached             命中缓存（不计费）
        comfort_quota_exhausted    额度用尽（没查）
        comfort_no_data            远端明确没有这一班的舒适度（事实性缺失）
        comfort_service_unavailable 服务不可用（余额/鉴权/超时）—— 与上面区分
        comfort_error              调用异常
    """
    fnum = str(flight_no or "").strip().upper()
    day = str(date or "").strip()
    if not fnum or not day:
        return {}, ["comfort_missing_args"]

    # 缓存优先：命中不占额度也不计费
    if quota is not None:
        cached = quota.get_cached(fnum, day)
        if cached is not None:
            return cached, ["comfort_cached"]

    from app.tools.broker import default_broker

    try:
        res = default_broker().call(
            "variflight_flight_happiness_index",
            {"fnum": fnum, "date": day},
        )
    except Exception as exc:
        logger.info("comfort fetch failed for %s: %s", fnum, exc)
        return {}, ["comfort_error"]

    if not res.get("ok"):
        tag, _note = _classify_failure(res)
        return {}, [tag]

    rec = _first_record(res.get("data"))
    normalized = normalize_comfort(rec)
    if not normalized:
        return {}, ["comfort_no_data"]

    if quota is not None:
        quota.set_cached(fnum, day, normalized)
    return normalized, ["comfort_hit"]


def fetch_comfort_batch(
    options: list[Any],
    date: str,
    *,
    quota: ComfortQuota | None = None,
    session_id: str = "",
) -> tuple[list[str], list[str]]:
    """给一批航班补舒适度。返回 (标签, 实际查了的航班号列表)。

    限量口径：
      - 额度不足 → 只查前 N 班（按 options 原顺序，即时间序）
      - 调用方若已按舒适度排序，则前 N 班就是「最好的几班」

    **服务不可用要短路**：第一班就报「服务不可用」（余额/鉴权/超时）时，
    后面几班不用再查 —— 它们一定也失败，而且每次失败都计费/耗额度。
    批量调用同一远端服务时，一次故障就足以说明整体不可用。
    """
    flags: list[str] = []
    queried: list[str] = []

    targets = [o for o in options if getattr(o, "flight_no", "")]
    if not targets:
        return ["comfort_no_targets"], []

    # 先看缓存能救回几个（不占额度）
    pending: list[Any] = []
    for opt in targets:
        fnum = str(getattr(opt, "flight_no", "") or "")
        cached = quota.get_cached(fnum, date) if quota is not None else None
        if cached is not None:
            opt.comfort = cached
        else:
            pending.append(opt)

    if not pending:
        return ["comfort_cached"] + flags, queried

    max_day = int(getattr(quota.settings, "flight_comfort_max_per_day", 60)) if quota else 60
    allow = quota.allow(session_id, len(pending)) if quota is not None else len(pending)
    if allow <= 0:
        flags.append("comfort_quota_exhausted")
        return flags, queried
    if allow < len(pending):
        flags.append("comfort_quota_partial")

    service_down = False
    for opt in pending[:allow]:
        fnum = str(getattr(opt, "flight_no", "") or "")
        data, fflags = fetch_comfort(fnum, date, quota=quota, session_id=session_id)
        flags.extend(fflags)
        if data:
            opt.comfort = data
            queried.append(fnum)
            continue
        if "comfort_service_unavailable" in fflags:
            # 服务整体不可用 → 短路，剩下的班不查了
            service_down = True
            break
    if service_down:
        flags.append("comfort_service_unavailable")
    _ = max_day  # 额度判定在 quota.allow 里，这里只作可读性占位
    return flags, queried
