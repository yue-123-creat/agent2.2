"""Agent 1：机场静态知识 Agent（T1 官方静态承诺）。

**定位**：航空域的**官方静态知识唯一提供者**。

Agent 1 回答的是「官网/知识库里写着的机场事实」：
值机柜台在哪、行李怎么托运、母婴室在几层、停车怎么收费、应急电话是多少。

**与其它 Agent 的分工**：
    Agent 1  官网静态知识（DB 结构化 + RAG 切片）      → T1 官方静态
    Agent 2  航班动态（飞常准）                        → T2 实时动态
    Agent 3  中转衔接风险（动态 + 官网阈值 + 时间）    → T3 计算推演
    Agent 4  机场服务双源（官网 + 第三方 POI）         → T1 / T4 混合

**关键设计**：

1. **② 任务单先行**：`StaticTicket` 显式记录机场、服务分类、缺槽位。
   缺机场 → 追问，不检索（避免全库乱捞）。

2. **③ 取证分层**：同一分类下 DB 精准命中（结构化硬事实）与 RAG 切片
   （向量文档）**分别成卡**，不混为一谈。DB 命中 → `official`，
   仅 RAG 命中 → `vector`。这两者在 ④ 仲裁里权重不同。

3. **④ 规则仲裁**：用 `INTENT_AUTHORITY` 表，不让模型选边。
   `regulation` / `location` → 官网权威；`general` → 官网权威。

4. **⑤ 输出契约**：T1 档位强制「以官网为准」标注；
   证据不足时**降级为边界话术**，不硬凑答案。

**为什么不直接复用 Agent 4**：Agent 4 的默认路径会拉第三方 POI，
而「值机截止时间」这类问题**根本不该**引入第三方数据——那会让
T1 降级成 T4，措辞被迫从「以官网为准」变成「以现场为准」，
反而削弱了确定性。Agent 1 保持纯官网通道。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from typing import Any

from app.core.evidence import EvidenceCard, SourceRef
from app.aviation.output_guard import (
    GENERAL_PREFIX,
    build_official_attribution,
    find_structural_cut,
    strip_orphan_tail,
)
from app.tools.airport_service import (
    infer_category,
    is_long_process_query,
    search_airport_service,
)

logger = logging.getLogger(__name__)

# --- 服务分类 -------------------------------------------------------------

# 官方服务分类（与 airport_services.service_category 对齐）
STATIC_CATEGORIES: tuple[str, ...] = (
    "transport",
    "navigation",
    "checkin",
    "facility",
    "lounge",
    "emergency",
    "policy",
)

# 分类中文标签（输出用）
CATEGORY_LABELS: dict[str, str] = {
    "transport": "交通接驳",
    "navigation": "乘机指引",
    "checkin": "值机与安检",
    "facility": "便民设施",
    "lounge": "贵宾与商业",
    "emergency": "异常与保障",
    "policy": "机场规定/净空",
}

# 兜底分类（问句推断不出时）
DEFAULT_CATEGORY = "navigation"

# 分类之间的邻接回退：某分类空结果时，可试的相邻分类。
# 顺序即优先级。设计依据：
#   - facility（便民设施：母婴室/座椅/充电）与 navigation（楼层/位置）常一起出现
#   - checkin（值机安检）与 navigation（柜台在哪）互相引用
#   - lounge（贵宾/餐饮）与 facility 共享商业设施
CATEGORY_FALLBACKS: dict[str, tuple[str, ...]] = {
    "facility": ("navigation", "lounge"),
    "navigation": ("facility", "checkin"),
    "checkin": ("navigation",),
    "lounge": ("facility",),
    "transport": ("navigation",),
    "emergency": ("policy", "navigation"),
    "policy": ("emergency",),
}


# --- ② 分诊台：任务单 ---------------------------------------------------


@dataclass
class StaticSubTask:
    """静态知识子任务。"""

    category: str
    goal: str = ""
    args: dict[str, Any] = field(default_factory=dict)


@dataclass
class StaticTicket:
    """Agent 1 任务单。"""

    domain: str = "aviation"
    airport_code: str = ""
    airport_label: str = ""
    categories: list[str] = field(default_factory=list)
    subtasks: list[StaticSubTask] = field(default_factory=list)
    missing_slots: list[str] = field(default_factory=list)
    query: str = ""
    search_query: str = ""
    long_process: bool = False
    commit_tier: str = "T1_static_official"
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "airport_code": self.airport_code,
            "airport_label": self.airport_label,
            "categories": list(self.categories),
            "subtasks": [
                {
                    "category": s.category,
                    "goal": s.goal,
                    "args": dict(s.args),
                }
                for s in self.subtasks
            ],
            "missing_slots": list(self.missing_slots),
            "long_process": self.long_process,
            "commit_tier": self.commit_tier,
            "notes": list(self.notes),
        }


def _normalize_category(raw: str) -> str:
    """把任意分类输入归一到官方 7 类之一。"""
    key = (raw or "").strip().lower()
    if key in STATIC_CATEGORIES:
        return key
    inferred = infer_category(raw)
    if inferred and inferred in STATIC_CATEGORIES:
        return inferred
    return DEFAULT_CATEGORY


def classify_nearby_category(query: str) -> str | None:
    """周边类问句的官网分类细分（与 Agent 4 的规则保持一致）。

    餐饮/酒店/购物 → lounge（贵宾与商业）；停车/交通 → transport。
    返回 None 表示不是周边类问句。

    为什么需要它：周边类问句（「附近有什么好吃的」）用通用关键词表推断会
    落到 navigation（乘机指引），召回一堆无关的航站楼指引。

    判定用 `detect_nearby_intent`（空间外部限定词 + 品类词），
    与 `detect_subtask_intent` 同一口径 —— 否则会出现
    「路由判 nearby、Agent 1 却按 facility 查」的不一致。
    """
    from app.aviation.airport_service_agent import pick_nearby_official_categories
    from app.aviation.arbitration import detect_nearby_intent

    q = str(query or "")
    if not q:
        return None
    if not detect_nearby_intent(q):
        return None
    cats = pick_nearby_official_categories(q)
    return cats[0] if cats else None


def build_static_ticket(
    query: str,
    *,
    airport_code: str = "",
    airport_label: str = "",
    category: str = "",
    search_query: str = "",
) -> StaticTicket:
    """② 分诊台：定机场、定分类、标缺槽位。"""
    q = (query or "").strip()
    code = (airport_code or "").strip().upper()

    cats: list[str] = []
    if category:
        c = _normalize_category(category)
        if c:
            cats.append(c)
    else:
        # 周边类问句先走细分规则（餐饮/酒店 → lounge；停车/交通 → transport）
        near = classify_nearby_category(q)
        if near:
            cats.append(near)
        else:
            c = _normalize_category(q)
            cats.append(c)

    ticket = StaticTicket(
        airport_code=code,
        airport_label=airport_label,
        categories=cats,
        query=q,
        search_query=(search_query or q),
        long_process=is_long_process_query(q),
    )
    ticket.commit_tier = "T1_static_official"

    if not code:
        ticket.missing_slots.append("机场（可点名或提供三字码）")

    for c in cats:
        ticket.subtasks.append(
            StaticSubTask(
                category=c,
                goal=f"取 {CATEGORY_LABELS.get(c, c)} 官方指引",
                args={
                    "airport_code": code,
                    "category": c,
                    "query": ticket.search_query,
                },
            )
        )
    return ticket


# --- ③ 执行层：取证 -----------------------------------------------------


def card_from_static_payload(
    tool: str,
    payload: dict[str, Any],
    *,
    category: str = "",
) -> EvidenceCard:
    """把工具返回包成 EvidenceCard。

    DB 精准命中 → `official`（结构化硬事实）
    仅 RAG 切片 → `vector`（官方内容的切片表示，权重低于官方本体）

    时效（updated_at）：
      - 有值 → 正常承诺
      - 无值 → **放行**（T1 按文档版本承诺，不按时间承诺），
              但在 notes 打 `updated_at_unknown`，
              ⑤ 输出层会要求标注「本条信息未标注明确更新日期」。
    """
    ev = payload.get("_evidence") if isinstance(payload, dict) else None
    ev = ev if isinstance(ev, dict) else {}
    kind = str(ev.get("source_kind") or "official")
    if kind not in {"official", "vector"}:
        kind = "official"

    db_hit = bool(payload.get("db_precise_hit"))
    chunk_id = ev.get("chunk_id")
    if not chunk_id:
        ids = payload.get("guide_chunk_ids") or payload.get("hit_chunk_ids") or []
        chunk_id = ",".join(str(c) for c in ids[:6]) if ids else None

    updated_at = str(
        ev.get("updated_at") or payload.get("updated_at") or ""
    ).strip() or None

    notes = ["db_precise_hit"] if db_hit else ["rag_only"]
    if ev.get("general_rule"):
        notes.append("general_rule")
    if not updated_at:
        notes.append("updated_at_unknown")

    return EvidenceCard(
        tool=tool,
        ok=bool(payload.get("ok")),
        data=payload,
        source=SourceRef(
            kind=kind,  # type: ignore[arg-type]
            name=str(ev.get("source_name") or f"{category or '机场'}官方指引"),
            chunk_id=(str(chunk_id) if chunk_id else None),
            updated_at=updated_at,
        ),
        updated_at=updated_at,
        commit_level=str(ev.get("commit_level") or "committed"),  # type: ignore[arg-type]
        error=(str(payload.get("error")) if payload.get("error") else None),
        notes=notes,
    )


# 内部别名（保持旧调用点兼容）
_card_from_tool = card_from_static_payload


def _split_db_and_vector(payload: dict[str, Any]) -> tuple[EvidenceCard, EvidenceCard | None]:
    """把一次工具返回拆成「DB 硬事实卡」与「RAG 切片卡」。

    这样 ④ 仲裁才能区分结构化硬事实与向量切片：
    两者都是官网内容，但 `official` 权重高于 `vector`。
    """
    db_card = card_from_static_payload("search_airport_service", payload)
    if payload.get("db_precise_hit"):
        db_card.source = replace(db_card.source, kind="official")
        db_card.notes = [
            n for n in db_card.notes if n not in {"rag_only", "db_precise_hit"}
        ] + ["db_precise_hit"]
        return db_card, None

    # 仅 RAG：主卡降级为 vector
    db_card.source = replace(db_card.source, kind="vector")
    db_card.notes = [
        n for n in db_card.notes if n not in {"rag_only", "db_precise_hit"}
    ] + ["rag_only"]
    return db_card, None


def collect_static_evidence(
    *,
    airport_code: str,
    category: str,
    query: str = "",
    include_all: bool = False,
) -> tuple[EvidenceCard, dict[str, Any]]:
    """③ 取证：调 `search_airport_service`，返回 (卡片, 原始载荷)。

    include_all=True 时返回该分类**全部**服务行（阈值取证等场景用）。
    """
    payload = search_airport_service(
        airport_code,
        category,
        query,
        include_all=include_all,
    )
    card, _ = _split_db_and_vector(payload)
    return card, payload


# --- ⑤ 输出层：正文生成 -------------------------------------------------

# 正文里的内部小节标题（工具 markdown 产物，不该给用户看）
_INTERNAL_SECTION_RE = re.compile(
    r"^#{1,6}\s*(?:机场基础信息|数据库硬事实|知识库切片|向量|RAG|流程指引补充).*$",
    re.M,
)
_NO_HIT_MARK = "（本问未精准命中库表服务行）"
_BASE_INFO_ITEM_RE = re.compile(
    r"^-\s*(?:三字码|名称|城市|别名|运营规则)\s*[:：].*$",
    re.M,
)
_DETAIL_WRAPPER_KEY_RE = re.compile(r"^\s*-\s*(?:text|content|body|value)\s*[:：]\s*(.*)$")
_RAG_SNIPPET_HEAD_RE = re.compile(r"^#{1,6}\s*摘录\s*\d+\s*$", re.M)
_RAG_MODE_RE = re.compile(r"^-\s*检索模式\s*[:：].*$", re.M)

# 不同场景的篇幅预算（字符）
_BODY_LIMIT_DEFAULT = 2000
_BODY_LIMIT_SHORT = 900


def clean_tool_markdown(md: str) -> str:
    """清洗工具 markdown：去内部标题、去 details 包装键、去重复基础信息。

    这是**面向用户**的清洗：工具返回的 markdown 含内部小节标题
    （「机场基础信息」「数据库硬事实（绝对权威）」）、检索模式行
    （「检索模式：anchored:topic|rerank:dashscope」）、details 包装键
    （「- text:」），这些**不能**出现在用户可见正文里。
    """
    body = str(md or "")
    if not body.strip():
        return ""

    body = _INTERNAL_SECTION_RE.sub("", body)
    # RAG 摘录小节：标题换成可读标题，检索模式行直接去掉
    body = _RAG_SNIPPET_HEAD_RE.sub("**官网指引摘录**", body)
    body = _RAG_MODE_RE.sub("", body)
    body = body.replace(_NO_HIT_MARK, "")

    # details 的 jsonb 包装键（- text: xxx → xxx）
    body = re.sub(
        r"^\s*-\s*(?:text|content|body|value)\s*[:：]\s*(.*)$",
        r"  - \1",
        body,
        flags=re.M,
    )

    # 基础信息条目去重（多分类检索时会重复）
    seen: set[str] = set()
    kept: list[str] = []
    for line in body.splitlines():
        if _BASE_INFO_ITEM_RE.match(line.strip()):
            key = line.strip()
            if key in seen:
                continue
            seen.add(key)
        kept.append(line)
    body = "\n".join(kept)

    # 压缩连续空行
    body = re.sub(r"\n{3,}", "\n\n", body)
    return body.strip()


def strip_repeated_base_info(texts: list[str]) -> list[str]:
    """跨多个 markdown 片段去掉**重复的机场基础信息块**。

    为什么需要它：`clean_tool_markdown` 的去重只在**单个** markdown 内生效，
    而 Agent 1 多分类检索时每个分类各返回一份基础信息
    （「## 机场基础信息 · PVG / - 名称：… / - 别名：…」），
    拼接后就是同一段机场名片重复 N 次。

    实测：问「上海机场可以过夜吗」→ 虹桥没有 facility 数据 →
    facility/navigation/lounge 三个分类全空 → 基础信息输出 3 遍，
    用户问「能不能过夜」得到的是「虹桥的别名列表」。

    这里做**全局**去重：基础信息条目（名称/城市/别名/运营规则）只保留
    第一次出现，后续片段里的同名行直接删掉。服务条目不受影响
    （不同分类的服务条目内容不同，本来就该都保留）。
    """
    seen: set[str] = set()
    out: list[str] = []
    for raw in texts:
        body = str(raw or "")
        if not body.strip():
            out.append(body)
            continue
        kept: list[str] = []
        for line in body.splitlines():
            if _BASE_INFO_ITEM_RE.match(line.strip()):
                key = line.strip()
                if key in seen:
                    continue
                seen.add(key)
            kept.append(line)
        out.append("\n".join(kept))
    return out


# 兼容旧调用点（测试与内部引用仍用私有名）
_clean_markdown = clean_tool_markdown


def _truncate(text: str, limit: int) -> str:
    """按篇幅预算截断，尽量在**结构完整**的位置断开。

    断开优先级见 `output_guard.find_structural_cut`：
    小节标题边界 > 段落边界 > 句号 > 硬切。

    与 Agent 4 的 `_truncate_to_budget` 同口径：官网切片的正文是
    「### 条目名 / 位置: / 详情:」这种条目列表，在段落边界断开常落在
    小节标题之后，留下半个条目。停在完整条目之后才是完整答案。
    """
    if len(text) <= limit:
        return text
    cut = find_structural_cut(text, limit)
    head = text[:cut].rstrip() if cut > 0 else text[:limit].rstrip() + "…"
    head = strip_orphan_tail(head).rstrip()
    return head + "\n\n（官网细则较长，此处仅摘录要点，可再问具体项目。）"


def build_static_text(
    *,
    ticket: StaticTicket,
    payloads: list[dict[str, Any]],
    tier: str = "T1_static_official",
    body_limit: int = _BODY_LIMIT_DEFAULT,
    updated_at: str = "",
    doc_version: str = "",
    body_override: str = "",
    general_rule: bool = False,
) -> str:
    """生成 Agent 1 结论文本（确定性，不经模型）。

    T1：官网数据 → 「以官网为准」

    时效标注：
      - updated_at = **知识库入库时间** → 「本条知识入库于 X」
      - doc_version = 官网文档自己的版本日期（部分机场有）→ 「官网文档版本 Y」
      - 两者都无 → **放行**，但标注「本条信息未标注明确更新日期」

    为什么无日期也放行：T1 的承诺依据是「官网文档的版本/口径」，
    不是「数据新鲜度」。机场官网对值机截止时间这类规则不会逐日更新，
    没有更新日期不等于内容不可信；拦截反而会让这类问题一律答不出。
    但用户有权知道时效未知，故强制标注。

    body_override: 已润色的正文（LLM 轻润色结果）。
                  传入则**直接采用**，不再走代码拼装；
                  留空则按原逻辑由代码拼装（确定性路径）。
    """
    label = ticket.airport_label or ticket.airport_code or "该机场"

    attribution = build_official_attribution(
        updated_at, doc_version=doc_version, tier=tier, general=general_rule
    )

    # 已润色的正文 → 直接用（尾部标注照旧补）
    polished = str(body_override or "").strip()
    if polished:
        parts_out = [polished]
        parts_out.append(attribution)
        return "\n\n".join(p for p in parts_out if p).strip()

    parts: list[str] = []
    cleaned = [
        _clean_markdown(str((payload or {}).get("markdown") or ""))
        for payload in payloads
    ]
    # 跨分类去重基础信息块（多分类各自带一份「机场基础信息」，
    # 拼起来会让机场名片重复 N 次 —— 详见 strip_repeated_base_info 注释）
    for md in strip_repeated_base_info(cleaned):
        if md and md.strip():
            parts.append(md)

    body = _truncate("\n\n".join(p for p in parts if p).strip(), body_limit)

    if not body:
        if general_rule:
            return (
                f"关于{label}这一项，我这边没有已整理的本场知识，"
                "全国通用规定里也没取到明确说明。"
                f"\n\n{attribution}"
            )
        # 证据不足 → 边界话术，不硬凑
        return (
            f"关于{label}这一项我暂时没取到官网的明确说明，"
            "不想凭印象给您指路。您方便说下具体要办的事和航站楼吗？"
            f"\n\n{attribution}"
        )

    if general_rule:
        # 通用规则必须显式标明来源口径：前缀 + 尾注。
        # 清洗层把「### 摘录 N」换成了「**官网指引摘录**」—— 对 GEN 是误导
        # （不是本机场官网），小节标题已说明来源，直接去掉。
        body = body.replace("**官网指引摘录**", "").strip()
        # 截断提示是官网口径措辞，通用规则下要改成中性说法
        body = body.replace(
            "（官网细则较长，此处仅摘录要点，可再问具体项目。）",
            "（通用细则较长，此处仅摘录要点，可再问具体项目。）",
        )
        body = re.sub(r"\n{3,}", "\n\n", body)
        body = f"{GENERAL_PREFIX}\n{body}"

    parts_out = [body]
    parts_out.append(attribution)
    return "\n\n".join(p for p in parts_out if p).strip()


# --- 取证 + 编排 --------------------------------------------------------


def gather_static_evidence(
    ticket: StaticTicket,
) -> tuple[list[EvidenceCard], list[dict[str, Any]], dict[str, Any]]:
    """③ 取证 + 分类回退。

    返回 (证据卡片列表, 原始载荷列表, 诊断)。
    主分类空 → 试邻接分类（设施↔指引、值机↔指引等）。
    """
    flags: list[str] = []
    payloads: list[dict[str, Any]] = []
    cards: list[EvidenceCard] = []
    tried: set[str] = set()

    def _collect(cat: str) -> bool:
        if not cat or cat in tried:
            return False
        tried.add(cat)
        card, payload = collect_static_evidence(
            airport_code=ticket.airport_code,
            category=cat,
            query=ticket.search_query,
        )
        cards.append(card)
        payload = dict(payload or {})
        payload["_category"] = cat
        payloads.append(payload)
        got = bool(payload.get("db_precise_hit")) or int(payload.get("rag_hit_count") or 0) > 0
        flags.append(
            f"static_{cat}:"
            + (
                "precise_hit"
                if payload.get("db_precise_hit")
                else (
                    "rag_only" if int(payload.get("rag_hit_count") or 0) > 0 else "empty"
                )
            )
        )
        return got

    got_any = False
    for cat in ticket.categories:
        if _collect(cat):
            got_any = True
            break

    if not got_any:
        for cat in ticket.categories:
            for alt in CATEGORY_FALLBACKS.get(cat, ()):
                if _collect(alt):
                    got_any = True
                    break
            if got_any:
                flags.append("static_category_fallback")
                break

    diag = {"flags": flags, "got_evidence": got_any}
    return cards, payloads, diag


def run_airport_static(
    query: str,
    *,
    airport_code: str = "",
    airport_label: str = "",
    category: str = "",
    search_query: str = "",
) -> tuple[str, dict[str, Any]]:
    """Agent 1 完整编排：② → ③ → ④ → ⑤（**确定性**，不经模型）。

    返回 (结论文本, 诊断信息)。

    ⚠️ 这是**同步**版本，正文永远由代码生成。
    需要 LLM 轻润色时用 `run_airport_static_async`。
    """
    diag: dict[str, Any] = {"flags": []}
    flags: list[str] = diag["flags"]

    ticket = build_static_ticket(
        query,
        airport_code=airport_code,
        airport_label=airport_label,
        category=category,
        search_query=search_query,
    )
    diag["ticket"] = ticket.to_dict()
    flags.append(f"static_agent_categories:{','.join(ticket.categories)}")

    if not ticket.airport_code:
        return (
            "要查机场的官方指引，我需要知道是哪个机场。"
            "您可以点名机场（比如「浦东机场」）或给我三字码（如 PVG）。",
            diag,
        )

    # ---- ③ 取证 ----
    cards, payloads, ediag = gather_static_evidence(ticket)
    flags.extend(ediag.get("flags") or [])
    got_any = bool(ediag.get("got_evidence"))
    diag["cards"] = [c.to_dict() for c in cards]

    # 出处 chunk_id（供 sources 挂载）
    chunk_ids: list[str] = []
    for payload in payloads:
        for cid in (
            payload.get("guide_chunk_ids")
            or payload.get("hit_chunk_ids")
            or []
        ):
            s = str(cid)
            if s and s not in chunk_ids:
                chunk_ids.append(s)
    diag["chunk_ids"] = chunk_ids

    # 知识库入库时间：取自证据卡片。未知 → 放行但标注（见 build_static_text）。
    updated_at = ""
    doc_version = ""
    for payload in payloads:
        if not doc_version:
            doc_version = str((payload or {}).get("doc_version") or "").strip()
    for card in cards:
        if card.ok and not card.error and card.updated_at:
            updated_at = str(card.updated_at)
            break
    diag["updated_at"] = updated_at or None
    diag["doc_version"] = doc_version or None
    if not updated_at:
        flags.append("static_updated_at_unknown")

    # ---- ④ 规则仲裁 ----
    from app.aviation.arbitration import arbitrate

    usable = [c for c in cards if c.ok and not c.error]
    arb = arbitrate(usable, intent="general")
    diag["arbitration"] = arb.to_dict()
    flags.extend(arb.flags)

    # GEN 通用规则：本机场无已整理知识，命中全国通用规定。
    # 此时档位不能是 T1（「以官网新规为准」对通用规则是不实陈述），
    # 改走 T3：内容由民航局公开规则推演，非本机场官方口径。
    general_rule = any(bool((p or {}).get("general_rule")) for p in payloads)
    general_topic = ""
    if general_rule:
        for p in payloads:
            t = str((p or {}).get("general_topic") or "").strip()
            if t:
                general_topic = t
                break
        flags.append(f"general_rule_used:{general_topic or 'unknown'}")
    diag["general_rule"] = general_rule
    diag["general_topic"] = general_topic or None

    # Agent 1 只出官网证据 → 档位恒为 T1；仅 GEN 通用规则时为 T3
    tier = "T3_derived" if general_rule else "T1_static_official"
    diag["commit_tier"] = tier

    # ---- ⑤ 输出 ----
    body_limit = (
        _BODY_LIMIT_SHORT if len(ticket.search_query) <= 24 else _BODY_LIMIT_DEFAULT
    )
    text = build_static_text(
        ticket=ticket,
        payloads=payloads,
        tier=tier,
        body_limit=body_limit,
        updated_at=updated_at,
        doc_version=doc_version,
        general_rule=general_rule,
    )

    if not got_any:
        diag["no_evidence"] = True
        flags.append("static_no_evidence")

    # T1 档位强制「以官网为准」标注；GEN 通用规则按 T3 + 通用口径校验
    from app.aviation.output_guard import validate_output

    # 时效未知 → 放行，但强制一句「未标注明确更新日期」
    unknown_date = not updated_at and not general_rule
    vflags = validate_output(
        text,
        tier=tier,
        updated_at_unknown=unknown_date,
        general_rule=general_rule,
    )
    diag["output_flags"] = vflags
    flags.extend(f"static_output:{f}" for f in vflags)
    if vflags:
        from app.aviation.output_guard import sanitize_output

        text, sflags = sanitize_output(
            text,
            tier=tier,
            updated_at_unknown=unknown_date,
            general_rule=general_rule,
        )
        flags.extend(f"static_sanitized:{f}" for f in sflags)
        diag["sanitize_flags"] = sflags

    return text, diag


async def run_airport_static_async(
    query: str,
    *,
    airport_code: str = "",
    airport_label: str = "",
    category: str = "",
    search_query: str = "",
    qwen: Any = None,
    allow_polish: bool = True,
) -> tuple[str, dict[str, Any]]:
    """Agent 1 编排 + **LLM 轻润色**官网原文。

    与 `run_airport_static`（同步、纯确定性）的差别只有一个：
    官网正文会先经**代码清洗**（去序号/去重叠/去标签前缀），
    再交给 LLM 做**轻润色**（只改表达，不改事实）。

    降级链（每一级都保证有输出）：
      LLM 润色成功 → 用润色版
      LLM 超时/异常/验收不过 → 用**清洗后的原文**（准确但呆）

    为什么不把润色做成「必须成功」：Agent 1 是 T1 官方承诺路径，
    正文不可用时不能空着 —— 兜底必须确定性。

    allow_polish: False → 直接走清洗后的原文（不调模型）。
    """
    from app.aviation.official_polish import (
        clean_official_markdown,
        polish_official_body,
    )

    # 先走确定性编排（拿票、取证、仲裁），再在其**之上**做润色。
    # ⚠️ 这里自己再取一次证，不复用 run_airport_static 的 diag ——
    # 避免把原始 payload 挂到公共 diag 上（会外泄到对外输出）。
    ticket = build_static_ticket(
        query,
        airport_code=airport_code,
        airport_label=airport_label,
        category=category,
        search_query=search_query,
    )
    if not ticket.airport_code:
        return run_airport_static(
            query,
            airport_code=airport_code,
            airport_label=airport_label,
            category=category,
            search_query=search_query,
        )

    cards, payloads, ediag = gather_static_evidence(ticket)
    # GEN 通用规则（未整理机场的 policy/emergency）：不走润色/T1 尾注路径，
    # 直接走确定性编排（它负责 T3 口径、通用前缀与专有断言拦截）。
    if any(bool((p or {}).get("general_rule")) for p in payloads):
        return run_airport_static(
            query,
            airport_code=airport_code,
            airport_label=airport_label,
            category=category,
            search_query=search_query,
        )
    if not payloads:
        return run_airport_static(
            query,
            airport_code=airport_code,
            airport_label=airport_label,
            category=category,
            search_query=search_query,
        )

    body_limit = (
        _BODY_LIMIT_SHORT if len(ticket.search_query) <= 24 else _BODY_LIMIT_DEFAULT
    )
    raw_body = build_static_text(
        ticket=ticket,
        payloads=payloads,
        tier="T1_static_official",
        body_limit=body_limit,
    )
    # 去掉尾部出处标注 —— 标注在拼装时补。
    # 两种形态都要认：旧形态「（…官网信息，以官网为准…）」、
    # 新形态「（以官网新规为准）」。
    body_only = re.sub(
        r"\n*[（(][^）)]*(?:官网信息[，,]?以官网为准|以官网新规为准)[^）)]*[）)]\s*$",
        "",
        raw_body,
    ).strip()
    if not body_only:
        return run_airport_static(
            query,
            airport_code=airport_code,
            airport_label=airport_label,
            category=category,
            search_query=search_query,
        )

    # ①+② 代码清洗
    cleaned = clean_official_markdown(body_only)
    if not cleaned.strip():
        return run_airport_static(
            query,
            airport_code=airport_code,
            airport_label=airport_label,
            category=category,
            search_query=search_query,
        )

    # 确定性编排的其余部分（仲裁、标注、契约）照旧走
    text, diag = run_airport_static(
        query,
        airport_code=airport_code,
        airport_label=airport_label,
        category=category,
        search_query=search_query,
    )
    flags: list[str] = diag["flags"]
    flags.extend(str(x) for x in (ediag.get("flags") or []))

    if not allow_polish or qwen is None:
        flags.append("static_polish_disabled")
        return text, diag

    # ③ LLM 轻润色
    from app.graph.reason_policy import flash_model_name

    polished, pflags = await polish_official_body(
        qwen=qwen,
        query=query,
        airport_label=airport_label or ticket.airport_label,
        body=cleaned,
        model=flash_model_name(),
    )
    flags.extend(pflags)

    if not polished:
        # 回落：用**清洗后**的原文（比原正文干净，但仍确定性）
        flags.append("static_polish_fallback_cleaned")
        polished = cleaned
    else:
        flags.append("static_polish_applied")

    updated_at = str(diag.get("updated_at") or "")
    attribution = build_official_attribution(
        updated_at,
        doc_version=str(diag.get("doc_version") or ""),
        tier="T1_static_official",
    )
    out_text = f"{polished}\n\n{attribution}"

    # 契约复检（润色可能带进强承诺/选边）
    from app.aviation.output_guard import sanitize_output, validate_output

    unknown_date = not updated_at
    vflags = validate_output(  # type: ignore[arg-type]
        out_text, tier="T1_static_official", updated_at_unknown=unknown_date
    )
    diag["output_flags"] = vflags
    flags.extend(f"static_output:{f}" for f in vflags)
    if vflags:
        out_text, sflags = sanitize_output(  # type: ignore[arg-type]
            out_text, tier="T1_static_official", updated_at_unknown=unknown_date
        )
        flags.extend(f"static_sanitized:{f}" for f in sflags)
        diag["sanitize_flags"] = sflags

    return out_text, diag
