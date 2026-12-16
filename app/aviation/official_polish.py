"""官网原文的**代码层清洗** + **LLM 轻润色**（模块二）。

定位
----
Agent 1 / Agent 4 / 兜底路径拿到的官网原文有两种形态：

  - **DB 精准行**（`### 1. 淋浴与过夜休憩` + `- 位置：` + `- 详情：`）→ 规整
  - **RAG 切片**（官网 PDF 转文本后的片段）→ 脏

RAG 切片的脏有四类（实测 PVG navigation 分类）：

  (i)   相邻切片**重叠**（512 字硬切导致，摘录1 结尾 = 摘录2 开头）
  (ii)  **标签前缀重复**（`T1：T1：二层到达大厅` —— 表格/列表标记转文本残留）
  (iii) **悬空表格引用**（`（上表数据来自…）` —— 表已被转成文本，引用成了孤儿）
  (iv)  **章节序号**（`一、乘机指引`、`（一）国内出发`）—— 对查信息的旅客无意义

处理顺序：**代码先清洗 → LLM 再轻润色 → 代码验收 → 不过则回落清洗后的原文**。

为什么代码清洗在前：这些是**确定性的脏**，靠模型每次现场判断不稳定
（这次去掉了下次可能漏），而且清洗后 LLM 的输入干净、失败率低。

①②（清洗）③（润色）都在本文件，但分函数、可单独测试。
"""

from __future__ import annotations

import re
from typing import Any

# --- ① 切片重叠去重 ------------------------------------------------------


def _longest_overlap(a: str, b: str, *, max_scan: int = 200) -> int:
    """求 a 结尾与 b 开头的最长公共子串长度（字符级）。

    RAG 切片是固定长度硬切，相邻切片共享一段内容 —— 摘录1 的结尾
    与摘录2 的开头完全相同（实测重叠 64 字符）。

    从长到短扫描，第一个完全相等的即最长重叠。
    """
    n = min(max_scan, len(a), len(b))
    for size in range(n, 0, -1):
        if a[-size:] == b[:size]:
            return size
    return 0


def dedupe_rag_chunks(chunks: list[str]) -> list[str]:
    """合并 RAG 切片并去掉相邻重叠。

    为什么要去重：重叠部分会让同一事实出现两次。
    实测「T2国内登机口含C54—C96…C220—C231」在摘录1 尾和摘录2 头各出现一次，
    润色后仍是重复 —— 用户看到「序号都写下来、显得呆笨」的一部分成因就在这。

    合并判据（两条，命中任一即合并）：
      1. **完全包含**：b 被 a 覆盖，或 a 被 b 覆盖 → 取更长的那份。
      2. **首尾重叠**：a 的结尾与 b 的开头有公共子串 → 拼接。

    为什么第 1 条必须单独判：重叠下限若设 8（防巧合匹配），
    「AAA」+「AAABBB」这种短片段就合不了 —— 但它确实是重叠。
    「完全包含」没有巧合风险，可以无条件判。
    """
    parts: list[str] = []
    for raw in chunks:
        seg = str(raw or "").strip()
        if not seg:
            continue
        if not parts:
            parts.append(seg)
            continue
        prev = parts[-1]
        # ① 完全包含（无巧合风险）
        if seg in prev:
            continue
        if prev in seg:
            parts[-1] = seg
            continue
        # ② 首尾重叠
        overlap = _longest_overlap(prev, seg)
        if overlap:
            parts[-1] = prev + seg[overlap:]
        else:
            parts.append(seg)
    return parts


# --- ② 脏数据清洗 -------------------------------------------------------

