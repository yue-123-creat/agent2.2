"""⑤ 输出层后置校验：按承诺档位拦截不该出现的表述。

五条拦截（对应用户框架）：
  1. 无来源拦截       → 承诺档位要求出处但正文缺出处
  2. 实时无时间戳拦截 → T2 档缺「数据更新时间」
  3. 强承诺拦截       → T3 档出现「能赶上」类绝对承诺
  4. 冲突选边拦截     → 正文出现「以 A 为准 / A 或 B」类选边表述
  5. 时效未知标注     → 官方静态信息缺更新日期时，必须说明「未标注明确更新日期」

第 5 条的设计取舍：**放行但必须说明**。
机场官网对值机截止时间这类规则不逐日更新，缺更新日期不等于内容不可信，
硬拦会让这类问题一律答不出；但用户有权知道时效未知，故强制一句说明。
"""

from __future__ import annotations

import re

from app.core.evidence import CommitTier, required_attribution

# 「能赶上」类强承诺
_STRONG_CLAIM_PATTERNS = (
    re.compile(r"能(?:赶上|来得及|接上)"),
    re.compile(r"(?:肯定|一定|保证|没问题)(?:能)?(?:赶上|来得及|接上)"),
    re.compile(r"来得及"),
    re.compile(r"稳稳(?:的)?(?:赶上|接上)"),
    re.compile(r"绝对(?:能)?(?:赶上|来得及)"),
)

# 冲突选边（正文里自行裁定权威性）
# 注意：
#   - 「以官网为准」「以现场为准」是 T1/T4 **要求的**出处标注，不算违规选边；
#   - 「数据更新时间」里的「更新」不是「更新版本更权威」，不得误判。
_CONFLICT_SIDING_PATTERNS = (
    # 以某来源的「数据/说法/口径/版本」为准
    re.compile(r"以[^。；;]{0,12}(?:数据|说法|口径|版本|信息)[^。；;]{0,6}为准"),
    # 某来源「更/最准/更权威」
    re.compile(
        r"\S{1,12}(?:的)?(?:数据|说法|口径|版本)[^。；;]{0,6}(?:更|最)(?:准|准确|权威|完整)"
    ),
    # 显式建议以某方为准
    re.compile(r"(?:应该|建议|请|需)\s*以[^。；;]{0,12}为准"),
)

# 出处标注关键词
#
# ⚠️ T1 的标记是「以官网新规为准」而不是「以官网为准」——
# 前者是**用户可见的正式措辞**，后者只是旧措辞（保留在列表里是为了
# 兼容历史正文与旧测试）。
_ATTRIBUTION_MARKERS = {
    "T1_static_official": ("以官网新规为准", "以官网为准", "官网", "官方"),
    "T2_realtime": ("数据更新时间", "更新时间", "更新于"),
    # 「民航通用规定 / 非本机场官方口径」= GEN 通用规则的 T3 出处标注：
    # 内容由民航局公开规则推演而来，不是本机场官网口径。
    "T3_derived": (
        "计算依据",
        "依据",
        "官网规则",
        "民航通用规定",
        "非本机场官方口径",
    ),
    "T4_mixed": ("第三方", "地图数据", "以现场为准"),
}

# T1 的**极简尾注**（用户可见）。
#
# 为什么极简：早期形态是
#   「（上海浦东国际机场官网信息，以官网为准。本条知识入库于 2026-11-18，
#     具体以官网最新公示为准。）」
# 括号里塞了机场名 + 入库时间 + 时效免责三层信息 —— 对用户是噪声，
# 而且两个括号连着读起来像模板。用户反馈「显得不专业」。
#
# 现在只留一句「以官网新规为准」：既满足契约（T1 必须有出处标注），
# 又自然地说明「官网可能出新规，以官网为准」。
OFFICIAL_ATTRIBUTION = "（以官网新规为准）"

# GEN 通用规则（未整理机场）的尾注与正文前缀。
#
# 为什么不能复用 OFFICIAL_ATTRIBUTION：GEN 内容来自民航局公开规则，
# **不是本机场官网口径**。给一个没整理过知识的机场写「以官网新规为准」
# 是不实陈述（用户会以为我们查过该机场官网）。
GENERAL_ATTRIBUTION = "（根据民航通用规定整理，非本机场官方口径，具体以机场现场公示为准）"
GENERAL_PREFIX = "根据民航通用规定："

# 「时效未知」的说明标记：正文里出现任一即视为已说明
UNKNOWN_DATE_NOTE = "本条信息未标注明确更新日期，具体以官网最新公示为准。"

