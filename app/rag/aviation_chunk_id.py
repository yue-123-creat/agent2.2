"""Aviation RAG 块编号规范（结构化）。

**为什么改**：旧编号 `chunk_{slug}_{nn}_{topic}` 的 seq 是**跨分类全局递增**，
且 topic 拼在末尾，导致：

1. **锚定粒度太粗**：一个 category 的 guide_chunk_ids 动辄 5–14 个长字符串，
   每次请求都要带一长串 MatchAny。
2. **编号不可读**：`chunk_ljg_32_lounge` 里的 32 是全局序号，
   要知道它属于哪类必须看尾部；`chunk_pvg_01_transport` 和
   `chunk_ljg_01_transport` 只差机场码，肉眼难分辨归属。
3. **无法硬过滤**：payload 里的 `topic` 没建索引，只能靠 chunk_id 字符串匹配。

**新方案**：`chunk_{CODE}_{topic}_{nn}`
   - `{CODE}`  机场 IATA 三字码（大写，如 LJG / PVG）
   - `{topic}` 服务分类（checkin / transport / lounge / ...）
   - `{nn}`    **该机场该分类内**的序号（两位，从 01 开始）

好处：
   - 分类独立编号 → 块数上限即该分类块数，一眼看出粒度
   - payload 里同时存 `airport_code` + `topic` + `chunk_id`，
     三个都是短值，可做 payload 硬过滤（airport_code + topic 双条件）
   - 编号可解析：`chunk_pvg_07_transport` → airport=PVG, topic=transport

**兼容性**：新编号与旧编号不同 → point_id（uuid5）也不同 → 灌库时需
先删除该机场的旧点位（`delete_airport_points` 已有此逻辑），否则会残留。
"""

from __future__ import annotations

import re

# 航空域的服务分类（与 airport_services.service_category 对齐）
AVIATION_TOPICS: tuple[str, ...] = (
    "transport",
    "navigation",
    "checkin",
    "facility",
    "lounge",
    "emergency",
    "policy",
)

# chunk_{CODE}_{topic}_{nn}
_AVIATION_CHUNK_RE = re.compile(
    r"^chunk_(?P<code>[A-Z]{3})_(?P<topic>[a-z_]+)_(?P<nn>\d{2,})$"
)

# 旧格式：chunk_{slug}_{nn}_{topic}
_LEGACY_CHUNK_RE = re.compile(
    r"^chunk_(?P<slug>[a-z0-9]+)_(?P<nn>\d{2})_(?P<topic>[a-z_]+)$"
)


def aviation_chunk_id(airport_code: str, topic: str, seq: int) -> str:
    """生成结构化块编号：`chunk_{CODE}_{topic}_{nn}`。

    seq 从 1 开始，输出两位（超过 99 自然扩展）。
    """
    code = (airport_code or "").strip().upper()
    if len(code) != 3 or not code.isalpha():
        raise ValueError(f"bad airport_code: {airport_code!r}")
    tp = (topic or "").strip().lower()
    if not tp or not re.fullmatch(r"[a-z_]+", tp):
        raise ValueError(f"bad topic: {topic!r}")
    n = int(seq)
    if n < 1:
        raise ValueError(f"bad seq: {seq}")
    return f"chunk_{code}_{tp}_{n:02d}"


def parse_aviation_chunk_id(chunk_id: str) -> dict[str, str | int] | None:
    """解析结构化块编号。新格式返回字典；旧格式/非法返回 None。"""
    m = _AVIATION_CHUNK_RE.match((chunk_id or "").strip())
    if not m:
        return None
    return {
        "airport_code": m.group("code"),
        "topic": m.group("topic"),
        "seq": int(m.group("nn")),
    }


def is_legacy_chunk_id(chunk_id: str) -> bool:
    """是否为旧格式编号（灌库前需要清理）。"""
    return bool(_LEGACY_CHUNK_RE.match((chunk_id or "").strip()))


def legacy_slug_to_code(slug: str) -> str:
    """旧 slug → 机场三字码。slug 一般就是小写三字码。"""
    s = (slug or "").strip().lower()
    return s.upper() if len(s) == 3 and s.isalpha() else s.upper()