# 标签前缀：表格/列表转文本后残留的「T1：」「S2：」这类行首标记。
# 实测会出现「T1：T1：一层到达大厅」—— 前缀重复两次。
_LABEL_PREFIX_RE = re.compile(r"^((?:T\d|S\d|卫星厅|国内|国际)[^：:]{0,6})[：:]\s*")
# 悬空表格引用：表已被转成文本，引用成了孤儿（读者看不到「上表」）。
# 实测：「注：上表数据来自上海机场集团公开资料与机场总规公开介绍，其中T1面积…」
#
# 清理策略：**只摘掉「上表」这个指示词**（及其括号/「注：」前缀），
# 保留句子里其余的来源说明 —— 「数据来自上海机场集团公开资料」本身
# 还是有价值的信息（告诉用户数据出处）。
#
# ⚠️ 不能用「上表…某分隔符」的整体匹配：那样会把
# 「数据来自上海机场集团公开资料」一起吃掉（那是有效信息）。
_DANGLING_TABLE_RE = re.compile(
    r"[（(]?\s*(?:注[：:])?\s*上表\s*(?:数据|内容|信息)?\s*(?:来自|见|参见)?\s*"
)
_DANGLING_TABLE_LEFTOVER_RE = re.compile(r"^[，,、；;。\s]+|[，,、；;。\s]+$")
# 章节序号：中文序号 + 顿号，或括号序号。保留序号后的**语义标题**。
_SECTION_NUM_RE = re.compile(r"^[（(]?[一二三四五六七八九十百]+[）)、]\s*")
# 章节序号后必须还有内容，否则整行只是一个序号（该行无信息量）
_ONLY_SECTION_NUM_RE = re.compile(r"^[（(]?[一二三四五六七八九十百]+[）)、]\s*$")


def strip_label_prefix(line: str) -> str:
    """去掉行首的表格标签前缀，并消除重复。

    实测两处脏：
      - 「T1：T1：一层到达大厅」→ 标签出现两次 → 「T1：一层到达大厅」
      - 「T2：T2：二层混流层到达」→ 「T2：二层混流层到达」

    为什么只去**一层**：`T1：` 是有信息量的（指明是哪个航站楼），
    去掉就丢了上下文。重复的那层才是脏数据。

    非标签行原样返回。
    """
    text = str(line or "")
    if not text.strip():
        return text
    m = _LABEL_PREFIX_RE.match(text)
    if not m:
        return text
    label = m.group(1)
    rest = text[m.end() :]
    # 前缀重复 → 只留一层
    m2 = _LABEL_PREFIX_RE.match(rest)
    if m2 and m2.group(1) == label:
        rest = rest[m2.end() :]
    return f"{label}：{rest}" if rest.strip() else text


def strip_dangling_table_ref(line: str) -> str:
    """去掉悬空的「上表」指示词，保留来源说明。

    「上表」指向一张已经被转成文本的表 —— 读者根本看不到表，
    这个指示词就变成了「指向一个不存在的东西」，只会让人困惑。

    实测整行：
        注：上表数据来自上海机场集团公开资料与机场总规公开介绍，其中T1面积…
    处理后：
        数据来自上海机场集团公开资料与机场总规公开介绍，其中T1面积…

    「数据来自…公开资料」这部分**保留** —— 它告诉用户数据出处，是有效信息。
    """
    text = str(line or "")
    if "上表" not in text:
        return text
    cleaned = _DANGLING_TABLE_RE.sub("", text, count=1)
    # 去掉指示词后可能留下孤立括号（「（上表）」→「）」）
    cleaned = re.sub(r"[（(]\s*[）)]", "", cleaned)
    cleaned = re.sub(r"^[）)\]】]+", "", cleaned.strip())
    cleaned = _DANGLING_TABLE_LEFTOVER_RE.sub("", cleaned.strip())
    return cleaned


def strip_section_number(line: str) -> str:
    """去掉章节序号，**保留语义化标题**。

    实测：
      「二、乘机指引」  → 「乘机指引」
      「（一）国内出发」→ 「国内出发」

    为什么保留标题：「乘机指引」「值机与安检」「便民设施」是官网的
    **分类名**，有信息量；而「一、」「（一）」只是序号，对查具体信息的
    旅客没有意义 —— 用户看到「序号都写下来」会觉得呆笨。

    注意：标题行去序号后仍应保持**独立成行**（层次感靠换行体现）。
    """
    text = str(line or "")
    if not text.strip():
        return text
    if _ONLY_SECTION_NUM_RE.match(text.strip()):
        # 整行只有序号 → 无信息量，整行去掉（交给调用方判断）
        return ""
    m = _SECTION_NUM_RE.match(text)
    if m:
        return text[m.end() :]
    return text


