"""航站楼内设施/静态指引意图：应走 aviation，禁止 travel 行程模板。"""

from __future__ import annotations

import re

# 航站楼/安检后场景
_TERMINAL_SCENE = re.compile(
    r"(?:"
    r"T\s*[123]|航站楼|出发层|到达层|候机厅|登机口|"
    r"过安检|刚过安检|安检后|安检口|"
    r"值机岛|远机位|廊桥|"
    r"浦东|虹桥|白云|咸阳|首都|大兴"
    r").{0,40}(?:"
    r"机场|T\s*[123]|航站楼|出发层|到达层|安检|登机"
    r")|"
    r"(?:机场|航站楼|出发层|到达层|候机).{0,20}(?:"
    r"T\s*[123]|过安检|安检后"
    r")"
)

# 更稳：场景词与设施词同时出现（可跨句）
_SCENE_TOKEN = re.compile(
    r"(?:T\s*[123]|航站楼|出发层|到达层|候机厅|登机口|过安检|刚过安检|安检后|"
    r"浦东机场|虹桥机场|上海浦东|机场)"
)
_FACILITY_TOKEN = re.compile(
    r"(?:休息区|免费休息|带插座|插座|充电|饮水机|直饮水|座椅|长椅|"
    r"洗手间|厕所|母婴室|行李手推车|问讯处)"
)
# 「别推免税店/餐厅」+ 要休息区 → 仍是设施问
_ANTI_RETAIL = re.compile(r"别(?:给我)?推|不是来消费|不想买|免税店|餐厅")


def is_airport_terminal_facility_query(text: str) -> bool:
    """
    航站楼内找休息区/插座/饮水机等静态设施 → True。
    与「转机去附近村子吃小吃」区分：后者无楼内场景+设施组合。
    """
    q = (text or "").strip()
    if not q:
        return False
    has_scene = bool(_SCENE_TOKEN.search(q))
    has_facility = bool(_FACILITY_TOKEN.search(q))
    if has_scene and has_facility:
        return True
    # 明确「机场/T1 + 休息/插座」短句
    if re.search(r"(?:机场|T\s*[12]).{0,30}(?:休息|插座|饮水)", q):
        return True
    if has_facility and _ANTI_RETAIL.search(q) and re.search(r"机场|出发层|安检|T\s*[12]", q):
        return True
    return False
