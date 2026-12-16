"""Normalize image / CDN URLs to absolute https (WeChat mini-program blocks http)."""

from __future__ import annotations

import re

# 任意 URI scheme（data:、blob:、mailto:、tel:…）。
# 排除单字母（Windows 盘符 C:\），避免把本地路径误判成协议。
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]+:")


def ensure_https_url(url: str) -> str:
    """统一为绝对 https。

    - https://… 原样
    - http://… → https://…
    - //host/… → https://host/…
    - 无协议但像 host/path → 补 https://
    - 空、相对路径（单 /）、其它协议（data:…）原样
    """
    u = (url or "").strip()
    if not u:
        return u
    lower = u.lower()
    if lower.startswith("https://"):
        return u
    if lower.startswith("http://"):
        return "https://" + u[7:]
    if u.startswith("//"):
        return "https:" + u
    # 已有其它 scheme（data:、blob:、mailto:、tel:…）→ 原样返回。
    # data: URI 不能加 https:// 前缀，否则 base64 内联图片会被破坏。
    if _SCHEME_RE.match(u):
        return u
    scheme_host = u.split("?", 1)[0]
    if "://" in scheme_host:
        return u
    # 纯相对路径无法臆造 host
    if u.startswith("/") or " " in u:
        return u
    return "https://" + u
