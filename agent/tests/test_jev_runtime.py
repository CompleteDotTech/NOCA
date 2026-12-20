# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
from io import BytesIO
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx2
from PIL import Image
from pydantic_ai import ModelRetry, RunUsage

from noca_agent.clients import ServiceClients
from noca_agent.config import ConfigurationError, load_settings
from noca_agent.executor import Observation, _Interrupted, _RunHooks
from noca_agent.jev import JevContext


class DecisionRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.settings = load_settings(environ={
            "NOCA_AGENT_SERVICES__AUTH_TOKEN": "private-controller",
            "NOCA_AGENT_JEV__ROUTER_HOST": "127.0.0.1",
        })
        self.requests = []
        self.reserved = []
        self.audit = []
        self.cancel = asyncio.Event()
        self.reply = {"model": "jev-1.16.0", "answers": {"ok": {"type": "noul", "noul": 0.95}},
                      "usage": {"input_tokens": 1000, "output_tokens": 12}}

        def respond(request):
            self.requests.append(request)
            return httpx2.Response(200, json=self.reply)

        clients = ServiceClients(self.settings, transport=httpx2.MockTransport(respond))
        self.addAsyncCleanup(clients.aclose)
        self.hooks = _RunHooks(2, Path(directory.name), clients, self.cancel, lambda *_: False,
                               on_request=lambda: self.reserved.append(True), audit=self.audit.append)
        self.ctx = JevContext(self.hooks, "computer_use", RunUsage())
        self.questions = {"ok": {"type": "noul", "instructions": "Is the state ready?"}}

    def test_inert_defaults_and_fixed_destination(self):
        self.assertNotIn("jev", load_settings(environ={}).model_dump(mode="json"))
        self.assertIsNone(self.ctx.clients._jev_http)
        self.assertEqual(self.settings.model_dump()["jev"]["router_host"], "127.0.0.1")
        for key, bad in [("ROUTER_HOST", "example.org"), ("THRESHOLD", ".5"),
                         ("TIMEOUT_SECONDS", "inf"), ("API_KEY", "secret")]:
            with self.assertRaises(ConfigurationError):
                load_settings(environ={"NOCA_AGENT_JEV__" + key: bad})

    async def test_reserves_one_batch_and_protects_the_last_prediction(self):
        response = await self.ctx.ask({"value": "private-data"}, self.questions)
        self.assertEqual(response, self.reply["answers"])
        self.assertIsNone(await self.ctx.ask({}, self.questions))
        self.assertEqual(len(self.requests), 1)
        request, = self.requests
        self.assertEqual(str(request.url), "http://127.0.0.1:8090/v1/systemone")
        self.assertNotIn("authorization", request.headers)
        self.assertNotIn("TypeSafe-Danger-Zone-Images", request.headers)
        self.assertNotIn(b"private-controller", request.content)
        self.assertEqual((self.hooks.requests, self.hooks.substeps, self.reserved), (1, 0, [True]))
        self.assertEqual(self.ctx.usage.details["jev_input_tokens"], 1000)
        self.assertEqual((self.ctx.usage.requests, self.ctx.usage.output_tokens), (1, 12))
        self.assertEqual([e["event"] for e in self.audit], ["jev_request", "jev_response", "jev_skipped"])
        self.assertNotIn("private", json.dumps(self.audit))

    async def test_abstain_on_wrong_model_and_propagate_cancellation(self):
        self.reply["model"] = "other"
        self.assertIsNone(await self.ctx.ask({}, self.questions))
        self.assertFalse(self.audit[-1]["valid"])
        self.assertEqual(self.hooks.requests, 1)
        self.cancel.set()
        with self.assertRaises(_Interrupted):
            await self.ctx.ask({}, self.questions)
        self.assertEqual(len(self.requests), 1)

    def test_only_step_owned_original_screenshot_files(self):
        path = self.hooks.artifacts / "obs-1-0.png"
        stream = BytesIO()
        Image.new("RGB", (280, 280), "green").save(stream, "PNG")
        path.write_bytes(stream.getvalue())
        obs = Observation("obs-1", "computer", "read", {}, [str(path)])
        self.hooks.observations.append(obs)
        self.assertEqual(self.ctx.image(obs.id), stream.getvalue())
        with self.assertRaises(ModelRetry):
            self.ctx.image("missing")
        with self.assertRaises(ModelRetry):
            self.ctx.image(obs.id, 1)
        obs.tool = "local_file"
        with self.assertRaises(ModelRetry):
            self.ctx.image(obs.id)
        obs.tool = "browser"
        path.unlink()
        with self.assertRaises(ModelRetry):
            self.ctx.image(obs.id)
