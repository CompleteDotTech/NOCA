# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Readable SDK turn events; recovery continues to use the original message history."""
import asyncio
from dataclasses import asdict, dataclass, is_dataclass, replace
from datetime import datetime, timezone
import json
import random
import time
from urllib.parse import urlsplit, urlunsplit
import re
from uuid import uuid4

from openai import APIConnectionError
from pydantic import BaseModel, SecretStr
from pydantic_ai.capabilities import Hooks
from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError, UsageLimitExceeded
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.usage import RequestUsage


# Provider statuses that describe a temporary condition, not a rejected request.
RETRYABLE_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504, 529})
# A gateway sometimes rejects a valid key for a moment (401). Retry it a few times; a key that
# is really invalid still fails within these few tries.
AUTH_RETRIES = 2
AUTH_RETRY_SECONDS = 15
# A gateway content filter can block a response that a repeated request lets through. Retry the
# same request a few times before letting the block fail the call.
CONTENT_FILTER_RETRIES = 2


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


def transient_model_error(error: Exception) -> bool:
    if isinstance(error, ChatGPTPlanError):
        return error.retryable
    if isinstance(error, ModelHTTPError):
        return error.status_code in RETRYABLE_STATUS
    return isinstance(error, (ModelAPIError, APIConnectionError, TimeoutError))


@dataclass(frozen=True)
class ModelRetryPolicy:
    """Bounded backoff for transient provider failures within one logical request.

    A model request has no target side effects, so repeating it is safe. Every
    attempt is still charged to the caller's request allocation.
    """
    retries: int
    window_seconds: float
    base_seconds: float = 2
    max_delay_seconds: float = 30

    @classmethod
    def from_limits(cls, limits) -> "ModelRetryPolicy | None":
        return cls(limits.model_retries, limits.model_retry_seconds) if limits.model_retries else None

    def delay(self, error: Exception, retry: int, elapsed: float) -> float | None:
        """Seconds to wait before retry number `retry` (1-based), or None to give up."""
        auth = isinstance(error, ModelHTTPError) and error.status_code == 401
        if retry > self.retries or not (transient_model_error(error) or (auth and retry <= AUTH_RETRIES)):
            return None
        delay = min(self.max_delay_seconds, self.base_seconds * 2 ** (retry - 1)) * random.uniform(.5, 1)
        if auth:
            delay = max(delay, AUTH_RETRY_SECONDS)
        headers = getattr(error, "headers", None) or {}
        try:
            delay = max(delay, float(headers.get("retry-after", 0)))
        except (TypeError, ValueError):
            pass  # HTTP-date values fall back to backoff.
        return delay if elapsed + delay <= self.window_seconds else None

    def retry_filtered(self, retry: int, filtered: int, elapsed: float) -> bool:
        """Whether retry number `retry` (1-based, shared with error retries) may repeat a filtered
        response; `filtered` counts filtered retries, which also have their own smaller cap."""
        return retry <= self.retries and filtered <= CONTENT_FILTER_RETRIES and elapsed < self.window_seconds


def redact(value, secrets=()):
    """Remove configured secrets and opaque payloads, retaining useful chat text.

    Free-form task content remains sensitive: this is not general-purpose DLP.
    """
    if isinstance(value, SecretStr):
        return "[redacted]"
    if isinstance(value, bytes):
        return "[binary artifact omitted]"
    if is_dataclass(value):
        value = asdict(value)
    elif isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    if isinstance(value, dict):
        return {str(k): ("[redacted]" if any(word in str(k).lower() for word in
                ("api_key", "auth_token", "password", "authorization", "signature", "encrypted_content"))
                or str(k).lower() in {"screenshot", "history", "provider_details", "headers", "token", "cookie", "set-cookie"}
                or str(k).lower().endswith("_token")
                else redact(v, secrets)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v, secrets) for v in value]
    if isinstance(value, str):
        for secret in sorted(set(secrets), key=len, reverse=True):
            if secret:
                value = value.replace(secret, "[redacted]")
        if value.lstrip().startswith(("{", "[")):
            try:
                # Re-encode so the log keeps the value's original type.
                return json.dumps(redact(json.loads(value), secrets), ensure_ascii=False)
            except ValueError:
                pass
        def safe_url(match):
            try:
                parsed = urlsplit(match.group())
                return urlunsplit((parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path, "", ""))
            except ValueError:
                return "[URL omitted]"
        value = re.sub(r"https?://[^\s\"'<>]+", safe_url, value)
        value = re.sub(r"(?i)Bearer\s+[A-Za-z0-9._~+/-]+=*", "Bearer [redacted]", value)
        value = re.sub(r"data:image/[^\s\"']+", "[image omitted]", value)
        return value
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return "[" + type(value).__name__ + "]"