def clean_official_lines(lines: list[str]) -> list[str]:
    """对官网原文逐行做 ② 三类清洗，返回清洗后的行。

    顺序：标签前缀 → 悬空表格引用 → 章节序号。

    ⚠️ 这一层是**纯规则**的，只去掉确定性脏数据，不改写内容。
    """
    out: list[str] = []
    for raw in lines:
        text = strip_label_prefix(str(raw or ""))
        text = strip_dangling_table_ref(text)
        text = strip_section_number(text)
        if not text.strip():
            # 整行被清空 → 可能是「只有序号」的行，或清洗后无内容
            continue
        out.append(text)
    return out


# RAG 摘录小节标题（工具 markdown 里是「### 摘录 N」）
_RAG_SNIPPET_HEAD_RE = re.compile(r"^\s*#{1,6}\s*摘录\s*\d+\s*$", re.M)
# 已经过 `clean_tool_markdown` 的形态：标题被换成「**官网指引摘录**」
_RAG_SNIPPET_TITLE_RE = re.compile(r"^\s*\*\*官网指引摘录\*\*\s*$", re.M)
# 工具 markdown 里的「## 流程指引补充…」内部小节标题
_RAG_SECTION_HEAD_RE = re.compile(
    r"^\s*#{1,6}\s*(?:流程指引补充|数据库硬事实|机场基础信息).*$", re.M
)
# 检索模式行（内部诊断信息）
_RAG_MODE_RE = re.compile(r"^\s*[-*]?\s*检索模式[：:].*$", re.M)
# details 的 jsonb 包装键
_DETAIL_WRAPPER_KEY_RE = re.compile(
    r"^\s*-\s*(?:text|content|body|value)\s*[:：]\s*(.*)$", re.M
)
# 机场基础信息条目（KB 字段清单，不是服务内容）
_BASE_INFO_ITEM_RE = re.compile(
    r"^\s*-\s*(?:名称|城市|别名|运营规则)\s*[:：].*$", re.M
)
# 内部提示行（「本问未精准命中库表服务行」等）—— 不该给用户看
_INTERNAL_HINT_RE = re.compile(
    r"^\s*[\（(【]?\s*(?:本问未精准命中|未精准命中|本问未命中|无精准命中)"
    r"[^）)】\n]*[\）)】]?\s*$",
    re.M,
)
# markdown 标题里的**阿拉伯数字序号**（`### 1. 淋浴与过夜休憩`）
# → 保留标题语义（`淋浴与过夜休憩`），只去序号。
_MD_HEADING_NUM_RE = re.compile(r"^(\s*#{1,6}\s*)\d+[、.．]\s*", re.M)


