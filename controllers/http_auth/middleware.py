"""Bearer-token authentication middleware for Lumina tool services."""

from __future__ import annotations

import hmac
import hashlib
import re
import os
from pathlib import Path
from typing import Iterable

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette._utils import get_route_path


TOKEN_FILE_ENV = "NOCA_SERVICE_AUTH_TOKEN_FILE"
PUBLIC_DOCS_ENV = "NOCA_SERVICE_AUTH_PUBLIC_DOCS"
AUTH_HEADER = "authorization"
BEARER_PREFIX = "Bearer "
DOCS_PATHS = {
    "/docs",
    "/docs/oauth2-redirect",
    "/openapi.json",
    "/redoc",
}


def _public_docs_enabled() -> bool:
    return os.environ.get(PUBLIC_DOCS_ENV, "true").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def _load_tokens() -> list[str]:
    token_file = os.environ.get(TOKEN_FILE_ENV, "").strip()
    if not token_file:
        return []
    try:
        contents = Path(token_file).read_text(encoding="utf-8")
    except OSError:
        return []
    return [line.strip() for line in contents.splitlines() if line.strip()]


def _matches_any(candidate: str, tokens: Iterable[str]) -> bool:
    digest = hashlib.sha256(candidate.encode("utf-8")).hexdigest()
    strict = os.environ.get("NOCA_SERVICE_CREDENTIAL_FORMAT") == "sha256-v1"
    for token in tokens:
        if re.fullmatch(r"sha256:[a-f0-9]{64}", token):
            if hmac.compare_digest(digest, token[7:]):
                return True
        elif not strict and hmac.compare_digest(candidate, token):
            return True
    return False


async def require_service_auth(request: Request, call_next):
    # Match the path Starlette routes. The URL built from Host can parse differently.
    if _public_docs_enabled() and get_route_path(request.scope) in DOCS_PATHS:
        return await call_next(request)

    tokens = _load_tokens()
    if not tokens:
        return JSONResponse(
            {"detail": "service authentication is not configured"},
            status_code=503,
        )

    authorization = request.headers.get(AUTH_HEADER, "")
    if not authorization.startswith(BEARER_PREFIX):
        return JSONResponse({"detail": "missing bearer authorization"}, status_code=401)

    token = authorization[len(BEARER_PREFIX) :].strip()
    if not token:
        return JSONResponse({"detail": "missing bearer authorization"}, status_code=401)
    if not _matches_any(token, tokens):
        return JSONResponse({"detail": "invalid bearer authorization"}, status_code=403)

    return await call_next(request)
