"""Service-local bearer admission using universal Phase 1 envelopes."""

from __future__ import annotations

import hashlib
import hmac
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from starlette._utils import get_route_path

from computer_controller.api.json_body import install_strict_body_schemas
from computer_controller.contracts.envelopes import ErrorEnvelope
from computer_controller.contracts.errors import (
    ErrorCode,
    build_error,
    error_http_status,
)
from computer_controller.core.identities import identity_authority


TOKEN_FILE_ENV = "NOCA_SERVICE_AUTH_TOKEN_FILE"
PUBLIC_DOCS_ENV = "NOCA_SERVICE_AUTH_PUBLIC_DOCS"
DOCS_PATHS = {
    "/docs",
    "/docs/oauth2-redirect",
    "/openapi.json",
    "/redoc",
}
SECURITY_SCHEME_NAME = "BearerAuth"
PHASE_1_SCOPES = frozenset(
    {
        "computer.act.semantic",
        "computer.act.visual",
        "computer.debug",
        "computer.observe.semantic",
        "computer.observe.visual",
    }
)


@dataclass(frozen=True)
class _TokenAdmission:
    token: str
    scopes: frozenset[str]


def new_request_id() -> str:
    return identity_authority.new_request_id()


def _public_docs_enabled() -> bool:
    return os.getenv(PUBLIC_DOCS_ENV, "false").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def _load_tokens() -> list[_TokenAdmission]:
    token_file = os.getenv(TOKEN_FILE_ENV, "").strip()
    if not token_file:
        return []
    try:
        contents = Path(token_file).read_text(encoding="utf-8")
    except OSError:
        return []
    admissions: list[_TokenAdmission] = []
    for source_line in contents.splitlines():
        line = source_line.strip()
        if not line:
            continue
        token, separator, scope_text = line.partition("\t")
        token = token.strip()
        if not token:
            continue
        scopes = PHASE_1_SCOPES
        if separator:
            scopes = frozenset(
                item
                for value in scope_text.split(",")
                for item in value.split()
                if item
            )
        admissions.append(_TokenAdmission(token=token, scopes=scopes))
    return admissions


def _matches_token(candidate: str, stored: str) -> bool:
    if stored.startswith("sha256:") and len(stored) == 71:
        digest = hashlib.sha256(candidate.encode("utf-8")).hexdigest()
        return hmac.compare_digest(digest, stored[7:])
    if os.getenv("NOCA_SERVICE_CREDENTIAL_FORMAT") == "sha256-v1":
        return False
    return hmac.compare_digest(candidate, stored)


def _error(
    *,
    request_id: str,
    code: ErrorCode,
    message: str,
    details: Mapping[str, object] | None = None,
) -> JSONResponse:
    envelope = ErrorEnvelope(
        ok=False,
        request_id=request_id,
        error=build_error(
            code=code,
            message=message,
            details={} if details is None else details,
        ),
    )
    return JSONResponse(
        status_code=error_http_status(code),
        content=envelope.to_wire(),
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "X-Request-Id": request_id,
        },
    )


async def _bounded_body(request: Request, maximum_bytes: int) -> bytes | None:
    chunks: list[bytes] = []
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > maximum_bytes:
            return None
        chunks.append(chunk)
    body = b"".join(chunks)
    # Starlette's body() uses this cache, so strict route dependencies see the
    # already-admitted bytes without consuming the ASGI receive stream again.
    request._body = body
    return body


def _finalize_response(response, request_id: str):
    response.headers["X-Request-Id"] = request_id
    if response.headers.get("content-type", "").lower() == "application/json":
        response.headers["Content-Type"] = "application/json; charset=utf-8"
    return response


async def bearer_admission(request: Request, call_next):
    request_id = new_request_id()
    request.state.request_id = request_id
    # Match the path Starlette routes. The URL built from Host can parse differently.
    if _public_docs_enabled() and get_route_path(request.scope) in DOCS_PATHS:
        response = await call_next(request)
        return _finalize_response(response, request_id)

    tokens = _load_tokens()
    if not tokens:
        return _error(
            request_id=request_id,
            code=ErrorCode.AUTHENTICATION_REQUIRED,
            message="service authentication is not configured",
        )

    authorization = request.headers.get("authorization", "")
    if not authorization.startswith("Bearer "):
        return _error(
            request_id=request_id,
            code=ErrorCode.AUTHENTICATION_REQUIRED,
            message="bearer authentication is required",
        )
    candidate = authorization[len("Bearer ") :].strip()
    admission = next(
        (
            item
            for item in tokens
            if candidate and _matches_token(candidate, item.token)
        ),
        None,
    )
    if admission is None:
        return _error(
            request_id=request_id,
            code=ErrorCode.INVALID_BEARER,
            message="bearer authentication failed",
        )

    token_fingerprint = hashlib.sha256(candidate.encode("utf-8")).hexdigest()
    principal_id = "bearer:" + token_fingerprint
    request.state.auth = {
        "principal_id": principal_id,
        "principal_hash": identity_authority.principal_hash(principal_id),
        "scopes": sorted(admission.scopes),
        "token_fingerprint": token_fingerprint,
    }

    if request.method in {"POST", "PUT", "PATCH"}:
        received_media_type = request.headers.get("content-type", "").split(
            ";", 1
        )[0].strip().lower()
        if received_media_type != "application/json":
            return _error(
                request_id=request_id,
                code=ErrorCode.UNSUPPORTED_MEDIA_TYPE,
                message="This route accepts only application/json.",
                details={
                    "received_media_type": received_media_type or "missing",
                    "accepted_media_types": ["application/json"],
                },
            )
        configured_maximum = (
            request.app.state.runtime_config.public_json_request_max_bytes
        )
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                declared_length = int(content_length, 10)
            except ValueError:
                declared_length = configured_maximum + 1
            if declared_length < 0:
                return _error(
                    request_id=request_id,
                    code=ErrorCode.INVALID_REQUEST,
                    message="The Content-Length header is invalid.",
                    details={"reason": "negative content length"},
                )
            if declared_length > configured_maximum:
                return _error(
                    request_id=request_id,
                    code=ErrorCode.REQUEST_TOO_LARGE,
                    message="The JSON request exceeds the configured limit.",
                    details={"configured_maximum_bytes": configured_maximum},
                )
        body = await _bounded_body(request, configured_maximum)
        if body is None:
            return _error(
                request_id=request_id,
                code=ErrorCode.REQUEST_TOO_LARGE,
                message="The JSON request exceeds the configured limit.",
                details={"configured_maximum_bytes": configured_maximum},
            )

    response = await call_next(request)
    return _finalize_response(response, request_id)


def install_bearer_openapi(app: FastAPI) -> None:
    def custom_openapi():
        if app.openapi_schema:
            return app.openapi_schema
        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=app.routes,
        )
        schemes = schema.setdefault("components", {}).setdefault(
            "securitySchemes", {}
        )
        schemes[SECURITY_SCHEME_NAME] = {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "opaque",
        }
        for path_item in schema.get("paths", {}).values():
            for operation in path_item.values():
                if isinstance(operation, dict):
                    operation.setdefault(
                        "security", [{SECURITY_SCHEME_NAME: []}]
                    )
        install_strict_body_schemas(schema)
        app.openapi_schema = schema
        return schema

    app.openapi = custom_openapi
