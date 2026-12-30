# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import base64
import json
from copy import deepcopy
from dataclasses import asdict
import json
import platform
import sys
import shutil
from pathlib import Path
import tempfile
import unittest

import httpx2
from pydantic_ai.messages import (
    ModelMessagesTypeAdapter,
    ModelResponse,
    RetryPromptPart,
    ToolCallPart,
    ToolReturnPart,
    TextPart,
)
from pydantic_ai.models.function import FunctionModel

from noca_agent.chatgpt_errors import ChatGPTPlanError
from noca_agent.clients import ServiceClients
from noca_agent.task_command import task_workspace
from noca_agent.config import load_settings
from noca_agent.executor import execute_step, configured_model, HumanRequest, Observation, StreamingChatModel
from noca_agent.skill_library import skills_for
from test_config import VALID

from interaction_fixtures import PNG, screenshot, action_result, type_action, image_payload


class ExecutorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / "config.toml"
        self.config.write_text(VALID)
        self.settings = load_settings(self.config, environ={})
        self.requests = []

        def service(request):
            self.requests.append(request)
            if "/screenshot/" in request.url.path:
                return httpx2.Response(
                    200, json=screenshot()
                )
            if request.url.path == "/actions":
                return httpx2.Response(200, json=action_result())
            if request.url.path == "/session/initiate":
                return httpx2.Response(200, json={"session_id": "session-1"})
            return httpx2.Response(
                200, json={"success": True, "return_code": 0, "output": "verified"}
            )

        self.clients = ServiceClients(self.settings, transport=httpx2.MockTransport(service))
        self.addAsyncCleanup(self.clients.aclose)

    async def run_step(self, model, **kwargs):
        return await execute_step(
            step_id=kwargs.pop("step_id", "step-1"),
            instructions="Verify the result",
            profile=kwargs.pop("profile", "terminal_use"),
            settings=self.settings,
            clients=self.clients,
            workspace=self.root,
            approval_required=kwargs.pop("approval_required", lambda tool, args: False),
            model=FunctionModel(model),
            **kwargs,
        )

    @staticmethod
    def finish(messages):
        evidence = []
        for message in messages:
            for part in message.parts:
                if (
                    isinstance(part, ToolReturnPart)
                    and isinstance(part.content, dict)
                    and "observation_id" in part.content
                ):
                    evidence.append(part.content["observation_id"])
        return ModelResponse(
            parts=[
                ToolCallPart(
                    "terminate",
                    {"status": "completed", "conclusion": "Verified", "evidence": evidence},
                    "finish",
                )
            ]
        )

    async def test_local_zoom_is_returned_as_evidence_without_service_call(self):
        from io import BytesIO
        import base64
        import hashlib
        from PIL import Image
        buffer = BytesIO()
        Image.new("RGB", (200, 100), "red").save(buffer, format="PNG")
        raw = buffer.getvalue()
        payload = {"disposition": "inline", "media_type": "image/png",
                   "decoded_bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
                   "base64": base64.b64encode(raw).decode()}
        async def service(request):
            self.requests.append(request)
            return httpx2.Response(200, json=screenshot(payload))
        async with ServiceClients(self.settings, transport=httpx2.MockTransport(service)) as clients:
            self.clients = clients
            def model(messages, info):
                returned = [p.content for m in messages for p in m.parts
                            if isinstance(p, ToolReturnPart) and isinstance(p.content, dict)]
                if not returned:
                    return ModelResponse(parts=[ToolCallPart("computer", {"action":"screenshot"}, "see")])
                if len(returned) == 1:
                    return ModelResponse(parts=[ToolCallPart("zoom_screenshot", {
                        "observation_id":returned[0]["observation_id"], "x":20,"y":10,
                        "width":40,"height":30,"output_width":80}, "zoom")])
                return self.finish(messages)
            result = await self.run_step(model, profile="computer_use")
        self.assertEqual(result.status, "completed")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(result.observations[-1].tool, "zoom_screenshot")
        with Image.open(result.observations[-1].artifacts[0]) as image:
            self.assertEqual(image.size, (80,60))

    async def test_environment_serialization_keeps_only_service_origins(self):
        for url, origin in [
            ("https://target.example/private-path-secret", "https://target.example"),
            ("http://user-secret:password-secret@target.example:8000/path-secret?token=query-secret#fragment-secret", "http://target.example:8000"),
            ("https://[::1]:8443/path-secret?token=query-secret", "https://[::1]:8443"),
            (None, None),
        ]:
            with self.subTest(url=url):
                # Assignment also covers defensive redaction of unvalidated settings.
                for field in ("computer_use_url", "browser_url", "terminal_use_url"):
                    setattr(self.clients.settings.services, field, url)
                result = await self.run_step(lambda messages, info: self.finish(messages))
                self.assertEqual(result.environment, {
                    "agent_os": platform.system(),
                    "model": FunctionModel(lambda messages, info: self.finish(messages)).model_name,
                    "computer_service": origin,
                    "browser_service": origin,
                    "terminal_service": origin,
                })
                serialized = json.dumps(asdict(result), default=str)
                self.assertNotIn("secret", serialized)
                self.assertEqual(self.clients.settings.services.computer_use_url, url)

    async def test_all_profiles_execute_real_tools_and_return_evidence(self):
        for profile, tool, args in [
            ("computer_use", "computer", {"action": "screenshot"}),
            ("browser_use", "browser", {"command": "navigate", "url": "https://example.com"}),
            ("terminal_use", "terminal", {"command": "run", "shell_command": "echo verified"}),
        ]:
            calls = 0

            def model(messages, info):
                nonlocal calls
                calls += 1
                if calls == 1:
                    return ModelResponse(parts=[ToolCallPart(tool, args, "action-1")])
                return self.finish(messages)

            with self.subTest(profile=profile):
                result = await self.run_step(model, profile=profile)
                self.assertEqual(result.status, "completed", result.error)
                self.assertEqual(result.model_requests, 2)
                self.assertEqual(result.observations[0].call_id, "action-1")
                selector = "action" if tool == "computer" else "command"
                self.assertEqual(result.observations[0].arguments[selector], args[selector])
                for key in args.keys() - {selector}:
                    self.assertEqual(result.observations[0].arguments[key], "[redacted]")
                self.assertEqual(result.output.evidence, [result.observations[0].id])
                if profile == "computer_use":
                    self.assertTrue(Path(result.observations[0].artifacts[0]).is_file())

    async def test_terminal_truncation_notice_preserves_evidence_without_replay(self):
        prefix = "✓" * 4096 + "omitted middle" + "x" * 20000
        tail = "z" * 4000 + "\nfinal error"
        partial = {"success": True, "return_code": 0, "output": prefix, "output_truncated": True}
        for args, payload, truncated in (
            ({"command": "run", "shell_command": "build"}, {**partial, "output_tail": tail}, True),
            ({"command": "operation", "operation_id": "op"},
             {"status": "failed", "result": {**partial, "success": False, "return_code": 7, "output_tail": tail}}, True),
            ({"command": "output"}, partial, True),  # Older controller without a tail.
            ({"command": "output"}, {**partial, "output_truncated": False}, False),
            ({"command": "run", "shell_command": "echo ok"}, {"success": True, "return_code": 0, "output": "ok"}, False),
        ):
            with self.subTest(args=args):
                requests, returned = [], []

                def service(request):
                    requests.append(request)
                    return httpx2.Response(200, json=payload)

                def model(messages, info):
                    returned.extend(p.content for m in messages for p in m.parts if isinstance(p, ToolReturnPart))
                    if not returned:
                        return ModelResponse(parts=[ToolCallPart("terminal", args, "cmd")])
                    return self.finish(messages)

                async with ServiceClients(self.settings, transport=httpx2.MockTransport(service)) as self.clients:
                    result = await self.run_step(model)
                self.assertEqual(result.status, "completed", result.error)
                self.assertEqual(len(requests), 1)
                self.assertEqual(result.observations[0].result, payload)
                if truncated:
                    expected = deepcopy(payload)
                    expected.get("result", expected)["output"] = prefix[:4096]
                    self.assertEqual(returned[0]["result"], expected)
                    self.assertNotIn("omitted middle", str(returned))
                    self.assertIn("read-only", returned[0]["notice"])
                    self.assertIn("Do not repeat actions", returned[0]["notice"])
                else:
                    self.assertEqual(returned[0]["result"], payload)
                    self.assertNotIn("notice", returned[0])

    async def test_oversize_guidance_only_for_terminal_file_read_413(self):
        for command, status in (("read_file", 413), ("read_file", 404), ("exists", 413)):
            with self.subTest(command=command, status=status):
                requests, feedback = [], []

                def service(request):
                    requests.append(request)
                    return httpx2.Response(status, json={"detail": "private diagnostic"})

                def model(messages, info):
                    feedback.extend(str(p.content) for m in messages for p in m.parts if isinstance(p, RetryPromptPart))
                    if not feedback:
                        return ModelResponse(parts=[ToolCallPart("terminal", {"command": command, "path": "log"}, "read")])
                    return self.finish(messages)

                async with ServiceClients(self.settings, transport=httpx2.MockTransport(service)) as self.clients:
                    result = await self.run_step(model)
                self.assertEqual(result.status, "completed", result.error)
                self.assertEqual(len(requests), 1)
                self.assertIn(f"service_http_{status}", feedback[0])
                self.assertNotIn("private", feedback[0])
                self.assertEqual("targeted read-only check" in feedback[0], command == "read_file" and status == 413)

    async def test_evidence_retry_identifies_exact_ids_without_accepting_prose(self):
        calls = 0

        def model(messages, info):
            nonlocal calls
            calls += 1
            if calls == 1:
                return ModelResponse(parts=[ToolCallPart("terminal", {"command": "run", "shell_command": "echo verified"}, "verify")])
            response = self.finish(messages)
            if calls == 2:
                response.parts[0].args["evidence"][0] += " — command succeeded"
            else:
                retry = messages[-1].parts[0].content
                self.assertIn("exact observation IDs only", retry)
                self.assertIn(response.parts[0].args["evidence"][0], retry)
            return response

        result = await self.run_step(model)
        self.assertEqual(result.status, "completed", result.error)
        self.assertEqual(calls, 3)
        self.assertEqual(result.output.evidence, [result.observations[0].id])

    async def test_completed_observations_redact_arguments_but_approvals_remain_exact(self):
        secret = "credential-marker-do-not-copy"
        for profile, tool, args in [
            ("computer_use", "computer_action", type_action(secret)),
            ("computer_use", "computer_action", {"state_id": "state_test", "actions": [
                {"action": "clipboard_write_and_paste", "target": {"focused": True},
                 "content": {"data": secret, "decoded_bytes": len(secret.encode())}}]}),
            ("browser_use", "browser", {"command": "navigate", "url": "https://example.com/?token=" + secret}),
            ("terminal_use", "terminal", {"command": "run", "shell_command": "echo " + secret}),
        ]:
            with self.subTest(tool=tool, args=list(args)):
                calls = 0

                def model(messages, info):
                    nonlocal calls
                    calls += 1
                    return (ModelResponse(parts=[ToolCallPart(tool, args, "sensitive")])
                            if calls == 1 else self.finish(messages))

                pending = await self.run_step(model, profile=profile, approval_required=lambda *args: True)
                self.assertEqual(pending.status, "awaiting_input")
                self.assertEqual(pending.observations, [])
                self.assertTrue(args.items() <= pending.human_request.approvals[0]["args"].items())
                calls = 0
                result = await self.run_step(model, profile=profile)
                self.assertEqual(result.status, "completed", result.error)
                self.assertNotIn(secret, json.dumps([asdict(o) for o in result.observations]))

    async def test_human_request_stops_sibling_calls_and_resumes(self):
        for request_first in (True, False):
            with self.subTest(request_first=request_first):
                self.requests.clear()
                calls = 0
                request = ToolCallPart("ask_user", {"question": "Approve deployment?"}, "ask-1")
                action = ToolCallPart(
                    "terminal", {"command": "run", "shell_command": "deploy"}, "must-not-run"
                )

                def model(messages, info):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        return ModelResponse(
                            parts=[request, action] if request_first else [action, request]
                        )
                    return self.finish(messages)

                result = await self.run_step(model)
                self.assertEqual(result.status, "awaiting_input", result.error)
                self.assertTrue(result.human_request.request_id.startswith("request-"))
                self.assertEqual(result.human_request.question, "Approve deployment?")
                self.assertEqual(self.requests, [])

                call_ids = {
                    part.tool_call_id
                    for message in result.history
                    for part in message.parts
                    if isinstance(part, ToolCallPart)
                }
                return_ids = {
                    part.tool_call_id
                    for message in result.history
                    for part in message.parts
                    if isinstance(part, ToolReturnPart)
                }
                self.assertEqual(call_ids, return_ids)

                restored_history = ModelMessagesTypeAdapter.validate_json(
                    ModelMessagesTypeAdapter.dump_json(result.history)
                )
                resumed = await self.run_step(
                    model,
                    history=restored_history,
                    task_context="The user approved deployment.",
                )
                self.assertEqual(resumed.status, "completed", resumed.error)
                self.assertEqual(self.requests, [])

    async def test_cut_off_response_continues_the_step_with_a_notice(self):
        calls, events = [], []

        def model(messages, info):
            calls.append(messages)
            if len(calls) == 1:  # Truncated mid tool call: invalid JSON arguments.
                return ModelResponse(parts=[ToolCallPart("terminate", '{"status": "comp', "cut")],
                                     finish_reason="length")
            if len(calls) == 2:  # The SDK's own correction attempt is cut off before any output.
                return ModelResponse(parts=[], finish_reason="length")
            return self.finish(messages)

        result = await self.run_step(model, audit=events.append)
        self.assertEqual((result.status, result.error), ("completed", None))
        self.assertEqual(len(calls), 3)
        # The continuation tells the model why and how to proceed, without replaying the partial call.
        last = [part for message in calls[2] for part in message.parts]
        self.assertTrue(any("cut off at the output token limit" in str(getattr(part, "content", "")) for part in last))
        self.assertFalse(isinstance(calls[2][-1], ModelResponse) and calls[2][-1].finish_reason == "length")
        self.assertFalse(any(isinstance(part, ToolCallPart) and part.tool_call_id == "cut"
                             for message in calls[2] for part in message.parts))
        self.assertEqual([e["attempt"] for e in events if e.get("event") == "output_truncated_retry"], [1])

    async def test_repeated_cut_off_fails_the_step_after_bounded_retries(self):
        calls, events = [], []

        def model(messages, info):
            calls.append(1)
            return ModelResponse(parts=[ToolCallPart("terminate", '{"status": ', "cut")], finish_reason="length")

        result = await self.run_step(model, audit=events.append)
        self.assertEqual((result.status, result.error), ("failed", "execution_error"))
        # Each try includes the SDK's one output correction; tries = 1 + OUTPUT_TRUNCATION_RETRIES.
        self.assertEqual(len(calls), 6)
        self.assertEqual([e["attempt"] for e in events if e.get("event") == "output_truncated_retry"], [1, 2])

    async def test_budget_counts_failed_model_attempt(self):
        def model(messages, info):
            raise RuntimeError("private provider details")

        result = await self.run_step(model)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.model_requests, 1)
        self.assertEqual(result.error, "execution_error")
        self.assertNotIn("private", str(result))

    async def test_browser_cannot_call_host_target_or_transfer_tools(self):
        from unittest.mock import patch

        for tool, args in (
            ("local_command", {"command": "printenv"}),
            ("local_file", {"command": "read", "path": "config.toml"}),
            ("terminal", {"command": "run", "shell_command": "printenv"}),
            (
                "transfer_artifact",
                {"direction": "upload", "local": "config.toml", "remote": "/tmp/key"},
            ),
            ("computer_action", type_action("command")),
            ("accessibility", {"command": "snapshot"}),
            ("computer", {"action": "screenshot"}),
        ):
            with self.subTest(tool=tool):
                calls = 0

                def model(messages, info):
                    nonlocal calls
                    calls += 1
                    # load_capability is offered only when the library has skills for this profile.
                    self.assertEqual(
                        {t.name for t in info.function_tools},
                        {"browser", "wait", "inspect_image", "step_details", "recall_context"}
                        | ({"load_capability"} if skills_for("browser_use") else set()),
                    )
                    if calls == 1:
                        return ModelResponse(parts=[ToolCallPart(tool, args, "forbidden")])
                    return self.finish(messages)

                with (
                    patch(
                        "noca_agent.profiles.asyncio.create_subprocess_shell",
                        side_effect=AssertionError("host shell exposed"),
                    ),
                    patch(
                        "noca_agent.profiles.asyncio.create_subprocess_exec",
                        side_effect=AssertionError("transfer exposed"),
                    ),
                ):
                    result = await self.run_step(model, profile="browser_use")
                self.assertEqual(result.status, "completed", result.error)
                self.assertEqual(result.observations, [])
                self.assertEqual(self.requests, [])

    async def pending_approval(self, calls):
        result = await self.run_step(
            lambda messages, info: ModelResponse(parts=calls),
            approval_required=lambda tool, args: args.get("command") == "run",
        )
        self.assertEqual(result.status, "awaiting_input", result.error)
        self.assertIsNone(result.uncertain_call_id)
        self.assertEqual(result.observations, [])
        self.assertEqual(self.requests, [])
        # Both request and SDK history survive a plain JSON/storage boundary.
        request = HumanRequest(**json.loads(json.dumps(asdict(result.human_request))))
        history = ModelMessagesTypeAdapter.validate_json(
            ModelMessagesTypeAdapter.dump_json(result.history)
        )
        return request, history

    async def test_transfer_overwrite_requires_approval_even_with_approve_all(self):
        from unittest.mock import AsyncMock, patch
        args = {"direction": "upload", "source": "file", "destination": "file", "overwrite": True}
        with patch("noca_agent.transfer.transfer", new_callable=AsyncMock) as transfer:
            result = await self.run_step(
                lambda messages, info: ModelResponse(parts=[ToolCallPart("transfer_artifact", args, "replace")]),
                approval_required=lambda *args: False,
            )
            self.assertEqual(result.status, "awaiting_input", result.error)
            self.assertTrue(result.human_request.approvals[0]["args"]["overwrite"])
            transfer.assert_not_awaited()

    async def test_approval_blocks_entire_batch_and_resumes_exact_calls(self):
        for protected_first in (True, False):
            for approved in (True, False):
                with self.subTest(protected_first=protected_first, approved=approved):
                    self.requests.clear()
                    protected = ToolCallPart(
                        "terminal", {"command": "run", "shell_command": "deploy"}, "protected"
                    )
                    sibling = ToolCallPart("terminal", {"command": "state"}, "sibling")
                    calls = [protected, sibling] if protected_first else [sibling, protected]
                    request, history = await self.pending_approval(calls)
                    self.assertEqual(
                        [c["call_id"] for c in request.approvals], [c.tool_call_id for c in calls]
                    )
                    with self.assertRaisesRegex(ValueError, "unresolved"):
                        await self.run_step(
                            lambda messages, info: self.fail("must await approval"), history=history
                        )
                    resumed = await self.run_step(
                        lambda messages, info: self.finish(messages),
                        history=history,
                        approval_request=request,
                        approval_decisions={"protected": approved, "sibling": True},
                        approval_required=lambda tool, args: args.get("command") == "run",
                    )
                    self.assertEqual(resumed.status, "completed", resumed.error)
                    self.assertEqual(resumed.model_requests, 1)
                    expected = [
                        "/command/execute" if c is protected else "/operation/state"
                        for c in calls
                        if approved or c is sibling
                    ]
                    self.assertEqual([r.url.path for r in self.requests], expected)
                    self.assertEqual(len(resumed.observations), 2 if approved else 1)
                    # A consumed call in the latest history cannot be approved again.
                    with self.assertRaisesRegex(ValueError, "Approval must match"):
                        await self.run_step(
                            lambda messages, info: self.fail("no replay"),
                            history=resumed.history,
                            approval_request=request,
                            approval_decisions={"protected": approved, "sibling": True},
                        )

    def use_browser_form(self):
        def service(request):
            self.requests.append(request)
            if request.url.path == "/interaction/input_text" and json.loads(request.content)["index"] == 99:
                return httpx2.Response(404, headers={"X-NOCA-Browser-Rejection": "element_not_found"},
                                       json={"detail": "private diagnostic"})
            if request.url.path == "/interaction/copy_element_text":
                return httpx2.Response(422, headers={"X-NOCA-Browser-Rejection": "no_copyable_text"},
                                       json={"detail": "private diagnostic"})
            if request.url.path == "/interaction/paste_text":
                return httpx2.Response(500, json={"detail": "paste failed after click"})
            return httpx2.Response(200, json={"result": "ok"})

        self.clients = ServiceClients(self.settings, transport=httpx2.MockTransport(service),
                                      browser_session_id="form-session")
        self.addAsyncCleanup(self.clients.aclose)

    async def test_rejected_input_skips_queued_submit_until_model_corrects_it(self):
        self.use_browser_form()
        turns = iter([
            [ToolCallPart("browser", {"command": "input", "index": 99, "text": "Taylor"}, "stale"),
             ToolCallPart("browser", {"command": "click", "index": 5}, "queued-save")],
            [ToolCallPart("browser", {"command": "state"}, "refresh")],
            [ToolCallPart("browser", {"command": "input", "index": 3, "text": "Taylor"}, "corrected"),
             ToolCallPart("browser", {"command": "click", "index": 5}, "save")],
        ])

        def model(messages, info):
            calls = next(turns, None)
            return ModelResponse(parts=calls) if calls else self.finish(messages)

        result = await self.run_step(model, profile="browser_use")
        self.assertEqual(result.status, "completed", result.error)
        self.assertIsNone(result.uncertain_call_id)
        self.assertEqual(result.browser_session_id, "form-session")
        self.assertEqual([r.url.path for r in self.requests], [
            "/interaction/input_text", "/state/get_current_state",
            "/interaction/input_text", "/interaction/click_element"])
        self.assertEqual([o.call_id for o in result.observations], ["refresh", "corrected", "save"])
        self.assertEqual(result.output.evidence, [o.id for o in result.observations])
        parts = [p for m in result.history for p in m.parts]
        self.assertEqual([p.tool_call_id for p in parts if isinstance(p, RetryPromptPart)], ["stale"])
        skipped = next(p for p in parts if isinstance(p, ToolReturnPart) and p.tool_call_id == "queued-save")
        self.assertIn("Not executed", str(skipped.content))
        self.assertNotIn("private diagnostic", str(result.history))

    async def test_missing_option_index_blocks_queued_save_before_http(self):
        self.use_browser_form()
        calls = [ToolCallPart("browser", {"command": "select_dropdown", "index": 3, "text": "Ave"}, "missing"),
                 ToolCallPart("browser", {"command": "click", "index": 5}, "queued-save")]
        result = await self.run_step(lambda *_: ModelResponse(parts=calls), profile="browser_use", request_budget=1)
        self.assertEqual(result.error, "model_request_budget_exhausted")
        self.assertIsNone(result.uncertain_call_id)
        self.assertEqual(self.requests, [])
        self.assertEqual(result.observations, [])

    async def test_new_prediction_can_still_have_an_uncertain_action(self):
        self.use_browser_form()
        turns = iter([
            ToolCallPart("browser", {"command": "input", "index": 99, "text": "Taylor"}, "stale"),
            ToolCallPart("browser", {"command": "input", "index": 3, "text": "Taylor"}, "corrected"),
            ToolCallPart("browser", {"command": "paste", "index": 4}, "paste"),
        ])
        result = await self.run_step(lambda *_: ModelResponse(parts=[next(turns)]), profile="browser_use")
        self.assertEqual((result.error, result.uncertain_call_id), ("service_http_500", "paste"))
        self.assertEqual([o.call_id for o in result.observations], ["corrected"])

    async def test_rejected_copy_skips_approved_paste_and_requests_fresh_approval(self):
        self.use_browser_form()
        calls = [ToolCallPart("browser", {"command": "copy_text", "index": 3}, "copy"),
                 ToolCallPart("browser", {"command": "paste", "index": 4}, "paste")]
        pending = await self.run_step(lambda *_: ModelResponse(parts=calls), profile="browser_use",
                                      approval_required=lambda *_: True)
        self.assertEqual(pending.status, "awaiting_input", pending.error)
        self.assertEqual(self.requests, [])
        corrected = ToolCallPart("browser", {"command": "copy_text", "index": 5}, "new-copy")
        resumed = await self.run_step(
            lambda *_: ModelResponse(parts=[corrected]), profile="browser_use",
            approval_required=lambda *_: True, history=pending.history,
            approval_request=pending.human_request, approval_decisions={"copy": True, "paste": True})
        self.assertEqual(resumed.status, "awaiting_input", resumed.error)
        self.assertIsNone(resumed.uncertain_call_id)
        self.assertEqual([r.url.path for r in self.requests], ["/interaction/copy_element_text"])
        self.assertEqual(resumed.observations, [])
        self.assertEqual([a["call_id"] for a in resumed.human_request.approvals], ["new-copy"])

    async def test_browser_rejection_obeys_tool_retry_limit_without_uncertainty(self):
        self.use_browser_form()
        self.settings.limits.tool_retries = 1

        def model(messages, info):
            return ModelResponse(parts=[
                ToolCallPart("browser", {"command": "input", "index": 99, "text": "Taylor"}, "stale"),
                ToolCallPart("browser", {"command": "click", "index": 5}, "save")])

        result = await self.run_step(model, profile="browser_use", request_budget=4)
        self.assertEqual(result.error, "tool_retries_exhausted")
        self.assertIsNone(result.uncertain_call_id)
        self.assertEqual(result.observations, [])
        self.assertEqual([r.url.path for r in self.requests], ["/interaction/input_text"] * 2)

    async def test_cancel_after_browser_rejection_leaves_no_uncertain_action(self):
        self.use_browser_form()
        cancel = asyncio.Event()

        async def stop(response):
            cancel.set()

        self.clients.http.event_hooks["response"].append(stop)
        calls = [ToolCallPart("browser", {"command": "input", "index": 99, "text": "Taylor"}, "stale"),
                 ToolCallPart("browser", {"command": "click", "index": 5}, "save")]
        result = await self.run_step(lambda *_: ModelResponse(parts=calls), profile="browser_use", cancel=cancel)
        self.assertEqual(result.status, "interrupted", result.error)
        self.assertIsNone(result.uncertain_call_id)
        self.assertEqual(result.observations, [])
        self.assertEqual([r.url.path for r in self.requests], ["/interaction/input_text"])

    async def test_approval_rejects_mismatched_requests_and_decisions_before_execution(self):
        request, history = await self.pending_approval(
            [ToolCallPart("terminal", {"command": "run", "shell_command": "deploy"}, "protected")]
        )
        changed_history = deepcopy(history)
        for message in changed_history:
            for part in message.parts:
                if isinstance(part, ToolCallPart) and part.tool_call_id == "protected":
                    part.args = {"command": "run", "shell_command": "changed action"}
        for override in (
            {"approval_decisions": {}},
            {"approval_decisions": {"wrong-id": True}},
            {"approval_decisions": {"protected": "approve"}},
            {"approval_decisions": {"protected": True, "extra": True}},
            {"approval_request": HumanRequest("unrelated", "Question?")},
            {"history": changed_history},
            {"profile": "browser_use"},
            {"step_id": "other-step"},
        ):
            with self.subTest(override=override):
                kwargs = {
                    "history": history,
                    "approval_request": request,
                    "approval_decisions": {"protected": True},
                    **override,
                }
                with self.assertRaisesRegex(ValueError, "Approval must match"):
                    await self.run_step(
                        lambda messages, info: self.fail("must not call model"), **kwargs
                    )
                self.assertEqual(self.requests, [])

    async def test_approval_policy_errors_fail_before_any_sibling_runs(self):
        for invalid in (None, "no", 0):
            with self.subTest(invalid=invalid):
                result = await self.run_step(
                    lambda messages, info: ModelResponse(
                        parts=[
                            ToolCallPart("terminal", {"command": "state"}, "first"),
                            ToolCallPart(
                                "terminal", {"command": "run", "shell_command": "deploy"}, "second"
                            ),
                        ]
                    ),
                    approval_required=lambda tool, args: (
                        invalid if args["command"] == "run" else False
                    ),
                )
                self.assertEqual(result.status, "failed")
                self.assertEqual(result.error, "execution_error")
                self.assertEqual(self.requests, [])
        with self.assertRaisesRegex(ValueError, "explicit approval policy"):
            await self.run_step(
                lambda messages, info: self.fail("must not call model"), approval_required=None
            )

    async def test_approved_call_respects_cancellation_and_exhausted_budget(self):
        request, history = await self.pending_approval(
            [ToolCallPart("terminal", {"command": "run", "shell_command": "deploy"}, "protected")]
        )
        cancel = asyncio.Event()
        cancel.set()
        for options, error in (
            ({"request_budget": 0}, "model_request_budget_exhausted"),
            ({"cancel": cancel}, "execution_interrupted"),
        ):
            with self.subTest(error=error):
                result = await self.run_step(
                    lambda messages, info: self.fail("must not call model"),
                    history=history,
                    approval_request=request,
                    approval_decisions={"protected": True},
                    **options,
                )
                self.assertEqual(result.error, error)
                self.assertEqual(result.model_requests, 0)
                self.assertEqual(self.requests, [])

    async def test_new_call_cannot_reuse_approval_even_with_same_call_id(self):
        request, history = await self.pending_approval(
            [
                ToolCallPart(
                    "terminal", {"command": "run", "shell_command": "first action"}, "protected"
                )
            ]
        )
        result = await self.run_step(
            lambda messages, info: ModelResponse(
                parts=[
                    ToolCallPart(
                        "terminal",
                        {"command": "run", "shell_command": "second action"},
                        "protected",
                    )
                ]
            ),
            history=history,
            approval_request=request,
            approval_decisions={"protected": True},
            approval_required=lambda tool, args: True,
        )
        self.assertEqual(result.status, "awaiting_input", result.error)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(json.loads(self.requests[0].content)["command"], "first action")
        self.assertNotEqual(result.human_request.request_id, request.request_id)
        self.assertEqual(
            result.human_request.approvals[0]["args"]["shell_command"], "second action"
        )
        with self.assertRaisesRegex(ValueError, "Approval must match"):
            await self.run_step(
                lambda messages, info: self.fail("stale approval"),
                history=result.history,
                approval_request=request,
                approval_decisions={"protected": True},
            )

    @unittest.skipUnless(sys.platform == "linux", "Linux write guard")
    async def test_host_command_requires_approval_before_touching_workspace(self):
        await self.check_task_command_approval("local_command")

    @unittest.skipUnless(sys.platform == "linux", "Linux write guard")
    async def test_new_task_command_requires_approval_before_touching_workspace(self):
        await self.check_task_command_approval("task_command")

    async def check_task_command_approval(self, tool):
        result = await self.run_step(
            lambda messages, info: ModelResponse(
                parts=[
                    ToolCallPart(
                        tool, {"command": "echo approved > approval-marker.txt"}, "host"
                    )
                ]
            ),
            approval_required=lambda tool, args: True,
        )
        marker = task_workspace(self.root) / "approval-marker.txt"
        self.addCleanup(shutil.rmtree, marker.parent, True)
        self.assertEqual(result.status, "awaiting_input", result.error)
        self.assertFalse(marker.exists())
        approved = await self.run_step(
            lambda messages, info: self.finish(messages),
            history=result.history,
            approval_request=result.human_request,
            approval_decisions={"host": True},
            approval_required=lambda tool, args: True,
        )
        self.assertEqual(approved.status, "completed", approved.error)
        self.assertEqual(marker.read_text().strip(), "approved")

    async def test_zero_budget_makes_no_calls(self):
        def model(messages, info):
            self.fail("Model must not be called")

        result = await self.run_step(model, request_budget=0)
        self.assertEqual(result.error, "model_request_budget_exhausted")
        self.assertEqual(result.model_requests, 0)

    async def test_cancel_between_tools_preserves_known_result(self):
        cancel = asyncio.Event()

        def service(request):
            self.requests.append(request)
            cancel.set()
            return httpx2.Response(200, json={"success": True, "return_code": 0})

        await self.clients.aclose()
        self.clients = ServiceClients(self.settings, transport=httpx2.MockTransport(service))
        self.addAsyncCleanup(self.clients.aclose)

        def model(messages, info):
            return ModelResponse(
                parts=[
                    ToolCallPart("terminal", {"command": "run", "shell_command": "one"}, "one"),
                    ToolCallPart("terminal", {"command": "run", "shell_command": "two"}, "two"),
                ]
            )

        result = await self.run_step(model, cancel=cancel)
        self.assertEqual(result.status, "interrupted")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(len(result.observations), 1)
        self.assertIsNone(result.uncertain_call_id)

    async def test_action_timeout_is_uncertain_and_not_retried(self):
        attempts = []

        def service(request):
            attempts.append(request)
            raise httpx2.ReadTimeout("secret endpoint", request=request)

        await self.clients.aclose()
        self.clients = ServiceClients(self.settings, transport=httpx2.MockTransport(service))
        self.addAsyncCleanup(self.clients.aclose)

        def model(messages, info):
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        "terminal", {"command": "run", "shell_command": "submit"}, "submit-1"
                    )
                ]
            )

        result = await self.run_step(model)
        self.assertEqual(result.error, "service_timeout")
        self.assertEqual(result.uncertain_call_id, "submit-1")
        self.assertEqual(len(attempts), 1)

    async def test_provider_routing_and_cleanup(self):
        seen = []

        def provider(request):
            seen.append(request)
            return httpx2.Response(
                200,
                json={
                    "id": "chat-1",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "routed",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "finish",
                                        "type": "function",
                                        "function": {
                                            "name": "terminate",
                                            "arguments": json.dumps(
                                                {
                                                    "status": "completed",
                                                    "conclusion": "Done",
                                                    "evidence": [],
                                                }
                                            ),
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 3, "total_tokens": 6},
                },
            )

        settings = self.settings.model_for("terminal_use").model_copy(
            update={"base_url": "https://inference.local/v1", "model": "routed"}
        )
        async with configured_model(
            settings, 60, transport=httpx2.MockTransport(provider)
        ) as model:
            result = await execute_step(
                step_id="s",
                instructions="Finish",
                profile="terminal_use",
                settings=self.settings,
                clients=self.clients,
                workspace=self.root,
                approval_required=lambda tool, args: False,
                model=model,
            )
        self.assertEqual(result.status, "completed", result.error)
        self.assertEqual(seen[0].headers["X-Model-Id"], "routed")
        self.assertEqual(seen[0].headers["Authorization"], "Bearer model-secret")
        payload = json.loads(seen[0].content)
        for key in ("max_completion_tokens", "temperature", "context_window"):
            self.assertNotIn(key, payload)
        settings = settings.model_copy(update={"max_output_tokens": 1024, "temperature": 0})
        async with configured_model(
            settings, 60, transport=httpx2.MockTransport(provider)
        ) as model:
            result = await execute_step(
                step_id="explicit",
                instructions="Finish",
                profile="terminal_use",
                settings=self.settings,
                clients=self.clients,
                workspace=self.root,
                approval_required=lambda tool, args: False,
                model=model,
            )
        self.assertEqual(result.status, "completed", result.error)
        payload = json.loads(seen[-1].content)
        self.assertEqual(payload["max_completion_tokens"], 1024)
        self.assertEqual(payload["temperature"], 0)

    async def test_configured_parser_is_attached_to_screenshot(self):
        self.settings.parser = self.settings.parser.model_copy(
            update={"enabled": True, "base_url": "https://parser.example/parse"}
        )
        calls = 0

        def model(messages, info):
            nonlocal calls
            calls += 1
            if calls == 1:
                return ModelResponse(
                    parts=[ToolCallPart("computer", {"action": "screenshot"}, "capture")]
                )
            return self.finish(messages)

        result = await self.run_step(model, profile="computer_use")
        self.assertEqual(result.status, "completed", result.error)
        self.assertIn("parser", result.observations[0].result)
        self.assertEqual(self.requests[-1].url.host, "parser.example")

    async def test_action_correction_is_bounded_and_preserves_previous_observation(self):
        self.settings.limits.tool_retries = 1
        for correction, budget, expected, count in [(True, 4, None, 4),
                                                    (False, 5, "tool_retries_exhausted", 3),
                                                    (True, 2, "model_request_budget_exhausted", 2)]:
            with self.subTest(correction=correction, budget=budget):
                self.requests.clear()
                calls = 0
                def model(messages, info):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        return ModelResponse(parts=[ToolCallPart("computer", {"action": "screenshot"}, "screen")])
                    if calls == 2 or (calls == 3 and not correction):
                        return ModelResponse(parts=[ToolCallPart("computer_action", {
                            "state_id": "state_test", "actions": [{"action": "click", "count": 4,
                            "target": {"point": {"space": "capture_px", "x": 0, "y": 0}}}]}, f"invalid-{calls}")])
                    if calls == 3:
                        feedback = [p for m in messages for p in m.parts if isinstance(p, RetryPromptPart)]
                        self.assertIn("count", str(feedback[-1].content))
                        return ModelResponse(parts=[ToolCallPart("computer_action", {
                            "state_id": "state_test", "actions": [{"action": "click", "count": 3,
                            "target": {"point": {"space": "capture_px", "x": 0, "y": 0}}}]}, "corrected")])
                    return self.finish(messages)
                result = await self.run_step(model, profile="computer_use", request_budget=budget)
                self.assertEqual(result.error, expected)
                self.assertEqual(result.model_requests, count)
                self.assertEqual(calls, count)
                self.assertEqual(len(result.observations), 2 if expected is None else 1)
                self.assertEqual([r.url.path for r in self.requests],
                                 ["/screenshot/", "/actions"] if expected is None else ["/screenshot/"])

    async def test_chatgpt_vision_interruption_keeps_earlier_effect_in_same_turn(self):
        path = self.root / "retained.png"
        path.write_bytes(base64.b64decode(PNG))
        prior = [Observation("retained", "computer", "capture", {}, [str(path)])]
        def model(messages, info):
            return ModelResponse(parts=[
                ToolCallPart("terminal", {"command": "run", "shell_command": "echo once"}, "action"),
                ToolCallPart("inspect_image", {"observation_id": "retained", "question": "Visible?"}, "vision"),
                ToolCallPart("terminal", {"command": "run", "shell_command": "echo later"}, "later"),
            ])

        def vision(messages, info):
            raise ChatGPTPlanError("chatgpt_login_required")

        result = await self.run_step(model, observations=prior, vision_model=FunctionModel(vision), request_budget=4)
        self.assertEqual((result.status, result.error), ("interrupted", "chatgpt_login_required"))
        self.assertIsNone(result.uncertain_call_id)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(result.model_requests, 2)
        returns = {p.tool_call_id: p for m in result.history for p in m.parts if isinstance(p, ToolReturnPart)}
        self.assertEqual(returns["vision"].outcome, "interrupted")
        self.assertEqual(returns["later"].outcome, "interrupted")
        self.assertEqual(returns["action"].content["observation_id"], result.observations[-1].id)

    async def test_vision_uses_shared_request_allocation(self):
        calls = 0

        def model(messages, info):
            nonlocal calls
            calls += 1
            if calls == 1:
                return ModelResponse(
                    parts=[ToolCallPart("computer", {"action": "screenshot"}, "capture")]
                )
            if calls == 2:
                observation = next(
                    p.content["observation_id"]
                    for m in messages
                    for p in m.parts
                    if isinstance(p, ToolReturnPart)
                )
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            "inspect_image",
                            {"observation_id": observation, "question": "What is visible?"},
                            "vision",
                        )
                    ]
                )
            return self.finish(messages)

        def vision(messages, info):
            return ModelResponse(parts=[TextPart("A screenshot fixture")])

        events = []
        self.settings.limits.max_substeps = 3
        result = await self.run_step(
            model, profile="computer_use", vision_model=FunctionModel(vision), request_budget=4, audit=events.append
        )
        self.assertEqual(result.substeps, 3)
        self.assertEqual(len([e for e in events if e.get("phase") == "vision" and e["event"] == "model_request"]), 1)
        self.assertEqual(result.status, "completed", result.error)
        self.assertEqual(result.model_requests, 4)
        self.assertEqual(len(result.observations), 2)
        self.assertEqual(result.observations[1].result["analysis"], "A screenshot fixture")
        returned = result.observations[1].result
        self.assertNotIn("history", returned)
        self.assertLess(len(json.dumps(returned)), 1000)
        saved = ModelMessagesTypeAdapter.validate_json(Path(returned["history_artifact"]).read_bytes())
        self.assertTrue(any(isinstance(p, TextPart) and p.content == "A screenshot fixture"
                            for m in saved for p in m.parts))
        self.assertTrue(any(getattr(item, "media_type", None) == "image/png"
                            for m in saved for p in m.parts
                            if isinstance(getattr(p, "content", None), list) for item in p.content))


    async def test_pending_operation_cannot_complete_step(self):
        await self.clients.aclose()
        self.clients = ServiceClients(
            self.settings,
            transport=httpx2.MockTransport(
                lambda request: httpx2.Response(
                    200, json={"operation_id": "pending-operation", "status": "started"}
                )
            ),
        )
        self.addAsyncCleanup(self.clients.aclose)
        calls = 0

        def model(messages, info):
            nonlocal calls
            calls += 1
            if calls == 1:
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            "terminal", {"command": "run_async", "shell_command": "build"}, "start"
                        )
                    ]
                )
            return self.finish(messages)

        result = await self.run_step(model, request_budget=3)
        self.assertEqual(result.status, "failed")
        self.assertIsNone(result.output)
        self.assertEqual(result.operation_ids, ["pending-operation"])

    async def test_earlier_steps_history_is_readable_but_never_own_evidence(self):
        prior = {"a": [Observation("obs-a", "terminal", "c1", {"output": "Total is in D14"})]}
        feedback = []

        def model(messages, info):
            returns = [p for m in messages for p in m.parts if isinstance(p, ToolReturnPart)]
            feedback.extend(str(p.content) for m in messages for p in m.parts if type(p).__name__ == "RetryPromptPart")
            if not returns:
                return ModelResponse(parts=[ToolCallPart("step_details", {"step_id": "a"}, "read")])
            read = returns[0].content["observation_id"]
            if not feedback:
                return ModelResponse(parts=[ToolCallPart(
                    "terminate", {"status": "completed", "conclusion": "copied", "evidence": [read]})])
            return ModelResponse(parts=[ToolCallPart(
                "terminate", {"status": "failed", "conclusion": "needs a fresh check", "evidence": []})])

        result = await self.run_step(model, prior_observations=prior, request_budget=5)
        self.assertIn("Total is in D14", str(result.observations[0].result))
        self.assertTrue(any("not this step's evidence" in f for f in feedback))
        self.assertEqual(result.status, "failed")

    async def test_inspect_image_selects_one_image_of_a_batch_observation(self):
        from PIL import Image
        paths = []
        for index, color in enumerate(("red", "blue")):
            path = self.root / f"batch-{index}.png"
            Image.new("RGB", (8, 8), color).save(path)
            paths.append(path)
        prior = [Observation("obs-batch", "computer_action", "act", {}, [str(p) for p in paths])]
        requests, seen, feedback = [{}, {"artifact_index": 0}, {"artifact_index": 5}], [], []

        def model(messages, info):
            feedback.extend(str(p.content) for m in messages for p in m.parts if type(p).__name__ == "RetryPromptPart")
            turn = sum(isinstance(m, ModelResponse) for m in messages)
            if turn < len(requests):
                return ModelResponse(parts=[ToolCallPart("inspect_image", {
                    "observation_id": "obs-batch", "question": "Which color?", **requests[turn]}, f"look-{turn}")])
            return ModelResponse(parts=[ToolCallPart("terminate", {"status": "failed", "conclusion": "checked",
                                                                   "evidence": []})])

        def vision(messages, info):
            seen.extend(item.data for m in messages for p in m.parts
                        for item in (p.content if isinstance(getattr(p, "content", None), list) else [])
                        if getattr(item, "media_type", None) == "image/png")
            return ModelResponse(parts=[TextPart("ok")])

        # No screenshot is saved in this run, so the artifact folder does not exist yet.
        result = await self.run_step(model, profile="computer_use", observations=prior,
                                     vision_model=FunctionModel(vision), request_budget=8)
        # Default is the latest image; an explicit index picks another; out of range is a correction.
        self.assertEqual(seen, [paths[1].read_bytes(), paths[0].read_bytes()])
        self.assertEqual([o.result["source_artifact_index"] for o in result.observations
                          if o.tool == "inspect_image"], [1, 0])
        self.assertTrue(any("between 0 and 1" in f for f in feedback))

    async def test_inspect_image_replays_legacy_jpeg_and_gif_with_their_media_types(self):
        from pydantic_ai import BinaryContent
        from PIL import Image

        for image_format, suffix, media_type in (("JPEG", ".jpg", "image/jpeg"), ("GIF", ".gif", "image/gif")):
            with self.subTest(image_format=image_format):
                path = self.root / f"retained{suffix}"
                Image.new("RGB", (8, 8), "red").save(path, format=image_format)
                prior = [Observation("retained", "mcp_images_read", "read", {}, [str(path)])]
                seen = []

                def model(messages, info):
                    if not any(isinstance(m, ModelResponse) for m in messages):
                        return ModelResponse(parts=[ToolCallPart("inspect_image", {
                            "observation_id": "retained", "question": "What is visible?"}, "inspect")])
                    return self.finish(messages)

                def vision(messages, info):
                    seen.extend(item for message in messages for part in message.parts
                                for item in (part.content if isinstance(getattr(part, "content", None), list) else [])
                                if isinstance(item, BinaryContent))
                    return ModelResponse(parts=[TextPart("Red image")])

                result = await self.run_step(model, observations=prior, vision_model=FunctionModel(vision))
                self.assertEqual(result.status, "completed", result.error)
                self.assertEqual([(item.data, item.media_type) for item in seen], [(path.read_bytes(), media_type)])

    async def test_unresolved_history_is_rejected_before_execution(self):
        from pydantic_ai.messages import ModelRequest, UserPromptPart

        history = [
            ModelRequest(parts=[UserPromptPart("act")]),
            ModelResponse(
                parts=[
                    ToolCallPart(
                        "terminal", {"command": "run", "shell_command": "submit"}, "unknown"
                    )
                ]
            ),
        ]
        with self.assertRaisesRegex(ValueError, "unresolved"):
            await self.run_step(lambda messages, info: self.fail("must not run"), history=history)
        self.assertEqual(self.requests, [])

    async def test_provider_error_is_retried_within_bounds_without_exposing_body(self):
        from unittest.mock import AsyncMock, patch

        for retries in (0, 2):
            with self.subTest(retries=retries):
                seen, events = [], []
                self.settings.limits.model_retries = retries

                def provider(request):
                    seen.append(request)
                    return httpx2.Response(
                        500,
                        json={
                            "error": {
                                "message": "private provider body",
                                "type": "server_error",
                                "code": "server_error",
                            }
                        },
                    )

                with patch("noca_agent.executor.asyncio.sleep", new=AsyncMock()) as sleep:
                    async with configured_model(
                        self.settings.model_for("terminal_use"), 60, transport=httpx2.MockTransport(provider)
                    ) as model:
                        result = await execute_step(
                            step_id="s",
                            instructions="Work",
                            profile="terminal_use",
                            settings=self.settings,
                            clients=self.clients,
                            workspace=self.root,
                            approval_required=lambda tool, args: False,
                            model=model,
                            audit=events.append,
                        )
                self.assertEqual(result.error, "model_http_500")
                # Every attempt is charged; retries stay within one prediction.
                self.assertEqual(result.model_requests, retries + 1)
                self.assertEqual(result.substeps, 1)
                self.assertEqual(len(seen), retries + 1)
                self.assertEqual(sleep.await_count, retries)
                self.assertEqual(sum(e["event"] == "model_retry" for e in events), retries)
                self.assertNotIn("private provider body", str(result) + str(events))

    async def test_only_router_response_limit_502_skips_provider_retries(self):
        from unittest.mock import AsyncMock, patch

        self.settings.limits.model_retries = 2
        for api, stream in (("chat", False), ("chat", True), ("responses", False)):
            for oversized in (False, True):
                with self.subTest(api=api, stream=stream, oversized=oversized):
                    seen, events = [], []
                    config = self.settings.model_for("terminal_use").model_copy(update={"api": api, "stream": stream})

                    def provider(request):
                        seen.append(request)
                        # Same JSON in both cases. Only the router's header identifies overflow.
                        return httpx2.Response(
                            502, headers={"X-NOCA-Router-Error": "response_too_large"} if oversized else {},
                            json={"error": {"code": "upstream_error", "type": "router_error",
                                            "message": "private provider body"}},
                        )

                    with patch("noca_agent.executor.asyncio.sleep", new=AsyncMock()) as sleep:
                        async with configured_model(config, 60, transport=httpx2.MockTransport(provider)) as model:
                            result = await execute_step(
                                step_id="s", instructions="Work", profile="terminal_use", settings=self.settings,
                                clients=self.clients, workspace=self.root, approval_required=lambda tool, args: False,
                                model=model, audit=events.append,
                            )
                    retries = 0 if oversized else self.settings.limits.model_retries
                    self.assertEqual(result.error, "model_http_502")
                    self.assertEqual(result.model_requests, retries + 1)
                    self.assertEqual(len(seen), retries + 1)
                    self.assertEqual(sleep.await_count, retries)
                    self.assertEqual(sum(e["event"] == "model_retry" for e in events), retries)
                    self.assertNotIn("private provider body", str(result) + str(events))

    async def test_continuation_reuses_evidence_without_repeating_action(self):
        calls = 0

        def model(messages, info):
            nonlocal calls
            calls += 1
            if calls == 1:
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            "terminal", {"command": "run", "shell_command": "echo verified"}, "read"
                        )
                    ]
                )
            return self.finish(messages)

        first = await self.run_step(model, request_budget=1)
        self.assertEqual(first.error, "model_request_budget_exhausted")
        count = len(self.requests)
        resumed = await self.run_step(
            lambda messages, info: self.finish(messages),
            history=first.history,
            observations=first.observations,
            operation_ids=first.operation_ids,
            request_budget=1,
        )
        self.assertEqual(resumed.status, "completed", resumed.error)
        self.assertEqual(resumed.output.evidence, [first.observations[0].id])
        self.assertEqual(len(self.requests), count)

    async def test_continuation_keeps_pending_operation_until_polled(self):
        from pydantic_ai.messages import ModelRequest, RetryPromptPart, UserPromptPart

        history = [
            ModelRequest(parts=[UserPromptPart("verify")]),
            ModelResponse(parts=[ToolCallPart("terminal", {"command": "operation"}, "bad")]),
            ModelRequest(
                parts=[
                    RetryPromptPart(
                        content="operation_id required", tool_name="terminal", tool_call_id="bad"
                    )
                ]
            ),
        ]
        blocked = await self.run_step(
            lambda messages, info: self.finish(messages),
            history=history,
            operation_ids=["existing-operation"],
            request_budget=1,
        )
        self.assertEqual(blocked.status, "failed")
        self.assertEqual(blocked.operation_ids, ["existing-operation"])
        await self.clients.aclose()
        self.clients = ServiceClients(
            self.settings,
            transport=httpx2.MockTransport(
                lambda request: httpx2.Response(200, json={"status": "completed", "result": {"return_code": 0}})
            ),
        )
        self.addAsyncCleanup(self.clients.aclose)
        calls = 0

        def model(messages, info):
            nonlocal calls
            calls += 1
            if calls == 1:
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            "terminal",
                            {"command": "operation", "operation_id": "existing-operation"},
                            "poll",
                        )
                    ]
                )
            return self.finish(messages)

        resumed = await self.run_step(model, history=history, operation_ids=blocked.operation_ids)
        self.assertEqual(resumed.status, "completed", resumed.error)
        self.assertEqual(resumed.operation_ids, [])

    async def test_reused_call_id_does_not_hide_later_unresolved_action(self):
        from pydantic_ai.messages import ModelRequest

        history = [
            ModelResponse(parts=[ToolCallPart("terminal", {"command": "state"}, "reused")]),
            ModelRequest(parts=[ToolReturnPart("terminal", {"output": "first"}, "reused")]),
            ModelResponse(
                parts=[
                    ToolCallPart(
                        "terminal", {"command": "run", "shell_command": "submit"}, "reused"
                    )
                ]
            ),
        ]
        with self.assertRaisesRegex(ValueError, "unresolved"):
            await self.run_step(
                lambda messages, info: self.fail("must not execute"), history=history
            )
        self.assertEqual(self.requests, [])

    async def test_failed_screenshot_processing_keeps_confirmed_action(self):
        from unittest.mock import patch

        await self.clients.aclose()
        response = action_result()
        response["data"]["final_successor"] = {
            "state_id": "state_next", "visual": {"image": image_payload()}}
        self.clients = ServiceClients(
            self.settings, transport=httpx2.MockTransport(
                lambda request: httpx2.Response(200, json=response)))
        self.addAsyncCleanup(self.clients.aclose)

        def model(messages, info):
            return ModelResponse(parts=[ToolCallPart(
                "computer_action", type_action("secret-typed-value"), "type")])

        with patch.object(Path, "write_bytes", side_effect=OSError("disk full")):
            result = await self.run_step(model, profile="computer_use")
        self.assertEqual(result.error, "artifact_write_failed")
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.observations[0].call_id, "type")
        retained = result.observations[0].result["data"]
        self.assertTrue(retained["results"][0]["dispatched"])
        self.assertEqual(retained["results"][0]["execution"]["status"], "dispatched")
        self.assertNotIn("secret-typed-value", json.dumps(asdict(result.observations[0])))
        self.assertNotIn(PNG, json.dumps(retained))
        self.assertIsNone(result.uncertain_call_id)

    async def test_responses_api_tool_history_and_usage_remain_local(self):
        seen = []
        def provider(request):
            self.assertEqual(request.url.path, "/v1/responses")
            payload = json.loads(request.content)
            seen.append(payload)
            self.assertFalse(payload["store"])
            self.assertNotIn("previous_response_id", payload)
            self.assertNotIn("extra_headers", payload)
            self.assertEqual(payload["max_output_tokens"], 1024)
            self.assertNotIn("reasoning.encrypted_content", payload.get("include", []))
            if len(seen) == 1:
                name, args = "terminal", {"command": "run", "shell_command": "echo verified"}
            else:
                outputs = [p for p in payload["input"] if p.get("type") == "function_call_output"]
                self.assertEqual(outputs[-1]["call_id"], "call-1")
                observation = json.loads(outputs[-1]["output"])["observation_id"]
                name, args = "terminate", {"status": "completed", "conclusion": "Verified", "evidence": [observation]}
            return httpx2.Response(200, json={
                "id": "resp-" + str(len(seen)), "object": "response", "created_at": 1,
                "model": "test", "status": "completed",
                "output": [{"type": "function_call", "id": "fc-" + str(len(seen)),
                            "call_id": "call-" + str(len(seen)), "name": name,
                            "arguments": json.dumps(args), "status": "completed"}],
                "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
            })
        config = self.settings.model_for("terminal_use").model_copy(
            update={"api": "responses", "max_output_tokens": 1024})
        async with configured_model(config, 60, transport=httpx2.MockTransport(provider)) as model:
            result = await execute_step(step_id="responses", instructions="Verify output",
                profile="terminal_use", settings=self.settings, clients=self.clients,
                workspace=self.root, approval_required=lambda *args: False, model=model)
        self.assertEqual(result.status, "completed", result.error)
        self.assertEqual(result.model_requests, 2)
        self.assertEqual(result.usage.input_tokens, 6)
        self.assertEqual(len(self.requests), 1)

    async def test_streaming_chat_stops_at_cumulative_byte_limit(self):
        from unittest.mock import patch

        class Body(httpx2.AsyncByteStream):
            closed = False
            sent = 0

            async def __aiter__(self):
                for _ in range(4):
                    self.sent += 1
                    yield b": keepalive\n\n"

            async def aclose(self):
                self.closed = True

        body = Body()

        def provider(request):
            return httpx2.Response(200, stream=body, headers={"content-type": "text/event-stream"})

        config = self.settings.model_for("terminal_use").model_copy(update={"stream": True})
        with patch("noca_agent.executor.MAX_CHAT_STREAM_BYTES", 2 * len(b": keepalive\n\n")):
            async with configured_model(config, 60, transport=httpx2.MockTransport(provider)) as model:
                result = await execute_step(step_id="streamed", instructions="Verify output",
                    profile="terminal_use", settings=self.settings, clients=self.clients,
                    workspace=self.root, approval_required=lambda *args: False, model=model)
        self.assertEqual(body.sent, 3)
        self.assertTrue(body.closed)
        self.assertEqual(result.error, "execution_error")
        self.assertEqual(result.model_requests, 1)
        self.assertEqual(self.requests, [])

    async def test_stream_limit_counts_decoded_bytes(self):
        import gzip
        from unittest.mock import patch
        from pydantic_ai.exceptions import UnexpectedModelBehavior
        from noca_agent.executor import _StreamingChatClient

        payload = b": keepalive\n\n" * 100

        async def compressed():
            yield gzip.compress(payload)

        def provider(request):
            return httpx2.Response(200, content=compressed(), headers={"content-encoding": "gzip"})

        async with _StreamingChatClient(transport=httpx2.MockTransport(provider)) as client:
            with patch("noca_agent.executor.MAX_CHAT_STREAM_BYTES", len(payload)):
                async with client.stream("GET", "https://example.test") as response:
                    self.assertEqual(await response.aread(), payload)
            with patch("noca_agent.executor.MAX_CHAT_STREAM_BYTES", len(payload) - 1):
                async with client.stream("GET", "https://example.test") as response:
                    with self.assertRaisesRegex(UnexpectedModelBehavior, "size limit"):
                        await response.aread()

    async def test_streaming_chat_model_assembles_streamed_tool_calls(self):
        seen = []
        def provider(request):
            payload = json.loads(request.content)
            seen.append(payload)
            self.assertTrue(payload["stream"])
            self.assertEqual(payload["reasoning_effort"], "high")
            if len(seen) == 1:
                name, args = "terminal", {"command": "run", "shell_command": "echo verified"}
            else:
                observation = next(json.loads(m["content"])["observation_id"] for m in reversed(payload["messages"])
                                   if m["role"] == "tool")
                name, args = "terminate", {"status": "completed", "conclusion": "Verified", "evidence": [observation]}
            call = {"index": 0, "id": f"call-{len(seen)}", "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)}}
            chunks = [
                {"choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [call]}, "finish_reason": None}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
                {"choices": [], "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}},
            ]
            body = "".join("data: " + json.dumps({"id": f"chunk-{len(seen)}", "object": "chat.completion.chunk",
                                                  "created": 1, "model": "test", **chunk}) + "\n\n" for chunk in chunks)
            return httpx2.Response(200, text=body + "data: [DONE]\n\n", headers={"content-type": "text/event-stream"})
        config = self.settings.model_for("terminal_use").model_copy(
            update={"stream": True, "reasoning_effort": "high", "max_output_tokens": 1024})
        async with configured_model(config, 60, transport=httpx2.MockTransport(provider)) as model:
            self.assertIsInstance(model, StreamingChatModel)
            result = await execute_step(step_id="streamed", instructions="Verify output",
                profile="terminal_use", settings=self.settings, clients=self.clients,
                workspace=self.root, approval_required=lambda *args: False, model=model)
        self.assertEqual(result.status, "completed", result.error)
        self.assertEqual(len(seen), 2)
        self.assertEqual(result.usage.input_tokens, 6)

    async def test_responses_reasoning_survives_alias_and_checkpoint_resume(self):
        for model_name, profile_model, chatgpt_plan in (
            ("gpt-5.6-sol", None, False), ("gpt-5.6-sol", None, True),
            ("noca/general", "gpt-5.6-sol", False), ("noca/planning", "gpt-5.6-sol", False),
        ):
            with self.subTest(model=model_name, chatgpt_plan=chatgpt_plan):
                self.requests.clear()
                seen = []
                def provider(request):
                    payload = json.loads(request.content)
                    seen.append(payload)
                    self.assertEqual(payload["model"], model_name)
                    self.assertFalse(payload["store"])
                    self.assertNotIn("previous_response_id", payload)
                    self.assertIn("reasoning.encrypted_content", payload["include"])
                    if len(seen) == 1:
                        output = [
                            {"type": "reasoning", "id": "rs-1", "summary": [],
                             "encrypted_content": "opaque-encrypted-reasoning"},
                            {"type": "function_call", "id": "fc-1", "call_id": "call-1",
                             "name": "terminal", "arguments": json.dumps(
                                 {"command": "run", "shell_command": "echo verified"}),
                             "status": "completed"}]
                        if chatgpt_plan:
                            output[-1]["namespace"] = "noca"
                    else:
                        reasoning = [p for p in payload["input"] if p.get("type") == "reasoning"]
                        self.assertEqual(len(reasoning), 1)
                        self.assertEqual(reasoning[0]["encrypted_content"], "opaque-encrypted-reasoning")
                        outputs = [p for p in payload["input"] if p.get("type") == "function_call_output"]
                        self.assertEqual(outputs[-1]["call_id"], "call-1")
                        if chatgpt_plan:
                            calls = [p for p in payload["input"] if p.get("type") == "function_call"]
                            self.assertEqual([(c["namespace"], c["call_id"]) for c in calls], [("noca", "call-1")])
                            if len(seen) == 2:
                                return httpx2.Response(502, json={"error": {"type": "chatgpt_plan_error",
                                    "message": "private-secret", "code": "stream_interrupted"}})
                        observation = json.loads(outputs[-1]["output"])["observation_id"]
                        output = [{"type": "function_call", "id": "fc-2", "call_id": "call-2",
                                   "name": "terminate", "arguments": json.dumps({"status": "completed",
                                   "conclusion": "Verified", "evidence": [observation]}), "status": "completed"}]
                    return httpx2.Response(200, json={
                        "id": "resp-" + str(len(seen)), "object": "response", "created_at": 1,
                        "model": "gpt-5.6-sol", "status": "completed", "output": output,
                        "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5}})
                config = self.settings.model_for("terminal_use").model_copy(update={
                    "api": "responses", "model": model_name, "profile_model": profile_model})
                if chatgpt_plan:
                    config.chatgpt_plan = True
                    config.base_url = "http://127.0.0.1:18427/p/profile/v1"
                args = dict(step_id="reasoning", instructions="Verify output", profile="terminal_use",
                            settings=self.settings, clients=self.clients, workspace=self.root,
                            approval_required=lambda tool, args: tool == "terminal")
                async with configured_model(config, 60, transport=httpx2.MockTransport(provider)) as model:
                    pending = await execute_step(**args, model=model)
                self.assertEqual(pending.status, "awaiting_input", pending.error)
                self.assertEqual(self.requests, [])
                history = ModelMessagesTypeAdapter.validate_json(ModelMessagesTypeAdapter.dump_json(pending.history))
                approval = HumanRequest(**json.loads(json.dumps(asdict(pending.human_request))))
                async with configured_model(config, 60, transport=httpx2.MockTransport(provider)) as model:
                    result = await execute_step(**args, model=model, history=history,
                                                approval_request=approval, approval_decisions={"call-1": True})
                if chatgpt_plan:
                    self.assertEqual((result.status, result.error), ("interrupted", "stream_interrupted"))
                    self.assertNotIn("private-secret", str(result.history))
                    history = ModelMessagesTypeAdapter.validate_json(ModelMessagesTypeAdapter.dump_json(result.history))
                    async with configured_model(config, 60, transport=httpx2.MockTransport(provider)) as model:
                        result = await execute_step(**args, model=model, history=history, observations=result.observations,
                                                    substeps=result.substeps)
                self.assertEqual(result.status, "completed", result.error)
                self.assertEqual(len(seen), 3 if chatgpt_plan else 2)
                self.assertEqual(len(self.requests), 1)

    def script(self, tool, args):
        calls = 0
        def model(messages, info):
            nonlocal calls
            calls += 1
            if calls == 1:
                return ModelResponse(parts=[ToolCallPart(tool, args, "action")])
            return self.finish(messages)
        return model

    async def test_browser_screenshot_failure_retains_structured_state(self):
        from unittest.mock import patch
        from contextlib import nullcontext
        for serialized in (False, True):
            for write_failure in (False, True):
                with self.subTest(serialized=serialized, write_failure=write_failure):
                    state = {"url": "https://example.test", "tabs": [{"title": "Example"}],
                             "interactive_elements": "[1] Submit", "nested": {"base64": "raw-image"}}
                    response = {"result": json.dumps(state) if serialized else state,
                                "screenshot": PNG if write_failure else "bad-image"}
                    async with ServiceClients(self.settings, transport=httpx2.MockTransport(
                            lambda request: httpx2.Response(200, json=response))) as clients:
                        clients.browser_session_id = "session-1"
                        previous, self.clients = self.clients, clients
                        try:
                            with (patch.object(Path, "write_bytes", side_effect=OSError("disk full"))
                                  if write_failure else nullcontext()):
                                result = await self.run_step(lambda messages, info: ModelResponse(parts=[
                                    ToolCallPart("browser", {"command": "state"}, "state")]), profile="browser_use")
                        finally:
                            self.clients = previous
                    self.assertEqual(result.error, "artifact_write_failed" if write_failure else "invalid_screenshot")
                    self.assertIsNone(result.uncertain_call_id)
                    retained = result.observations[0].result
                    self.assertEqual(retained["result"]["tabs"], state["tabs"])
                    self.assertEqual(retained["result"]["interactive_elements"], state["interactive_elements"])
                    self.assertNotIn("raw-image", json.dumps(retained))
                    self.assertNotIn("screenshot", retained)

    async def test_browser_state_response_with_screenshot_produces_image_and_dom_evidence(self):
        response = {"result": {"tabs": [{"title": "Example"}], "interactive_elements": "[1] Submit"},
                    "screenshot": PNG}
        async with ServiceClients(self.settings, transport=httpx2.MockTransport(
                lambda request: httpx2.Response(200, json=response))) as clients:
            clients.browser_session_id = "session-1"
            previous, self.clients = self.clients, clients
            try:
                result = await self.run_step(self.script("browser", {"command": "state"}), profile="browser_use")
            finally:
                self.clients = previous
        self.assertEqual(result.status, "completed", result.error)
        observation = result.observations[0]
        self.assertEqual(observation.result["result"], response["result"])
        self.assertEqual(Path(observation.artifacts[0]).read_bytes(), base64.b64decode(PNG))

    async def test_default_tool_schema_retains_constraints_and_exact_validation(self):
        advertised = {}
        calls = 0

        def model(messages, info):
            nonlocal calls
            calls += 1
            advertised.update({t.name: t.parameters_json_schema for t in [*info.function_tools, *info.output_tools]})
            if calls == 1:
                return ModelResponse(parts=[ToolCallPart("computer_action", {"state_id": "state-1", "actions": [
                    {"action": "click", "point": {"space": "capture_px", "x": 1, "y": 2}}]}, "bad")])
            return self.finish(messages)

        result = await self.run_step(model, profile="computer_use")
        self.assertIn("computer_action", advertised)
        self.assertIn("terminate", advertised)
        actions = advertised["computer_action"]["properties"]["actions"]
        self.assertEqual((actions["minItems"], actions["maxItems"]), (1, 20))
        self.assertIn("oneOf", actions["items"])
        retry = next(p for m in result.history for p in m.parts if isinstance(p, RetryPromptPart))
        self.assertIn("target", json.dumps(retry.content))
        self.assertFalse(any(r.url.path == "/actions" for r in self.requests))

    async def test_schema_compatibility_is_applied_only_to_the_configured_model(self):
        for api in ("chat", "responses"):
            for compatibility in ("native", "tagged_unions"):
                with self.subTest(api=api, compatibility=compatibility):
                    self.requests.clear()
                    seen = []

                    def provider(request):
                        payload = json.loads(request.content)
                        seen.append(payload)
                        tools = {t.get("function", t)["name"]: t.get("function", t)
                                 for t in payload["tools"]}
                        schema = tools["computer_action"]["parameters"]
                        actions = schema["properties"]["actions"]
                        self.assertEqual((actions["minItems"], actions["maxItems"]), (1, 20))
                        self.assertIn("anyOf" if compatibility == "tagged_unions" else "oneOf", actions["items"])
                        self.assertIn("enum" if compatibility == "tagged_unions" else "const",
                                      schema["$defs"]["Click"]["properties"]["action"])
                        if len(seen) == 1:
                            name, args = "computer_action", {"state_id": "state-1", "actions": [
                                {"action": "move_pointer", "target": {"point": {
                                    "space": "capture_px", "x": 1, "y": 2}}}]}
                        else:
                            outputs = ([p["content"] for p in payload["messages"] if p["role"] == "tool"]
                                       if api == "chat" else [p["output"] for p in payload["input"]
                                                              if p.get("type") == "function_call_output"])
                            observation = json.loads(outputs[-1])["observation_id"]
                            name, args = "terminate", {"status": "completed", "conclusion": "Verified",
                                                      "evidence": [observation]}
                        call = {"name": name, "arguments": json.dumps(args)}
                        if api == "chat":
                            response = {"id": "response-1", "object": "chat.completion", "created": 0,
                                "model": "test", "choices": [{"index": 0, "finish_reason": "tool_calls",
                                "message": {"role": "assistant", "content": None, "tool_calls": [{
                                    "id": "call-" + str(len(seen)), "type": "function", "function": call}]}}]}
                        else:
                            response = {"id": "response-1", "object": "response", "created_at": 1,
                                "model": "test", "status": "completed", "output": [{
                                    "type": "function_call", "id": "fc-" + str(len(seen)),
                                    "call_id": "call-" + str(len(seen)), "status": "completed", **call}]}
                        return httpx2.Response(200, json=response)

                    config = self.settings.model_for("computer_use").model_copy(
                        update={"api": api, "schema_compatibility": compatibility, "profile_model": "gpt-5.6-sol"})
                    async with configured_model(config, 60, transport=httpx2.MockTransport(provider)) as model:
                        self.assertTrue(model.profile["openai_supports_encrypted_reasoning_content"])
                        result = await execute_step(step_id="schemas", instructions="Verify output",
                            profile="computer_use", settings=self.settings, clients=self.clients,
                            workspace=self.root, approval_required=lambda *args: False, model=model)
                    self.assertEqual(result.status, "completed", result.error)
                    self.assertEqual(result.model_requests, 2)
                    self.assertEqual(len(self.requests), 1)

    async def test_nested_action_arguments_keep_types_without_sensitive_payloads(self):
        from noca_agent.executor import observation_arguments
        args = type_action("secret-text")
        args["actions"].append({"action": "click", "target": {"point": {"space": "capture_px", "x": 1, "y": 2}}})
        result = await self.run_step(self.script("computer_action", args), profile="computer_use")
        self.assertEqual(result.status, "completed", result.error)
        self.assertEqual(result.observations[0].arguments["actions"],
                         [{"action": "type_text"}, {"action": "click"}])
        self.assertTrue(all(value == "[redacted]" for key, value in
                            result.observations[0].arguments.items() if key != "actions"))
        self.assertEqual(observation_arguments("computer_action", {"actions": [{"action": "secret"}]}),
                         {"actions": "[redacted]"})

    async def test_expired_approved_action_requires_fresh_approval_for_new_state(self):
        attempts = []
        def service(request):
            attempts.append(json.loads(request.content))
            return httpx2.Response(410, json={"ok": False, "error": {"code": "state_expired"}})
        async with ServiceClients(self.settings, transport=httpx2.MockTransport(service)) as clients:
            previous, self.clients = self.clients, clients
            try:
                blocked = await self.run_step(self.script("computer_action", type_action("hello")),
                                              profile="computer_use", approval_required=lambda *args: True)
                self.assertEqual(blocked.status, "awaiting_input")
                fresh_args = {**type_action("hello"), "state_id": "fresh-state"}
                def model(messages, info):
                    self.assertTrue(any(isinstance(p, RetryPromptPart) for m in messages for p in m.parts))
                    return ModelResponse(parts=[ToolCallPart("computer_action", fresh_args, "fresh-action")])
                resumed = await self.run_step(model, profile="computer_use", approval_required=lambda *args: True,
                    history=blocked.history,
                    approval_request=blocked.human_request, approval_decisions={"action": True})
            finally:
                self.clients = previous
        self.assertEqual(resumed.status, "awaiting_input", resumed.error)
        self.assertIsNone(resumed.uncertain_call_id)
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["state_id"], "state_test")
        self.assertEqual(resumed.human_request.approvals[0]["args"]["state_id"], "fresh-state")
