# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import unittest
from types import SimpleNamespace

import httpx2

from noca_agent.clients import ServiceClients
from noca_agent.config import load_settings
from noca_agent.executor import Observation, observation_arguments
from noca_agent.jev_waiting import _download_source
from noca_agent.orchestrator import eligible_evidence


class WaitProvenanceTests(unittest.IsolatedAsyncioTestCase):
    def test_optional_capture_selectors_retain_only_presence(self):
        args = {"action": "screenshot", "root_id": None, "display_id": None}
        self.assertEqual(observation_arguments("computer", args), {"action": "screenshot"})
        for key in ("root_id", "display_id"):
            self.assertEqual(observation_arguments("computer", {**args, key: "private"}),
                             {"action": "screenshot", key: "[redacted]"})

    async def test_legacy_click_status_reconstructs_only_a_session_bound_id(self):
        settings = load_settings(environ={"NOCA_AGENT_JEV__WAITING": "true",
                                          "NOCA_AGENT_SERVICES__BROWSER_URL": "http://browser.test"})
        session, download = "abc", "download_abc_14839"
        record = {"status": "in_progress", "started_at": 14.839}
        response = {"result": record}

        def serve(request):
            self.assertEqual(request.url.path, "/download/get_status")
            self.assertEqual(json.loads(request.content)["session_id"], session)
            return httpx2.Response(200, json=response)

        async with ServiceClients(settings, transport=httpx2.MockTransport(serve)) as clients:
            clients.browser_session_id = session

            async def lookup(key):
                result = await clients.browser("download_status", download_id=key)
                return Observation("download", "browser", "lookup", result,
                                   arguments={"command": "download_status", "download_id": "[redacted]"})

            self.assertTrue(_download_source(await lookup(download), download, session))
            for key in ("download_other_14839", "report.pdf", "download_abc_report.pdf"):
                self.assertNotIn("id", (await lookup(key)).result["result"])
            record["id"] = "different"
            self.assertFalse(_download_source(await lookup(download), download, session))
            record.pop("id")
            record.pop("started_at")
            self.assertNotIn("id", (await lookup(download)).result["result"])

    def test_empty_wait_is_excluded_at_termination_and_assessment(self):
        observations = [
            Observation("no-capture", "jev_wait_until", "a", {"status": "unavailable"}),
            Observation("capture", "jev_wait_until", "b", {"status": "unknown"}, [__file__]),
            Observation("unbound", "jev_wait_download", "c", {"status": "completed"}),
            Observation("unknown", "jev_wait_download", "d", {"status": "unknown", "download_id": "d1"}),
            Observation("known", "jev_wait_download", "e", {"status": "completed", "download_id": "d1"}),
        ]
        step = SimpleNamespace(status="completed", output=SimpleNamespace(status="completed"),
                               observations=observations, uncertain_call_id=None, error=None,
                               operation_ids=[], human_request=None)
        self.assertEqual([o.id for o in observations if o.can_cite()], ["capture", "known"])
        self.assertEqual(eligible_evidence({"a": step}), {"a": ["capture", "known"]})
