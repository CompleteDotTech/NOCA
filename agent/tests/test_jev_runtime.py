# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import hashlib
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
        self.response_started = asyncio.Event()
        self.response_gate = asyncio.Event()
        self.response_gate.set()
        self.response_finished = asyncio.Event()
        self.reply = {"model": "jev-1.16.0", "answers": {"ok": {"type": "noul", "noul": 0.95}},
                      "usage": {"input_tokens": 1000, "output_tokens": 12}}

        async def respond(request):
            self.requests.append(request)
            self.response_started.set()
            try:
                await self.response_gate.wait()
                return httpx2.Response(200, json=self.reply)
            finally:
                self.response_finished.set()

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

    async def test_no_submission_after_the_final_prediction_substep(self):
        self.hooks.substeps = self.hooks.substep_limit
        self.assertIsNone(await self.ctx.ask({}, self.questions))
        self.assertEqual((self.requests, self.reserved, self.ctx.usage.requests), ([], [], 0))
        self.assertEqual(self.audit[-1]["reason"], "substep_budget")

    async def test_sibling_reservations_are_checked_again_before_submission(self):
        # The other step reserves during the handoff to the cancellable task.
        availability = iter([True, False])
        self.hooks.may_request_jev = lambda: next(availability)
        self.assertIsNone(await self.ctx.ask({}, self.questions))
        self.assertEqual((self.requests, self.reserved, self.hooks.requests), ([], [], 0))
        self.assertEqual(self.audit[-1]["reason"], "request_budget")

    async def test_abstain_on_wrong_model_and_propagate_cancellation(self):
        self.reply["model"] = "other"
        self.assertIsNone(await self.ctx.ask({}, self.questions))
        self.assertFalse(self.audit[-1]["valid"])
        self.assertEqual(self.hooks.requests, 1)
        self.cancel.set()
        with self.assertRaises(_Interrupted):
            await self.ctx.ask({}, self.questions)
        self.assertEqual(len(self.requests), 1)

    async def test_concurrent_batches_protect_the_last_prediction(self):
        answers = await asyncio.gather(
            self.ctx.ask({}, self.questions),
            self.ctx.ask({}, self.questions),
        )
        self.assertCountEqual(answers, [self.reply["answers"], None])
        self.assertEqual((self.hooks.requests, self.ctx.usage.requests, len(self.requests)), (1, 1, 1))
        self.assertEqual([e["reason"] for e in self.audit if e["event"] == "jev_skipped"], ["request_budget"])

    async def _assert_cancelled_request(self, interrupt, error):
        tasks_before = asyncio.all_tasks()
        self.response_gate.clear()
        request = asyncio.create_task(self.ctx.ask({}, self.questions))
        try:
            await asyncio.wait_for(self.response_started.wait(), timeout=1)
            interrupt(request)
            with self.assertRaises(error):
                await asyncio.wait_for(request, timeout=1)
            self.assertTrue(self.response_finished.is_set())
        finally:
            self.response_gate.set()
            await asyncio.gather(request, return_exceptions=True)

        self.assertEqual(asyncio.all_tasks(), tasks_before)
        self.assertEqual((self.hooks.requests, self.ctx.usage.requests, self.reserved), (1, 1, [True]))
        self.assertEqual((self.ctx.usage.input_tokens, self.ctx.usage.output_tokens), (0, 0))
        self.assertEqual([e["event"] for e in self.audit], ["jev_request", "jev_response"])
        self.assertEqual(self.audit[0]["decision_id"], self.audit[1]["decision_id"])
        self.assertFalse(self.audit[1]["valid"])

    async def test_step_cancellation_stops_in_flight_decision(self):
        await self._assert_cancelled_request(lambda _: self.cancel.set(), _Interrupted)

    async def test_caller_cancellation_drains_work_and_step_listener(self):
        await self._assert_cancelled_request(asyncio.Task.cancel, asyncio.CancelledError)

    async def test_caller_can_cancel_in_flight_decision_without_step_event(self):
        self.hooks.cancel = None
        await self._assert_cancelled_request(asyncio.Task.cancel, asyncio.CancelledError)

    async def test_caller_cancellation_during_handoff_prevents_submission(self):
        request = asyncio.create_task(self.ctx.ask({}, self.questions))
        asyncio.get_running_loop().call_soon(request.cancel)
        with self.assertRaises(asyncio.CancelledError):
            await request
        self.assertEqual((self.requests, self.reserved, self.ctx.usage.requests), ([], [], 0))

    async def test_step_cancellation_during_handoff_prevents_starting_read(self):
        started = False

        async def read():
            nonlocal started
            started = True

        asyncio.get_running_loop().call_soon(self.cancel.set)
        with self.assertRaises(_Interrupted):
            await self.ctx.cancellable(read())
        self.assertFalse(started)

    async def test_failed_read_drains_step_listener(self):
        tasks_before = asyncio.all_tasks()

        async def read():
            raise RuntimeError("read failed")

        with self.assertRaisesRegex(RuntimeError, "read failed"):
            await self.ctx.cancellable(read())
        self.assertEqual(asyncio.all_tasks(), tasks_before)
        self.assertEqual(self.hooks.requests, 0)

    def test_only_step_owned_original_screenshot_files(self):
        path = self.hooks.artifacts / "obs-1-0.png"
        latest = self.hooks.artifacts / "obs-1-1.png"
        stream = BytesIO()
        Image.new("RGB", (280, 280), "green").save(stream, "PNG")
        path.write_bytes(stream.getvalue())
        obs = Observation("obs-1", "computer", "read", {}, [str(path), str(latest)])
        self.hooks.observations.append(obs)
        self.assertEqual(self.ctx.artifact_index(obs.id), 1)
        self.assertEqual(self.ctx.artifact_index(obs.id, 0), 0)
        latest.write_bytes(stream.getvalue())
        self.assertEqual(self.ctx.image(obs.id), stream.getvalue())
        with self.assertRaises(ModelRetry):
            self.ctx.image("missing")
        with self.assertRaises(ModelRetry):
            self.ctx.image(obs.id, 2)
        obs.tool = "local_file"
        with self.assertRaises(ModelRetry):
            self.ctx.image(obs.id)
        obs.tool = "browser"
        latest.unlink()
        with self.assertRaises(ModelRetry):
            self.ctx.image(obs.id)

    def test_replaced_screenshots_must_match_their_own_capture(self):
        def screenshot(color):
            with BytesIO() as buffer, Image.new("RGB", (280, 280), color) as image:
                image.save(buffer, "PNG")
                return buffer.getvalue()

        first, last = screenshot("red"), screenshot("green")
        paths = [self.hooks.artifacts / f"obs-2-{index}.png" for index in range(2)]
        results = []
        for path, raw in zip(paths, (first, last)):
            path.write_bytes(raw)
            results.append({"successor": {"screenshot": str(path), "image": {
                "sha256": hashlib.sha256(raw).hexdigest(), "decoded_bytes": len(raw)}}})
        obs = Observation("obs-2", "computer_action", "action", {"data": {"results": results}},
                          [str(path) for path in paths])
        self.hooks.observations.append(obs)
        self.assertEqual(self.ctx.image(obs.id), last)
        paths[0].write_bytes(last)
        with self.assertRaises(ModelRetry):
            self.ctx.image(obs.id, 0)
        self.assertEqual(self.ctx.image(obs.id), last)

        # Browser captures lack the Computer Interaction image descriptor.
        obs.tool = "browser"
        obs.result = {"screenshot": str(paths[1])}
        obs.artifact_sha256 = {str(paths[1]): hashlib.sha256(last).hexdigest()}
        self.assertEqual(self.ctx.image(obs.id), last)
        paths[1].write_bytes(first)
        with self.assertRaises(ModelRetry):
            self.ctx.image(obs.id)
