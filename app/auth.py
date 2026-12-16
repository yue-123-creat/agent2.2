from __future__ import annotations

from fastapi import Header, HTTPException, Query, Request

from app.config import Settings


def _unauthorized(message: str) -> HTTPException:
    return HTTPException(status_code=401, detail={"code": "unauthorized", "message": message})


def _normalize_uid(raw: str) -> str:
    uid = (raw or "").strip()
    if not uid:
        raise _unauthorized("empty uid")
    # 网关注入 / mock 都禁止空白与控制字符，避免脏键污染会话与配额
    if any(ch.isspace() for ch in uid):
        raise _unauthorized("uid must not contain whitespace")
    return uid


def extract_bearer_token(authorization: str | None) -> str | None:
    raw = (authorization or "").strip()
    if not raw:
        return None
    parts = raw.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def parse_user_token(user_token: str, auth_mode: str = "mock") -> str:
    """兼容旧调用点：仅解析 body/query 里的 token（mock）。正式路径请用 resolve_request_uid。"""
    return resolve_request_uid(
        auth_mode=auth_mode,
        user_token=user_token,
        authorization=None,
        trusted_uid=None,
    )


def resolve_request_uid(
    *,
    auth_mode: str,
    user_token: str | None = None,
    authorization: str | None = None,
    trusted_uid: str | None = None,
    trusted_header_name: str = "X-Trusted-Uid",
) -> str:
    """按 AUTH_MODE 解析可信 uid。

    - mock：Authorization Bearer 优先，否则 body/query 的 user_token；形如 uid:<id>
    - trusted：只信网关注入头（默认 X-Trusted-Uid），忽略客户端自报身份
    """
    mode = (auth_mode or "mock").strip().lower()

    if mode == "trusted":
        raw = (trusted_uid or "").strip()
        if not raw:
            raise _unauthorized(f"missing trusted uid header {trusted_header_name}")
        return _normalize_uid(raw)

    if mode == "mock":
        token = extract_bearer_token(authorization) or (user_token or "").strip()
        if not token:
            raise _unauthorized(
                "expected Authorization: Bearer uid:<id> or user_token=uid:<id>"
            )
        if token.startswith("uid:"):
            return _normalize_uid(token[4:])
        raise _unauthorized("expected user_token uid:<id>")

    raise _unauthorized(f"unsupported auth mode: {mode}")


def read_trusted_uid(request: Request, settings: Settings) -> str | None:
    header = (settings.trusted_uid_header or "X-Trusted-Uid").strip() or "X-Trusted-Uid"
    value = request.headers.get(header)
    if value is None:
        return None
    value = value.strip()
    return value or None


def require_uid(
    request: Request,
    user_token: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> str:
    """GET/DELETE 等 query 路由：统一依赖。"""
    from app.deps import get_container

    c = get_container()
    return resolve_request_uid(
        auth_mode=c.settings.auth_mode,
        user_token=user_token,
        authorization=authorization,
        trusted_uid=read_trusted_uid(request, c.settings),
        trusted_header_name=c.settings.trusted_uid_header,
    )


def resolve_uid_from_request(
    request: Request,
    *,
    user_token: str | None = None,
    authorization: str | None = None,
) -> str:
    """POST body 路由：在 handler 内调用。"""
    from app.deps import get_container

    c = get_container()
    return resolve_request_uid(
        auth_mode=c.settings.auth_mode,
        user_token=user_token,
        authorization=authorization,
        trusted_uid=read_trusted_uid(request, c.settings),
        trusted_header_name=c.settings.trusted_uid_header,
    )
