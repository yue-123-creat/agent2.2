"""三亚(SYX) / 甘孜康定(KGT) / 西宁曹家堡(XNN) 指引：切块入库 + 结构化编号。

来源（Projects 根目录 docx → data/knowledge/_*_raw.txt）：
  - 三亚凤凰国际机场官网信息汇编-1111.docx        → _syx_01_raw.txt
  - 甘孜康定机场旅客服务信息汇编2.docx            → _kgt_01_raw.txt
  - 西宁曹家堡国际机场旅客服务信息汇编2.docx      → _xnn_01_raw.txt

**切分策略：按章节语义分分类，不按行号**
----
已有 5 个机场（LJG/WNZ/LYA/PVG/JHG）的 ingest 脚本用「起止标题」硬切原文。
这三个新文档的章节名与它们**同构但不完全一致**（比如 SYX 用
「乘机指南 / 旅客服务 / 贵宾服务 / 机场设施 / 延伸服务 / 服务承诺」，
KGT/XNN 用「一、机场概况 / 二、乘机指引 / 旅客服务 / 四、贵宾、货运与商业服务 …」），
硬编码行号很脆。

所以这里按**章节标题的关键字**映射到官方 7 分类：

    navigation  乘机指引 / 乘机指南 / 乘机业务 / 机场地图 / 楼内指引
    checkin     值机服务 / 值机 / 安检服务 / 特殊旅客 / 首乘服务 / 国际通关
    transport   机场交通 / 交通换乘 / 机场巴士 / 自驾 / 停车
    facility    机场设施 / 便民设施 / 延伸服务 / 母婴 / 休息区
    lounge      贵宾服务 / 贵宾 / 商业服务 / 免税店 / 餐饮
    emergency   异常与保障 / 应急 / 延误 / 失物
    policy      机场规定 / 净空 / 禁飞 / 携带规定

章节内再按 `split_with_overlap` 细切，块编号沿用规范 `chunk_{CODE}_{topic}_{nn}`
（分类内独立计数），payload 带 airport_code + topic → 检索侧可硬过滤。

用法:
    python scripts/ingest_airport_rag_new.py --dry-run
    python scripts/ingest_airport_rag_new.py --airports SYX,KGT,XNN
    python scripts/ingest_airport_rag_new.py --airports SYX --pg-only
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import get_settings
from app.rag.aviation_chunk_id import aviation_chunk_id
from app.rag.chunking import TextChunk, split_with_overlap

# --- 机场清单 -------------------------------------------------------------

AIRPORTS: dict[str, dict[str, str]] = {
    "SYX": {
        "slug": "syx",
        "city": "三亚",
        "spot": "三亚凤凰国际机场",
        "raw": "_syx_01_raw.txt",
    },
    "KGT": {
        "slug": "kgt",
        "city": "甘孜康定",
        "spot": "甘孜康定机场",
        "raw": "_kgt_01_raw.txt",
    },
    "XNN": {
        "slug": "xnn",
        "city": "西宁",
        "spot": "西宁曹家堡国际机场",
        "raw": "_xnn_01_raw.txt",
    },
}

RAW_DIR = ROOT / "data" / "knowledge"

# 分类顺序（决定 chunk 编号的分类序；与已有机场一致）
CAT_ORDER: tuple[str, ...] = (
    "transport",
    "navigation",
    "checkin",
    "facility",
    "lounge",
    "emergency",
    "policy",
)

# --- 章节 → 分类 的关键字映射 --------------------------------------------
# 一个章节可命中多个分类（如「特殊旅客」既属 checkin 也含 facility 语义），
# 这里按**顺序**取第一个命中的分类作为该章节的主归属。
CAT_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "transport",
        (
            "机场交通",
            "交通换乘",
            "地面交通",
            "机场巴士",
            "公共交通",
            "自驾",
            "停车",
            "出租车",
            "网约车",
            "轨道交通",
            "磁浮",
        ),
    ),
    (
        "navigation",
        (
            "乘机指引",
            "乘机指南",
            "乘机业务",
            "乘机流程",
            "乘机手续",
            "机场地图",
            "楼内指引",
            "指引",
            "问询",
        ),
    ),
    (
        "checkin",
        (
            "值机服务",
            "值机",
            "安检服务",
            "安检",
            "安全检查",
            "特殊旅客",
            "首乘服务",
            "国际通关",
            "行李服务",
            "行李",
            "托运",
            "登机",
        ),
    ),
    (
        "facility",
        (
            "机场设施",
            "便民设施",
            "延伸服务",
            "母婴",
            "休息区",
            "无障碍",
            "轮椅",
            "寄存",
            "设施",
        ),
    ),
    (
        "lounge",
        (
            "贵宾服务",
            "贵宾",
            "商业服务",
            "免税店",
            "餐饮",
            "航站楼商铺",
            "综合体",
            "贵宾与商业",
            "玩转机场",
            "机场酒店",
        ),
    ),
    (
        "emergency",
        (
            "异常与保障",
            "应急",
            "保障",
            "延误",
            "失物",
            "异常",
            "投诉",
            "货运服务",
            "货运",
        ),
    ),
    (
        "policy",
        (
            "机场规定",
            "规定",
            "净空",
            "禁飞",
            "携带",
            "安检规定",
            "服务承诺",
            "锐器",
            "钝器",
            "液态",
            "限制物品",
            "其他",
        ),
    ),
)

# 文档元信息章节：不该进向量库（只是出处链接，没有可回答的事实）
SKIP_KEYWORDS = (
    "信息来源与核验网址",
    "信息来源",
    "核验网址",
    "参考来源",
    "资料来源",
)

# 「机场概况」类文档里的子章节（设计参数、运营情况、航站楼布局等）→ navigation
_OVERVIEW_KEYWORDS = (
    "机场概况",
    "机场概览",
    "基本情况",
    "简介",
    "建设规划",
    "硬件设施",
    "设计参数",
    "运营与航班",
    "运营情况",
    "楼层与功能布局",
    "航站楼分区与楼层布局",
    "开放时间与联系渠道",
    "航空观景",
    "价值意义",
    "所获荣誉",
    "航线航点",
    "生产数据",
    "联系方式",
)


# 容器章节：本身不承载内容，内容在其下的二级子章节里。
# 这类章节标题不参与分类，只作为「上下文前缀」传给子章节。
CONTAINER_KEYWORDS = (
    "乘机指南",
    "乘机指引",
    "乘机业务",
    "旅客服务",
    "机场概况",
    "机场概览",
    "贵宾、货运与商业服务",
    "机场设施与延伸服务",
    "机场交通",
    "交通换乘",
    "服务承诺",
    "机场设施",
)

def _is_container(title: str) -> bool:
    """该章节是否为「容器章节」（内容在子章节里）。"""
    t = str(title or "").strip()
    if not t:
        return False
    return any(k in t for k in CONTAINER_KEYWORDS)


def classify_section(title: str, context: str = "") -> str | None:
    """章节标题 → 官方分类。无法判定返回 None（跳过该章节）。

    context 是所属容器章节的标题。用于解决「国内出发 / 国际出发」这类
    本身不含分类关键词、但语义由容器决定的小节：
        「乘机指南」>「国内出发」 → navigation
        「旅客服务」>「值机服务」 → checkin
    """
    t = str(title or "").strip()
    if not t:
        return None
    # 元信息章节：跳过，不入库
    if any(k in t for k in SKIP_KEYWORDS):
        return None
    # 概况类
    if any(k in t for k in _OVERVIEW_KEYWORDS):
        return "navigation"
    for cat, keys in CAT_KEYWORDS:
        if any(k in t for k in keys):
            return cat
    # 标题本身判不出 → 看容器上下文
    ctx = str(context or "").strip()
    if ctx:
        for cat, keys in CAT_KEYWORDS:
            if any(k in ctx for k in keys):
                return cat
    return None


# --- 解析原文为「章节」结构 -------------------------------------------------

_HEAD_RE = re.compile(r"^(#{1,6})\s+(.*)$")


def parse_sections(text: str) -> list[tuple[int, str, str, str]]:
    """把提取后的 txt 解析成 [(level, title, body, context)]。

    层级规则：
      - `#`    一级章节（换机场时换章）
      - `##`   二级章节（分类归属的基本单位）
      - `###`  三级及以下 → 并入所属二级章节

    context = 所属容器章节的标题（用于「乘机指南」这种只含子章节的容器）。
    容器章节自身**不产出条目**，其内容由子章节承担。
    """
    sections: list[tuple[int, str, str, str]] = []
    cur_level = 0
    cur_title = ""
    cur_body: list[str] = []
    ctx = ""  # 当前容器章节标题
    ctx_body: list[str] = []  # 容器章节自身的正文（被子章节继承）

    def flush() -> None:
        nonlocal cur_title, cur_body
        if cur_title:
            sections.append((cur_level, cur_title, "\n".join(cur_body).strip(), ctx))
        cur_title = ""
        cur_body = []

    for line in text.splitlines():
        m = _HEAD_RE.match(line)
        if m:
            lvl = len(m.group(1))
            title = m.group(2).strip()
            if lvl <= 2:
                flush()
                if lvl == 1:
                    # 一级章节：可能是容器（「旅客服务」），也可能直接是内容章
                    if _is_container(title):
                        ctx = title
                        ctx_body = []
                        cur_level = 0
                        cur_title = ""
                        cur_body = []
                    else:
                        ctx = ""
                        ctx_body = []
                        cur_level = lvl
                        cur_title = title
                        cur_body = []
                else:
                    cur_level = lvl
                    cur_title = title
                    # 二级若是容器，其正文留给子章节继承
                    if _is_container(title):
                        ctx = title
                        ctx_body = []
                        cur_body = []
                    else:
                        # 非容器二级：继承上层容器的正文
                        if ctx_body:
                            cur_body = list(ctx_body)
                            ctx_body = []
            else:
                # 三级标题：作为独立小节并入当前二级章节的 body
                if cur_title:
                    cur_body.append(f"\n### {title}")
            continue
        if cur_title:
            cur_body.append(line)
        elif ctx:
            # 容器章节的正文：暂存，等子章节出现时继承
            ctx_body.append(line)
    flush()

    # 容器章节若有正文但没有子章节 → 作为独立一条（用容器自身分类）
    if ctx and ctx_body:
        body = "\n".join(ctx_body).strip()
        if body:
            cat = classify_section(ctx)
            if cat:
                sections.append((1, ctx, body, ""))
    return sections


def build_category_texts(text: str) -> tuple[dict[str, str], dict[str, int]]:
    """把章节按分类聚合成可检索正文。

    返回 (cat_texts, stat)：
      cat_texts[cat] = 该分类下所有章节拼成的正文
      stat[cat]     = 该分类命中了几个章节（便于诊断）

    容器章节（如「乘机指南」）本身不产内容，但它的子章节会带上容器名做上下文，
    这样「国内出发 / 国际出发」这类子标题才能落到 navigation。
    """
    sections = parse_sections(text)
    buckets: dict[str, list[str]] = defaultdict(list)
    stat: dict[str, int] = defaultdict(int)

    for lvl, title, body, ctx in sections:
        cat = classify_section(title, ctx)
        if not cat:
            continue
        stat[cat] += 1
        head = "#" * max(lvl, 1)
        piece = f"{head} {title}"
        if body:
            piece += "\n" + body
        buckets[cat].append(piece)

    cat_texts = {cat: "\n\n".join(parts).strip() for cat, parts in buckets.items()}
    return cat_texts, dict(stat)


def build_fine_chunks(
    *,
    slug: str,
    airport_code: str,
    city: str,
    spot: str,
    cat_order: list[str],
    cat_texts: dict[str, str],
    size: int,
    overlap: int,
) -> tuple[list[TextChunk], dict[str, list[str]]]:
    """按分类细切，生成结构化编号 `chunk_{CODE}_{topic}_{nn}`（分类内计数）。"""
    chunks: list[TextChunk] = []
    by_cat: dict[str, list[str]] = defaultdict(list)
    for cat in cat_order:
        text = (cat_texts.get(cat) or "").strip()
        if not text:
            continue
        cat_seq = 0
        for piece in split_with_overlap(text, size=size, overlap=overlap):
            cat_seq += 1
            cid = aviation_chunk_id(airport_code, cat, cat_seq)
            chunks.append(
                TextChunk(
                    chunk_id=cid,
                    place_slug=slug,
                    topic=cat,
                    seq=cat_seq,
                    text=piece,
                    spot_name=spot,
                    city=city,
                    kb_id=airport_code,
                )
            )
            by_cat[cat].append(cid)
    return chunks, dict(by_cat)


def delete_airport_points(airport_code: str) -> int:
    from qdrant_client.http import models as qm

    from app.rag.collections import (
        AVIATION_COLLECTION,
        ensure_collections,
        get_qdrant_client,
    )

    s = get_settings()
    ensure_collections(s)
    client = get_qdrant_client(s)
    coll = (s.qdrant_aviation_collection or AVIATION_COLLECTION).strip() or AVIATION_COLLECTION
    code = airport_code.strip().upper()
    flt = qm.Filter(
        must=[qm.FieldCondition(key="airport_code", match=qm.MatchValue(value=code))]
    )
    ids: list = []
    offset = None
    while True:
        points, next_offset = client.scroll(
            collection_name=coll,
            scroll_filter=flt,
            limit=200,
            offset=offset,
            with_payload=False,
            with_vectors=False,
        )
        ids.extend(p.id for p in points)
        if next_offset is None:
            break
        offset = next_offset
    if ids:
        client.delete(
            collection_name=coll,
            points_selector=qm.PointIdsList(points=ids),
        )
    return len(ids)


def update_postgres(airport_code: str, chunk_ids_by_cat: dict[str, list[str]]) -> int:
    import psycopg

    s = get_settings()
    n = 0
    with psycopg.connect(s.database_url) as conn:
        for cat, ids in chunk_ids_by_cat.items():
            rag = json.dumps({"guide_chunk_ids": ids}, ensure_ascii=False)
            cur = conn.execute(
                """
                UPDATE airport_services
                SET rag_links = %s::jsonb
                WHERE airport_code = %s AND service_category = %s
                """,
                (rag, airport_code, cat),
            )
            n += cur.rowcount or 0
        conn.commit()
    return n


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--airports", default="SYX,KGT,XNN")
    ap.add_argument("--pg-only", action="store_true")
    ap.add_argument("--qdrant-only", action="store_true")
    args = ap.parse_args()

    s = get_settings()
    size = int(s.rag_chunk_size or 512)
    overlap = int(s.rag_chunk_overlap or 64)
    want = [x.strip().upper() for x in args.airports.split(",") if x.strip()]

    print(f"chunk size={size} overlap={overlap}")
    for code in want:
        meta = AIRPORTS.get(code)
        if not meta:
            print(f"  !! unknown airport {code}")
            continue
        raw_path = RAW_DIR / meta["raw"]
        if not raw_path.is_file():
            print(f"  !! missing {raw_path}（先跑 docx_to_text.py）")
            continue

        text = raw_path.read_text(encoding="utf-8")
        cat_texts, stat = build_category_texts(text)
        chunks, by_cat = build_fine_chunks(
            slug=meta["slug"],
            airport_code=code,
            city=meta["city"],
            spot=meta["spot"],
            cat_order=list(CAT_ORDER),
            cat_texts=cat_texts,
            size=size,
            overlap=overlap,
        )

        print(f"\n{code} {meta['spot']}: {len(chunks)} chunks")
        for cat in CAT_ORDER:
            ids = by_cat.get(cat) or []
            print(
                f"  {cat:<10} sections={stat.get(cat, 0):<3} "
                f"src={len(cat_texts.get(cat) or ''):<6} -> {len(ids)} chunks"
            )
        unassigned = [
            (lvl, t)
            for lvl, t, _b, c in parse_sections(text)
            if not classify_section(t, c)
        ]
        if unassigned:
            print(f"  跳过章节 {len(unassigned)} 个（未归类/元信息）:")
            for lvl, t in unassigned[:12]:
                print(f"    {'#' * lvl} {t}")

        if args.dry_run:
            preview = ROOT / "data" / "knowledge" / "_airport_chunk_preview_fine" / meta["slug"]
            preview.mkdir(parents=True, exist_ok=True)
            for c in chunks:
                (preview / f"{c.chunk_id}.txt").write_text(c.text, encoding="utf-8")
            print(f"  preview: {preview}")
            print(f"  rag_links: {json.dumps(by_cat, ensure_ascii=False)}")
            continue

        if not args.pg_only:
            from app.rag.upsert import upsert_aviation_chunks

            deleted = delete_airport_points(code)
            print(f"  deleted old points: {deleted}")
            stats = upsert_aviation_chunks(chunks, airport_code=code, batch_size=8)
            print(f"  qdrant: {stats}")

        if not args.qdrant_only:
            n = update_postgres(code, by_cat)
            print(f"  postgres updated rows: {n}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
