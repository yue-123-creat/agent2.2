"""显示宽度计算（中文/全角字符按 2 列宽）。

为什么需要
----------
`len("航班")` 返回 2，但它在等宽终端/小程序里占 **4 列**。用 `len` 对齐
中文表格，结果是每一行都错位 —— 表头、分隔行、数据行互相对不上。

实测（8 列航班表，`len` 对齐）：
    表头实际宽 70 / 分隔行 50 / 数据行 56   ← 20 列偏差

**必须**用显示宽度而不是字符数来算列宽。

规则
----
- East Asian Width 为 `W`（Wide）或 `F`（Fullwidth）→ 2 列
- 其余（ASCII、半角假名、组合符号）→ 1 列
- 组合字符（`Mn` 类，如声调符号）→ 0 列（它们叠在基字符上，不占位）
"""

from __future__ import annotations

import unicodedata

# 显示宽度为 2 列的字符类别
_WIDE = frozenset({"W", "F"})

# 零宽字符（组合记号、零宽空格等）
_ZERO_CATS = frozenset({"Mn", "Me", "Cf"})


def char_width(ch: str) -> int:
    """单字符的显示宽度（0 / 1 / 2）。"""
    if unicodedata.category(ch) in _ZERO_CATS:
        return 0
    if unicodedata.east_asian_width(ch) in _WIDE:
        return 2
    return 1


def display_width(text: str) -> int:
    """字符串的显示宽度（列数）。"""
    return sum(char_width(c) for c in str(text or ""))


def truncate_to_width(text: str, width: int, ellipsis: str = "…") -> str:
    """按显示宽度截断，超出部分用省略号代替。

    保证结果宽度 **<= width**（省略号本身也计入）。
    """
    s = str(text or "")
    if width <= 0:
        return ""
    if display_width(s) <= width:
        return s
    ell_w = display_width(ellipsis)
    if width <= ell_w:
        # 放不下省略号 → 硬截
        out = ""
        acc = 0
        for ch in s:
            w = char_width(ch)
            if acc + w > width:
                break
            out += ch
            acc += w
        return out
    budget = width - ell_w
    out = ""
    acc = 0
    for ch in s:
        w = char_width(ch)
        if acc + w > budget:
            break
        out += ch
        acc += w
    return out + ellipsis


def pad_to_width(text: str, width: int) -> str:
    """按显示宽度**右侧补空格**（用于列对齐）。

    超宽则原样返回（不截断）—— 截断由调用方决定。
    """
    s = str(text or "")
    pad = width - display_width(s)
    return s + " " * pad if pad > 0 else s