class AuditHooks(Hooks):
    def __init__(self, audit=None, on_request=None, retry: ModelRetryPolicy | None = None, pause=None):
        super().__init__()
        self.audit = audit
        self.audit_request = on_request
        self.retry_policy = retry
        self._pause = pause
        self.turn = 0
        self.request_id = None

    async def pause(self, seconds):
        """Wait before a retry; callers can supply cancellation-aware waiting."""
        if self._pause is not None:
            return await self._pause(seconds)
        await asyncio.sleep(seconds)

    def reserve_retry(self):
        # A retry is another provider request: charge it like the first attempt.
        if self.audit_request is not None:
            self.audit_request()

    async def wrap_model_request(self, ctx, *, request_context, handler):
        # SDK 2.54 wraps the whole lifecycle and permits only one handler call.
        # Retry only the provider request, preserving one prediction/substep.
        if self.retry_policy is not None:
            model = _RetryModel(request_context.model, self, ctx.usage)
            request_context = replace(request_context, model=model)
        return await handler(request_context)

    def emit(self, event, **data):
        if self.audit is not None:
            self.audit({"event": event, "timestamp": datetime.now(timezone.utc).isoformat(),
                        "request_id": self.request_id, "turn": self.turn, **data})

    async def before_model_request(self, ctx, request_context):
        if self.audit_request is not None:
            self.audit_request()
        self.turn += 1
        self.request_id = uuid4().hex
        # Only new request messages; preceding responses already have their own events.
        messages = []
        for message in reversed(request_context.messages):
            if message.kind == "response":
                break
            messages.append(message)
        self.emit("model_request", model=request_context.model.model_name,
                  instructions=request_context.model_request_parameters.instruction_parts,
                  messages=list(reversed(messages)))
        return request_context

    async def after_model_request(self, ctx, *, request_context, response):
        self.emit("model_response", response=response, usage=response.usage)
        return response

    async def on_model_request_error(self, ctx, *, request_context, error):
        self.emit("model_error", error=type(error).__name__)
        raise error

    async def on_tool_validate_error(self, ctx, *, call, tool_def, args, error):
        self.emit("tool_validation_error", call_id=call.tool_call_id, tool=call.tool_name,
                  error=type(error).__name__)
        raise error

    async def before_tool_execute(self, ctx, *, call, tool_def, args):
        self.emit("tool_started", call_id=call.tool_call_id, tool=call.tool_name, arguments=args)
        return args

    async def after_tool_execute(self, ctx, *, call, tool_def, args, result):
        self.emit("tool_finished", call_id=call.tool_call_id, tool=call.tool_name, result=result)
        return result

    async def on_tool_execute_error(self, ctx, *, call, tool_def, args, error):
        self.emit("tool_error", call_id=call.tool_call_id, tool=call.tool_name, error=type(error).__name__)
        raise error


class _RetryModel(WrapperModel):
    """Bound provider retries without repeating lifecycle hooks or tool effects."""

    def __init__(self, wrapped, hooks, run_usage):
        super().__init__(wrapped)
        self.hooks = hooks
        self.run_usage = run_usage

    async def request(self, messages, model_settings, model_request_parameters):
        discarded = RequestUsage()
        try:
            return await self._request_with_retries(messages, model_settings, model_request_parameters, discarded)
        except (Exception, asyncio.CancelledError):
            # The SDK only charges a returned response. On failure, no response carries these tokens.
            if discarded.has_values():
                self.run_usage.incr(discarded)
            raise

    async def _request_with_retries(self, messages, model_settings, model_request_parameters, discarded):
        # One retry count for every reason, so `retries` bounds all attempts of this request.
        started, retry, filtered = time.monotonic(), 0, 0
        while True:
            try:
                response = await self.wrapped.request(messages, model_settings, model_request_parameters)
            except Exception as error:
                retry += 1
                delay = self.hooks.retry_policy.delay(error, retry, time.monotonic() - started)
                if delay is None:
                    raise
                self.hooks.emit("model_error", error=type(error).__name__)
                await self.hooks.pause(delay)
                try:
                    self.hooks.reserve_retry()
                except UsageLimitExceeded:
                    # A failed reservation must not turn a plan interruption into
                    # an executor failure that triggers a new planning request.
                    if isinstance(error, ChatGPTPlanError):
                        raise error from None
                    raise
                self.hooks.emit("model_retry", attempt=retry + 1, error=type(error).__name__,
                                status=getattr(error, "status_code", None), delay_seconds=round(delay, 2))
                continue
            if (response.finish_reason == "content_filter"
                    and self.hooks.retry_policy.retry_filtered(retry + 1, filtered + 1, time.monotonic() - started)):
                retry, filtered = retry + 1, filtered + 1
                discarded.incr(response.usage)
                self.hooks.emit("model_retry", attempt=retry + 1, error="content_filter", status=None,
                                delay_seconds=0, usage=response.usage)
                self.hooks.reserve_retry()
                continue
            # A filtered response still used tokens: charge them to the response that is kept.
            return replace(response, usage=response.usage + discarded) if discarded.has_values() else response
