# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Safe interruption codes and HTTP error mapping for the ChatGPT plan relay."""

import re

import httpx2
from openai import APIConnectionError
from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError


# The host relay may report a failed stream as an HTTP error. Trust only its
# documented codes. Never attach the response body or upstream message to a task.
CHATGPT_PLAN_ERRORS = frozenset({
    "chatgpt_login_required", "chatgpt_consent_required", "chatgpt_relay_error",
    "subscription_sharing_usage_limit_exceeded", "subscription_sharing_usage_unavailable",
    "subscription_sharing_user_not_eligible", "subscription_sharing_unsupported_capability",
    "subscription_sharing_route_not_supported", "subscription_sharing_invalid_user",
    "subscription_sharing_user_unavailable", "chatpass_v2_scope_not_authorized",
    "chatpass_v2_invalid_authorization_context", "stream_invalid", "stream_interrupted",
    "response_incomplete", "invalid_request", "unsupported_parameter", "invalid_tool",
    "model_mismatch", "missing_token", "request_budget_exhausted", "request_too_large",
    "upstream_error", "upstream_timeout", "upstream_unavailable",
})


class ChatGPTPlanError(Exception):
    """Safe interruption reason for an opted-in local Responses model."""

    def __init__(self, code: str, *, retryable: bool = False):
        self.code = code if isinstance(code, str) and code in CHATGPT_PLAN_ERRORS else "chatgpt_relay_error"
        self.retryable = retryable
        self.headers: dict[str, str] = {}
        super().__init__(self.code)

    @classmethod
    def from_transport(cls, error: ModelAPIError | TimeoutError) -> "ChatGPTPlanError":
        # The SDK wraps connect, write and read failures alike. Once dispatch
        # is possible, the relay may already have completed the inference.
        sdk_error = error.__cause__
        retryable = isinstance(sdk_error, APIConnectionError) and isinstance(
            sdk_error.__cause__, (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout)
        )
        return cls("chatgpt_relay_error", retryable=retryable)

    @classmethod
    def from_http(cls, error: ModelHTTPError) -> "ChatGPTPlanError":
        # OpenAI SDK versions may unwrap the outer error object.
        body = error.body
        if isinstance(body, dict):
            body = body.get("error", body)
        if not isinstance(body, dict) or body.get("type") != "chatgpt_plan_error":
            return cls("chatgpt_relay_error")
        code = body.get("code")
        retryable = error.status_code in (408, 500, 502, 503, 504) and code in (
            "subscription_sharing_usage_unavailable", "subscription_sharing_user_unavailable",
            "upstream_timeout", "upstream_unavailable", "upstream_error", "chatgpt_relay_error",
        )
        detail = cls(code, retryable=retryable)
        # Preserve only the relay's numeric backoff hint, never arbitrary headers.
        delay = (error.headers or {}).get("retry-after")
        if retryable and isinstance(delay, str) and re.fullmatch(r"[0-9]{1,10}", delay) and 0 < int(delay) < 2**31:
            detail.headers["retry-after"] = delay
        return detail
