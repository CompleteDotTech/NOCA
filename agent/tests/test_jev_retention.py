# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import base64
import hashlib
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import httpx2
from PIL import Image
from pydantic_ai import BinaryContent, ModelRetry, RunUsage
from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

from noca_agent.clients import ServiceClients
from noca_agent.config import load_settings
from noca_agent.executor import _RunHooks, execute_step
from noca_agent.jev import JevContext
from noca_agent.store import decode_result, encode_result


class BrowserScreenshotRetentionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.workspace = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.settings = load_settings(environ={
            "NOCA_AGENT_SERVICES__BROWSER_URL": "https://browser.example",
            "NOCA_AGENT_LIMITS__TOOL_RETRIES": "0",
        })
        self.state = {"tabs": [{"title": "Example"}], "interactive_elements": "[1] Submit"}

    async def capture(self, clients):
        def model(messages, info):
            for message in messages:
                for part in message.parts:
                    if isinstance(part, ToolReturnPart) and part.tool_name == "browser":
                        return ModelResponse(parts=[ToolCallPart("terminate", {
                            "status": "completed", "conclusion": "Observed the browser",
                            "evidence": [part.content["observation_id"]],
                        }, "finish")])
            return ModelResponse(parts=[ToolCallPart("browser", {"command": "state"}, "state")])

        clients.browser_session_id = "test-session"
        return await execute_step(
            step_id="browser", instructions="Read the browser state", profile="browser_use",
            settings=self.settings, clients=clients, workspace=self.workspace,
            approval_required=lambda *_: False, model=FunctionModel(model), request_budget=2,
        )

    def transport(self, screenshot, *, nested=False):
        def controller(request):
            self.assertEqual(request.url.path, "/state/get_current_state")
            self.assertEqual(json.loads(request.content), {"session_id": "test-session"})
            response = ({"result": json.dumps({**self.state, "screenshot": screenshot})} if nested
                        else {"result": self.state, "screenshot": screenshot})
            return httpx2.Response(200, json=response)

        return httpx2.MockTransport(controller)

    async def test_browser_screenshot_can_be_replayed_and_used_by_jev(self):
        for image_format, suffix, media_type in (("PNG", ".png", "image/png"), ("JPEG", ".jpg", "image/jpeg")):
            for data_uri in (False, True):
                with self.subTest(image_format=image_format, data_uri=data_uri):
                    with Image.new("RGB", (320, 300), "green") as image, BytesIO() as stream:
                        image.save(stream, image_format)
                        raw = stream.getvalue()
                    screenshot = base64.b64encode(raw).decode("ascii")
                    if data_uri:
                        screenshot = f"data:{media_type};base64,{screenshot}"
                    async with ServiceClients(self.settings, transport=self.transport(
                            screenshot, nested=data_uri)) as clients:
                        result = await self.capture(clients)
                        self.assertEqual(result.status, "completed", result.error)
                        observation, = result.observations
                        path, = map(Path, observation.artifacts)
                        self.assertEqual((path.suffix, path.read_bytes()), (suffix, raw))
                        self.assertEqual(observation.artifact_media_type(str(path)), media_type)
                        self.assertEqual(observation.artifact_sha256, {str(path): hashlib.sha256(raw).hexdigest()})
                        self.assertEqual(observation.result["result"]["tabs"], self.state["tabs"])
                        self.assertEqual(result.output.evidence, [observation.id])
                        screenshot_owner = observation.result["result"] if data_uri else observation.result
                        self.assertEqual(screenshot_owner["screenshot"], str(path))

                        history = ModelMessagesTypeAdapter.validate_json(
                            ModelMessagesTypeAdapter.dump_json(result.history))
                        images = [item for message in history for part in message.parts
                                  for item in (part.content if isinstance(getattr(part, "content", None), list) else [])
                                  if isinstance(item, BinaryContent)]
                        self.assertEqual([(image.media_type, image.data) for image in images], [(media_type, raw)])

                        hooks = _RunHooks(None, self.workspace / "artifacts", clients, None, lambda *_: False)
                        hooks.observations = result.observations
                        context = JevContext(hooks, "browser_use", RunUsage())
                        self.assertEqual(context.image(observation.id), raw)

    async def test_resumed_browser_capture_rejects_a_replaced_image(self):
        def png(color):
            with Image.new("RGB", (320, 300), color) as image, BytesIO() as stream:
                image.save(stream, "PNG")
                return stream.getvalue()

        raw = png("blue")
        encoded = base64.b64encode(raw).decode("ascii")
        async with ServiceClients(self.settings, transport=self.transport(encoded)) as clients:
            saved = encode_result(await self.capture(clients))
            observation, = decode_result(saved).observations
            hooks = _RunHooks(None, self.workspace / "artifacts", clients, None, lambda *_: False)
            hooks.observations = [observation]
            ctx = JevContext(hooks, "browser_use", RunUsage())
            self.assertEqual(ctx.image(observation.id), raw)
            Path(observation.artifacts[0]).write_bytes(png("red"))
            with self.assertRaises(ModelRetry):
                ctx.image(observation.id)

        legacy = json.loads(saved)
        del legacy["observations"][0]["artifact_sha256"]
        self.assertEqual(decode_result(json.dumps(legacy)).observations[0].artifact_sha256, {})

    async def test_invalid_browser_jpeg_retains_state_without_an_artifact(self):
        fake_jpeg = base64.b64encode(b"\xff\xd8\xffinvalid JPEG").decode("ascii")
        async with ServiceClients(self.settings, transport=self.transport(fake_jpeg, nested=True)) as clients:
            result = await self.capture(clients)
        self.assertEqual(result.error, "invalid_screenshot")
        self.assertTrue(result.observations)
        for observation in result.observations:
            self.assertEqual(observation.artifacts, [])
            self.assertEqual(observation.result["result"], self.state)
