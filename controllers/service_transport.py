"""Listener and mandatory TLS configuration for packaged NOCA services."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path


TLS_CERT_FILE_ENV = "NOCA_SERVICE_TLS_CERT_FILE"
TLS_KEY_FILE_ENV = "NOCA_SERVICE_TLS_KEY_FILE"


def listener_host(variable: str, default: str) -> str:
    """An explicitly blank host must not fall back to all interfaces."""
    host = os.environ.get(variable, default).strip()
    if not host:
        raise ValueError(f"{variable} must be a non-empty host")
    return host


def listener_port(variable: str, default: int) -> int:
    """Reject invalid overrides instead of listening on an unintended port."""
    value = os.environ.get(variable, str(default))
    if value.isdecimal() and 1 <= (port := int(value)) <= 65535:
        return port
    raise ValueError(f"{variable} must be an integer between 1 and 65535")


def uvicorn_tls_kwargs(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return validated Uvicorn TLS arguments for HTTPS-only services."""
    values = os.environ if environ is None else environ
    cert_file = values.get(TLS_CERT_FILE_ENV, "").strip()
    key_file = values.get(TLS_KEY_FILE_ENV, "").strip()

    if not cert_file or not key_file:
        raise RuntimeError(
            f"{TLS_CERT_FILE_ENV} and {TLS_KEY_FILE_ENV} are required"
        )

    for variable, configured_path in (
        (TLS_CERT_FILE_ENV, cert_file),
        (TLS_KEY_FILE_ENV, key_file),
    ):
        path = Path(configured_path)
        if not path.is_file():
            raise RuntimeError(f"{variable} does not reference a readable file: {path}")

    return {"ssl_certfile": cert_file, "ssl_keyfile": key_file}
