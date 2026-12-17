"""封闭词典内的同音错别字归一化（机场 / 城市 / 省 / 景点）。

设计约束（宁可少改，不要错改）：
  - 只在**封闭词典**里纠正：候选必须是词典里已有的名字，绝不自由泛化；
  - 只做**完全同音且等长**的纠正（忽略声调），不做任意编辑距离替换
    （避免「上海」→「上饶」这类误伤）；
  - 同音候选必须**唯一**，多候选一律不改，只记录歧义；
  - 机场类候选要求本轮有**机场语境**；城市/景点类要求有出行语境；
  - 否定片段（不是从红桥出发）不纠正；
  - 每次纠正都产出 `Correction`，由调用方写 tag、回显确认。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Iterable

_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")

# 与 app/aviation/service.py 的 _AIRPORT_SCENE_RE 同口径：机场类纠正的前提。
_AIRPORT_SCENE_RE = re.compile(
    r"(?:T\s*[123]|航站楼|出发层|到达层|候机|过安检|刚过安检|安检后|登机|值机|机场|"
    r"转机|中转|托运|行李|休息室|插座|饮水|停车|接机|送机|廊桥|摆渡)"
)

# 城市/省/景点类纠正的前提：本轮像在聊出行。
_TRAVEL_CONTEXT_RE = re.compile(
    r"(?:机场|航班|机票|航司|航空|景点|景区|旅游|旅行|行程|攻略|酒店|民宿|"
    r"高铁|火车|车站|出发|到达|飞|去|到|玩|游|住|吃|美食|门票|一日游|几天|周末|假期)"
)

_GEO_SUFFIX_RE = re.compile(r"^(?:市|区|县|省|站|机场|国际机场|古镇|古城|景区|公园)")

_NEGATION_PREFIX_RE = re.compile(r"(?:不是|不去|不到|不要|没有|无需|别|不想|并非|而非)\s*$")
_NEGATION_LOOKBACK = 6

# 16日测试问题：机场类纠错的最小证据：纠正目标 ≥3 字，或原片段自带地理后缀。
# 两字机场名（连城/果洛/奇台）与常用词同音碰撞面太大（联程→连城、划路→果洛、
# 期能→奇台），宁可漏纠也不静默改写用户原话。
_AIRPORT_MIN_TARGET_LEN = 3
# 16日测试问题：只认机场专属后缀做前缀判断：「有什么区别」的「区」不算地理后缀。
_AIRPORT_SUFFIX_PREFIX_RE = re.compile(r"^(?:国际机场|机场|航站楼|T\s*[123])")

# 太泛的名字不能作为纠正目标（「机场」本身不是实体）。
_GENERIC_NAMES = frozenset({"机场", "国际机场", "航站楼", "出发层", "到达层"})

_KIND_PRIORITY = {"city": 0, "province": 1, "airport": 2, "spot": 3}

_AIRPORT_SUFFIX_RE = re.compile(r"(?:国际机场|机场)$")


@dataclass(frozen=True)
class Correction:
    """一次词典内纠正。raw/fixed 都是用户可见的原始词与规范名。"""

    raw: str
    fixed: str
    kind: str
    via: str = "pinyin"
    confident: bool = True

    def tag(self) -> str:
        return f"typo_corrected:{self.raw}->{self.fixed}:{self.kind}:{self.via}"


@dataclass(frozen=True)
class EntityVocab:
    names: frozenset[str]
    by_pinyin: dict[str, tuple[str, str]] = field(default_factory=dict)
    ambiguous_pinyin: dict[str, tuple[str, ...]] = field(default_factory=dict)
    lengths: frozenset[int] = frozenset()


@lru_cache(maxsize=4096)
def _pinyin_key(s: str) -> str:
    """无声调、无空格的全拼（按上下文取主读音）；非汉字字符丢弃。"""
    try:
        from pypinyin import Style, lazy_pinyin
    except Exception:  # pragma: no cover - 依赖缺失时不做同音纠正
        return ""
    parts = lazy_pinyin(s, style=Style.NORMAL, errors="ignore")
    return "".join(p for p in parts if p)


@lru_cache(maxsize=4096)
def _pinyin_variants(s: str) -> tuple[str, ...]:
    """多音字的所有读音组合（查询侧展开，词典侧只用主读音）。

    「都江堰」被读成 dujiangyan，用户打错成「都江燕」时主读音是 doujiangyan，
    查询侧把组合都查一遍才能命中。
    组合数上限 24，超出只保留主读音。
    """
    try:
        from pypinyin import Style, pinyin
    except Exception:  # pragma: no cover
        return ()
    rows = pinyin(s, style=Style.NORMAL, heteronym=True, errors="ignore")
    per_char: list[list[str]] = []
    for readings in rows:
        vals = [str(r) for r in (readings or []) if str(r)]
        if not vals:
            continue
        # 多音字读音太多时截断，避免组合爆炸
        per_char.append(vals[:3])
    if not per_char:
        return ()
    combos: list[str] = [""]
    for vals in per_char:
        nxt: list[str] = []
        for prefix in combos:
            for v in vals:
                nxt.append(prefix + v)
                if len(nxt) >= 24:
                    break
            if len(nxt) >= 24:
                break
        combos = nxt
    primary = _pinyin_key(s)
    out = {primary} if primary else set()
    out.update(combos[:24])
    return tuple(sorted(out))


def _add_name(
    names: dict[str, str],
    raw: str,
    kind: str,
) -> None:
    s = str(raw or "").strip()
    if len(s) < 2 or s in _GENERIC_NAMES:
        return
    if not _CJK_RUN_RE.fullmatch(s):
        return
    old = names.get(s)
    if old is None or _KIND_PRIORITY[kind] < _KIND_PRIORITY.get(old, 99):
        names[s] = kind


def _airport_names(rows: Iterable[dict[str, Any]]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        code = str(row.get("airport_code") or "").strip()
        name = str(row.get("name") or "").strip()
        city = str(row.get("city") or "").strip()
        aliases = row.get("aliases_airport") or []
        if not isinstance(aliases, (list, tuple)):
            aliases = []
        for v in [name, city, *[str(a) for a in aliases]]:
            if not v:
                continue
            out.append((v, "airport"))
            core = _AIRPORT_SUFFIX_RE.sub("", v).strip()
            if core and core != v:
                out.append((core, "airport"))
        if code:
            out.append((code, "airport"))
    return out


@lru_cache(maxsize=8)
def _build_vocab_cached(
    airport_sig: tuple[tuple[str, str], ...],
    spot_sig: tuple[str, ...],
) -> EntityVocab:
    names: dict[str, str] = {}

    try:
        from app.travel.kb_normalize import (
            CITY_BASES,
            OVERSEAS_CITY_BASES,
            PROVINCE_BASES,
            PROVINCE_SHORT_TO_NAME,
        )

        for c in CITY_BASES:
            _add_name(names, c, "city")
        for c in OVERSEAS_CITY_BASES:
            _add_name(names, c, "city")
        for p in PROVINCE_BASES:
            _add_name(names, p, "province")
        for p in PROVINCE_SHORT_TO_NAME.values():
            _add_name(names, p, "province")
    except Exception:  # pragma: no cover - 词表不可用时只做机场
        pass

    for raw, kind in airport_sig:
        _add_name(names, raw, kind)
    for s in spot_sig:
        # "kind:name" 形式（vocab_from_names）；无前缀时按景点处理。
        k, _, n = str(s).partition(":")
        if n:
            _add_name(names, n, k or "spot")
        else:
            _add_name(names, k, "spot")

    buckets: dict[str, set[str]] = {}
    kinds: dict[str, str] = {}
    for name, kind in names.items():
        # 词典侧只用**主读音**建索引：多音组合只在查询侧展开。
        # 反过来（词典侧也展开）会让「胜利」的非主读音 xingli 撞上「行李」，
        # 把「机场可以寄存行李吗」改成「寄存胜利吗」→ 误锚到东营胜利机场。
        keys = (_pinyin_key(name),)
        for key in keys:
            if not key:
                continue
            buckets.setdefault(key, set()).add(name)
        kinds[name] = kind

    by_pinyin: dict[str, tuple[str, str]] = {}
    ambiguous: dict[str, tuple[str, ...]] = {}
    for key, cands in buckets.items():
        if len(cands) == 1:
            name = next(iter(cands))
            by_pinyin[key] = (name, kinds[name])
        else:
            ambiguous[key] = tuple(sorted(cands, key=len, reverse=True))

    return EntityVocab(
        names=frozenset(names),
        by_pinyin=by_pinyin,
        ambiguous_pinyin=ambiguous,
        lengths=frozenset(len(n) for n in names),
    )


def build_vocab(
    *,
    airport_rows: Iterable[dict[str, Any]] | None = None,
    spot_names: Iterable[str] | None = None,
) -> EntityVocab:
    """构建封闭词典。airport_rows 即 `_load_airport_kb_rows()` 的返回。"""
    airport_sig = tuple(
        sorted(
            {
                (str(v or ""), kind)
                for v, kind in _airport_names(airport_rows or [])
                if str(v or "").strip()
            }
        )
    )
    spot_sig = tuple(sorted({str(s) for s in (spot_names or []) if str(s or "").strip()}))
    return _build_vocab_cached(airport_sig, spot_sig)


def vocab_from_names(names: Iterable[str], *, kind: str = "spot") -> EntityVocab:
    """从任意名字集合构建词典（调用方已保证是封闭集合，如已知地名表）。"""
    sig = tuple(sorted({str(n) for n in (names or []) if str(n or "").strip()}))
    return _build_vocab_cached((), tuple(f"{kind}:{n}" for n in sig))


def _in_negation(text: str, start: int) -> bool:
    prefix = text[max(0, start - _NEGATION_LOOKBACK) : start]
    return bool(_NEGATION_PREFIX_RE.search(prefix))


def _kind_allowed(kind: str, text: str, after: str) -> bool:
    if kind == "airport":
        return bool(_AIRPORT_SCENE_RE.search(text))
    return bool(_TRAVEL_CONTEXT_RE.search(text) or _GEO_SUFFIX_RE.match(after or ""))


def _airport_target_grounded(fixed: str, raw: str, after: str) -> bool:
    """16日测试问题：机场类纠正目标的证据门槛：≥3 字，或原片段紧跟机场专属后缀（红桥机场）。"""
    if len(fixed) >= _AIRPORT_MIN_TARGET_LEN:
        return True
    return bool(_AIRPORT_SUFFIX_PREFIX_RE.match(after or "")) or raw.endswith(
        ("机场", "航站楼")
    )


@dataclass
class EntityFixResult:
    """一轮纠正的完整结果。

    text: 纠正后的文本
    corrections: 已确定的纠正（可直接检索，需回显确认）
    ambiguous: 疑似错别字但有多个候选（只反问，不改原文）
    """

    text: str
    corrections: list[Correction] = field(default_factory=list)
    ambiguous: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.corrections)

    def tags(self) -> list[str]:
        out = correction_tags(self.corrections)
        out.extend(f"typo_ambiguous:{raw}" for raw, _ in self.ambiguous)
        return out


def analyze_entities(
    text: str,
    *,
    vocab: EntityVocab,
    max_corrections: int = 4,
    strict_context: bool = True,
) -> EntityFixResult:
    """词典内同音纠正。strict_context=True 时按机场/出行语境门控。

    共享入口（topic_gate 等）已经处于具体业务分支，可用 strict_context=False，
    只保留「封闭词典 + 同音唯一」两道保险。
    """
    src = str(text or "")
    if not src or not vocab.names:
        return EntityFixResult(text=src)

    out: list[str] = []
    corrections: list[Correction] = []
    ambiguous: list[tuple[str, tuple[str, ...]]] = []
    pos = 0
    lengths = sorted(vocab.lengths, reverse=True)
    max_len = lengths[0] if lengths else 0

    for m in _CJK_RUN_RE.finditer(src):
        run_start, run_end = m.span()
        run = m.group(0)
        out.append(src[pos:run_start])
        pos = run_start

        i = 0
        while i < len(run):
            if len(corrections) >= max_corrections:
                out.append(run[i:])
                break
            hit: tuple[str, str, str] | None = None  # (raw, fixed, kind)
            advance = 1
            for L in lengths:
                if i + L > len(run) or L > max_len:
                    continue
                w = run[i : i + L]
                if w in vocab.names:
                    # 已是词典里的名字：整段跳过，避免在正确名字内部再纠正。
                    advance = L
                    hit = None
                    break
                # 查询侧也可能读错音（都江燕 → doujiangyan），
                # 所以把多音组合都查一遍，只接受唯一候选。
                keys = _pinyin_variants(w) or (_pinyin_key(w),)
                cands: dict[str, str] = {}
                alts: set[str] = set()
                for key in keys:
                    got = vocab.by_pinyin.get(key)
                    if got:
                        cands[got[0]] = got[1]
                    for alt in vocab.ambiguous_pinyin.get(key) or ():
                        alts.add(alt)
                if len(cands) > 1 or (not cands and alts):
                    if not _in_negation(src, run_start + i):
                        ambiguous.append((w, tuple(sorted(cands or alts, key=len, reverse=True))))
                    continue
                if not cands:
                    continue
                fixed = next(iter(cands))
                kind = cands[fixed]
                if fixed == w:
                    continue
                global_start = run_start + i
                if _in_negation(src, global_start):
                    continue
                # 16日测试问题：机场类两字目标必须自带地理后缀才算证据（防常用词同音误伤）。
                if kind == "airport" and not _airport_target_grounded(
                    fixed, w, run[i + L :]
                ):
                    continue
                if strict_context and not _kind_allowed(kind, src, run[i + L :]):
                    continue
                hit = (w, fixed, kind)
                advance = L
                break
            if hit is not None:
                raw, fixed, kind = hit
                out.append(fixed)
                corrections.append(Correction(raw=raw, fixed=fixed, kind=kind))
                i += advance
            else:
                out.append(run[i : i + advance])
                i += advance
        pos = run_end

    out.append(src[pos:])
    return EntityFixResult(text="".join(out), corrections=corrections, ambiguous=ambiguous)


def fix_entities(
    text: str,
    *,
    vocab: EntityVocab,
    max_corrections: int = 4,
    strict_context: bool = True,
) -> tuple[str, list[Correction]]:
    """兼容简洁调用：返回 (纠正后文本, 纠正列表)。"""
    res = analyze_entities(
        text,
        vocab=vocab,
        max_corrections=max_corrections,
        strict_context=strict_context,
    )
    return res.text, res.corrections


@lru_cache(maxsize=1)
def place_vocab() -> EntityVocab:
    """进程内城市/省词典（不碰数据库，可在纯解析/测试里安全调用）。"""
    return _build_vocab_cached((), ())


@lru_cache(maxsize=1)
def default_vocab() -> EntityVocab:
    """进程内默认词典：城市/省 + airport_kb（取不到就只用城市/省）。

    机场表来自数据库，进程内缓存一次；启动后机场库变更需重启生效。
    """
    rows: list[dict[str, Any]] = []
    try:
        from app.aviation.service import _load_airport_kb_rows

        rows = list(_load_airport_kb_rows() or [])
    except Exception:  # pragma: no cover - 无数据库时退化为城市/省
        rows = []
    return build_vocab(airport_rows=rows)


def correction_tags(corrections: Iterable[Correction]) -> list[str]:
    return [c.tag() for c in corrections if isinstance(c, Correction)]


def first_guess(corrections: Iterable[Correction]) -> str:
    """澄清话术用：第一个纠正后的规范名。"""
    for c in corrections:
        if c.confident:
            return c.fixed
    return ""
