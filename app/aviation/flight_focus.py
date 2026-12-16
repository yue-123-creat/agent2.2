"""**增量修正**：把「上一轮在聊的航班」记成焦点槽位，供后续追问沿用。

问题背景（实测会话 s_aeda61ee0e324d37）
--------------------------------------
    用户：明天有没有从下午1点到3点间从上海飞成都的航班，航班舒适度高一点，不要中转
    助手：…（列出 9 班）…
    用户：MU5867，14:15 起飞 → 17:30 到达，出发航站楼 T2，到达航站楼 T2，
          这趟航班的机场是哪一个虹桥还是浦东？你还没有回答我舒适度怎么样呢
    助手：MU5867 从上海虹桥机场 T2 出发…
    用户：到达哪个机场
    助手：MU5867 到达的是上海虹桥机场…
    用户：到成都的哪个机场          ← 这一句判错了
    助手：名称：成都双流国际机场 / 城市：成都 / 别名：…   ← 答非所问

第三句「到成都的哪个机场」被判成了**机场静态知识**问（走 Agent 1），
于是查的是「成都机场」这个实体，而不是「MU5867 到达哪里」。

两个断点
--------
1. **航班号没进槽位**：用户第一句就说了 MU5867，但 STM 槽位里只有航线/日期，
   没有「当前聚焦的航班」。后续问句不带航班号 → 判定时看不到它。
2. **判定只看本轮问句**：`detect_flight_dynamic_intent(query)` 不看槽位，
   于是「到成都的哪个机场」既没有状态词也没有航班号 → 不判航班动态。

本模块提供
----------
- `FlightFocus` 槽位的读写
- `resolve_flight_focus(query, slots, history)` —— 本轮问句 > 槽位 > 历史文本
- `is_flight_followup(query)` —— 判定「这是对某班航班的追问」

关键设计
--------
**「到成都的哪个机场」这类问句必须能定位到航班**。判定不靠「句子里有航班号」，
而靠「句子里有**航班属性词**（哪个机场/航站楼/几点/延误…）」+「上下文有航班」。

边界
----
上下文**没有**航班号时（「到成都的哪个机场」作为独立问题）→ 不该判成航班动态，
而应回答「成都有哪些机场 + 双流/天府怎么选」。这条由
`flight_focus_present()` 的 False 分支保证。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from app.aviation.flight_dynamic import extract_all_flight_nos, extract_flight_no

# STM 槽位键
FLIGHT_FOCUS_SLOT = "flight_focus"

# 航班属性词：问句在问这班航班的**属性**。
#
# ⚠️ 关键：「哪个机场 / 哪座机场 / 落在哪」是**到达机场**的意思，
# 跟「航班动态」的状态词（延误/准点/起飞了吗）不在一个类别里 ——
# 但两者都是「这班航班怎么了」，所以都归到航班焦点。
_FLIGHT_ATTR_RE = re.compile(
    r"(?:"
    r"哪个机场|哪座机场|落在哪|降落在哪|到哪个机场|"
    r"航站楼|哪个航站楼|几层|值机|登机口|行李|"
    r"几点|什么时候|多久|准点|延误|取消|延误多久|"
    r"起飞了吗|落地了吗|到哪了|晚点|早到|"
    r"舒适度|座位|餐食|机型|娱乐|行李额|"
    r"在哪|地址|位置"
    r")"
)

# 「这班/这趟/它」等**回指**词 —— 明确指向上下文里的某个航班
_FLIGHT_REF_RE = re.compile(r"(?:这班|这趟|这一班|它|该航班|那班|那趟)")


@dataclass
class FlightFocus:
    """当前聚焦的航班（增量修正的核心状态）。"""

    flight_no: str = ""
    date: str = ""

    def to_slot(self) -> dict[str, Any]:
        return {"flight_no": self.flight_no, "date": self.date}

    @classmethod
    def from_slot(cls, raw: Any) -> "FlightFocus":
        if not isinstance(raw, dict):
            return cls()
        return cls(
            flight_no=str(raw.get("flight_no") or "").strip().upper(),
            date=str(raw.get("date") or "").strip(),
        )

    def ok(self) -> bool:
        return bool(self.flight_no)


def read_focus(slots: dict[str, Any] | None) -> FlightFocus:
    """从 STM 槽位读当前聚焦的航班。"""
    return FlightFocus.from_slot((slots or {}).get(FLIGHT_FOCUS_SLOT))


def write_focus(
    slots_patch: dict[str, Any],
    flight_no: str,
    date: str = "",
) -> dict[str, Any]:
    """把航班号写进 slots_patch（供下一轮沿用）。"""
    fnum = str(flight_no or "").strip().upper()
    if not fnum:
        return slots_patch
    slots_patch[FLIGHT_FOCUS_SLOT] = {"flight_no": fnum, "date": str(date or "")}
    return slots_patch


def resolve_flight_focus(
    query: str,
    *,
    slots: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
) -> FlightFocus:
    """解析「当前聚焦的航班」。

    优先级：
      1. 本轮问句里的航班号（「MU5867 这班怎么样」）
      2. STM 槽位 `flight_focus`（上一轮已记下）
      3. 最近几轮对话文本里出现的航班号（槽位缺失时的兜底）

    第 3 条要小心：历史里可能有**多个**航班号（用户列了一堆航班），
    取**最后一个** —— 用户最后提到的那个才是他正在问的。
    """
    fnum = extract_flight_no(query)
    if fnum:
        focus = read_focus(slots)
        return FlightFocus(flight_no=fnum, date=focus.date)

    focus = read_focus(slots)
    if focus.ok():
        return focus

    # 兜底：从历史文本里找最后一个航班号
    last = ""
    for msg in history or []:
        if not isinstance(msg, dict):
            continue
        if str(msg.get("role") or "") != "user":
            continue
        nos = extract_all_flight_nos(str(msg.get("content") or ""))
        if nos:
            last = nos[-1]
    if last:
        return FlightFocus(flight_no=last, date=focus.date)
    return FlightFocus()


def is_flight_followup(query: str) -> bool:
    """问句是否在问某班航班的属性。

    判定：出现**航班属性词**（哪个机场/航站楼/几点/延误/舒适度…）。
    「到成都的哪个机场」「这趟的航站楼是几号」「延误多久」都命中。
    """
    q = str(query or "")
    if not q.strip():
        return False
    return bool(_FLIGHT_ATTR_RE.search(q))


def should_route_to_flight(query: str, focus: FlightFocus) -> bool:
    """是否该路由到航班 Agent（而不是机场静态知识 Agent）。

    条件（都要满足）：
      1. 上下文里**有**聚焦的航班（否则「到成都的哪个机场」是独立问题，
         该回答「成都有哪些机场」而不是追问航班号）
      2. 本轮问句在问**航班属性**

    例：
      - 「到成都的哪个机场」+ 上下文有 MU5867 → True
      - 「到成都的哪个机场」+ 无上下文 → False（独立问题）
      - 「值机柜台在哪」+ 上下文有 MU5867 → True（问的是这班的值机柜台）
    """
    if not focus.ok():
        return False
    return is_flight_followup(query)


def describe_focus(focus: FlightFocus) -> str:
    """把焦点航班描述成用户可见的短句（让用户知道系统在答哪班）。

    用户要求：**增量修正要体现出来** —— 回答里要明确说出航班号，
    否则用户不知道系统理解的是哪一班。
    """
    fnum = (focus.flight_no or "").strip().upper()
    if not fnum:
        return ""
    if focus.date:
        return f"{fnum}（{focus.date}）"
    return fnum
