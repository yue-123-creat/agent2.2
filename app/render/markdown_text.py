"""Lightweight Markdown → plain text (no extra deps; mini-program friendly)."""

from __future__ import annotations

import re
from collections.abc import Iterator

from app.render.https_url import ensure_https_url
from app.render.text_width import display_width, pad_to_width, truncate_to_width

_CODE_FENCE = re.compile(r"```[\w+-]*\n?([\s\S]*?)```", re.MULTILINE)
_INLINE_CODE = re.compile(r"`([^`]+)`")
_IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
_LINK = re.compile(r"(?<!!)\[([^\]]+)\]\([^)]+\)")
_HEADING = re.compile(r"^#{1,6}\s*", re.MULTILINE)
_BOLD_ITALIC = re.compile(r"(\*\*\*|___|\*\*|__|\*|_)(.+?)\1")
_STRIKE = re.compile(r"~~(.+?)~~")
_BLOCKQUOTE = re.compile(r"^>\s?", re.MULTILINE)
_HR = re.compile(r"^(\s*[-*_]\s*){3,}$", re.MULTILINE)
_UL = re.compile(r"^(\s*)([-*+])\s+", re.MULTILINE)
_OL = re.compile(r"^(\s*)\d+\.\s+", re.MULTILINE)
# 三个及以上换行（中间可夹空格/Tab）→ 段间最多保留一个空行，避免前端排版撕裂
_MULTI_NL = re.compile(r"\n(?:[ \t]*\n){2,}")
# 出口兜底：清掉未解析的图片占位符（含字面 [图片N]、全角等）
_LEAKED_PHOTO_PLACEHOLDER = re.compile(r"\[图片[^\]]*\]")
# markdown 表格：表头行 + 分隔行（|---|---|）+ 数据行
_TABLE_SEP_ROW = re.compile(r"^\s*\|?[\s:\-|]+\|[\s:\-|]*$")
_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")


def _is_table_sep_row(line: str) -> bool:
    """是否是表格的分隔行（`|---|---|` 或 `| :--- | ---: |`）。"""
    s = line.strip()
    if not s or "-" not in s:
        return False
    return bool(_TABLE_SEP_ROW.match(s))


def _render_tables_in_text(text: str) -> str:
    """把正文里连续的 markdown 表格块渲染成对齐的纯文本表格。

    只处理**连续行都像表格行**的块；中间夹了别的内容就当普通文本处理
    （避免把正文里的 `|` 竖线误判成表格）。
    """
    lines = (text or "").split("\n")
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        # 找表格块起点：当前行像表格行，且下一行是分隔行
        if (
            _TABLE_ROW.match(lines[i])
            and i + 1 < n
            and _is_table_sep_row(lines[i + 1])
        ):
            j = i + 2
            block = [lines[i], lines[i + 1]]
            while j < n and _TABLE_ROW.match(lines[j]):
                block.append(lines[j])
                j += 1
            out.extend(render_markdown_table(block))
            i = j
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


def render_markdown_table(lines: list[str]) -> list[str]:
    """把 markdown 表格渲染成**对齐的纯文本表格**。

    为什么自己排版而不是留着 `|`：小程序端不渲染 markdown 表格，
    裸的 `|` 会变成一堵竖线墙。这里按每列最宽内容对齐 —— 窄屏可读。

    ⚠️ 列宽必须用**显示宽度**而不是 `len()`：中文按 2 列宽，
    用 `len` 会让表头/分隔行/数据行互相对不上（实测偏差 20 列）。

    表头加粗标记（`**`）在 `markdown_to_plain` 后续会被剥掉，
    这里先剥一次避免宽度计算把 `**` 算进去。
    """
    rows: list[list[str]] = []
    header: list[str] = []
    for line in lines:
        if _is_table_sep_row(line):
            continue
        if not _TABLE_ROW.match(line):
            # 表格结束 → 后面可能还有别的内容
            if rows or header:
                break
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if not header and not rows:
            header = cells
        else:
            rows.append(cells)
    if not header:
        # 没有表头 → 把第一行当表头
        if not rows:
            return lines
        header = rows.pop(0)
    if not rows:
        return lines

    ncol = max([len(header)] + [len(r) for r in rows])
    header += [""] * (ncol - len(header))
    rows = [r + [""] * (ncol - len(r)) for r in rows]

    def clean(c: str) -> str:
        return c.replace("**", "").replace("__", "").strip()

    header = [clean(c) for c in header]
    rows = [[clean(c) for c in r] for r in rows]
    widths = [
        max(display_width(header[i]), max((display_width(r[i]) for r in rows), default=0))
        for i in range(ncol)
    ]

    def fmt(cells: list[str]) -> str:
        # ⚠️ **不能 rstrip** —— 末列的填充空格是保证各行等宽的一部分。
        # rstrip 掉末列填充后，表头行会比数据行短 1 列（末列是中文时
        # 表头「到达」宽 4、数据「16:25」宽 5，rstrip 后表头少 1）。
        # 尾随空格在窄屏渲染无影响，对齐才是关键。
        return "  ".join(
            pad_to_width(c, widths[i]) for i, c in enumerate(cells)
        )

    out = [fmt(header), "  ".join("-" * w for w in widths)]
    out.extend(fmt(r) for r in rows)
    return out


