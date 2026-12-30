# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from tests.fixtures.credential_backend import install_unit_credential_backend, credential_environment

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from noca_agent.cli import build_parser, main
from test_config import VALID


install_unit_credential_backend()


def invoke(args):
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = main(args)
    return code, stdout.getvalue(), stderr.getvalue()


class CommandTests(unittest.TestCase):
    def test_control_and_mcp_commands_do_not_resolve_unrelated_credentials(self):
        """Dispatch metadata and MCP operations while model/service vault entries are offline."""
        from noca_agent.config import ConfigurationError
        from noca_agent.store import Store
        from test_credentials import REF

        state = self.root / "state"
        Store(state, create=True).create_task("saved", "Control persisted data", "sequential")
        self.config.write_text(f'[models.default]\nmodel="test"\nbase_url="https://example.invalid"\napi_key_ref="{REF}"\n'
                               f'[parser]\napi_key_ref="{REF}"\n[services]\nauth_token_ref="{REF}"\n')
        prefix = ["--config", str(self.config), "--state-dir", str(state)]
        cases = (
            (["respond", "--task-id", "saved", "--request-id", "q", "--answer", "yes"],
             "noca_agent.store.Store.respond", False),
            (["replan", "--task-id", "saved", "--message", "Update"],
             "noca_agent.store.Store.queue_control", False),
            (["mcp-check", "--server", "documents"], "noca_agent.mcp.check_server", True),
            (["mcp-login", "--server", "documents"], "noca_agent.mcp_oauth.login_server", True),
            (["mcp-logout", "--server", "documents"], "noca_agent.mcp_oauth.logout_server", False),
            (["mcp-relay", "--ssh-config", str(self.root / "ssh"), "--ssh-host", "host", "--socket",
              str(self.root / "socket"), "--server", "documents", "--sandbox", "vm", "--instance", "instance"],
             "noca_agent.mcp_relay.host_relay", True),
        )
        with patch("noca_agent.credentials.read", side_effect=ConfigurationError("credential_backend_unavailable")) as read:
            for args, target, asynchronous in cases:
                with self.subTest(command=args[0]), patch(target, **(
                        {"new_callable": AsyncMock} if asynchronous else {})) as dispatch:
                    dispatch.return_value = {}
                    code, out, _ = invoke(prefix + args)
                    self.assertEqual(code, 0, out)
                    dispatch.assert_called_once()
            for args in (["lite-tools"], ["lite-start"], ["lite-status"], ["lite-terminate"]):
                with self.subTest(command=args[0]):
                    code, out, _ = invoke(prefix + args)
                    self.assertEqual(code, 0, out)
            read.assert_not_called()

    def test_service_commands_resolve_service_credentials_without_model_credentials(self):
        """Keep service actions authenticated without requiring unrelated provider keys."""
        from noca_agent.config import ConfigurationError
        from noca_agent.store import Store
        from test_credentials import REF

        service_ref = REF[:-32] + "d" * 32
        state = self.root / "state"
        Store(state, create=True).create_task("saved", "Control persisted data", "sequential")
        self.config.write_text(f'[models.default]\nmodel="test"\nbase_url="https://example.invalid"\napi_key_ref="{REF}"\n'
                               f'[services]\nauth_token_ref="{service_ref}"\n')

        def read(reference):
            """Keep the service token available while the provider token is offline."""
            if reference != service_ref:
                raise ConfigurationError("credential_backend_unavailable")
            return b"synthetic-service-token"

        for args, target in ((["lite-view"], "noca_agent.lite.view"),
                             (["lite-request", "--service", "terminal", "--method", "GET", "--path", "/health/live"],
                              "noca_agent.lite.request"),
                             (["pause", "--task-id", "saved"], "noca_agent.orchestrator.control_task"),
                             (["stop", "--task-id", "saved"], "noca_agent.orchestrator.control_task")):
            with self.subTest(command=args[0]), patch("noca_agent.credentials.read", side_effect=read) as lookup, \
                    patch(target, new_callable=AsyncMock, return_value={}) as dispatch:
                code, out, _ = invoke(["--config", str(self.config), "--state-dir", str(state), *args])
                self.assertEqual(code, 0, out)
                lookup.assert_called_once_with(service_ref)
                settings = dispatch.call_args.kwargs.get("settings") or dispatch.call_args.args[0]
                self.assertEqual(settings.services.auth_token.get_secret_value(), "synthetic-service-token")

    def test_saved_task_inspection_does_not_require_available_credentials(self):
        """Keep saved task inspection available while the host vault is offline."""
        from noca_agent.config import ConfigurationError
        from noca_agent.store import Store
        from test_credentials import REF

        state = self.root / "state"
        Store(state, create=True).create_task("saved", "Inspect persisted data", "sequential")
        self.config.write_text('[models.default]\nmodel="test"\n'
                               f'base_url="https://example.invalid"\napi_key_ref="{REF}"\n')
        prefix = ["--config", str(self.config), "--state-dir", str(state)]
        with patch("noca_agent.credentials.read", side_effect=ConfigurationError(
                "credential_backend_unavailable")) as read:
            for command in ("status", "list", "result", "events", "config"):
                args = [command] + (["--task-id", "saved"] if command not in ("list", "config") else [])
                with self.subTest(command=command):
                    code, out, _ = invoke(prefix + args)
                    self.assertEqual(code, 0, out)
            read.assert_not_called()
            for args in (["config", "--check"],
                         ["run", "--task-id", "new", "--query", "Execute", "--mode", "sequential"]):
                with self.subTest(execution=args):
                    code, out, _ = invoke(prefix + args)
                    self.assertEqual(code, 2)
                    self.assertEqual(json.loads(out)["error"]["code"], "invalid_configuration")
            self.assertEqual(read.call_count, 2)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / "agent.toml"
        self.config.write_text(VALID)
        self.env = patch.dict(os.environ, credential_environment(), clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_help_does_not_load_configuration(self):
        with patch("noca_agent.config.load_settings", side_effect=AssertionError("config loaded")):
            for args in (["--help"], ["run", "--help"], ["config", "--help"]):
                with self.subTest(args=args), self.assertRaises(SystemExit) as caught:
                    invoke(args)
                self.assertEqual(caught.exception.code, 0)

    def test_model_settings_preview_is_read_only_and_excludes_credentials(self):
        router = "http://host.openshell.internal:8090/v1"
        config = VALID.replace("https://model.example/v1", router)
        config += ('\n[sandbox_model_overrides.default]\nprofile_model="local:qwen/qwen3.6-35b-a3b"\n'
                   'repair_json_arguments=false\n[models.planner]\nmodel="direct"\n'
                   'base_url="https://private.example"\napi_key="planner-secret"\n')
        self.config.write_text(config)
        args = ["--config", str(self.config), "config", "--model-settings", "--model-profiles"]
        profiles = {"test-model": "local:qwen/qwen3.6-35b-a3b", "direct": "local:qwen4-35b-a3b"}
        with patch("noca_agent.credentials.resolve_settings", side_effect=AssertionError("credentials")):
            code, out, err = invoke(args + [json.dumps(profiles)])
        self.assertEqual((code, err), (0, ""))
        data = json.loads(out)["data"]
        self.assertEqual(set(data), {"default", "planner"})
        self.assertEqual(data["default"]["model"], "test-model")
        self.assertEqual(data["default"]["profile_model"], profiles["test-model"])
        self.assertEqual(data["default"]["overrides"], {"repair_json_arguments": False})
        self.assertEqual(data["default"]["effective"]["coordinate_scale"], 1000)
        self.assertFalse(data["default"]["effective"]["repair_json_arguments"])
        self.assertIsNone(data["planner"]["profile_model"])
        for hidden in ("secret", "example", "api_key", "base_url", router, "services", "state_dir"):
            self.assertNotIn(hidden, out)
        profiles["test-model"] = "anthropic:claude-sonnet-5-5"
        code, out, _ = invoke(args + [json.dumps(profiles)])
        self.assertEqual(code, 0)
        default = json.loads(out)["data"]["default"]
        self.assertEqual(default["overrides"], {})
        self.assertEqual(default["inactive_overrides_for"], "local:qwen/qwen3.6-35b-a3b")
        self.assertIsNone(default["effective"]["coordinate_scale"])
        self.assertEqual(self.config.read_text(), config)

    def test_model_profiles_only_accept_an_alias_map_in_preview(self):
        for args in (["--model-profiles", "{}"], ["--model-settings", "--check"],
                     ["--model-settings", "--model-profiles", "bad-secret"],
                     ["--model-settings", "--model-profiles", '{"bad alias":"openai:example"}'],
                     ["--model-settings", "--model-profiles", '{"alias":"openai:sk-secret"}'],
                     ["--model-settings", "--model-profiles", '{"alias":{"token":"secret"}}']):
            with self.subTest(args=args):
                code, out, err = invoke(["config", *args])
                self.assertEqual(code, 2)
                self.assertNotIn("secret", out + err)

    def test_model_settings_redact_misplaced_credentials(self):
        self.config.write_text(VALID.replace('model = "test-model"', 'model = "sk-secret"\n'
                                            'profile_model = "local:https://example.invalid/?key=secret"'))
        code, out, err = invoke(["--config", str(self.config), "config", "--model-settings"])
        self.assertEqual(code, 0, out)
        self.assertNotIn("secret", out + err)
        self.assertNotIn("example.invalid", out + err)

    def test_all_task_commands_parse(self):
        cases = [
            ["run", "--query", "Build it", "--mode", "sequential"],
            ["run", "--query", "Build it", "--mode", "parallel"],
            ["status"], ["result"], ["events"], ["pause"], ["stop"], ["resume"],
            ["respond", "--request-id", "q1", "--answer", "Release A"],
            ["respond", "--request-id", "q1", "--decision", "deny"],
            ["replan", "--message", "Use release B"],
        ]
        for command in cases:
            with self.subTest(command=command):
                args = command + ["--task-id", "task-1"]
                parsed = build_parser().parse_args(args)
                self.assertEqual(parsed.task_id, "task-1")
                if command[0] == "run":
                    continue  # Execution is covered through the integrated model/service tests.
                code, out, err = invoke(["--config", str(self.config)] + args)
                self.assertEqual(code, 4)
                self.assertEqual(json.loads(out)["error"]["code"], "task_not_found")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["agent.toml"])

    def test_argument_errors_are_structured(self):
        cases = [[], ["missing"], ["status"], ["status", "--task-id", "../escape"],
                 ["run", "--task-id", "t", "--query", "x"],
                 ["run", "--task-id", "t", "--query", " ", "--mode", "parallel"],
                 ["run", "--task-id", "t", "--query", "x", "--mode", "invalid"],
                 ["respond", "--task-id", "t", "--request-id", "q"],
                 ["respond", "--task-id", "t", "--request-id", "q", "--answer", "x", "--decision", "approve"],
                 ["events", "--task-id", "t", "--after", "-1"],
                 ["events", "--task-id", "t", "--limit", "1001"],
                 ["replan", "--task-id", "t", "--message", ""],
                 ["status", "--task", "t"]]
        for args in cases:
            with self.subTest(args=args):
                code, out, err = invoke(args)
                self.assertEqual(code, 2)
                self.assertEqual(json.loads(out)["error"]["code"], "invalid_arguments")
                self.assertTrue(err)

    def test_inspection_and_check_have_distinct_requirements(self):
        code, out, err = invoke(["config"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["data"]["models"], {})
        self.assertEqual(err, "")
        code, out, _ = invoke(["config", "--check"])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["error"]["code"], "invalid_configuration")

    def test_mcp_check_needs_no_model_configuration_and_redacts_diagnostics(self):
        from noca_agent.mcp import MCPConnectionError
        from unittest.mock import AsyncMock
        with patch("noca_agent.mcp.check_server", new=AsyncMock(return_value={"server": "custom", "tool_count": 3})):
            code, out, err = invoke(["mcp-check", "--server", "custom"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["data"]["tool_count"], 3)
        self.assertEqual(err, "")
        code, out, err = invoke(["mcp-check", "--server", "custom"])
        self.assertEqual(code, 5)
        self.assertEqual(json.loads(out)["error"]["code"], "mcp_server_not_registered")
        with patch("noca_agent.mcp.check_server", new=AsyncMock(side_effect=MCPConnectionError("custom", "mcp_auth_required", 401))):
            code, out, err = invoke(["mcp-check", "--server", "custom"])
        self.assertEqual(code, 5)
        self.assertEqual(json.loads(out)["error"]["code"], "mcp_auth_required")

    def test_missing_mcp_registry_fails_before_command_dispatch(self):
        registry = self.root / "PRIVATE_REGISTRY.yaml"
        with patch("noca_agent.mcp.check_server", side_effect=AssertionError("MCP command dispatched")) as check:
            for command in (["config"], ["mcp-check", "--server", "custom"]):
                with self.subTest(command=command):
                    code, out, err = invoke(["--config", str(self.config), "--mcp-registry", str(registry)] + command)
                    self.assertEqual(code, 2)
                    self.assertEqual(json.loads(out)["error"]["code"], "invalid_configuration")
                    self.assertIn("Configured MCP registry_file must be an existing file", err)
                    self.assertNotIn("PRIVATE_REGISTRY", out + err)
            check.assert_not_called()
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["agent.toml"])

    def test_mcp_login_and_logout_need_no_model_configuration(self):
        from unittest.mock import AsyncMock
        with patch("noca_agent.mcp_oauth.login_server", new=AsyncMock(return_value={"server": "documents", "authenticated": True})) as login:
            code, out, err = invoke(["mcp-login", "--server", "documents", "--timeout", "15", "--force"])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["data"]["authenticated"])
        self.assertEqual(err, "")
        self.assertEqual(login.call_args.kwargs["timeout"], 15)
        self.assertTrue(login.call_args.kwargs["force"])
        with patch("noca_agent.mcp_oauth.logout_server", return_value={"credentials_cleared": True}):
            code, out, err = invoke(["mcp-logout", "--server", "documents"])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["data"]["credentials_cleared"])
        self.assertEqual(err, "")

    def test_oauth_commands_reject_linked_registry_ancestors_before_transport(self):
        root = self.root.resolve()
        target = root / "actual"
        target.mkdir()
        (target / "servers.yaml").write_text("servers:\n  documents:\n    url: https://documents.example/mcp\n    oauth: {}\n")
        link = root / "PRIVATE_REDIRECT"
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError:
            self.skipTest("Directory symlinks are unavailable on this host")
        with patch("fastmcp.client.transports.StreamableHttpTransport", side_effect=AssertionError("transport constructed")) as transport, \
                patch("noca_agent.mcp_oauth.open_browser", side_effect=AssertionError("browser opened")) as browser:
            for command in (["mcp-login"], ["mcp-login", "--force"], ["mcp-check"], ["mcp-logout"]):
                with self.subTest(command=command):
                    code, out, err = invoke(["--mcp-registry", str(link / "servers.yaml")] + command + ["--server", "documents"])
                    self.assertEqual(code, 2)
                    self.assertEqual(json.loads(out)["error"]["code"], "invalid_configuration")
                    self.assertIn("MCP registry directories must not be symbolic links or reparse points", err)
                    self.assertNotIn("PRIVATE_REDIRECT", out + err)
            transport.assert_not_called()
            browser.assert_not_called()
        self.assertEqual(sorted(p.name for p in target.iterdir()), ["servers.yaml"])

    def test_secrets_absent_from_cli_output(self):
        code, out, err = invoke(["--config", str(self.config), "config", "--check"])
        self.assertEqual(code, 0)
        for secret in ("model-secret", "service-secret"):
            self.assertNotIn(secret, out + err)

    def test_stored_queries_do_not_require_execution_configuration(self):
        code, out, _ = invoke(["status", "--task-id", "existing"])
        self.assertEqual(code, 4)
        self.assertEqual(json.loads(out)["error"]["code"], "task_not_found")

    def test_list_is_offline_and_reports_store_failures(self):
        from noca_agent.store import Store
        state = self.root / "tasks"
        args = ["--state-dir", str(state), "list"]
        code, out, _ = invoke(args)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["data"], {"tasks": []})
        self.assertFalse(state.exists())
        store = Store(state, create=True)
        store.create_task("task-a", "first query", "sequential")
        store.create_task("task-b", "second query", "parallel")
        code, out, _ = invoke(args)
        self.assertEqual(code, 0)
        tasks = json.loads(out)["data"]["tasks"]
        self.assertEqual([task["task_id"] for task in tasks], ["task-b", "task-a"])
        self.assertEqual(tasks[1]["query"], "first query")
        with store.runner("task-a"):
            events = store.events("task-a")
            acquired = next(event for event in events if event["kind"] == "runner_acquired")
            self.assertEqual(acquired["data"]["pid"], os.getpid())
        store.path.write_bytes(b"invalid sqlite database")
        code, out, _ = invoke(args)
        self.assertEqual(code, 4)
        self.assertEqual(json.loads(out)["error"]["code"], "storage_error")

    def test_list_ignores_launcher_artifacts_before_first_task(self):
        from noca_agent.store import Store
        state = self.root / "tasks"
        task_dir = state / "failed-start"
        task_dir.mkdir(parents=True)
        log = task_dir / "agent.log"
        log.write_text("agent failed before creating its database\n")
        (state / "workspace").mkdir()
        (state / "history").mkdir()
        (state / "history" / "agent.log").write_text("another failed launch\n")
        args = ["--state-dir", str(state), "list"]
        code, out, _ = invoke(args)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["data"], {"tasks": []})
        self.assertFalse((state / "tasks.sqlite3").exists())
        store = Store(state, create=True)
        store.create_task("retry", "retry the failed launch", "sequential")
        code, out, _ = invoke(args)
        self.assertEqual(code, 0)
        self.assertEqual([task["task_id"] for task in json.loads(out)["data"]["tasks"]], ["retry"])
        self.assertEqual(log.read_text(), "agent failed before creating its database\n")

    def test_list_does_not_hide_a_missing_existing_database(self):
        for name in ("runner.lock", "tasks.sqlite3-wal", "tasks.sqlite3-shm", "tasks.sqlite3-journal"):
            with self.subTest(name=name):
                state = self.root / name
                state.mkdir()
                marker = state / name
                marker.touch()
                code, out, _ = invoke(["--state-dir", str(state), "list"])
                self.assertEqual(code, 4)
                self.assertEqual(json.loads(out)["error"]["code"], "storage_unavailable")

    def test_list_does_not_hide_a_deleted_existing_database(self):
        from noca_agent.store import Store
        state = self.root / "tasks"
        store = Store(state, create=True)
        store.create_task("task-a", "persisted query", "sequential")
        with store.runner("task-a"):
            pass
        store.path.unlink()
        code, out, _ = invoke(["--state-dir", str(state), "list"])
        self.assertEqual(code, 4)
        self.assertEqual(json.loads(out)["error"]["code"], "storage_unavailable")

    def test_list_does_not_hide_an_inaccessible_state_directory(self):
        from noca_agent.store import Store
        state = self.root / "tasks"
        store = Store(state, create=True)
        with patch.object(store, "root") as root:
            # Some pathlib versions suppress OS errors in exists().
            root.exists.return_value = False
            root.stat.side_effect = PermissionError("state directory is inaccessible")
            with patch("noca_agent.store.Store", return_value=store):
                code, out, _ = invoke(["--state-dir", str(state), "list"])
        self.assertEqual(code, 4)
        self.assertEqual(json.loads(out)["error"]["code"], "storage_unavailable")

    def test_list_does_not_hide_an_inaccessible_database(self):
        from noca_agent.store import Store
        state = self.root / "tasks"
        store = Store(state, create=True)
        with patch.object(store, "path") as path:
            path.exists.return_value = False
            path.stat.side_effect = PermissionError("database is inaccessible")
            with patch("noca_agent.store.Store", return_value=store):
                code, out, _ = invoke(["--state-dir", str(state), "list"])
        self.assertEqual(code, 4)
        self.assertEqual(json.loads(out)["error"]["code"], "storage_unavailable")

    def test_errors_are_actionable_and_bounded(self):
        code, out, err = invoke(["events", "--task-id", "t", "--limit", "1001"])
        self.assertEqual(code, 2)
        self.assertIn("between 1 and 1000", err)
        self.assertLess(len(out + err), 600)
        self.config.write_text(VALID.replace("https://model.example/v1", "https://user:secret@example.com"))
        code, out, err = invoke(["--config", str(self.config), "config"])
        self.assertEqual(code, 2)
        self.assertIn("without credentials", err)
        self.assertNotIn("secret", out + err)


if __name__ == "__main__":
    unittest.main()