_UNKNOWN_DATE_MARKERS = (
    "未标注明确更新日期",
    "未标注更新日期",
    "未标注明确更新时间",
    "未标注更新时间",
    "没有标注更新日期",
    "无明确更新日期",
    "未注明更新日期",
)

# 「已标注更新日期」的标记：正文里出现这些说明时效已知，
# 此时不再要求「未标注明确更新日期」这句。
#
# 注意「入库于」「入库时间」也必须在列：updated_at 的语义是**知识库入库时间**，
# 正文写的是「本条知识入库于 X」，不含「更新」二字 —— 漏了会让收口器
# 在已经标了入库时间之后又补一句「未标注明确更新日期」，自相矛盾。
#
# 「以官网新规为准」也在列：T1 的尾注已极简化成这一句，
# 不再带入库时间 —— 但它本身**承载时效语义**（官网可能出新规，以官网为准），
# 所以它就算「已说明时效」，收口器不该再补那句啰嗦的免责说明。
_KNOWN_DATE_MARKERS = (
    "更新于",
    "更新时间",
    "更新日期",
    "数据更新",
    "版本日期",
    "入库于",
    "入库时间",
    "以官网新规为准",
)

# 「数据更新时间：xxx」整行（用于 verify 改写后**还原**真实时间戳）
_TIMESTAMP_LINE_RE = re.compile(r"^\s*数据更新时间[：:]\s*(\S.*?)\s*$", re.MULTILINE)

# 小节标题行（markdown 标题），用于截断时找结构边界
_HEADING_LINE_RE = re.compile(r"^#{1,6}\s+\S.*$", re.MULTILINE)

# KB 元信息行（机场基础信息块里的字段）—— 给用户看的是服务条目本身，
# 不是 KB 的字段清单。这些行在兜底路径必须剥掉。
_BASE_INFO_ITEM_RE = re.compile(
    r"^\s*-\s*(?:名称|城市|别名|运营规则)\s*[:：].*$",
    re.MULTILINE,
)

# 服务条目的小节标题：``### 1. 值机截止时间`` / ``### 值机截止时间``
_SERVICE_ENTRY_HEAD_RE = re.compile(r"^\s*#{1,6}\s*(?:\d+[.、)]\s*)?(.+?)\s*$")
# 条目内的字段行：``- 位置：xxx`` / ``- 详情：``
_SERVICE_FIELD_RE = re.compile(r"^\s*-\s*(位置|详情)\s*[:：]\s*(.*)$")
# 详情里的子项（``  - 具体内容``）
_DETAIL_SUBITEM_RE = re.compile(r"^\s{2,}-\s*(.+)$")


def strip_base_info_items(text: str) -> str:
    """剥掉 KB 基础信息行（`- 名称：` / `- 城市：` / `- 别名：` / `- 运营规则：`）。

    这些是机场 KB 的**字段**，不是给用户看的事实。Agent 1 的正文保留了它们
    （作为机场自我介绍的一部分），但兜底路径要输出的是**服务条目**，
    留着这些行会像在倒数据库。
    """
    return _BASE_INFO_ITEM_RE.sub("", str(text or ""))


def find_structural_cut(text: str, limit: int) -> int:
    """在 ``text`` 的前 ``limit`` 字内找最合适的结构断开点，返回切分下标。

    断开优先级（从优到劣）：
      1. 小节标题行之前 —— 不留下半个条目
      2. 段落边界（空行）
      3. 句号
      4. 硬切（返回 ``limit``）

    为什么标题边界优先于段落边界：官网切片的正文是
    「### 店名 / 位置: / 电话: / 营业时间: / *」这种**条目列表**，
    条目之间只有单个换行。空行边界往往落在「## 机场综合体」这类
    小节标题之后 —— 在那里断开会留下一个**空标题**；而标题边界断开
    能保证停在一条完整条目之后（「### 麦当劳」有位置、有电话、有营业时间，
    而不是只有位置）。

    半个条目比少给几行更糟：用户会拿到一个看起来完整、实际残缺的答案。

    每一级都有「充裕度」门槛（``limit`` 的一半）：太靠前的边界会让
    正文短得没必要。但若所有级别都够不着门槛，宁可退到**最近的结构
    边界**，也不要硬切在行中间 —— 半行比少几行更难看。

    返回 ``limit`` 表示「无可用边界，应硬切」。
    """
    body = str(text or "")
    if len(body) <= limit:
        return len(body)
    head = body[:limit]
    floor = limit * 0.5

    # 各级候选（按优先级）
    headings = [m.start() for m in _HEADING_LINE_RE.finditer(head) if m.start() > 0]
    para_cut = head.rfind("\n\n")
    sent_cut = head.rfind("。")

    # 1) 标题边界（充裕）
    rich_headings = [p for p in headings if p >= floor]
    if rich_headings:
        return rich_headings[-1]
    # 2) 段落边界（充裕）
    if para_cut >= floor:
        return para_cut
    # 3) 句号（充裕）
    if sent_cut >= floor:
        return sent_cut + 1
    # 4~6) 都不够充裕 → 退到最近的结构边界，而不是硬切
    if headings:
        return headings[-1]
    if para_cut > 0:
        return para_cut
    if sent_cut > 0:
        return sent_cut + 1
    # 7) 无任何边界 → 硬切
    return limit


