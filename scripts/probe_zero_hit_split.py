"""验证：零命中问句里，业务 vs 闲聊能否靠锚点/方向区分（只读，不改产品代码）。

用法：python scripts/probe_zero_hit_split.py
"""

from __future__ import annotations

from app.graph.anchor import resolve_airport_anchor, resolve_direction
from app.graph.capabilities import capability_scores, primary_capability
from app.graph.datetime_cap import is_datetime_query, is_pure_datetime_query

BUSINESS = [
    "上海机场可以过夜吗",
    "浦东机场可以过夜吗",
    "虹桥机场有睡眠舱吗",
    "双流机场有充电的地方吗",
    "首都机场 T3 怎么去市区",
    "机场可以寄存行李吗",
    "黄花机场晚上还开门吗",
    "白云机场有淋浴间吗",
    "天府机场离市区多远",
    "咸阳机场转机要多久",
    "机场停车一天多少钱",
    "虹桥火车站到虹桥机场怎么走",
    "浦东机场几点停止值机",
    "机场有母婴室吗",
    "宝安机场附近有酒店吗",
    "我在 T2 出发层，饮水机在哪",
    "上海机场可以过夜吗，明天早班机",
    "龙嘉机场能办临时身份证吗",
    "大兴机场有免税店吗",
    "机场轮椅服务怎么申请",
]

CHITCHAT = [
    "1+1等于多少",
    "讲个笑话",
    "随便聊聊",
    "好的谢谢",
    "嗯嗯",
    "唱首歌",
    "今天心情不太好",
    "今天好累",
    "你今年多大了",
    "帮我写一首诗",
    "二进制和十进制有什么区别",
    "我失恋了",
    "推荐一本好看的书",
    "你好呀",
    "在吗",
    "晚安",
    "你觉得人工智能会取代人类吗",
    "给我讲个睡前故事",
    "1 加 1 等于几",
    "为什么天是蓝的",
]


def _probe(q: str) -> dict:
    scores = capability_scores(q)
    primary = primary_capability(q)
    anchor = resolve_airport_anchor(q)
    direction, _ = resolve_direction(q, "")
    dt = is_datetime_query(q)
    dt_pure = is_pure_datetime_query(q, other_caps=list(scores))
    return {
        "scores": scores,
        "primary": primary,
        "anchor": f"{anchor.type}:{anchor.id}" if anchor.type != "none" else "none",
        "explicit": anchor.explicit if anchor.type != "none" else False,
        "direction": direction or "-",
        "datetime": dt,
        "dt_pure": dt_pure,
    }


def _fmt(q: str, r: dict) -> str:
    return (
        f"{q!r:<34} scores={str(r['scores']):<34} primary={r['primary'] or '-':<20} "
        f"anchor={r['anchor']:<12} explicit={str(r['explicit']):<5} "
        f"dir={r['direction']:<10} dt={r['datetime']}/{r['dt_pure']}"
    )


def main() -> None:
    print("=" * 40, "BUSINESS", "=" * 40)
    for q in BUSINESS:
        print(_fmt(q, _probe(q)))
    print("=" * 40, "CHITCHAT", "=" * 40)
    for q in CHITCHAT:
        print(_fmt(q, _probe(q)))


if __name__ == "__main__":
    main()
