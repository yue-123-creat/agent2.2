"""对比开启/关闭 rerank 的命中顺序与 MRR、nDCG、p95 延迟。

用法（在 agent2.2 根目录）:
  python scripts/eval_rag_rerank.py
  python scripts/eval_rag_rerank.py --cases data/eval/rag_rerank_cases.json
  python scripts/eval_rag_rerank.py --offline-metrics-only

说明:
  - 默认对每条 case 各跑一遍 rerank=off / on，打印 top 命中与指标汇总。
  - relevant_chunk_ids 为空时，用 relevant_keywords 弱监督：命中文本含关键词计为相关。
  - 需本机 Qdrant + DASHSCOPE_API_KEY；离线模式只校验 metrics 公式。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Settings, get_settings
from app.rag.metrics import mean_ndcg_at_k, mean_reciprocal_rank, p95_latency_ms
from app.rag.search import RagHit, search_aviation_rag, search_travel_rag


def _with_rerank(settings: Settings, enabled: bool) -> Settings:
    return settings.model_copy(update={"rag_rerank_enabled": enabled})


def _load_cases(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    cases = data.get("cases") if isinstance(data, dict) else data
    if not isinstance(cases, list):
        raise SystemExit("cases must be a list")
    return [c for c in cases if isinstance(c, dict)]


def _ids_of(hits: list[RagHit]) -> list[str]:
    return [h.chunk_id for h in hits if h.chunk_id]


def _weak_relevant_ids(hits: list[RagHit], keywords: list[str]) -> list[str]:
    kws = [k for k in keywords if str(k).strip()]
    if not kws:
        return []
    out: list[str] = []
    for h in hits:
        blob = f"{h.text}\n{h.payload.get('note') or ''}"
        if any(k in blob for k in kws):
            if h.chunk_id:
                out.append(h.chunk_id)
    return out


def _run_one(
    case: dict[str, Any],
    *,
    settings: Settings,
) -> dict[str, Any]:
    q = str(case.get("query") or "").strip()
    domain = str(case.get("domain") or "aviation").lower()
    ids = [str(x) for x in (case.get("guide_chunk_ids") or []) if str(x).strip()]
    t0 = time.perf_counter()
    if domain == "travel":
        res = search_travel_rag(
            q,
            guide_chunk_ids=ids or None,
            city=str(case.get("city") or ""),
            spot_name=str(case.get("spot_name") or ""),
            settings=settings,
        )
    else:
        res = search_aviation_rag(
            q,
            guide_chunk_ids=ids or None,
            airport_code=str(case.get("airport_code") or ""),
            settings=settings,
        )
    wall_ms = (time.perf_counter() - t0) * 1000.0
    ranked = _ids_of(list(res.hits or []))
    gold = [str(x) for x in (case.get("relevant_chunk_ids") or []) if str(x).strip()]
    if not gold:
        # 弱监督：在更大候选语义下，用关键词标相关；此处用本轮 hits 近似
        gold = _weak_relevant_ids(list(res.hits or []), list(case.get("relevant_keywords") or []))
    return {
        "id": case.get("id"),
        "query": q,
        "style": case.get("style"),
        "mode": res.mode,
        "ranked_ids": ranked,
        "gold_ids": gold,
        "top_preview": [
            {
                "chunk_id": h.chunk_id,
                "score": round(float(h.score), 4),
                "text": (h.text or "")[:80],
                "note": str((h.payload or {}).get("note") or "")[:40],
            }
            for h in (res.hits or [])[:5]
        ],
        "candidate_n": res.candidate_n,
        "rerank_backend": res.rerank_backend,
        "rerank_latency_ms": res.rerank_latency_ms,
        "search_latency_ms": res.search_latency_ms,
        "wall_ms": wall_ms,
        "message": res.message,
    }


def _summarize(rows: list[dict[str, Any]], *, k: int = 5) -> dict[str, float]:
    runs = [(r["ranked_ids"], r["gold_ids"]) for r in rows if r.get("gold_ids")]
    # 无 gold 的行不进 MRR/nDCG，但仍计延迟
    return {
        "mrr": mean_reciprocal_rank(runs) if runs else 0.0,
        "ndcg": mean_ndcg_at_k(runs, k=k) if runs else 0.0,
        "p95_wall_ms": p95_latency_ms(r["wall_ms"] for r in rows),
        "p95_rerank_ms": p95_latency_ms(r.get("rerank_latency_ms") or 0.0 for r in rows),
        "n_scored": float(len(runs)),
        "n_cases": float(len(rows)),
    }


def _offline_metrics_smoke() -> None:
    ranked = ["a", "b", "c", "d", "e"]
    gold = ["c"]
    assert abs(mean_reciprocal_rank([(ranked, gold)]) - (1.0 / 3.0)) < 1e-6
    assert mean_ndcg_at_k([(ranked, gold)], k=5) > 0
    assert p95_latency_ms([10, 20, 30, 40, 100]) >= 40
    print("offline metrics smoke: OK")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--cases",
        default=str(ROOT / "data" / "eval" / "rag_rerank_cases.json"),
    )
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--offline-metrics-only", action="store_true")
    ap.add_argument("--json-out", default="")
    args = ap.parse_args()

    if args.offline_metrics_only:
        _offline_metrics_smoke()
        return 0

    cases = _load_cases(Path(args.cases))
    base = get_settings()

    off = _with_rerank(base, False)
    on = _with_rerank(base, True)

    print(f"cases={len(cases)}  model={base.rag_rerank_model}  pool={base.rag_vector_top_k}")
    rows_off: list[dict[str, Any]] = []
    rows_on: list[dict[str, Any]] = []

    for case in cases:
        print("\n==", case.get("id"), "|", case.get("style"), "==")
        print("Q:", case.get("query"))
        try:
            r0 = _run_one(case, settings=off)
            r1 = _run_one(case, settings=on)
        except Exception as e:
            print("  ERROR:", e)
            continue
        rows_off.append(r0)
        rows_on.append(r1)
        print(
            f"  off: mode={r0['mode']} cand={r0['candidate_n']} "
            f"top={r0['ranked_ids'][:3]} wall={r0['wall_ms']:.0f}ms"
        )
        print(
            f"  on : mode={r1['mode']} backend={r1['rerank_backend']} "
            f"cand={r1['candidate_n']} top={r1['ranked_ids'][:3]} "
            f"wall={r1['wall_ms']:.0f}ms rr={r1['rerank_latency_ms']:.0f}ms"
        )
        if r0["ranked_ids"][:3] != r1["ranked_ids"][:3]:
            print("  ORDER_CHANGED: yes")
        else:
            print("  ORDER_CHANGED: no")

    s0 = _summarize(rows_off, k=args.k)
    s1 = _summarize(rows_on, k=args.k)
    print("\n======== SUMMARY ========")
    print(
        f"rerank OFF  MRR={s0['mrr']:.4f}  nDCG@{args.k}={s0['ndcg']:.4f}  "
        f"p95_wall={s0['p95_wall_ms']:.1f}ms  scored={int(s0['n_scored'])}/{int(s0['n_cases'])}"
    )
    print(
        f"rerank ON   MRR={s1['mrr']:.4f}  nDCG@{args.k}={s1['ndcg']:.4f}  "
        f"p95_wall={s1['p95_wall_ms']:.1f}ms  p95_rerank={s1['p95_rerank_ms']:.1f}ms  "
        f"scored={int(s1['n_scored'])}/{int(s1['n_cases'])}"
    )
    delta_mrr = s1["mrr"] - s0["mrr"]
    delta_ndcg = s1["ndcg"] - s0["ndcg"]
    print(f"delta MRR={delta_mrr:+.4f}  delta nDCG={delta_ndcg:+.4f}")
    if s1["n_scored"] > 0 and delta_mrr < -1e-9 and delta_ndcg < -1e-9:
        print("WARN: rerank 后 MRR 与 nDCG 均下降，请检查模型/融合或 gold 标注。")
    elif s1["n_scored"] > 0 and (delta_mrr > 0 or delta_ndcg > 0):
        print("OK: 至少一项排序指标提升。")
    else:
        print("NOTE: 指标持平或缺少 gold；请补 relevant_chunk_ids 后复测。")

    if args.json_out:
        out = {
            "off": {"rows": rows_off, "summary": s0},
            "on": {"rows": rows_on, "summary": s1},
        }
        Path(args.json_out).write_text(
            json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print("wrote", args.json_out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