def clean_official_markdown(md: str) -> str:
    """清洗工具 markdown 里的**官网正文**部分（①+②）。

    处理顺序：
      1. 拆出 RAG 摘录小节 → 相邻重叠去重（①）
      2. 去内部标题 / 检索模式行 / details 包装键 / 基础信息条目
      3. 逐行做 ② 三类清洗（标签前缀 / 悬空引用 / 章节序号）

    返回**清洗后的正文**（可直接喂给 LLM 润色，也可直接给用户）。

    ⚠️ 这一层是**纯规则**的，不改写任何内容 —— 只去掉确定性脏数据。
    """
    text = str(md or "")
    if not text.strip():
        return ""

    # ① RAG 摘录分段去重
    #    两种形态都要认：工具原始 markdown 的「### 摘录 N」，
    #    以及经 `clean_tool_markdown` 换过的「**官网指引摘录**」。
    #
    #    注意：去重是**跨相邻摘录**的（摘录1 尾 = 摘录2 头，实测重叠 64 字），
    #    而 `**官网指引摘录**` 是每个摘录的标题 —— 合并后标题会重复。
    #    这里把标题当**分隔标记**消费掉，合并完再补一个统一的标题。
    chunk_marks = list(_RAG_SNIPPET_HEAD_RE.finditer(text))
    chunk_marks += list(_RAG_SNIPPET_TITLE_RE.finditer(text))
    chunk_marks.sort(key=lambda m: m.start())
    chunks: list[str] = []
    pos = 0
    for m in chunk_marks:
        if m.start() > pos:
            chunks.append(text[pos : m.start()])
        pos = m.end()
    if pos < len(text):
        chunks.append(text[pos:])
    merged = dedupe_rag_chunks(chunks)
    has_rag = bool(chunk_marks)

    body = "\n\n".join(c for c in merged if c.strip())
    if not body.strip():
        return ""

    # ② 内部信息与脏数据
    body = _RAG_SECTION_HEAD_RE.sub("", body)
    body = _RAG_MODE_RE.sub("", body)
    body = _INTERNAL_HINT_RE.sub("", body)
    body = _DETAIL_WRAPPER_KEY_RE.sub(r"  - \1", body)
    # markdown 标题的阿拉伯数字序号（`### 1. 淋浴与过夜休憩` → `### 淋浴与过夜休憩`）
    body = _MD_HEADING_NUM_RE.sub(r"\1", body)

    lines: list[str] = []
    seen_base: set[str] = set()
    for raw in body.splitlines():
        stripped = raw.strip()
        if _BASE_INFO_ITEM_RE.match(stripped):
            if stripped in seen_base:
                continue
            seen_base.add(stripped)
            continue
        lines.append(raw)

    cleaned = clean_official_lines(lines)
    out = "\n".join(cleaned)
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    # RAG 摘录：合并后补一个统一标题（原本每个摘录各有一个标题，
    # 去重后重复出现 —— 用户看到「**官网指引摘录**」出现两次只会困惑）
    if has_rag and out.strip():
        out = "**官网指引摘录**\n" + out
    return out


# --- ③ LLM 轻润色 -------------------------------------------------------

# 润色结果的最短长度（低于此值直接回落清洗后的原文）
_MIN_ACCEPT_CHARS = 40
# 长度比下限：润色后不得比原文短太多（短太多 = 丢信息）
_MIN_LENGTH_RATIO = 0.4
# 长度比上限：不得比原文长太多（长太多 = 自行补充）
_MAX_LENGTH_RATIO = 2.0

OFFICIAL_POLISH_SYSTEM = (
    "你是机场服务助手，负责把给定的机场官网原文改写成一段**自然、易读**的中文说明，"
    "让旅客一眼看懂机场的流程与设施。\n"
    "硬性要求：\n"
    "1. 只使用给定原文中的信息。**不得新增任何事实**（地点、时间、数量、"
    "通道号、面积、政策一律不得编造或推算）。\n"
    "2. 所有数字、时间、编号、楼号、通道号必须**原样保留**"
    "（保留「约」「近」「A—M」这类限定与区间写法，不得取整、换算、"
    "改写单位或省略）。\n"
    "3. 不得把「查到的部分」说成全部（不说「只有」「全部」「就这些」）。\n"
    "4. 不得作强承诺（不说「保证」「一定」「绝对」「肯定」）。\n"
    "5. **保留原文的段落层次**：原文里的分类标题（如「乘机指引」「国内出发」"
    "「值机岛分布」）要保留为独立的一行，只是不要在前面加「一、」「（一）」"
    "这类序号。\n"
    "6. 不得输出 markdown 符号（不要 #、-、** 等），只输出正文本身。\n"
    "7. 不要复述用户的问题，不要客套，不要「根据官网」这类空话开头。\n"
    "8. 篇幅与原文相当，不要大幅压缩也不要大幅扩写。"
)


def build_official_polish_prompt(
    *,
    query: str,
    airport_label: str,
    body: str,
) -> str:
    """喂给模型的数据块（原文全文，不加任何提示性包装）。"""
    return (
        f"用户问的是：{query}\n"
        f"机场：{airport_label}\n\n"
        "以下是官网原文，请改写成自然易读的中文：\n"
        "----------\n"
        f"{body}\n"
        "----------\n"
        "只输出改写后的正文。"
    )


# --- 验收工具 ------------------------------------------------------------

_NUM_RE = re.compile(r"\d+(?:\.\d+)?")


