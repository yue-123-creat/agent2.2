"""通用 docx → 纯文本提取（保留标题层级标记）。

机场指引文档（旅客服务信息汇编）都是「标题 + 正文 + 表格」结构。
切块入库的前提是把 docx 拆成带层级标记的纯文本，再按分类/章节切分。

产出格式（每行一段）：
    # 一、机场概况            ← 标题（按 outlineLvl/样式判定）
    正文段落……
    | 列1 | 列2 |             ← 表格转 markdown 行
    | --- | --- |

用法:
    python scripts/docx_to_text.py "D:/Projects/三亚凤凰国际机场官网信息汇编-1111.docx" \
        -o data/knowledge/_syx_01_raw.txt
"""

from __future__ import annotations

import argparse
import re
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

sys.stdout.reconfigure(encoding="utf-8")

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _text_of(node: ET.Element) -> str:
    """取一个 w:p / w:tc 里的所有文本（含 tab / br）。"""
    parts: list[str] = []
    for el in node.iter():
        tag = el.tag
        if tag == f"{W}t":
            parts.append(el.text or "")
        elif tag == f"{W}tab":
            parts.append("\t")
        elif tag in (f"{W}br", f"{W}cr"):
            parts.append("\n")
    return "".join(parts).strip()


def _is_heading(p: ET.Element, styles: dict[str, str]) -> int:
    """判断段落层级：0=正文，1..6=标题级别。

    关键：不能只靠「中文序号开头」判标题——正文里的编号条款
    （「1. 确认行李领取的位置；」）也会命中，会把正文切成标题。
    判定顺序：
      1) outlineLvl / 样式名（Word 自己的标记，最可靠）
      2) 文本形态兜底，但要求「序号 + 短文本 + 不以分号/逗号结尾」
         且长度不过长（章节名短，条款长）
    """
    txt = _text_of(p)
    # 1) outlineLvl（Word 大纲级别）
    ppr = p.find(f"{W}pPr")
    if ppr is not None:
        ol = ppr.find(f"{W}outlineLvl")
        if ol is not None:
            try:
                return int(ol.get(f"{W}val", "9")) + 1
            except ValueError:
                pass
        ps = ppr.find(f"{W}pStyle")
        if ps is not None:
            style_id = ps.get(f"{W}val", "")
            name = styles.get(style_id, "")
            m = re.search(r"(?:heading|标题)\s*(\d)", name, re.I)
            if m:
                return int(m.group(1))
            if re.search(r"(?:heading|标题)", name, re.I):
                return 1

    if not txt:
        return 0

    # 2) 文本形态兜底
    #    条款特征：以分号/逗号/句号结尾，或长度偏长 → 正文
    if txt.endswith(("；", ";", "，", ",", "。", ".")):
        return 0
    #    章节名一般不超过 30 字
    if len(txt) > 30:
        return 0
    #    纯数字/纯符号行（表格残留等）不算标题
    if not re.search(r"[一-鿿A-Za-z]", txt):
        return 0
    if re.match(r"^[（(]?[一二三四五六七八九十\d]+[）)、.．]\s*", txt):
        return 2
    if re.match(r"^（[一二三四五六七八九十\d]+）", txt):
        return 3
    return 0


def _table_to_md(tbl: ET.Element) -> list[str]:
    """表格转 markdown 行（首行为表头）。"""
    rows: list[list[str]] = []
    for tr in tbl.findall(f"{W}tr"):
        cells: list[str] = []
        for tc in tr.findall(f"{W}tc"):
            cells.append(_text_of(tc).replace("\n", " "))
        if any(c.strip() for c in cells):
            rows.append(cells)
    if not rows:
        return []
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    out = ["| " + " | ".join(rows[0]) + " |"]
    out.append("| " + " | ".join(["---"] * width) + " |")
    for r in rows[1:]:
        out.append("| " + " | ".join(r) + " |")
    return out


def extract_docx(path: Path) -> str:
    """提取 docx 正文为纯文本。"""
    with zipfile.ZipFile(path) as z:
        doc_xml = z.read("word/document.xml")
        styles: dict[str, str] = {}
        if "word/styles.xml" in z.namelist():
            try:
                st = ET.fromstring(z.read("word/styles.xml"))
                for s in st.findall(f"{W}style"):
                    sid = s.get(f"{W}styleId", "")
                    nm = s.find(f"{W}name")
                    styles[sid] = (nm.get(f"{W}val", "") if nm is not None else "")
            except ET.ParseError:
                pass

    root = ET.fromstring(doc_xml)
    body = root.find(f"{W}body")
    if body is None:
        return ""

    lines: list[str] = []
    for el in body:
        if el.tag == f"{W}p":
            txt = _text_of(el)
            if not txt:
                continue
            lvl = _is_heading(el, styles)
            if lvl:
                lines.append(f"{'#' * min(lvl, 6)} {txt}")
            else:
                lines.append(txt)
        elif el.tag == f"{W}tbl":
            lines.extend(_table_to_md(el))
            lines.append("")

    # 压缩连续空行
    out: list[str] = []
    for ln in lines:
        if not ln.strip() and out and not out[-1].strip():
            continue
        out.append(ln)
    return "\n".join(out).strip() + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("docx", help="docx 文件路径")
    ap.add_argument("-o", "--out", default="", help="输出 txt 路径")
    args = ap.parse_args()

    src = Path(args.docx)
    if not src.is_file():
        raise SystemExit(f"missing {src}")
    text = extract_docx(src)
    out = Path(args.out) if args.out else src.with_suffix(".txt")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")

    heads = [ln for ln in text.splitlines() if ln.startswith("#")]
    print(f"{src.name} -> {out}")
    print(f"  chars={len(text)}  lines={len(text.splitlines())}  headings={len(heads)}")
    for h in heads[:40]:
        print(f"    {h}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
