"""洛阳北郊机场（LYA）RAG 灌库：按分类切原文。

分类映射（从现有点位反推）：
    navigation  ← 一、机场概览 / 二、乘机指引
    checkin     ← 值机服务 / 安检服务 / 行李服务 / 海关边检
    transport   ← 五、机场交通（巴士/公交/出租/网约/停车）
    facility    ← 四、机场设施（延伸服务/休息区/餐饮等）
    lounge      ← 贵宾休息室 / 餐饮商业
    emergency   ← 应急与保障
    policy      ← 机场规定 / 净空

原文：data/knowledge/_lya_airport_raw.txt（章节用中文序号，与其他机场不同）
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "knowledge" / "_lya_airport_raw.txt"

CITY = "洛阳"
SPOT = "洛阳北郊机场"
CODE = "LYA"

# 分类 → 原文里包含该分类关键词的行（大小写不敏感的关键词列表）
CAT_RULES: dict[str, tuple[str, ...]] = {
    "navigation": (
        "一、机场概览",
        "二、乘机指引",
        "机场概览",
        "乘机指引",
        "国内出发",
        "国际出发",
        "国内到达",
        "国际到达",
        "机场地图",
        "值机柜台",
        "登机口",
        "航站楼",
    ),
    "checkin": (
        "值机服务",
        "安检服务",
        "行李服务",
        "海关",
        "边检",
        "检验检疫",
        "值机手续",
        "托运",
        "行李提取",
        "行李转盘",
        "身份证",
        "特殊旅客",
        "人工值机",
        "自助值机",
        "值机手续",
        "值机柜台",
        "值机时间",
        "托运",
        "行李提取",
        "行李转盘",
        "行李打包",
        "行李寄存",
        "身份证",
        "海关",
        "边检",
        "检验检疫",
        "国际通关",
        "通关",
    ),
    "transport": (
        "五、机场交通",
        "机场交通",
        "机场巴士",
        "公交",
        "出租",
        "网约",
        "停车",
        "轨道交通",
        "地铁",
        "机场周边交通",
        "摆渡",
        "高铁动车",
        "机场大巴",
    ),
    "facility": (
        "四、机场设施",
        "机场设施",
        "延伸服务",
        "便民设施",
        "休息区",
        "母婴室",
        "洗手间",
        "卫生间",
        "饮水",
        "医疗",
        "轮椅",
        "无障碍",
        "储物",
        "充电",
        "首乘服务",
        "机场问询",
        "问询",
        "失物认领",
        "失物招领",
        "服务台",
    ),
    "lounge": (
        "贵宾",
        "休息室",
        "头等舱",
        "公务舱",
        "贵宾室",
        "机场酒店",
    ),
    "emergency": (
        "应急",
        "急救",
        "医疗急救",
        "航班延误",
        "不正常",
        "消防",
        "报警",
        "投诉",
        "服务与投诉",
        "服务质量",
        "意见反馈",
    ),
    "policy": (
        "净空",
        "禁止携带",
        "管制物品",
        "限制物品",
        "安检规定",
        "锂电池",
        "打火机",
        "人工值机",
        "值机手续",
    ),
    # 商业/零售/餐饮/免税/特产（最终并入 lounge —— DB 无 commercial 类）
    "commercial": (
        "商业",
        "免税",
        "零售",
        "餐饮",
        "特产",
        "便利店",
        "商铺",
        "机场综合",
        "机场综合体",
        "玩转机场",
    ),
}

# 中间分类 → 最终 service_category（DB 只有 7 类）
CAT_ALIAS: dict[str, str] = {
    "commercial": "lounge",
}

# 章节标题行（整行匹配，视为标题而非内容）
_HEADING_RE = re.compile(
    r"^(?:[一二三四五六七八九十]+、|\(?[一二三四五六七八九十]+\)|"
    r"\d+\.\s*[^：:]{2,20}$|机场概览|乘机指引|旅客服务|"
    r"机场设施|机场交通|机场服务|政策|规定)"
)


def _body_text(raw: str) -> str:
    """去掉文档头部（标题行），保留正文。"""
    lines = raw.splitlines()
    for i, ln in enumerate(lines):
        s = ln.strip()
        if s and i >= 1:
            return "\n".join(lines[i:])
    return raw


def _extract(body: str, start: str, end: str | None = None) -> str:
    """取 start 到 end（不含）之间的正文。"""
    s = body.find(start)
    if s < 0:
        return ""
    if end:
        e = body.find(end, s + len(start))
        if e < 0:
            e = len(body)
    else:
        e = len(body)
    return body[s:e].strip()


def build_category_texts(raw: str) -> dict[str, str]:
    """按 CAT_RULES 关键词把原文行归入各分类。

    - 一行可能命中多个分类 → 复制到各分类（保证召回覆盖）
    - commercial 通过 CAT_ALIAS 并入 lounge
    - 未归类行归入 emergency（兜底，避免丢失事实）
    """
    body = _body_text(raw)
    buckets: dict[str, list[str]] = {c: [] for c in CAT_RULES}
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        matched = False
        for cat, keywords in CAT_RULES.items():
            if any(k in line for k in keywords):
                buckets[cat].append(line)
                matched = True
        if not matched:
            buckets["emergency"].append(line)

    out: dict[str, list[str]] = {}
    for cat, lines in buckets.items():
        target = CAT_ALIAS.get(cat, cat)
        out.setdefault(target, []).extend(lines)
    return {c: "\n".join(v).strip() for c, v in out.items() if v}


def main() -> int:
    if not RAW.is_file():
        raise SystemExit(f"missing {RAW}")
    raw = RAW.read_text(encoding="utf-8")
    texts = build_category_texts(raw)
    for cat, text in texts.items():
        print(f"{cat:<12} {len(text):>6} chars")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