def strip_orphan_tail(text: str) -> str:
    """去掉结尾的孤立小节标题行。

    在标题边界断开时，如果标题行之后紧跟的是空标题（下一行又是一个标题），
    或标题行本身是最后一行，就把该标题行去掉 —— 只留一个「## 机场综合体」
    而下面没有任何内容，用户看到的是个空壳。
    """
    lines = str(text or "").split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    # 结尾是标题行 → 去掉（下面没有内容了）
    while lines and _HEADING_LINE_RE.match(lines[-1].strip()):
        lines.pop()
        while lines and not lines[-1].strip():
            lines.pop()
    return "\n".join(lines)


def extract_timestamp_line(text: str) -> str:
    """从正文里取「数据更新时间：xxx」那行；没有则返回空串。

    用于 verify 改写正文后，把**真实**的时间戳还原回去 ——
    不能用「（数据更新时间）」这种无意义占位替代。
    """
    m = _TIMESTAMP_LINE_RE.search(str(text or ""))
    return m.group(0).strip() if m else ""


def has_unknown_date_note(text: str) -> bool:
    """正文是否已说明「未标注明确更新日期」。"""
    t = str(text or "")
    return any(m in t for m in _UNKNOWN_DATE_MARKERS)


def build_official_attribution(
    updated_at: str = "",
    *,
    doc_version: str = "",
    tier: str = "T1_static_official",
    general: bool = False,
) -> str:
    """生成官网侧的**出处尾注**。

    T1（纯官网）→ `（以官网新规为准）`
    T4（掺第三方）→ `（以上含第三方地图数据，营业状态以现场为准）`
    general=True（GEN 通用规则）→ `（根据民航通用规定整理，非本机场官方口径…）`

    为什么不再带机场名 + 入库时间：
    旧形态「（上海浦东国际机场官网信息，以官网为准。本条知识入库于
    2026-11-18，具体以官网最新公示为准。）」把三层信息塞进一个括号，
    两个括号连读像模板 —— 用户反馈「显得不专业」。
    现在尾注只承担一件事：**告诉用户以谁的版本为准**。

    时效语义由「以官网新规为准」本身承载（官网可能出新规，以官网为准），
    所以入库时间不再出现在正文里，但时效**并未丢失**。

    参数保留 ``updated_at`` / ``doc_version`` 是为了接口稳定与将来需要时
    能重新加回更详细的尾注；当前实现不使用。
    """
    if general:
        return GENERAL_ATTRIBUTION
    if tier == "T4_mixed":
        return "（以上含第三方地图数据，营业状态以现场为准）"
    return OFFICIAL_ATTRIBUTION


def build_time_note(
    updated_at: str,
    *,
    doc_version: str = "",
) -> str:
    """生成正文里的时效说明句。

    ``updated_at`` 现在是**知识库入库时间**（不是官网文档的版本日期）。
    措辞必须说清楚这一点 —— 说成「官网信息更新于 X」会让用户以为官网
    在 X 那天更新过，那是**假陈述**（官网可能早就更新过，只是我们
    最近才入库）。

    ``doc_version`` 是官网文档自己的版本日期（目前只有 LJG 有）。
    有值时两个日期都给出来 —— 用户既知道官网版本，也知道我们的快照时间。
    """
    stamp = str(updated_at or "").strip()
    ver = str(doc_version or "").strip()
    if stamp and ver:
        return f"官网文档版本 {ver}，本条知识入库于 {stamp}。"
    if stamp:
        return f"本条知识入库于 {stamp}，具体以官网最新公示为准。"
    if ver:
        return f"官网文档版本 {ver}，具体以官网最新公示为准。"
    return "本条信息未标注明确更新日期，具体以官网最新公示为准。"


