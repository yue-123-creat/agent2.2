"""稳定用户事实卡：跨轮要记住的短事实，单独存 STM slots。

为什么需要它：`stm_summary` 是有损压缩，实测会把「非出行相关」的信息判掉
（名字、爱吃的水果都可能在摘要里被标成「不构成有效行程要素」而不保留）；
而这类信息恰恰是闲聊/陪伴记忆最需要的。所以另立一张结构化事实卡，
不参与摘要裁剪，也不占用摘要字数上限。

只做**保守**抽取：命中不了就不记，宁可少记也不误记。
值一律截短，避免把整句话塞进 slots。
"""

from __future__ import annotations

import re
from typing import Any

# (事实键, 正则)。group(1) 是值。
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("name", re.compile(r"我(?:叫|名字叫|的名字是)\s*([\u4e00-\u9fffA-Za-z]{1,12})")),
    ("home_city", re.compile(r"我(?:常住|住在|家在|来自)\s*([\u4e00-\u9fff]{2,10})")),
    ("secret", re.compile(r"暗号\s*(?:是|为|[:：])?\s*([A-Za-z0-9][A-Za-z0-9\-_]{1,19})")),
]

# 喜好：「我最喜欢的水果是芒果」→ like_水果=芒果；「我喜欢吃火锅」→ like_偏好=火锅
_LIKE_KIND_RE = re.compile(
    r"我(?:最)?喜欢(?:吃)?(?:的)?([\u4e00-\u9fff]{1,4})[是为：:]\s*([\u4e00-\u9fffA-Za-z0-9]{1,8})"
)
_LIKE_BARE_RE = re.compile(r"我(?:最)?喜欢(?:吃)?([\u4e00-\u9fffA-Za-z0-9]{1,8})")

MAX_ITEMS = 12
MAX_VALUE_CHARS = 20

# 疑问代词的「值」不是事实：「我叫什么名字」「我最喜欢的水果是什么」必须忽略。
_INTERROGATIVE_RE = re.compile(r"(?:什么|啥|哪|谁|多少|几|怎么|怎样|如何)")

# 事实卡的中文标签（注入 prompt 用）
LABELS: dict[str, str] = {
    "name": "称呼",
    "home_city": "常住城市",
    "secret": "暗号",
}


def _clean(value: str) -> str:
    return (value or "").strip()[:MAX_VALUE_CHARS]


def _is_fact_value(value: str) -> bool:
    """值必须像事实：非空、不是疑问代词。"""
    v = (value or "").strip()
    if not v:
        return False
    return not _INTERROGATIVE_RE.search(v)


def extract_user_facts(text: str) -> dict[str, str]:
    """从一句用户原话里抽稳定事实；没有就返回空 dict。"""
    q = (text or "").strip()
    if not q:
        return {}
    found: dict[str, str] = {}
    for key, pat in _PATTERNS:
        m = pat.search(q)
        if not m:
            continue
        value = _clean(m.group(1))
        if _is_fact_value(value):
            found[key] = value
    m = _LIKE_KIND_RE.search(q)
    if m:
        kind, value = _clean(m.group(1)), _clean(m.group(2))
        if _is_fact_value(kind) and _is_fact_value(value):
            found[f"like_{kind}"] = value
    else:
        m = _LIKE_BARE_RE.search(q)
        if m:
            value = _clean(m.group(1))
            if _is_fact_value(value):
                found["like_偏好"] = value
    return found


def merge_user_facts(current: Any, patch: dict[str, str]) -> dict[str, str]:
    """合并事实卡：新值覆盖旧值，最多保留 MAX_ITEMS 条（先留最新）。"""
    base: dict[str, str] = {}
    if isinstance(current, dict):
        for k, v in current.items():
            if isinstance(v, str) and v.strip():
                base[str(k)] = v.strip()[:MAX_VALUE_CHARS]
    for k, v in (patch or {}).items():
        if isinstance(v, str) and v.strip():
            base.pop(str(k), None)  # 覆盖后重新插入，保证「最新在后」
            base[str(k)] = v.strip()[:MAX_VALUE_CHARS]
    if len(base) > MAX_ITEMS:
        base = dict(list(base.items())[-MAX_ITEMS:])
    return base


def format_user_facts(facts: Any) -> str:
    """事实卡 → 一行中文（注入 facts 载荷）。空则返回空串。"""
    if not isinstance(facts, dict) or not facts:
        return ""
    parts: list[str] = []
    for k, v in facts.items():
        if not isinstance(v, str) or not v.strip():
            continue
        key = str(k)
        if key.startswith("like_"):
            label = f"喜欢{key[len('like_'):]}" if key[len("like_") :] != "偏好" else "偏好"
        else:
            label = LABELS.get(key, key)
        parts.append(f"{label}：{v.strip()}")
    return "；".join(parts)
