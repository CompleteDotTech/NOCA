# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from dataclasses import replace
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

from pydantic_ai import BinaryContent, RunUsage
from pydantic_ai.messages import ModelRequest, UserPromptPart
from noca_agent.executor import ExecutionResult, HumanRequest, Observation, StepOutput
from noca_agent.store import Store, StoreError, decode_result, encode_result


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root, create=True, busy_timeout=0.05)
        self.store.create_task("t", "build and verify", "parallel")
        self.child_env = dict(os.environ)
        if not self.child_env.get("NOCA_TEST_INSTALLED"):
            self.child_env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")

    def result(self, step="s"):
        image = self.root / (step + ".png")
        image.write_bytes(b"\x89PNG\r\n\x1a\n")
        return ExecutionResult(
            step,
            "computer_use",
            "completed",
            StepOutput(status="completed", conclusion="observed", evidence=["obs"]),
            None,
            [
                ModelRequest(
                    parts=[
                        UserPromptPart(
                            [BinaryContent(data=image.read_bytes(), media_type="image/png")]
                        )
                    ]
                )
            ],
            RunUsage(requests=1, input_tokens=3),
            1,
            [Observation("obs", "computer", "call", {"screenshot_id": "shot"}, [str(image)])],
        )

    def save(self, token, **kwargs):
        return self.store.save_progress(
            "t",
            token,
            expected_revision=self.store.read_task("t")["revision"],
            status=kwargs.pop("status", "running"),
            reason="test",
            **kwargs,
        )

    def test_losing_concurrent_acquisition_cannot_clear_current_owner(self):
        import fcntl
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event, current_thread
        from unittest.mock import patch

        first_locked, second_entered, first_yielded, second_done = (Event() for _ in range(4))
        original_flock = fcntl.flock

        def competing_flock(fd, operation):
            if current_thread().name.endswith("_0"):
                original_flock(fd, operation)
                first_locked.set()
                self.assertTrue(second_entered.wait(5))
            else:
                second_entered.set()
                self.assertTrue(first_yielded.wait(5))
                original_flock(fd, operation)

        def first():
            with self.store.runner("t") as token:
                first_yielded.set()
                self.assertTrue(second_done.wait(5))
                self.save(token, status="paused")

        def second():
            try:
                with self.assertRaises(StoreError) as caught:
                    with self.store.runner("t"):
                        self.fail("A second runner acquired the lock")
                self.assertEqual(caught.exception.code, "runner_active")
            finally:
                second_done.set()

        with patch("fcntl.flock", side_effect=competing_flock), ThreadPoolExecutor(2) as pool:
            first_result = pool.submit(first)
            self.assertTrue(first_locked.wait(5))
            second_result = pool.submit(second)
            second_result.result(timeout=10)
            first_result.result(timeout=10)
        self.assertEqual(self.store.read_task("t")["status"], "paused")

    def test_unanswered_input_blocks_resume_but_not_stop(self):
        with self.store.runner("t") as token:
            self.store.request_input("t", token, "question", {"question": "Which release?"})
            self.save(token, status="awaiting_input")
        with self.assertRaisesRegex(StoreError, "unanswered_input"):
            with self.store.runner("t"):
                pass
        self.store.queue_control("t", "stop", "stop")
        with self.store.runner("t") as token:
            with self.assertRaisesRegex(StoreError, "unanswered_input"):
                self.save(token, status="running")
            self.save(token, status="stopped", applied_requests=["stop"])
        task = self.store.read_task("t")
        self.assertEqual(task["status"], "stopped")
        requests = {r["id"]: r for r in task["requests"]}
        self.assertEqual(requests["question"]["status"], "superseded")
        self.assertEqual(requests["stop"]["status"], "applied")

    def test_roundtrip_binary_history_usage_and_missing_artifacts(self):
        result = self.result()
        restored = decode_result(encode_result(result))
        self.assertEqual(restored.history[0].parts[0].content[0].data, b"\x89PNG\r\n\x1a\n")
        self.assertEqual(restored.usage.input_tokens, 3)
        with self.store.runner("t") as token:
            self.save(token, results=[result], plan=[{"id": "s", "profile": "computer_use"}])
            self.save(
                token, status="succeeded", final={"conclusion": "verified", "evidence": ["s"]}
            )
        fresh = Store(self.root).read_task("t")
        self.assertEqual((fresh["status"], fresh["used_requests"]), ("succeeded", 1))
        Path(result.observations[0].artifacts[0]).unlink()
        self.assertEqual(len(Store(self.root).read_task("t")["missing_artifacts"]), 1)

    def test_decimal_usage_survives_checkpoint_reload_and_cli_result(self):
        cost = Decimal("0.0001234567890123456789")
        result = self.result()
        result.usage.cost = cost
        restored = decode_result(encode_result(result))
        self.assertIsInstance(restored.usage.cost, Decimal)
        self.assertEqual(restored.usage.cost, cost)
        with self.store.runner("t") as token:
            self.save(token, results=[result], plan=[{"id": "s", "profile": "computer_use"}])
        loaded = Store(self.root).latest_result("t", "s")
        self.assertIsInstance(loaded.usage.cost, Decimal)
        self.assertEqual(loaded.usage.cost, cost)
        # Resumed usage must remain numeric, rather than the JSON string form.
        loaded.usage.incr(RunUsage(cost=cost))
        self.assertEqual(loaded.usage.cost, cost + cost)
        command = subprocess.run([sys.executable, "-m", "noca_agent", "--state-dir", str(self.root),
                                  "result", "--task-id", "t"], env=self.child_env,
                                 capture_output=True, text=True, timeout=20)
        self.assertEqual(command.returncode, 0, command.stderr)
        usage = json.loads(command.stdout)["data"]["steps"][0]["usage"]
        self.assertEqual(usage["cost"], str(cost))
        self.assertEqual(usage["input_tokens"], 3)

    def test_unknown_zero_and_legacy_usage_cost_remain_distinct(self):
        for cost in (None, Decimal("0")):
            with self.subTest(cost=cost):
                result = self.result()
                result.usage.cost = cost
                restored = decode_result(encode_result(result))
                self.assertEqual(restored.usage.cost, cost)
                if cost is not None:
                    self.assertIsInstance(restored.usage.cost, Decimal)
        legacy = json.loads(encode_result(self.result()))
        legacy["usage"].pop("cost")
        self.assertIsNone(decode_result(json.dumps(legacy)).usage.cost)

    def test_image_media_metadata_roundtrip_and_legacy_observations(self):
        result = self.result()
        path = result.observations[0].artifacts[0]
        result.observations[0].artifact_media_types = {path: "image/png"}
        restored = decode_result(encode_result(result))
        self.assertEqual(restored.observations[0].artifact_media_types, {path: "image/png"})
        data = json.loads(encode_result(result))
        del data["observations"][0]["artifact_media_types"]
        legacy = decode_result(json.dumps(data)).observations[0]
        self.assertEqual(legacy.artifact_media_types, {})
        self.assertEqual(legacy.artifact_media_type(path), "image/png")

    def test_missing_compaction_archive_is_reported_like_other_artifacts(self):
        archive = self.root / ("context-" + "a" * 32 + ".json")
        archive.write_text("[]")
        result = self.result()
        result.archives = [str(archive)]
        self.assertEqual(decode_result(encode_result(result)).archives, [str(archive)])
        with self.store.runner("t") as token:
            self.save(token, results=[result], plan=[{"id": "s", "profile": "computer_use"}])
        self.assertEqual(Store(self.root).read_task("t")["missing_artifacts"], [])
        archive.unlink()
        # Resume refuses a task whose recall archive disappeared.
        self.assertEqual(Store(self.root).read_task("t")["missing_artifacts"], [str(archive)])
        # A new reference to it is rejected, but the committed result can still be
        # re-saved, so settling or stopping is never blocked by the loss.
        other = replace(result, step_id="other")
        with self.store.runner("t") as token, self.assertRaisesRegex(StoreError, "missing_artifact"):
            self.save(token, results=[other])
        with self.store.runner("t") as token:
            self.save(token, results=[replace(result, operation_ids=[])])
        self.assertEqual(Store(self.root).read_task("t")["missing_artifacts"], [str(archive)])

    def test_results_saved_before_archive_tracking_still_decode(self):
        data = json.loads(encode_result(self.result()))
        del data["archives"]
        self.assertEqual(decode_result(json.dumps(data)).archives, [])

    def test_missing_artifact_prevents_partial_commit(self):
        result = self.result()
        Path(result.observations[0].artifacts[0]).unlink()
        with self.store.runner("t") as token:
            before = self.store.read_task("t")
            with self.assertRaisesRegex(StoreError, "missing_artifact"):
                self.save(token, results=[result])
            self.assertEqual(self.store.read_task("t"), before)

    def test_failed_transaction_rolls_back_steps_usage_progress_and_events(self):
        with self.store.runner("t") as token:
            before = self.store.read_task("t")
            events = self.store.events("t")
            with sqlite3.connect(self.store.path) as db:
                db.execute(
                    "CREATE TRIGGER fail_progress BEFORE INSERT ON events WHEN NEW.kind='progress' BEGIN SELECT RAISE(ABORT,'injected'); END"
                )
            with self.assertRaisesRegex(StoreError, "storage_error"):
                self.save(token, results=[self.result()])
            self.assertEqual(self.store.read_task("t"), before)
            self.assertEqual(self.store.events("t"), events)

    def test_contention_is_bounded_retryable_and_readers_see_committed_state(self):
        db = sqlite3.connect(self.store.path)
        self.addCleanup(db.close)
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE tasks SET query='not committed'")
        self.assertEqual(Store(self.root).read_task("t")["query"], "build and verify")
        start = time.monotonic()
        with self.assertRaises(StoreError) as caught:
            self.store.queue_control("t", "pause-1", "pause")
        self.assertEqual(caught.exception.code, "storage_busy")
        self.assertTrue(caught.exception.retryable)
        self.assertLess(time.monotonic() - start, 1)
        db.rollback()
        self.assertEqual(self.store.read_task("t")["requests"], [])

    def test_controls_race_with_completion_and_revision_accounting(self):
        with self.store.runner("t") as token:
            result = self.result()
            self.save(token, results=[result])
            rev = self.store.read_task("t")["revision"]
            self.store.queue_control("t", "pause-1", "pause")
            with self.assertRaisesRegex(StoreError, "stale_revision"):
                self.store.save_progress(
                    "t", token, expected_revision=rev, status="succeeded", reason="done", final={}
                )
            with self.assertRaisesRegex(StoreError, "pending_requests"):
                self.save(token, status="succeeded", final={})
            self.save(token, status="paused", applied_requests=["pause-1"])
            self.assertEqual(self.store.read_task("t")["used_requests"], 1)
        self.assertEqual(self.store.read_task("t")["status"], "paused")

    def test_request_retries_and_response_consumption(self):
        with self.store.runner("t") as token:
            self.store.request_input("t", token, "q", {"question": "which release?"})
            self.save(token, status="awaiting_input")
        with self.assertRaisesRegex(StoreError, "unanswered_input"):
            with Store(self.root).runner("t"):
                self.fail("must not acquire")
        response = {"answer": "A"}
        self.store.respond("t", "q", response)
        events = self.store.events("t")
        self.store.respond("t", "q", response)
        self.assertEqual(events, self.store.events("t"))
        with self.assertRaisesRegex(StoreError, "response_conflict"):
            self.store.respond("t", "q", {"answer": "B"})
        with self.store.runner("t") as token:
            self.save(token, consumed_responses=["q"])
            with self.assertRaisesRegex(StoreError, "stale_request"):
                self.save(token, consumed_responses=["q"])
            self.save(token, status="stopped")
        self.assertEqual(self.store.queue_control("t", "stop", "stop")["status"], "applied")
        with self.assertRaisesRegex(StoreError, "terminal_task"):
            self.store.queue_control("t", "pause", "pause")

    def test_awaiting_input_persists_its_request_atomically(self):
        result = self.result()
        request = HumanRequest("q", "Which release?")
        result.status = "awaiting_input"
        result.output = None
        result.human_request = request

        with self.store.runner("t") as token:
            revision = self.store.read_task("t")["revision"]
            self.assertEqual(self.save(token, status="awaiting_input", results=[result]), revision + 1)
            self.assertEqual(self.store.read_task("t")["revision"], revision + 1)

        task = Store(self.root).read_task("t")
        self.assertEqual(task["status"], "awaiting_input")
        self.assertEqual(len(task["requests"]), 1)
        self.assertEqual(task["requests"][0]["id"], request.request_id)
        self.assertEqual(task["requests"][0]["payload"]["question"], request.question)
        self.assertEqual(task["requests"][0]["status"], "pending")
        with self.assertRaisesRegex(StoreError, "unanswered_input"):
            with Store(self.root).runner("t"):
                pass

    def test_human_request_and_result_roll_back_together(self):
        from unittest.mock import patch

        result = self.result()
        result.status = "awaiting_input"
        result.output = None
        result.human_request = HumanRequest("q", "Which release?")
        with self.store.runner("t") as token:
            before, events = self.store.read_task("t"), self.store.events("t")
            event = self.store._event

            def fail_progress(db, task_id, kind, payload):
                if kind == "progress":
                    raise RuntimeError("injected commit failure")
                return event(db, task_id, kind, payload)

            with patch.object(self.store, "_event", side_effect=fail_progress):
                with self.assertRaisesRegex(RuntimeError, "injected commit failure"):
                    self.save(token, status="awaiting_input", results=[result])
            self.assertEqual(self.store.read_task("t"), before)
            self.assertEqual(self.store.events("t"), events)

    def test_pending_human_request_allows_active_siblings_to_settle(self):
        from dataclasses import asdict

        result = self.result()
        result.status = "awaiting_input"
        result.output = None
        result.human_request = HumanRequest("q", "Which release?")
        with self.store.runner("t") as token:
            self.save(token)
            self.save(token, results=[result])
            self.save(token, results=[self.result("sibling")])
            before = self.store.read_task("t")
            events = self.store.events("t")
            self.store.request_input("t", token, "q", asdict(result.human_request))
            self.assertEqual(self.store.read_task("t"), before)
            self.assertEqual(self.store.events("t"), events)
            with self.assertRaisesRegex(StoreError, "unanswered_input"):
                self.save(token, plan=[{"id": "new"}], results=[self.result("new")])
            self.save(token, status="awaiting_input")
            self.assertEqual(len(self.store.read_task("t")["steps"]), 2)

    def test_conflicting_human_request_rolls_back_new_result(self):
        result = self.result()
        result.status = "awaiting_input"
        result.output = None
        result.human_request = HumanRequest("q", "Which release?")
        with self.store.runner("t") as token:
            self.store.request_input("t", token, "q", {"question": "A different question?"})
            before, events = self.store.read_task("t"), self.store.events("t")
            with self.assertRaisesRegex(StoreError, "request_conflict"):
                self.save(token, status="awaiting_input", results=[result])
            self.assertEqual(self.store.read_task("t"), before)
            self.assertEqual(self.store.events("t"), events)

    def test_response_type_must_match_human_request(self):
        cases = (
            (
                "clarification",
                {"question": "Which release?", "approvals": []},
                {"decision": "approve"},
            ),
            (
                "approval",
                {
                    "question": "Approve this action?",
                    "approvals": [
                        {"call_id": "call-1", "tool": "terminal", "args": {}}
                    ],
                },
                {"answer": "yes"},
            ),
        )
        for task_id, payload, response in cases:
            with self.subTest(task_id=task_id):
                self.store.create_task(task_id, "verify response type", "sequential")
                with self.store.runner(task_id) as token:
                    self.store.request_input(task_id, token, "q", payload)
                    self.store.save_progress(
                        task_id,
                        token,
                        expected_revision=self.store.read_task(task_id)["revision"],
                        status="awaiting_input",
                        reason="waiting for response",
                    )

                before = self.store.read_task(task_id)
                events = self.store.events(task_id)
                with self.assertRaisesRegex(StoreError, "response_type_mismatch"):
                    self.store.respond(task_id, "q", response)
                self.assertEqual(self.store.read_task(task_id), before)
                self.assertEqual(self.store.events(task_id), events)
                valid = {"answer": "release A"} if task_id == "clarification" else {"decision": "deny"}
                self.assertEqual(self.store.respond(task_id, "q", valid)["status"], "answered")
                answered = self.store.read_task(task_id)
                self.assertEqual(answered["revision"], before["revision"] + 1)
                self.store.respond(task_id, "q", valid)
                self.assertEqual(self.store.read_task(task_id), answered)

    def test_one_runner_for_all_tasks_and_recovery_after_process_death(self):
        self.store.create_task("other", "second", "sequential")
        code = """from pathlib import Path
import sys,time
from noca_agent.store import Store
s=Store(Path(sys.argv[1]))
with s.runner("t"):
 print("owned",flush=True)
 time.sleep(60)
"""
        proc = subprocess.Popen(
            [sys.executable, "-B", "-c", code, str(self.root)],
            stdout=subprocess.PIPE, text=True, env=self.child_env,
        )
        try:
            self.assertEqual(proc.stdout.readline().strip(), "owned")
            with self.assertRaisesRegex(StoreError, "runner_active"):
                with self.store.runner("other"):
                    self.fail("duplicate runner")
        finally:
            proc.kill()
            proc.wait(timeout=5)
            proc.stdout.close()
        with self.store.runner("t") as token:
            self.assertEqual(self.store.read_task("t")["status"], "interrupted")
            self.save(token, status="stopped")
        self.assertTrue(
            any(e["data"].get("reason") == "runner_lost" for e in self.store.events("t"))
        )

    def test_schema_and_unknown_task_queries_do_not_initialize_storage(self):
        absent = self.root / "absent"
        with self.assertRaisesRegex(StoreError, "task_not_found"):
            Store(absent).read_task("missing")
        self.assertFalse(absent.exists())
        with sqlite3.connect(self.store.path) as db:
            db.execute("PRAGMA user_version=9")
        with self.assertRaisesRegex(StoreError, "unsupported_schema"):
            Store(self.root).read_task("t")

    def _fresh_process(self, code, *args):
        proc = subprocess.run(
            [sys.executable, "-c", code, *args], capture_output=True, text=True,
            env=self.child_env, timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def test_result_type_hints_resolve_on_demand(self):
        self._fresh_process("""import sys
from typing import get_type_hints
import noca_agent
from noca_agent.store import Store, decode_result, encode_result

assert not hasattr(noca_agent, "unknown_attribute")
assert "noca_agent.executor" not in sys.modules
result = get_type_hints(decode_result)["return"]
from noca_agent.executor import ExecutionResult
assert result is ExecutionResult
assert get_type_hints(encode_result)["result"] is ExecutionResult
assert get_type_hints(Store.save_progress)["results"] == list[ExecutionResult]
assert get_type_hints(Store.step_history)["return"] == list[ExecutionResult]
assert get_type_hints(Store.latest_result)["return"] is ExecutionResult
""")

    def test_store_result_types_remain_importable(self):
        self._fresh_process("""import sys
from noca_agent import store
assert not hasattr(store, "unknown_attribute")
assert "noca_agent.executor" not in sys.modules
from noca_agent.store import ExecutionResult, HumanRequest, Observation, StepOutput
from noca_agent import executor
for cls in (ExecutionResult, HumanRequest, Observation, StepOutput):
    assert cls is getattr(executor, cls.__name__)
""")

    def test_invalid_result_preserves_reader_errors(self):
        with self.store.runner("t") as token:
            self.save(token, results=[self.result()], status="paused")
        with sqlite3.connect(self.store.path) as db:
            db.execute("UPDATE steps SET result='{' WHERE task_id='t'")
        with self.assertRaises(json.JSONDecodeError):
            self.store.latest_result("t", "s")
        with self.assertRaisesRegex(StoreError, "invalid_stored_data"):
            self.store.step_history("t", "s")
        with self.assertRaisesRegex(StoreError, "invalid_stored_data"):
            self.store.read_task("t")

    def test_cold_snapshot_includes_control_queued_during_import(self):
        with self.store.runner("t") as token:
            self.save(token, results=[self.result()], status="paused")
        code = """import json, sys
from pathlib import Path
from noca_agent.store import Store

store = Store(Path(sys.argv[1]))
class QueueOnImport:
    def find_spec(self, fullname, path, target=None):
        if fullname == "noca_agent.executor":
            store.queue_control("t", "stop", "stop")

sys.meta_path.insert(0, QueueOnImport())
print(json.dumps(store.read_task("t")))
"""
        task = json.loads(self._fresh_process(code, self.root))
        self.assertEqual([r["id"] for r in task["requests"]], ["stop"])
        self.assertEqual(task, self.store.read_task("t"))

    def test_saved_results_are_decoded_outside_sqlite_transactions(self):
        from unittest.mock import patch

        with self.store.runner("t") as token:
            self.save(token, results=[self.result()], status="paused")

        def checked_decode(*args, **kwargs):
            # A reader pinning the WAL would prevent checkpointing the new frame.
            with sqlite3.connect(self.store.path, timeout=0) as writer:
                writer.execute("UPDATE tasks SET revision=revision+1 WHERE id='t'")
                writer.commit()
                busy, _, _ = writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                self.assertEqual(busy, 0)
            return decode_result(*args, **kwargs)

        with patch("noca_agent.store.decode_result", side_effect=checked_decode) as decode:
            self.store.read_task("t")
            self.store.step_history("t", "s")
            self.store.latest_result("t", "s")
            self.assertEqual(decode.call_count, 3)

    def test_offline_queries_do_not_import_model_runtime(self):
        code = """import sys
from noca_agent.cli import main

status = main()
loaded = {"noca_agent.executor", "pydantic_ai"}.intersection(sys.modules)
if loaded:
    raise AssertionError(f"Unexpected runtime imports: {sorted(loaded)}")
raise SystemExit(status)
"""
        task = self.store.read_task("t")
        for command, expected in (
            ("list", {"tasks": self.store.list_tasks()}),
            ("events", {"events": self.store.events("t")}),
            ("status", task),
            ("result", task),
        ):
            with self.subTest(command=command):
                args = ["--state-dir", self.root, command]
                if command != "list":
                    args.extend(["--task-id", "t"])
                self.assertEqual(json.loads(self._fresh_process(code, *args))["data"], expected)

    def test_cli_queries_in_fresh_process_without_model_configuration(self):
        with self.store.runner("t") as token:
            self.save(token, status="running")
            self.save(
                token, results=[self.result()], status="succeeded", final={"conclusion": "verified"}
            )
        for command in ("status", "result", "events"):
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "noca_agent",
                    "--state-dir",
                    str(self.root),
                    command,
                    "--task-id",
                    "t",
                ],
                capture_output=True,
                text=True,
                env=self.child_env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertTrue(data["ok"])
            if command != "events":
                self.assertEqual(data["data"]["status"], "succeeded")

    def test_concurrent_step_completions_keep_both_results_and_exact_usage(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        ready = Barrier(2)
        results = [self.result("a"), self.result("b")]
        with self.store.runner("t") as token:
            revision = self.store.read_task("t")["revision"]

            def complete(result):
                ready.wait(timeout=5)
                try:
                    self.store.save_progress(
                        "t",
                        token,
                        expected_revision=revision,
                        status="running",
                        reason="step finished",
                        results=[result],
                    )
                except StoreError as error:
                    self.assertEqual(error.code, "stale_revision")
                    self.save(token, results=[result])

            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(complete, results))
            data = self.store.read_task("t")
            self.assertEqual([r["step_id"] for r in data["steps"]], ["a", "b"])
            self.assertEqual(data["used_requests"], 2)
            self.assertEqual(sum(e["kind"] == "progress" for e in self.store.events("t")), 2)

    def test_terminal_completion_wins_before_late_control(self):
        with self.store.runner("t") as token:
            self.save(token, status="running")
            self.save(token, status="succeeded", final={"conclusion": "done"})
            before = self.store.events("t")
            with self.assertRaisesRegex(StoreError, "terminal_task"):
                Store(self.root).queue_control("t", "late", "stop")
            self.assertEqual(self.store.events("t"), before)
            with self.assertRaisesRegex(StoreError, "terminal_task"):
                self.save(token, status="stopped")

    def test_control_deduplication_and_event_pagination(self):
        first = self.store.queue_control("t", "pause", "pause")
        self.assertEqual(self.store.queue_control("t", "pause", "pause"), first)
        with self.assertRaisesRegex(StoreError, "request_conflict"):
            self.store.queue_control("t", "pause", "stop")
        events = self.store.events("t", limit=1)
        following = self.store.events("t", after=events[-1]["seq"])
        self.assertTrue(all(e["seq"] > events[-1]["seq"] for e in following))

    def test_duplicate_pending_controls_do_not_leave_requests_behind(self):
        for kind, state in (("pause", "paused"), ("replan", "running"), ("stop", "stopped")):
            with self.subTest(kind=kind):
                self.store.create_task(kind, "verify controls", "sequential")
                with self.store.runner(kind) as token:
                    self.store.save_progress(
                        kind, token, expected_revision=self.store.read_task(kind)["revision"],
                        status="running", reason="start",
                    )
                    first = self.store.queue_control(kind, "first", kind)
                    before = self.store.read_task(kind)
                    events = self.store.events(kind)
                    with self.assertRaisesRegex(StoreError, "control_pending"):
                        self.store.queue_control(kind, "second", kind)
                    self.assertEqual(self.store.read_task(kind), before)
                    self.assertEqual(self.store.events(kind), events)
                    self.assertEqual(self.store.queue_control(kind, "first", kind), first)
                    revision = self.store.save_progress(
                        kind, token, expected_revision=first["revision"], status=state,
                        reason="apply", applied_requests=["first"],
                    )
                    if kind != "stop":
                        if kind == "pause":
                            revision = self.store.save_progress(
                                kind, token, expected_revision=revision, status="running", reason="resume")
                        self.store.save_progress(
                            kind, token, expected_revision=revision, status="succeeded",
                            reason="done", final={"conclusion": "verified"},
                        )
                    self.assertEqual(len(self.store.read_task(kind)["requests"]), 1)

    def test_input_retry_returns_current_revision_without_another_write(self):
        with self.store.runner("t") as token:
            payload = {"question": "which release?"}
            revision = self.store.read_task("t")["revision"]
            first = self.store.request_input("t", token, "q", payload)
            self.assertEqual(first["revision"], revision + 1)
            self.assertEqual(self.store.request_input("t", token, "q", payload), first)
            control = self.store.queue_control("t", "pause", "pause")
            events = self.store.events("t")
            retry = self.store.request_input("t", token, "q", payload)
            self.assertEqual(retry["revision"], control["revision"])
            self.assertEqual(self.store.events("t"), events)
            self.store.save_progress(
                "t", token, expected_revision=retry["revision"],
                status="awaiting_input", reason="waiting",
            )

    def test_repeated_step_preserves_previous_result_and_plan(self):
        with self.store.runner("t") as token:
            result = self.result()
            self.save(token, results=[result], plan=[{"id": "s", "description": "original"}])
            result.output = StepOutput(status="completed", conclusion="rechecked", evidence=["obs"])
            self.save(token, results=[result], plan=[{"id": "s", "description": "revised"}])
            history = self.store.step_history("t", "s")
            self.assertEqual([r.output.conclusion for r in history], ["observed", "rechecked"])
            self.assertEqual(
                self.store.read_task("t")["steps"][0]["output"]["conclusion"], "rechecked"
            )
            plans = [e["data"]["plan"] for e in self.store.events("t") if "plan" in e["data"]]
            self.assertEqual(len(plans), 2)

    def test_runner_preserves_work_error_and_releases_ownership(self):
        error = OSError("tool failed")
        with self.assertRaises(OSError) as caught:
            with self.store.runner("t"):
                raise error
        self.assertIs(caught.exception, error)
        self.assertEqual(self.store.read_task("t")["status"], "interrupted")
        with Store(self.root).runner("t"):
            pass

    def test_invalid_stored_payload_returns_structured_cli_error(self):
        with sqlite3.connect(self.store.path) as db:
            db.execute("UPDATE tasks SET plan=? WHERE id='t'", ('{"private-content":',))
        for command in ("status", "result"):
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "noca_agent",
                    "--state-dir",
                    str(self.root),
                    command,
                    "--task-id",
                    "t",
                ],
                capture_output=True,
                text=True,
                env=self.child_env,
            )
            self.assertEqual(proc.returncode, 4, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["error"]["code"], "invalid_stored_data")
            self.assertNotIn("private-content", proc.stdout + proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)
        with sqlite3.connect(self.store.path) as db:
            self.assertEqual(
                db.execute("SELECT plan FROM tasks").fetchone()[0], '{"private-content":'
            )

    def test_invalid_execution_snapshot_fails_without_overwriting_history(self):
        with self.store.runner("t") as token:
            self.save(token, results=[self.result()], status="paused")
        with sqlite3.connect(self.store.path) as db:
            db.execute("UPDATE steps SET result='{}'")
        with self.assertRaisesRegex(StoreError, "invalid_stored_data"):
            self.store.step_history("t", "s")
        with self.assertRaisesRegex(StoreError, "invalid_stored_data"):
            self.store.read_task("t")

    def test_control_acknowledgement_requires_matching_committed_state(self):
        with self.store.runner("t") as token:
            for kind, state in (("pause", "paused"), ("stop", "stopped")):
                self.save(token, status="running")
                self.store.queue_control("t", kind, kind)
                before = self.store.read_task("t")
                events = self.store.events("t")
                with self.assertRaisesRegex(StoreError, "control_state_mismatch"):
                    self.save(
                        token,
                        status="succeeded",
                        final={"conclusion": "done"},
                        applied_requests=[kind],
                    )
                self.assertEqual(self.store.read_task("t"), before)
                self.assertEqual(self.store.events("t"), events)
                self.save(token, status=state, applied_requests=[kind])
                request = next(r for r in self.store.read_task("t")["requests"] if r["id"] == kind)
                self.assertEqual(request["status"], "applied")

    def test_stop_supersedes_pause_without_false_acknowledgement(self):
        with self.store.runner("t") as token:
            self.store.queue_control("t", "pause", "pause")
            self.store.queue_control("t", "stop", "stop")
            before = self.store.read_task("t")
            with self.assertRaisesRegex(StoreError, "stop_pending"):
                self.save(token, status="paused", applied_requests=["pause"])
            self.assertEqual(self.store.read_task("t"), before)
            self.save(token, status="stopped", applied_requests=["stop"])
            requests = {r["id"]: r["status"] for r in self.store.read_task("t")["requests"]}
            self.assertEqual(requests, {"pause": "superseded", "stop": "applied"})

    def test_forked_child_cannot_release_parent_ownership(self):
        code = """import os,sys
from pathlib import Path
from noca_agent.store import Store
s=Store(Path(sys.argv[1]))
with s.runner("t") as token:
 pid=os.fork()
 if pid:
  _,status=os.waitpid(pid,0)
  assert status==0
  s.save_progress("t",token,expected_revision=s.read_task("t")["revision"],status="paused",reason="parent still owns")
if pid==0:
 os._exit(0)
print("parent retained ownership")
"""
        proc = subprocess.run(
            [sys.executable, "-B", "-c", code, str(self.root)],
            capture_output=True,
            text=True,
            timeout=15,
            env=self.child_env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("parent retained ownership", proc.stdout)
        self.assertEqual(self.store.read_task("t")["status"], "paused")

    def test_image_history_lives_outside_database_and_missing_history_is_visible(self):
        with self.store.runner("t") as token:
            result = self.result()
            self.save(token, results=[result], status="paused")
        with sqlite3.connect(self.store.path) as db:
            stored = db.execute("SELECT result FROM steps").fetchone()[0]
        self.assertNotIn("iVBOR", stored)
        reference = json.loads(stored)["history"]["path"]
        self.assertTrue(Path(reference).is_file())
        restored = self.store.step_history("t", "s")[0]
        self.assertEqual(restored.history[0].parts[0].content[0].data, b"\x89PNG\r\n\x1a\n")
        Path(reference).unlink()
        snapshot = self.store.read_task("t")
        self.assertEqual(snapshot["status"], "paused")
        self.assertIn(reference, snapshot["missing_artifacts"])
        with self.assertRaisesRegex(StoreError, "missing_history_artifact"):
            self.store.step_history("t", "s")

    def test_history_write_failure_never_commits_progress(self):
        from unittest.mock import patch

        with self.store.runner("t") as token:
            before = self.store.read_task("t")
            events = self.store.events("t")
            result = self.result()
            with patch.object(Path, "write_text", side_effect=OSError("disk full")):
                with self.assertRaisesRegex(StoreError, "artifact_write_failed"):
                    self.save(token, results=[result])
            self.assertEqual(self.store.read_task("t"), before)
            self.assertEqual(self.store.events("t"), events)

    def test_non_string_answers_are_rejected_without_writes(self):
        with self.store.runner("t") as token:
            self.store.request_input("t", token, "q", {"question": "Which release?"})
            self.save(token, status="awaiting_input")
        before, events = self.store.read_task("t"), self.store.events("t")
        for value in (7, None, True, {}, [], "", "   "):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.store.respond("t", "q", {"answer": value})
            self.assertEqual(self.store.read_task("t"), before)
            self.assertEqual(self.store.events("t"), events)
        self.assertEqual(self.store.respond("t", "q", {"answer": "release A"})["status"], "answered")

    def test_failure_cannot_leave_pending_control(self):
        with self.store.runner("t") as token:
            self.store.queue_control("t", "stop", "stop")
            before, events = self.store.read_task("t"), self.store.events("t")
            with self.assertRaisesRegex(StoreError, "control_pending"):
                self.save(token, status="failed", final={"conclusion": "budget exhausted"})
            self.assertEqual(self.store.read_task("t"), before)
            self.assertEqual(self.store.events("t"), events)

    def test_all_state_pairs_enforce_transition_contract(self):
        # Independent expected table: terminal states are immutable; completion
        # requires running, and pausing cannot jump back into execution.
        allowed = {
            "planning": "planning running pausing paused awaiting_input failed stopped interrupted",
            "running": "running planning pausing paused awaiting_input succeeded failed stopped interrupted",
            "pausing": "pausing paused awaiting_input stopped interrupted",
            "paused": "paused planning running pausing awaiting_input failed stopped interrupted",
            "awaiting_input": "awaiting_input planning running pausing paused failed stopped interrupted",
            "interrupted": "interrupted planning running awaiting_input failed stopped",
            "succeeded": "", "failed": "", "stopped": "",
        }
        with self.store.runner("t") as token:
            for source in allowed:
                for target in allowed:
                    with self.subTest(source=source, target=target):
                        with self.store._connection(write=True) as db:
                            db.execute("UPDATE tasks SET status=? WHERE id='t'", (source,))
                        before, events = self.store.read_task("t"), self.store.events("t")
                        if target in allowed[source].split():
                            self.save(token, status=target, final={"conclusion": "verified"})
                            self.assertEqual(self.store.read_task("t")["status"], target)
                        else:
                            with self.assertRaisesRegex(StoreError, "terminal_task|invalid_transition"):
                                self.save(token, status=target, final={"conclusion": "verified"})
                            self.assertEqual(self.store.read_task("t"), before)
                            self.assertEqual(self.store.events("t"), events)