def has_known_date_note(text: str) -> bool:
    """正文是否已标注具体更新日期/版本。"""
    t = str(text or "")
    return any(m in t for m in _KNOWN_DATE_MARKERS)


def contains_strong_claim(text: str) -> bool:
    """是否含「能赶上」类强承诺。"""
    t = str(text or "")
    return any(p.search(t) for p in _STRONG_CLAIM_PATTERNS)


def contains_conflict_siding(text: str) -> bool:
    """是否自行选边（应由 ④ 规则仲裁决定，不该在正文里裁定）。"""
    t = str(text or "")
    return any(p.search(t) for p in _CONFLICT_SIDING_PATTERNS)


# --- GEN 通用规则模式下的「本场专有断言」拦截 ---------------------------
#
# 用全国通用规则回答未整理机场时，我们**没有**该机场的任何数据：
# 航站楼号、柜台号、登机口号、门号、电话号码、营业时间、具体地址
# 一旦出现，一定是模型编的（或从别的机场串来的）。
#
# 模式刻意保守：只匹配「带具体编号」的表述，避免误伤 GEN 正文里
# 本就存在的数字（100Wh、3C 标识、55 公里净空半径等）。
_AIRPORT_SPECIFIC_PATTERNS = (
    # 航站楼：T1 / T2 / 1号航站楼 / 航站楼 A
    re.compile(r"(?<![A-Za-z0-9])T[1-9]\d?(?![0-9])"),
    re.compile(r"\d+\s*号航站楼"),
    re.compile(r"航站楼\s*[A-Z](?![A-Za-z])"),
    # 登机口 / 柜台 / 门
    re.compile(r"登机口\s*[A-Z]?\d+"),
    re.compile(r"值机柜台\s*[A-Z]?\d+"),
    re.compile(r"柜台\s*[A-Z]\d+"),
    re.compile(r"\d+\s*号门"),
    # 电话：400-xxx-xxxx / 021-xxxxxxxx / 8 位以上连号数字（前面有电话类词）
    re.compile(r"(?:400|800)[-\s]?\d{3}[-\s]?\d{4}"),
    re.compile(r"0\d{2,3}[-\s]?\d{7,8}"),
    re.compile(r"(?:电话|热线|拨打|致电)[^。；\n]{0,12}\d{6,}"),
    # 营业/开放时间
    re.compile(r"(?:营业|开放|服务|运营)时间[^。；\n]{0,12}\d{1,2}\s*[:：]\s*\d{2}"),
    re.compile(r"\d{1,2}\s*[:：]\s*\d{2}\s*[-–~至]\s*\d{1,2}\s*[:：]\s*\d{2}"),
    # 具体地址（门牌号）
    re.compile(r"[\u4e00-\u9fa5]{2,}(?:路|街|大道)\s*\d+\s*号"),
)


def contains_airport_specific_claim(text: str) -> bool:
    """正文是否含本场专有断言（航站楼/柜台/登机口/门号/电话/营业时间/地址）。"""
    t = str(text or "")
    return any(p.search(t) for p in _AIRPORT_SPECIFIC_PATTERNS)


def _strip_airport_specific_sentences(text: str) -> str:
    """删掉含本场专有断言的句子（GEN 模式下只能这么保守）。"""
    kept: list[str] = []
    for s in _split_sentences(text):
        if contains_airport_specific_claim(s):
            continue
        kept.append(s)
    return "".join(kept).strip()


def has_attribution(text: str, tier: CommitTier) -> bool:
    """正文是否含该档位要求的出处标注。"""
    t = str(text or "")
    markers = _ATTRIBUTION_MARKERS.get(tier, ())
    return any(m in t for m in markers)


