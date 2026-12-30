# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Offline checks of the runner's OpenRouter configuration."""
import io
import json
import os
import subprocess
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import failure_analysis as fa

HELPER = Path(__file__).resolve().parents[1] / "osworld_openrouter.sh"


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.gateway = fa.Gateway("https://openrouter.ai/api/v1", "test-key", "test-model", None)
        patcher = mock.patch.object(fa.urllib.request, "build_opener")
        self.opener = patcher.start().return_value
        self.addCleanup(patcher.stop)

    def http_error(self, code, body):
        return urllib.error.HTTPError(self.gateway.url, code, "error", {}, io.BytesIO(body))

    def test_terminal_error_includes_only_provider_message(self):
        body = json.dumps({"error": {"message": "Invalid model", "metadata": "private request"}}).encode()
        self.opener.open.side_effect = self.http_error(400, body)
        with self.assertRaisesRegex(RuntimeError, "^gateway HTTP 400: Invalid model$"):
            self.gateway.chat([], [])
        self.assertEqual(self.opener.open.call_count, 1)

    def test_error_redacts_keys_before_truncating(self):
        secret = "sk-or-" + "x" * 350
        message = f"Invalid test-key\n{secret} ghp_{'y' * 30} " + "detail " * 100
        body = json.dumps({"error": {"message": message}}).encode()
        self.opener.open.side_effect = self.http_error(401, body)
        with self.assertRaises(RuntimeError) as raised:
            self.gateway.chat([], [])
        detail = str(raised.exception).removeprefix("gateway HTTP 401: ")
        self.assertTrue(detail.startswith("Invalid [redacted] [redacted] [redacted] "))
        self.assertEqual(len(detail), 300)
        self.assertNotIn("test-key", detail)
        self.assertNotIn("sk-or-", detail)

    def test_safe_error_reaches_analysis_finding(self):
        body = json.dumps({"error": {"message": "Rejected test-key reasoning_effort"}}).encode()
        self.opener.open.side_effect = self.http_error(400, body)
        ctx = fa.TaskContext(label="014", task_id="014", instruction="x", score=0.5,
                             previous_score=None, previous_model="", predictions=1, outcome="scored",
                             task_dir=None, previous_task_dir=None, grader_paths=[], grader_output="")
        findings = fa.analyse_all([ctx], self.gateway, budget_tokens=1000, workers=1, log=lambda _: None)
        self.assertEqual(findings["014"], {
            "status": "not_analysed",
            "reason": "RuntimeError: gateway HTTP 400: Rejected [redacted] reasoning_effort",
        })

    def test_missing_or_invalid_detail_preserves_status(self):
        for body in (b"", b"not JSON", b"\xff", b"[]", b"null", b"{}", b'{"error": null}',
                     b'{"error": {"message": 42}}', b'{"error": {"message": "  "}}',
                     json.dumps({"error": {"message": "x" * 20_000}}).encode()):
            with self.subTest(body=body[:80]):
                self.opener.open.side_effect = self.http_error(400, body)
                with self.assertRaisesRegex(RuntimeError, "^gateway HTTP 400$"):
                    self.gateway.chat([], [])

    def test_unreadable_error_body_preserves_status(self):
        error = self.http_error(400, b"")
        error.fp.read = mock.Mock(side_effect=OSError("read failed"))
        self.opener.open.side_effect = error
        with self.assertRaisesRegex(RuntimeError, "^gateway HTTP 400$"):
            self.gateway.chat([], [])

    @mock.patch.object(fa.time, "sleep")
    def test_retryable_errors_can_recover(self, sleep):
        for code in (408, 409, 429, 500, 502, 503, 504):
            with self.subTest(code=code):
                response = mock.MagicMock()
                response.__enter__.return_value.read.return_value = b'{"choices": []}'
                self.opener.open.reset_mock()
                sleep.reset_mock()
                self.opener.open.side_effect = [self.http_error(code, b""), response]
                self.assertEqual(self.gateway.chat([], []), {"choices": []})
                self.assertEqual(self.opener.open.call_count, 2)
                sleep.assert_called_once_with(10.0)

    @mock.patch.object(fa.time, "sleep")
    def test_exhausted_retries_include_final_error_message(self, sleep):
        self.opener.open.side_effect = [
            self.http_error(429, json.dumps({"error": {"message": f"Rate limit {n}"}}).encode())
            for n in range(8)
        ]
        with self.assertRaisesRegex(RuntimeError, "^gateway HTTP 429: Rate limit 7$"):
            self.gateway.chat([], [])
        self.assertEqual(self.opener.open.call_count, 8)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [10, 20, 40, 80, 160, 180, 180])


class OpenRouterTests(unittest.TestCase):
    def run_helper(self, script, **env):
        with tempfile.TemporaryDirectory() as home:
            folder = Path(home) / "osworld"
            folder.mkdir()
            (folder / "openrouter-secret-id").write_text("test-id\n")
            return subprocess.run(
                ["bash", "-eu", "-c", 'source "$1"\n' + script, "test", str(HELPER)],
                env={"HOME": home, "PATH": os.defpath, **env}, capture_output=True, text=True,
            )

    def test_benchmark_profiles(self):
        for version in ("2.1", "1.0"):
            with self.subTest(benchmark=version):
                result = self.run_helper("""
                    configure_osworld_models
                    echo "$OSWORLD_AGENT_MODEL $OSWORLD_OPENROUTER_AGENT $OSWORLD_OPENROUTER_VISION_EFFORT"
                    echo "${OSWORLD_OPENROUTER_JUDGE:-none} ${OSWORLD_OPENROUTER_SIMULATOR:-none}"
                """, BENCHMARK=version, OSWORLD_OPENROUTER_JUDGE="stale")
                self.assertEqual(result.returncode, 0, result.stderr)
                models = "openai/gpt-6.2-sol openai/gpt-6.1-terra" if version == "2.1" else "none none"
                self.assertEqual(result.stdout.splitlines(), ["astra-openrouter openai/gpt-6.2-astra minimal", models])

    def test_secret_lookup_and_mask(self):
        result = self.run_helper("""
            aws() {
                [[ "$*" == "secretsmanager get-secret-value --region us-east-1 --secret-id test-id --query SecretString --output text" ]] || return 1
                echo sk-or-test
            }
            load_openrouter_key
            bash -c '[[ $OPENROUTER_API_KEY == sk-or-test ]]'
        """, GITHUB_ACTIONS="true")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "::add-mask::sk-or-test\n")
        self.assertEqual(result.stderr, "")

    def test_missing_and_invalid_secret_clear_inherited_key(self):
        for stub in ("return 1", "echo None", "echo invalid", "echo sk-or-test; echo invalid"):
            result = self.run_helper("aws() { " + stub + "; }\n" + """
                if load_openrouter_key; then exit 1; fi
                [[ -z ${OPENROUTER_API_KEY:-} ]]
            """, OPENROUTER_API_KEY="stale", NVIDIA_API_KEY="unused")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout + result.stderr, "")

    def test_analysis_requires_openrouter_key_and_uses_fixed_endpoint(self):
        with mock.patch.dict(os.environ, {"NVIDIA_API_KEY": "unused", "REPORT_MODEL_BASE_URL": "https://invalid"},
                             clear=True):
            self.assertIsNone(fa.gateway_from_env())
            os.environ["OPENROUTER_API_KEY"] = "test"
            gateway = fa.gateway_from_env()
            self.assertEqual(gateway.url, "https://openrouter.ai/api/v1/chat/completions")
            self.assertEqual((gateway.model, gateway.effort, gateway.api_key), ("openai/gpt-6.2-astra", "high", "test"))