def _norm_num(raw: str) -> str:
    """数字归一：'455' / '455.0' → '455'；'1.10' → '1.1'。"""
    try:
        f = float(str(raw))
    except (TypeError, ValueError):
        return str(raw)
    if f == int(f):
        return str(int(f))
    return f"{f:g}"


def _norm_nums_in(text: str) -> set[str]:
    return {_norm_num(m) for m in _NUM_RE.findall(str(text or ""))}


# 关键实体：航站楼/卫星厅编号、通道号、区域代号 —— 这些丢了用户就没法用了
_ENTITY_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?:T\d|S\d|"
    r"[A-Z]\d{1,3}(?:—[A-Z]\d{1,3})?|"
    r"[A-Z]\d{1,3}"
    r")"
    r"(?![A-Za-z0-9])"
)

# 强承诺（机场语境）：保证/绝对/肯定/一定 + 有/能/可
_STRONG_CLAIM_RE = re.compile(
    r"(?:保证|绝对|肯定|一定|必定|保准|百分百|绝对能|肯定能)"
    r"[^。；;！!？?\n]{0,10}"
    r"(?:有|能|可|会|提供|开放|营业|开通|设)",
)

# 完整性断言：把「查到的这部分」说成全部
#
# ⚠️ 「一共」「总共」**不算**完整性断言 —— 它们后面跟的是数量，
# 描述的是原文里的事实（原文「共12个值机岛」→「一共设了12个值机岛」）。
# 误判一次就会把完全合规的润色整段丢掉。
# 真正的完整性断言是「只有」「全部」「就这些」「所有」这类**穷举词**。
_EXCLUSIVE_RE = re.compile(
    r"(?:只有|就这(?:些|个|家)?|全部|所有|均已|均已覆盖)"
    r"[^。；;！!？?\n]{0,8}"
    r"(?:家|个|处|条|是|项|的|区|座|层|流程|设施|规定)"
)

_MD_BULLET_RE = re.compile(r"^\s*[-*+]\s+", re.M)
_MD_HEAD_RE = re.compile(r"^\s*#{1,6}\s+", re.M)


def _clean_model_text(text: str) -> str:
    """去掉模型可能带出的 markdown 痕迹。"""
    body = str(text or "").strip()
    body = _MD_HEAD_RE.sub("", body)
    body = _MD_BULLET_RE.sub("", body)
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    body = "".join(lines) if len(lines) > 1 else (lines[0] if lines else "")
    return body.strip()


def _split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[。！？!?\n])", str(text or ""))
    return [p for p in parts if p and p.strip()]