def validate_output(
    text: str,
    *,
    tier: CommitTier,
    has_timestamp: bool = True,
    has_source: bool = True,
    updated_at_unknown: bool = False,
    general_rule: bool = False,
) -> list[str]:
    """输出层校验。返回命中的拦截标签列表（空 = 通过）。

    标签：
      output_no_source          缺出处标注
      output_realtime_no_stamp  实时档缺数据更新时间
      output_strong_claim       出现强承诺（不输出「能赶上」）
      output_conflict_siding    正文自行选边
      output_unknown_date_note  时效未知但未说明「未标注明确更新日期」

    updated_at_unknown=True 时：官方静态信息缺更新日期 → 要求正文带一句说明。
    这**不是拒绝**，是强制补一句（sanitize 会自动补上）。
    """
    body = str(text or "").strip()
    flags: list[str] = []
    if not body:
        return flags

    if not has_source or not has_attribution(body, tier):
        flags.append("output_no_source")
    elif general_rule and "非本机场官方口径" not in body:
        flags.append("output_no_source")
    if tier == "T2_realtime" and not has_timestamp:
        flags.append("output_realtime_no_stamp")
    if tier == "T3_derived" and contains_strong_claim(body):
        flags.append("output_strong_claim")
    if contains_conflict_siding(body):
        flags.append("output_conflict_siding")
    if general_rule and contains_airport_specific_claim(body):
        flags.append("output_general_blocked_specific")
    if (
        updated_at_unknown
        and not has_unknown_date_note(body)
        and not has_known_date_note(body)
    ):
        flags.append("output_unknown_date_note")
    return flags


def enforce_output(
    text: str,
    *,
    tier: CommitTier | None,
    has_timestamp: bool = True,
    has_source: bool = True,
    updated_at_unknown: bool = False,
    require_unknown_date_note: bool = True,
    general_rule: bool = False,
) -> tuple[str, list[str]]:
    """⑤ 统一出口：校验 → 保守修正。返回 (正文, flags)。

    这是**幂等**的：对已合规的正文不会重复追加标注（`has_attribution`
    能认出已追加的措辞），因此 Agent 内部已跑过一次 guard 的路径
    再过一遍是安全的。

    参数：
      tier           该路径的承诺档位。
                    - None 表示该路径**不做档位承诺**（未入库安抚、实时拒答、
                      空正文等），此时只校验「不改正文」，不追加任何标注。
      has_timestamp  T2 实时档是否有数据更新时间。
      has_source     是否允许声称有出处。
      updated_at_unknown  官方静态信息缺更新日期。
      require_unknown_date_note
                    是否强制补「本条信息未标注明确更新日期」这句。
                    默认 True（Agent 1/4 的正式承诺路径需要）。
                    **兜底短事实路径可传 False**：那句免责声明会削弱用户信任，
                    而兜底内容本身已带「以官网为准」标注，出处可追溯。

    T2 特例：实时档缺时间戳时**不补**「（数据更新时间）」这种无意义标注——
    正确做法是改写边界话术，由调用方负责；这里只记 flag 供观测。
    """
    body = str(text or "").strip()
    if not body or tier is None:
        return body, []

    flags = validate_output(
        body,
        tier=tier,
        has_timestamp=has_timestamp,
        has_source=has_source,
        updated_at_unknown=updated_at_unknown,
        general_rule=general_rule,
    )
    if not flags:
        return body, flags

    # T2 无时间戳：调用方已输出边界说明，补标注反而是错的
    if tier == "T2_realtime" and "output_realtime_no_stamp" in flags:
        return body, flags

    # 兜底短事实路径：不要「未标注明确更新日期」那句（削弱信任）
    if not require_unknown_date_note:
        flags = [f for f in flags if f != "output_unknown_date_note"]
        if not flags:
            return body, flags

    # T3 特例：sanitize_output 对 T3 刻意不补出处（正文生成器会自己写
    # 「计算依据：…」）。若正文仍缺，补一句**有意义**的推演口径，
    # 而不是干巴巴的「（计算依据）」。
    # GEN 通用规则不走这条：它的出处是「民航通用规定」，由 sanitize 补。
    if (
        tier == "T3_derived"
        and not general_rule
        and "output_no_source" in flags
    ):
        flags = [f for f in flags if f != "output_no_source"]
        body = f"{body}\n\n（计算依据：官网公开规则与航班时刻推算。）"
        if not flags:
            return body, flags

    body, sflags = sanitize_output(
        body,
        tier=tier,
        updated_at_unknown=updated_at_unknown and require_unknown_date_note,
        general_rule=general_rule,
    )
    return body, list(dict.fromkeys(flags + sflags))