def collapse_excess_newlines(text: str) -> str:
    """把 \\n\\s*\\n\\s*\\n+ 压成 \\n\\n。"""
    return _MULTI_NL.sub("\n\n", text or "")


def upgrade_markdown_image_urls(text: str) -> str:
    """正文 ![](url) 内 URL 统一 https。"""

    def _repl(m: re.Match[str]) -> str:
        alt = m.group(1) or ""
        url = ensure_https_url((m.group(2) or "").strip())
        return f"![{alt}]({url})"

    return _IMAGE.sub(_repl, text or "")


def sanitize_agent_answer(text: str) -> str:
    """最终 answer 出口清洗：图片协议 + 残留占位符 + 多余空行。"""
    s = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    s = upgrade_markdown_image_urls(s)
    # 编号占位符应在 travel 管线已替换；此处清掉字面 [图片N] 等漏网
    s = _LEAKED_PHOTO_PLACEHOLDER.sub("", s)
    s = collapse_excess_newlines(s)
    return s.strip()


def extract_markdown_images(text: str) -> list[dict[str, str]]:
    """抽取正文 ![alt](url)，供 images 字段对齐（URL 统一 https）。"""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for m in _IMAGE.finditer(text or ""):
        alt = (m.group(1) or "").strip()
        url = ensure_https_url((m.group(2) or "").strip())
        if not url or url in seen:
            continue
        seen.add(url)
        out.append({"name": alt or "景点", "url": url, "role": "inline_md", "placement": "inline"})
    return out


def strip_markdown_images(text: str) -> str:
    """去掉 ![alt](url)，用于本轮不出图时清洗正文。"""
    s = _IMAGE.sub("", text or "")
    s = collapse_excess_newlines(s)
    return s.strip()


def markdown_to_plain(text: str) -> str:
    """Markdown → 可读纯文本；保留 ![alt](url) 以便图文混排。"""
    raw = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not raw.strip():
        return ""

    def _fence(m: re.Match[str]) -> str:
        body = (m.group(1) or "").strip("\n")
        return f"\n{body}\n"

    s = _CODE_FENCE.sub(_fence, raw)

    # 先抽出图片 MD，避免斜体 `_…_` / `__…__` 误伤 URL 中的下划线
    img_stash: list[str] = []

    def _stash_img(m: re.Match[str]) -> str:
        img_stash.append(m.group(0))
        return f"\x00IMG{len(img_stash) - 1}\x00"

    s = _IMAGE.sub(_stash_img, s)

    s = _LINK.sub(lambda m: (m.group(1) or "").strip(), s)
    s = _INLINE_CODE.sub(r"\1", s)
    s = _HEADING.sub("", s)
    s = _BLOCKQUOTE.sub("", s)
    s = _HR.sub("", s)
    s = _STRIKE.sub(r"\1", s)
    for _ in range(3):
        s2 = _BOLD_ITALIC.sub(r"\2", s)
        if s2 == s:
            break
        s = s2
    s = _UL.sub(r"\1", s)
    s = _OL.sub(r"\1", s)

    # markdown 表格 → 对齐的纯文本表格（小程序端不渲染 markdown 表格）
    s = _render_tables_in_text(s)

    s = s.replace("**", "").replace("__", "")
    s = collapse_excess_newlines(s)

    for i, raw_img in enumerate(img_stash):
        # 还原时顺带升 https，避免模型/资料里的 http 漏网
        restored = upgrade_markdown_image_urls(raw_img)
        s = s.replace(f"\x00IMG{i}\x00", restored)
    return s.strip()


def iter_plain_chunks(text: str, *, size: int = 24) -> Iterator[str]:
    """按字符块切分，供 SSE 流式推送（体感更快）。"""
    body = text or ""
    n = max(8, int(size))
    i = 0
    while i < len(body):
        yield body[i : i + n]
        i += n
