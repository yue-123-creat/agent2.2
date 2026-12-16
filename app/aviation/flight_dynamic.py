"""航班动态取证（Agent 2：飞常准 API）。

职责：把飞常准原始载荷归一成**稳定字段**，并标注数据时间戳。
只取有权限的字段；无权限字段（行李转盘 / 登机口变更历史 / 前序航班）不猜测。

字段权限（实测自 data/variflight_fields_dump.txt）：
  ✅ FlightDeptimePlanDate / FlightArrtimePlanDate  计划起降
  ✅ FlightDeptimeDate / FlightArrtimeDate            实际起降（未起飞时为空）
  ✅ FlightArrtimeReadyDate / VeryZhunReadyArrtimeDate 预计到达（就绪时间）
  ✅ FlightHTerminal（起飞航站楼）/ FlightTerminal（到达航站楼）
  ✅ CheckDoor  登机口（计划值；变更历史 BoardGate/BoardState 实测为空）
  ✅ CheckinTable 值机柜台 / LastCheckinTime 值机截止
  ✅ FlightState 航班状态（计划/提前取消/…）/ DelayReason 延误原因
  ✅ OntimeRate / ArrOntimeRate 正点率
  ❌ BaggageID 行李转盘（无数据）
  ❌ 登机口变更历史（BoardGate/BoardState 为空）
  ❌ 前序航班（无对应字段）
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.tools.broker import default_broker
from app.tools.registry import ToolSpec

_FLIGHT_NO_RE = re.compile(
    r"(?<![A-Z0-9])([A-Z]{2}|[0-9][A-Z]|[A-Z][0-9])\s?([0-9]{2,4})(?![0-9])"
)


def extract_flight_no(text: str) -> str:
    """从文本抽航班号（必须带航司二字码，否则查不到）。"""
    nos = extract_all_flight_nos(text)
    return nos[0] if nos else ""


def extract_all_flight_nos(text: str) -> list[str]:
    """抽取文本中全部航班号（按出现顺序，去重）。

    注意：不能先 strip 空格再匹配——「MU2157 MU5136」会变成
    「MU2157MU5136」导致只匹配到第一个。改为在原文上匹配，
    允许字码与数字之间有空格。
    """
    t = str(text or "").upper()
    out: list[str] = []
    for m in _FLIGHT_NO_RE.finditer(t):
        fnum = f"{m.group(1)}{m.group(2)}"
        if fnum not in out:
            out.append(fnum)
    return out


def extract_transfer_flight_nos(text: str) -> tuple[str, str]:
    """从「A 转 B」类表述中提取 (前段, 后段) 航班号。

    句式：MU2157 转 MU5136 / MU2157转MU5136 / 前段MU2157，后段MU5136
    - 出现「转」时：「转」之前的为前段，之后的为后段
    - 未出现「转」时：按出现顺序，第一个为前段、第二个为后段

    返回 (inbound, outbound)，缺哪个返回空串。
    """
    t = str(text or "").upper()
    nos = extract_all_flight_nos(t)
    if not nos:
        return "", ""
    if len(nos) == 1:
        return "", nos[0]

    # 找「转」的位置，用它切分前后
    m = re.search(r"转", t)
    if m:
        pos = m.start()
        before = extract_all_flight_nos(t[:pos])
        after = extract_all_flight_nos(t[pos:])
        inbound = before[-1] if before else ""
        outbound = after[0] if after else ""
        if inbound and outbound:
            return inbound, outbound
    # 无「转」：按顺序
    return nos[0], nos[1]


@dataclass
class FlightSnapshot:
    """一段航班的归一化快照。"""

    flight_no: str = ""
    state: str = ""
    delay_reason: str = ""
    dep_airport: str = ""
    arr_airport: str = ""
    dep_code: str = ""
    arr_code: str = ""
    dep_terminal: str = ""
    arr_terminal: str = ""
    dep_plan: datetime | None = None
    arr_plan: datetime | None = None
    dep_actual: datetime | None = None
    arr_actual: datetime | None = None
    arr_ready: datetime | None = None
    gate: str = ""
    checkin_table: str = ""
    checkin_deadline: datetime | None = None
    ontime_rate: str = ""
    arr_ontime_rate: str = ""
    updated_at: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def arrival_for_transfer(self) -> tuple[datetime | None, str]:
        """中转计算用的「前段到达」：实际 > 预计就绪 > 计划。

        返回 (时间, 依据说明)。依据说明会写进最终回答，必须如实。
        """
        if self.arr_actual is not None:
            return self.arr_actual, "飞常准实际到达时间"
        if self.arr_ready is not None:
            return self.arr_ready, "飞常准预计到达（就绪）时间"
        if self.arr_plan is not None:
            return self.arr_plan, "飞常准计划到达时间（按计划估算）"
        return None, ""

    def departure_for_transfer(self) -> datetime | None:
        """后段计划起飞。"""
        return self.dep_plan

    def is_cancelled(self) -> bool:
        return "取消" in (self.state or "")

    def to_dict(self) -> dict[str, Any]:
        return {
            "flight_no": self.flight_no,
            "state": self.state,
            "delay_reason": self.delay_reason,
            "dep_airport": self.dep_airport,
            "arr_airport": self.arr_airport,
            "dep_terminal": self.dep_terminal,
            "arr_terminal": self.arr_terminal,
            "dep_plan": self.dep_plan.strftime("%Y-%m-%d %H:%M") if self.dep_plan else None,
            "arr_plan": self.arr_plan.strftime("%Y-%m-%d %H:%M") if self.arr_plan else None,
            "dep_actual": (
                self.dep_actual.strftime("%Y-%m-%d %H:%M") if self.dep_actual else None
            ),
            "arr_actual": (
                self.arr_actual.strftime("%Y-%m-%d %H:%M") if self.arr_actual else None
            ),
            "arr_ready": (
                self.arr_ready.strftime("%Y-%m-%d %H:%M") if self.arr_ready else None
            ),
            "gate": self.gate,
            "checkin_table": self.checkin_table,
            "checkin_deadline": (
                self.checkin_deadline.strftime("%Y-%m-%d %H:%M")
                if self.checkin_deadline
                else None
            ),
            "ontime_rate": self.ontime_rate,
            "arr_ontime_rate": self.arr_ontime_rate,
            "updated_at": self.updated_at,
        }


def _parse_dt(value: Any) -> datetime | None:
    from app.aviation.transfer_risk import parse_flight_time

    return parse_flight_time(value)


def _first_record(data: Any) -> dict[str, Any] | None:
    """飞常准载荷可能是 list[dict] 或 dict；取第一条航班记录。"""
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and (item.get("FlightNo") or item.get("flightno")):
                return item
        if data and isinstance(data[0], dict):
            return data[0]
        return None
    if isinstance(data, dict):
        # 外壳 {code,message,data} 或直接单条
        inner = data.get("data")
        if isinstance(inner, list):
            return _first_record(inner)
        if isinstance(inner, dict):
            inner = inner
        if inner.get("FlightNo") or inner.get("flightno"):
            return inner
    return None


def normalize_flight(record: dict[str, Any], *, updated_at: str = "") -> FlightSnapshot:
    """把一条飞常准航班记录归一成 FlightSnapshot。"""
    snap = FlightSnapshot(updated_at=updated_at, raw=dict(record))

    def g(*keys: str) -> str:
        for k in keys:
            v = record.get(k)
            if v not in (None, ""):
                return str(v).strip()
        return ""

    snap.flight_no = g("FlightNo", "flightno")
    snap.state = g("FlightState")
    snap.delay_reason = g("DelayReason")
    snap.dep_airport = g("FlightDepAirport", "FlightDep", "depaptcname")
    snap.arr_airport = g("FlightArrAirport", "FlightArr", "arraptcname")
    snap.dep_code = g("FlightDepcode", "FlightDepCode")
    snap.arr_code = g("FlightArrcode", "FlightArrCode")
    snap.dep_terminal = g("FlightHTerminal", "flighthterminal")
    snap.arr_terminal = g("FlightTerminal", "flightterminal")
    snap.gate = g("CheckDoor")
    snap.checkin_table = g("CheckinTable")
    snap.ontime_rate = g("OntimeRate")
    snap.arr_ontime_rate = g("ArrOntimeRate")

    snap.dep_plan = _parse_dt(record.get("FlightDeptimePlanDate"))
    snap.arr_plan = _parse_dt(record.get("FlightArrtimePlanDate"))
    snap.dep_actual = _parse_dt(record.get("FlightDeptimeDate"))
    snap.arr_actual = _parse_dt(record.get("FlightArrtimeDate"))
    snap.arr_ready = _parse_dt(
        record.get("FlightArrtimeReadyDate") or record.get("VeryZhunReadyArrtimeDate")
    )
    snap.checkin_deadline = _parse_dt(record.get("LastCheckinTime"))
    return snap


def fetch_flight_by_number(
    flight_no: str,
    date: str,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """按航班号 + 日期查单班航班。

    返回 (归一后 snapshot, 原始 payload)。失败时 snapshot=None。
    """
    fnum = str(flight_no or "").strip().upper()
    if not fnum or not date:
        return None, {"ok": False, "error": "missing_flight_no_or_date"}
    res = default_broker().call(
        "variflight_search_flights_by_number",
        {"fnum": fnum, "date": date},
    )
    if not res.get("ok"):
        return None, res
    data = res.get("data")
    rec = _first_record(data)
    if rec is None:
        return None, {"ok": False, "error": "flight_not_found", "data": data}
    ev = res.get("_evidence") or {}
    return normalize_flight(rec, updated_at=str(ev.get("updated_at") or "")), res


def tool_source_kind(name: str) -> str:
    """取工具声明的来源类型（④ 仲裁用）。"""
    spec: ToolSpec | None = default_broker().spec(name)
    return str(spec.source_kind) if spec else "external"