def repair_output(
    text: str,
    *,
    tier: CommitTier | None,
    original: str = "",
    updated_at_unknown: bool = False,
    require_unknown_date_note: bool = True,
) -> tuple[str, list[str]]:
    """⑤ 后置修复：verify 改写正文后，把**丢失的档位标注**还原回去。

    与 `enforce_output` 的区别：
      - `enforce_output` 用于**首次**生成：缺什么补什么，必要时降级删句；
      - `repair_output` 用于**改写后**：正文内容是可信的（模型只做小修），
        丢的只是档位标注。此时**不该删句、也不该降级**，只该把标注补回去，
        而且要用**原始标注原文**（如「（上海浦东国际机场官网信息，以官网为准。）」
        或「数据更新时间：2026-12-04 11:20」），而不是「（以官网为准）」这种
        干巴巴的占位 —— 后者会削弱用户信任，也丢掉机场名等有用信息。

    参数：
      tier        该路径的承诺档位；None = 不做承诺 → 正文不动。
      original    改写前的原文；用于提取被丢失的标注原文。
      updated_at_unknown / require_unknown_date_note  同 enforce_output。
    """
    body = str(text or "").strip()
    src = str(original or "").strip()
    if not body or tier is None:
        return body, []
    if has_attribution(body, tier):
        return body, []

    # 从原文里捞回被丢掉的标注（按档位优先匹配）
    restored = _extract_attribution_from(src, tier)
    if restored:
        return f"{body}\n\n{restored}", ["output_contract_restored"]

    # 原文里也没有 → 走常规补齐（保守）
    return enforce_output(
        body,
        tier=tier,
        updated_at_unknown=updated_at_unknown,
        require_unknown_date_note=require_unknown_date_note,
    )


def _extract_attribution_from(original: str, tier: CommitTier) -> str:
    """从改写前的正文里提取档位标注原文。

    - T2：整行「数据更新时间：xxx」（连同那一行）
    - T1/T4：末尾的括号标注「（…以官网为准…）」整段
    - T3：以「计算依据」开头的段落
    """
    src = str(original or "").strip()
    if not src:
        return ""
    if tier == "T2_realtime":
        line = extract_timestamp_line(src)
        return line
    if tier == "T3_derived":
        m = re.search(r"计算依据[：:].*", src)
        return m.group(0).strip() if m else ""
    # T1 / T4：取末尾括号标注
    # ⚠️ 匹配词要覆盖新措辞「以官网新规为准」（旧措辞「以官网为准」也保留）
    m = re.search(
        r"（[^（）]*(?:以官网新规为准|以官网为准|以现场为准|第三方)[^（）]*）\s*$", src
    )
    if m:
        return m.group(0).strip()
    return ""


def sanitize_output(
    text: str,
    *,
    tier: CommitTier,
    updated_at_unknown: bool = False,
    general_rule: bool = False,
) -> tuple[str, list[str]]:
    """按档位做保守降级：拦截项对应修正。

    - 强承诺 / 选边 → 去掉相关句子，改为边界话术
    - 缺出处 → 追加该档位的标准标注
    - 时效未知 → 追加「本条信息未标注明确更新日期」说明（不删内容）
    - general_rule=True → 删掉本场专有断言句，出处改用通用规则尾注
    """
    body = str(text or "").strip()
    flags: list[str] = []

    if contains_strong_claim(body):
        flags.append("output_strong_claim")
        body = _strip_claim_sentences(body)
    if contains_conflict_siding(body):
        flags.append("output_conflict_siding")
        body = _strip_siding_sentences(body)
    if general_rule and contains_airport_specific_claim(body):
        flags.append("output_general_blocked_specific")
        body = _strip_airport_specific_sentences(body) or body

    if general_rule:
        if "非本机场官方口径" not in body:
            flags.append("output_no_source")
            body = f"{body}\n\n{GENERAL_ATTRIBUTION}"
    elif tier != "T3_derived" and not has_attribution(body, tier):
        flags.append("output_no_source")
        body = f"{body}\n\n（{required_attribution(tier)}）"

    if (
        updated_at_unknown
        and not has_unknown_date_note(body)
        and not has_known_date_note(body)
    ):
        flags.append("output_unknown_date_note")
        body = f"{body}\n\n{UNKNOWN_DATE_NOTE}"

    return body.strip(), flags


def _split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[。！？!?\n])", text)
    return [p for p in parts if p]


def _strip_claim_sentences(text: str) -> str:
    kept: list[str] = []
    for s in _split_sentences(text):
        if contains_strong_claim(s):
            continue
        kept.append(s)
    out = "".join(kept).strip()
    return out or "这部分我暂时无法给出可承诺的结论，建议您以航司官方渠道为准。"


def _strip_siding_sentences(text: str) -> str:
    kept: list[str] = []
    for s in _split_sentences(text):
        if contains_conflict_siding(s):
            continue
        kept.append(s)
    out = "".join(kept).strip()
    return out or text.strip()
