"""把 docs/general-aviation-rules.md 转成可入库的 GEN 通用规则块。

口径（与 docs/general-aviation-rules.md 一致）：
  - airport_code = "GEN"（独立数据集，不是机场实体，不写 airport_kb）
  - topic 只取 policy / emergency
  - chunk_id 沿用 chunk_{CODE}_{topic}_{nn}，由文档小节标题给出
  - scope=national 写入 payload.tags（schema 变更前先用 tags 承载）

用法:
  python scripts/ingest_general_aviation_rules.py --dry-run
  python scripts/ingest_general_aviation_rules.py
  python scripts/ingest_general_aviation_rules.py --replace   # 先删旧 GEN 点再灌
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DOC = ROOT / "docs" / "general-aviation-rules.md"

GEN_CODE = "GEN"
ALLOWED_TOPICS = ("policy", "emergency")

# ### `chunk_GEN_policy_01` · 充电宝
_ENTRY_RE = re.compile(
    r"^###\s+`(?P<cid>chunk_GEN_(?P<topic>[a-z_]+)_(?P<nn>\d{2,}))`\s*[·・]\s*(?P<title>.+?)\s*$"
)


def parse_doc(path: Path = DOC) -> list[dict[str, str]]:
    """按小节标题切块：每条从 `### chunk_...` 到下一个 `###` / `---` / `##`。"""
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    entries: list[dict[str, str]] = []
    cur: dict[str, str] | None = None
    body: list[str] = []

    def flush() -> None:
        nonlocal cur, body
        if cur is None:
            return
        chunk = "\n".join(body).strip()
        # 去掉尾部分隔线
        chunk = re.sub(r"\n*-{3,}\s*$", "", chunk).strip()
        cur["text"] = chunk
        entries.append(cur)
        cur = None
        body = []

    for line in lines:
        m = _ENTRY_RE.match(line)
        if m:
            flush()
            topic = m.group("topic")
            cur = {
                "chunk_id": m.group("cid"),
                "topic": topic,
                "title": m.group("title"),
            }
            body = []
            continue
        if cur is None:
            continue
        if line.startswith("## ") or line.startswith("# "):
            flush()
            continue
        body.append(line)
    flush()

    bad = [e["chunk_id"] for e in entries if e["topic"] not in ALLOWED_TOPICS]
    if bad:
        raise SystemExit(f"unexpected topic in {bad} (only {ALLOWED_TOPICS})")
    seen: set[str] = set()
    for e in entries:
        if e["chunk_id"] in seen:
            raise SystemExit(f"duplicate chunk_id: {e['chunk_id']}")
        seen.add(e["chunk_id"])
        if not e["text"]:
            raise SystemExit(f"empty chunk: {e['chunk_id']}")
    return entries


def build_chunks(entries: list[dict[str, str]]):
    from app.rag.chunking import TextChunk

    out: list[TextChunk] = []
    for e in entries:
        seq = int(e["chunk_id"].rsplit("_", 1)[1])
        out.append(
            TextChunk(
                chunk_id=e["chunk_id"],
                place_slug="general",
                topic=e["topic"],
                seq=seq,
                text=f"{e['title']}\n\n{e['text']}",
                spot_name="民航通用规定",
                city="全国",
                kb_id=GEN_CODE,
                tags=("scope:national",),
            )
        )
    return out


def delete_gen_points() -> int:
    from qdrant_client.http import models as qm

    from app.config import get_settings
    from app.rag.collections import AVIATION_COLLECTION, ensure_collections, get_qdrant_client

    s = get_settings()
    ensure_collections(s)
    client = get_qdrant_client(s)
    coll = (s.qdrant_aviation_collection or AVIATION_COLLECTION).strip() or AVIATION_COLLECTION
    flt = qm.Filter(
        must=[qm.FieldCondition(key="airport_code", match=qm.MatchValue(value=GEN_CODE))]
    )
    ids = []
    points, offset = client.scroll(
        collection_name=coll, scroll_filter=flt, limit=200,
        with_payload=False, with_vectors=False,
    )
    ids.extend(p.id for p in points)
    while offset is not None:
        points, offset = client.scroll(
            collection_name=coll, scroll_filter=flt, limit=200, offset=offset,
            with_payload=False, with_vectors=False,
        )
        ids.extend(p.id for p in points)
    if ids:
        client.delete(collection_name=coll, points_selector=qm.PointIdsList(points=ids))
    return len(ids)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--replace", action="store_true", help="先删 GEN 旧点再灌")
    ap.add_argument("--doc", default=str(DOC))
    ap.add_argument(
        "--export",
        default="",
        help="导出 JSONL 数据文件（不写 Qdrant），如 data/general_aviation_rules_chunks.jsonl",
    )
    args = ap.parse_args()

    entries = parse_doc(Path(args.doc))
    chunks = build_chunks(entries)

    print(f"doc: {args.doc}")
    print(f"entries: {len(entries)}  (policy={sum(e['topic'] == 'policy' for e in entries)}, "
          f"emergency={sum(e['topic'] == 'emergency' for e in entries)})")
    for c in chunks:
        print(f"  {c.chunk_id:28s} topic={c.topic:9s} chars={len(c.text):4d}  {c.text.splitlines()[0]}")

    if args.dry_run:
        return 0

    if args.export:
        import json

        out = Path(args.export)
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", encoding="utf-8") as fh:
            for c in chunks:
                fh.write(
                    json.dumps(
                        {
                            "chunk_id": c.chunk_id,
                            "text": c.text,
                            "topic": c.topic,
                            "seq": c.seq,
                            "airport_code": GEN_CODE,
                            "kb_id": GEN_CODE,
                            "place_slug": c.place_slug,
                            "spot_name": c.spot_name,
                            "city": c.city,
                            "domain": "aviation",
                            "tags": list(c.tags),
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
        print(f"exported {len(chunks)} chunks -> {out}")
        return 0

    if args.replace:
        n = delete_gen_points()
        print(f"deleted GEN points: {n}")

    from app.rag.upsert import upsert_aviation_chunks

    stats = upsert_aviation_chunks(chunks, airport_code=GEN_CODE, batch_size=8)
    print(f"upsert: {stats}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
