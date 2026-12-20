# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from itertools import product
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx2
from pydantic_ai.models.wrapper import WrapperModel

from noca_agent.config import ModelSettings, Settings
from noca_agent.executor import configured_model
from noca_agent.planner import _prompt, assess_task


class ChatGPTAssessmentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_skip_oversize_view_and_keep_smaller_evidence_in_order(self):
        images = []
        for name, data in (("cited", b"one"), ("middle", b"large"), ("final", b"two")):
            path = self.root / f"{name}.png"
            path.write_bytes(data)
            images.append((f"s/{name}", str(path)))
        context = {"results": [{"step_id": "s", "output": {"evidence": ["cited", "middle"]}}]}
        prompt = _prompt("Verify", context, images, image_limit=6)
        self.assertEqual(json.loads(prompt[0]), {"query": "Verify", "context": context})
        self.assertEqual((prompt[1], prompt[2].data), ("Evidence screenshot s/cited:", b"one"))
        self.assertIn("s/middle omitted", prompt[3])
        self.assertEqual((prompt[4], prompt[5].data), ("Evidence screenshot s/final:", b"two"))
        self.assertEqual((self.root / "middle.png").read_bytes(), b"large")
        with patch.object(Path, "read_bytes", side_effect=AssertionError("oversize image read")):
            omitted = _prompt("Verify", context, images, image_limit=2)
        self.assertTrue(all("omitted" in item for item in omitted[1:]))
        self.assertEqual(len(omitted), 4)

    async def test_only_chatgpt_bounds_assessment_images_before_encoding(self):
        path = self.root / "view.bin"
        path.write_bytes(b"view")
        images = [(f"s/o{i}", str(path), "image/jpeg") for i in range(8)]
        for plan, wrapped in product((True, False), repeat=2):
            config = ModelSettings(model="test", api="responses", chatgpt_plan=plan,
                                   base_url="http://127.0.0.1:18427/p/test/v1")
            requests = []

            def provider(request):
                requests.append(json.loads(request.content)["input"][0]["content"])
                output = {"type": "function_call", "name": "assess", "namespace": "noca",
                          "id": "fc1", "call_id": "assess", "status": "completed",
                          "arguments": json.dumps({"conclusion": "Checked", "requirements": [
                              {"requirement_id": "r1", "status": "unknown", "reason": "Incomplete"}]})}
                return httpx2.Response(200, json={"id": "r1", "object": "response", "created_at": 1,
                                                  "model": config.model, "status": "completed", "output": [output]})

            with self.subTest(chatgpt_plan=plan, wrapped=wrapped), patch("noca_agent.executor.CHATGPT_HISTORY_IMAGE_BYTES", 8):
                async with configured_model(config, 30, transport=httpx2.MockTransport(provider)) as model:
                    # An injected model determines the limit even without a configured planner role.
                    if wrapped:
                        model = WrapperModel(WrapperModel(model))
                    result = await assess_task("Verify", settings=Settings(), request_budget=1,
                                               model=model, context={}, images=images)
                self.assertIsNone(result.error)
                self.assertEqual(len(requests), 1)
                content = requests[0]
                labels = [part["text"] for part in content if part["type"] == "input_text"]
                urls = [part["image_url"] for part in content if part["type"] == "input_image"]
                start = 6 if plan else 0
                self.assertEqual(labels[1 + start:], [f"Evidence screenshot s/o{i}:" for i in range(start, 8)])
                self.assertEqual(sum("omitted" in label for label in labels), start)
                self.assertEqual(urls, ["data:image/jpeg;base64,dmlldw=="] * (8 - start))