def validate_official_polish(
    text: str,
    original: str,
) -> tuple[str, list[str]]:
    """代码验收（**严格版**）：返回 (清洗后正文, 违规标签)。

    严格版 = **关键实体一个不少**。官网信息删错了用户会误事，
    而「呆」只是体验问题 —— 宁可呆不可错。

    违规标签：
      official_polish_empty            空输出
      official_polish_strong_claim     强承诺（「保证有过夜设施」）
      official_polish_exclusive        完整性断言（「就这5个值机岛」）
      official_polish_number_drift     数字越界（原文没有的数字）
      official_polish_entity_lost      关键实体丢失（航站楼号/通道号）
      official_polish_too_short        太短
      official_polish_length_ratio     长度比失衡（丢信息或自行扩写）

    违规处理分两类：
      - **可局部修**（强承诺 / 完整性断言 / 数字越界）→ **删掉违规句**，
        再对剩余内容复检；复检通过就用（标签保留，提示曾删过）。
      - **不可局部修**（关键实体丢失 / 太短 / 长度比失衡）→ **整段丢弃**，
        回落清洗后的原文。

    为什么不全丢：LLM 输出有随机性 —— 同一问句这次说「只有12个值机岛」，
    下次就正常。整段丢弃会让一次抖动浪费整段润色。
    删句后复检能保证「剩下的内容仍然是忠实于原文的」。
    """
    body = _clean_model_text(text)
    if not body:
        return "", ["official_polish_empty"]

    src = str(original or "")
    src_nums = _norm_nums_in(src)
    src_entities = {e for e in _ENTITY_RE.findall(src)}

    # ⚠️ 顺序要紧：**先判长度**，再判实体。
    # 短文本必然丢实体（entity_lost 会抢先触发），那就永远看不到
    # 「太短」/「长度比失衡」这两个更准确的诊断。
    if len(body) < _MIN_ACCEPT_CHARS:
        return "", ["official_polish_too_short"]
    src_len = len(src.strip())
    if src_len:
        ratio = len(body) / src_len
        if ratio < _MIN_LENGTH_RATIO or ratio > _MAX_LENGTH_RATIO:
            return "", ["official_polish_length_ratio"]

    # --- 可局部修的违规：删句 + 复检 ---
    kept: list[str] = []
    flags: list[str] = []
    for sent in _split_sentences(body):
        if _STRONG_CLAIM_RE.search(sent):
            flags.append("official_polish_strong_claim")
            continue
        if _EXCLUSIVE_RE.search(sent):
            flags.append("official_polish_exclusive")
            continue
        sent_nums = _norm_nums_in(sent)
        if not sent_nums.issubset(src_nums):
            # 句子里有原文没有的数字 → 删这一句
            flags.append("official_polish_number_drift")
            continue
        kept.append(sent)

    repaired = "".join(kept).strip()
    if not repaired:
        return "", flags or ["official_polish_empty"]
    # 复检：删句后长度与实体是否还达标
    if len(repaired) < _MIN_ACCEPT_CHARS:
        return "", flags + ["official_polish_too_short"]
    if src_len:
        ratio = len(repaired) / src_len
        if ratio < _MIN_LENGTH_RATIO or ratio > _MAX_LENGTH_RATIO:
            return "", flags + ["official_polish_length_ratio"]
    out_entities = {e for e in _ENTITY_RE.findall(repaired)}
    lost = src_entities - out_entities
    if lost:
        # 删句把关键实体也删掉了 → 整段不可用
        return "", flags + ["official_polish_entity_lost"]

    return repaired, flags


async def polish_official_body(
    *,
    qwen: Any,
    query: str,
    airport_label: str,
    body: str,
    timeout_s: float = 12.0,
    max_tokens: int = 1600,
    model: str | None = None,
) -> tuple[str | None, list[str]]:
    """LLM 轻润色官网原文。返回 (正文 or None, 标签)。

    **None = 不可用**（超时 / 异常 / 验收不过）→ 调用方回落清洗后的原文。

    三道防线（与 `poi_polish` 同构）：
      1. **prompt 红线**（软约束）：不得新增事实、不得改数字。
      2. **代码验收**（硬约束）：数字集合、关键实体、长度比、强承诺 ——
         **不靠模型自觉**。
      3. **回落**（终局）：回落清洗后的原文（准确但呆），不回落空。
    """
    import asyncio

    tags: list[str] = []
    src = str(body or "").strip()
    if not src:
        return None, ["official_polish_empty_input"]
    if qwen is None or not getattr(qwen, "configured", False):
        return None, ["official_polish_skipped"]

    user = build_official_polish_prompt(
        query=query, airport_label=airport_label, body=src
    )
    try:
        raw, _tin, _tout = await asyncio.wait_for(
            qwen.chat(
                system=OFFICIAL_POLISH_SYSTEM,
                user=user,
                temperature=0.3,
                max_tokens=max_tokens,
                model=model,
            ),
            timeout=timeout_s,
        )
    except asyncio.TimeoutError:
        return None, ["official_polish_timeout"]
    except Exception as exc:  # 网络/鉴权/模型异常一律降级
        tags.append(f"official_polish_error:{type(exc).__name__}")
        return None, tags

    out, vflags = validate_official_polish(str(raw or ""), src)
    if vflags:
        tags.extend(vflags)
    # ⚠️ 区分「已删句修好」与「整段不可用」：
    #   - validate 返回**非空正文** → 删句后仍忠实于原文 → 可用
    #   - 返回**空正文** → 关键实体丢了/太短 → 整段不可用 → 回落
    if not out:
        return None, tags or ["official_polish_invalid"]
    if vflags:
        # 删句修好的情况：正文可用，但要标明曾删过（便于观测）
        tags.append("official_polish_repaired")
    return out, ["official_polish_llm"] + tags
