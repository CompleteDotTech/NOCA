# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from pathlib import Path
import unittest

from pydantic_ai.exceptions import ModelHTTPError

from noca_agent.chatgpt_errors import CHATGPT_PLAN_ERRORS, ChatGPTPlanError


class ChatGPTErrorTests(unittest.TestCase):
    def test_relay_error_contract(self):
        path = Path(__file__).parent / "fixtures/chatgpt_errors.json"
        fixture = json.loads(path.read_text(encoding="utf-8"))
        known = fixture["retryable_codes"] + fixture["terminal_codes"]
        self.assertCountEqual(CHATGPT_PLAN_ERRORS, known)
        self.assertNotIn(fixture["unknown_code"], known)
        for code in [*known, fixture["unknown_code"]]:
            body = {"error": {"type": "chatgpt_plan_error", "code": code}}
            expected_code = code if code in known else "chatgpt_relay_error"
            transient = code in fixture["retryable_codes"]
            for status in range(400, 600):
                with self.subTest(code=code, status=status):
                    retryable = transient and status in fixture["retryable_statuses"]
                    error = ModelHTTPError(status, "test", body, headers={"Retry-After": "12"})
                    detail = ChatGPTPlanError.from_http(error)
                    self.assertEqual(detail.code, expected_code)
                    self.assertEqual(detail.retryable, retryable)
                    self.assertEqual(detail.headers, {"retry-after": "12"} if retryable else {})
