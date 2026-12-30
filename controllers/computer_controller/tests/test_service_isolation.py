import ast
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import computer_controller.core.lifespan as lifespan_module
from computer_controller.contracts.adapters import AdapterPlatform
from computer_controller.contracts.health import ComponentStatus, HealthComponent
from computer_controller.core.runtime import (
    DEFAULT_PORT,
    WindowsDpiAwarenessError,
    configure_windows_dpi_awareness,
    parse_port,
)
from computer_controller.main import app
from computer_controller.services.http_health import Phase1HealthService
from computer_controller.scripts import generate_legacy_baselines, verify_artifact


REPO_ROOT = Path(__file__).resolve().parents[2]
SERVICE_ROOT = REPO_ROOT / "computer_controller"


class ServiceIsolationTests(unittest.TestCase):
    def test_windows_adapters_use_canonical_platforms_namespace(self):
        expected = (
            SERVICE_ROOT / "platforms" / "windows" / "native.py",
            SERVICE_ROOT / "platforms" / "windows" / "visual.py",
        )
        legacy = (
            SERVICE_ROOT / "platform" / "windows_native.py",
            SERVICE_ROOT / "platform" / "windows_visual.py",
        )

        self.assertTrue(all(path.is_file() for path in expected), expected)
        self.assertTrue(all(not path.exists() for path in legacy), legacy)

    def test_new_service_does_not_import_protected_runtime_packages(self):
        forbidden_roots = {
            "browser_controller",
            "computer_controller.legacy",
            "http_auth",
            "terminal_controller",
        }
        violations = []
        for path in SERVICE_ROOT.rglob("*.py"):
            if path.is_relative_to(SERVICE_ROOT / "legacy"):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module]
                for name in names:
                    if any(name == root or name.startswith(root + ".") for root in forbidden_roots):
                        violations.append(
                            (str(path.relative_to(SERVICE_ROOT)), node.lineno, name)
                        )
        self.assertEqual(violations, [])

    def test_runtime_uses_absolute_imports_and_does_not_load_schema_app(self):
        runtime_files = (
            SERVICE_ROOT / "launcher.py",
            SERVICE_ROOT / "run_server.py",
            SERVICE_ROOT / "main.py",
        )
        source = "\n".join(
            path.read_text(encoding="utf-8") for path in runtime_files
        )
        self.assertNotIn("sys.path", source)
        self.assertNotIn("schema.openapi_app", source)

    def test_pywin32_is_absent_from_new_service_only(self):
        requirements = (SERVICE_ROOT / "requirements.txt").read_text(
            encoding="utf-8"
        ).lower()
        self.assertNotIn("pywin32", requirements)
        forbidden = {
            "pythoncom",
            "pywintypes",
            "win32api",
            "win32con",
            "win32gui",
            "win32process",
        }
        imported = set()
        for path in SERVICE_ROOT.rglob("*.py"):
            if path.is_relative_to(SERVICE_ROOT / "legacy"):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.update(alias.name.split(".", 1)[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.add(node.module.split(".", 1)[0])
        self.assertTrue(imported.isdisjoint(forbidden), imported & forbidden)

    def test_windows_entrypoints_establish_dpi_awareness_first(self):
        for relative_path in ("launcher.py", "run_server.py"):
            tree = ast.parse(
                (SERVICE_ROOT / relative_path).read_text(encoding="utf-8")
            )
            main = next(
                node
                for node in tree.body
                if isinstance(node, ast.FunctionDef) and node.name == "main"
            )
            first_call = main.body[0].value
            self.assertIsInstance(first_call, ast.Call)
            self.assertEqual(first_call.func.id, "configure_windows_dpi_awareness")

        semantic = (
            SERVICE_ROOT / "platforms" / "windows" / "semantic.py"
        ).read_text(encoding="utf-8")
        self.assertLess(
            semantic.index(
                "        if not configure_windows_dpi_awareness(required=False):"
            ),
            semantic.index('            self._comtypes = importlib.import_module("comtypes")'),
        )

    def test_windows_dpi_awareness_is_set_and_verified(self):
        class User32:
            calls = []

            @classmethod
            def SetProcessDpiAwarenessContext(cls, context):
                cls.calls.append(("set", context.value))
                return 1

            @classmethod
            def GetThreadDpiAwarenessContext(cls):
                cls.calls.append(("get",))
                return 123

            @classmethod
            def AreDpiAwarenessContextsEqual(cls, active, expected):
                cls.calls.append(("equal", active, expected.value))
                return int(active == 123 and expected.value is not None)

        self.assertTrue(
            configure_windows_dpi_awareness(
                platform_name="Windows",
                user32=User32,
                last_error=lambda: 0,
            )
        )
        self.assertEqual([call[0] for call in User32.calls], ["set", "get", "equal"])

    def test_incompatible_windows_dpi_context_can_report_unavailable(self):
        class User32:
            @staticmethod
            def SetProcessDpiAwarenessContext(context):
                return 0

            @staticmethod
            def GetThreadDpiAwarenessContext():
                return 123

            @staticmethod
            def AreDpiAwarenessContextsEqual(active, expected):
                return 0

        self.assertFalse(
            configure_windows_dpi_awareness(
                required=False,
                platform_name="Windows",
                user32=User32,
                last_error=lambda: 5,
            )
        )

    def test_existing_windows_dpi_context_must_already_be_per_monitor_v2(self):
        class User32:
            @staticmethod
            def SetProcessDpiAwarenessContext(context):
                return 0

            @staticmethod
            def GetThreadDpiAwarenessContext():
                return 123

            @staticmethod
            def AreDpiAwarenessContextsEqual(active, expected):
                return 0

        with self.assertRaises(WindowsDpiAwarenessError):
            configure_windows_dpi_awareness(
                platform_name="Windows",
                user32=User32,
                last_error=lambda: 5,
            )

        User32.AreDpiAwarenessContextsEqual = staticmethod(
            lambda active, expected: 1
        )
        self.assertTrue(
            configure_windows_dpi_awareness(
                platform_name="Windows",
                user32=User32,
                last_error=lambda: 5,
            )
        )


class LegacyRegressionTests(unittest.TestCase):
    def test_legacy_packages_apis_specs_and_runners_match_head_baselines(self):
        completed = subprocess.run(
            (
                sys.executable,
                "-m",
                "computer_controller.scripts.generate_legacy_baselines",
                "--check",
            ),
            cwd=REPO_ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(
            completed.returncode,
            0,
            completed.stdout + completed.stderr,
        )

    def test_legacy_baseline_check_does_not_require_git(self):
        with mock.patch.object(
            generate_legacy_baselines,
            "_run",
            side_effect=AssertionError("Git must not run during --check"),
        ):
            generate_legacy_baselines.check_stored_files()

    def test_legacy_source_hash_is_line_ending_independent(self):
        self.assertEqual(
            generate_legacy_baselines._source_digest(b"synthetic\nsource\n"),
            generate_legacy_baselines._source_digest(
                b"synthetic\r\nsource\r\n"
            ),
        )

    def test_default_runners_select_computer_interaction(self):
        for relative_path in (
            "start.bat",
            "start.sh",
            "stop.bat",
            "stop.sh",
            "run_executables.bat",
            "run_executables.sh",
        ):
            source = (REPO_ROOT / relative_path).read_text(encoding="utf-8")
            self.assertIn("Computer Interaction", source)
            self.assertNotIn('start_service "Computer Use', source)
        for relative_path in ("run_executables.bat", "run_executables.sh"):
            source = (REPO_ROOT / relative_path).read_text(encoding="utf-8")
            self.assertIn("computer_controller", source)

    def test_legacy_executable_names_are_frozen(self):
        expected = {
            "scripts/legacy_computer_controller.spec": "computer-use-service",
            "scripts/browser_controller.spec": "browser_controller",
            "scripts/browser_controller_linux.spec": "browser_controller",
            "scripts/terminal_controller.spec": "terminal_controller",
        }
        for relative_path, executable_name in expected.items():
            source = (REPO_ROOT / relative_path).read_text(encoding="utf-8")
            self.assertIn(f"name='{executable_name}'", source)


class ArtifactVerifierTests(unittest.TestCase):
    def test_smoke_test_does_not_pipe_undrained_startup_output(self):
        process = mock.Mock()
        process.poll.return_value = None
        process.wait.return_value = 0
        tls_context = mock.Mock()

        with (
            mock.patch.object(
                verify_artifact.subprocess,
                "Popen",
                return_value=process,
            ) as popen,
            mock.patch.object(
                verify_artifact.urllib.request,
                "urlopen",
            ) as urlopen,
            mock.patch.object(
                verify_artifact.json,
                "load",
                return_value={"ok": True, "data": {"status": "live"}},
            ),
            mock.patch.object(
                verify_artifact.ssl,
                "create_default_context",
                return_value=tls_context,
            ),
            mock.patch.object(
                verify_artifact,
                "_terminate_process_tree",
            ) as terminate,
        ):
            verify_artifact.smoke_test(
                Path("synthetic-artifact"),
                tls_cert_file=Path("synthetic-cert.pem"),
                tls_key_file=Path("synthetic-key.pem"),
                tls_ca_file=Path("synthetic-ca.pem"),
            )

        terminate.assert_called_once_with(process)
        launch = popen.call_args.kwargs
        self.assertIsNot(launch["stdout"], verify_artifact.subprocess.PIPE)
        self.assertEqual(launch["stderr"], verify_artifact.subprocess.STDOUT)
        self.assertEqual(
            launch["env"]["NOCA_SERVICE_TLS_CERT_FILE"],
            str(Path("synthetic-cert.pem").resolve()),
        )
        self.assertEqual(
            launch["env"]["NOCA_SERVICE_TLS_KEY_FILE"],
            str(Path("synthetic-key.pem").resolve()),
        )
        request = urlopen.call_args.args[0]
        self.assertTrue(request.full_url.startswith("https://127.0.0.1:"))
        self.assertTrue(request.full_url.endswith("/health/live"))
        self.assertEqual(
            request.get_header("Authorization"),
            f"Bearer {verify_artifact.AUTH_TOKEN}",
        )
        self.assertIs(
            urlopen.call_args.kwargs["context"],
            tls_context,
        )

    def test_windows_smoke_cleanup_terminates_the_process_tree(self):
        process = mock.Mock()
        process.pid = 1234
        process.poll.return_value = None
        process.wait.return_value = 0
        completed = mock.Mock(returncode=0)

        with mock.patch.object(
            verify_artifact.subprocess,
            "run",
            return_value=completed,
        ) as run:
            verify_artifact._terminate_process_tree(
                process,
                platform_name="nt",
            )

        run.assert_called_once_with(
            ["taskkill", "/PID", "1234", "/T", "/F"],
            check=False,
            stdout=verify_artifact.subprocess.DEVNULL,
            stderr=verify_artifact.subprocess.DEVNULL,
        )
        process.wait.assert_called_once_with(timeout=10)
        process.terminate.assert_not_called()
        process.kill.assert_not_called()


class ProductionSurfaceTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        token_file = Path(self.temp_dir.name) / "token"
        token_file.write_text("synthetic-token\n", encoding="utf-8")
        self.environment = mock.patch.dict(
            os.environ,
            {
                "NOCA_SERVICE_AUTH_TOKEN_FILE": str(token_file),
                "NOCA_SERVICE_AUTH_PUBLIC_DOCS": "true",
            },
            clear=False,
        )
        self.environment.start()

    def tearDown(self):
        self.environment.stop()
        self.temp_dir.cleanup()

    def test_production_openapi_contains_the_phase_1_http_surface(self):
        self.assertEqual(
            set(app.openapi()["paths"]),
            {
                "/health/live",
                "/health/ready",
                "/accessibility/capabilities",
                "/accessibility/diagnostics",
                "/screenshot/capabilities",
                "/debug/inputConfig",
                "/debug/validKeys",
                "/accessibility/windows",
                "/accessibility/roots",
                "/screenshot/",
                "/screenshot/screen",
                "/artifacts/{artifact_id}",
                "/accessibility/snapshot",
                "/accessibility/search",
                "/accessibility/expand",
                "/accessibility/inspect",
                "/accessibility/read-text",
                "/actions",
                "/holds/start",
                "/holds/release",
                "/accessibility/action",
                "/mouse/click",
                "/mouse/moveTo",
                "/mouse/drag",
                "/mouse/scroll",
                "/keyboard/type",
                "/keyboard/keyPress",
                "/keyboard/hotkey",
                "/keyboard/keyDownUp",
            },
        )

    def test_live_is_authenticated_and_returns_request_id(self):
        with TestClient(app) as client:
            unauthorized = client.get("/health/live")
            self.assertEqual(unauthorized.status_code, 401)
            self.assertEqual(
                unauthorized.json()["error"]["code"],
                "authentication_required",
            )
            response = client.get(
                "/health/live",
                headers={"Authorization": "Bearer synthetic-token"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["data"]["status"] == "live")
        self.assertEqual(
            response.headers["x-request-id"],
            response.json()["request_id"],
        )

    def test_host_header_cannot_make_operational_routes_public(self):
        with TestClient(app) as client:
            response = client.get("/health/live", headers={"Host": "testserver/docs?"})

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"]["code"], "authentication_required")

    def test_invalid_and_unconfigured_bearer_fail_as_401_non_retryable(self):
        with TestClient(app) as client:
            invalid = client.get(
                "/health/live",
                headers={"Authorization": "Bearer invalid-token"},
            )
        self.assertEqual(invalid.status_code, 401)
        self.assertEqual(invalid.json()["error"]["code"], "invalid_bearer")
        self.assertFalse(invalid.json()["error"]["retryable"])
        self.assertEqual(invalid.json()["error"]["details"], {})

        with (
            mock.patch.dict(
                os.environ,
                {"NOCA_SERVICE_AUTH_TOKEN_FILE": ""},
                clear=False,
            ),
            TestClient(app) as client,
        ):
            unconfigured = client.get("/health/live")
        self.assertEqual(unconfigured.status_code, 401)
        self.assertEqual(
            unconfigured.json()["error"]["code"],
            "authentication_required",
        )
        self.assertFalse(unconfigured.json()["error"]["retryable"])
        self.assertEqual(unconfigured.json()["error"]["details"], {})

    def test_ready_is_success_envelope_even_when_unavailable(self):
        with TestClient(app) as client:
            response = client.get(
                "/health/ready",
                headers={"Authorization": "Bearer synthetic-token"},
            )
        self.assertIn(response.status_code, {200, 503})
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertIn("cleanup_unknown", body["data"])

    def test_ready_has_no_noncontractual_controller_isolation_component(self):
        with TestClient(app) as client:
            response = client.get(
                "/health/ready",
                headers={"Authorization": "Bearer synthetic-token"},
            )
        component_names = {
            item["name"] for item in response.json()["data"]["components"]
        }
        self.assertNotIn("controller_isolation", component_names)
        self.assertIn("root_registry", component_names)

    def test_live_service_identity_matches_root_registry_identity(self):
        with TestClient(app) as client:
            response = client.get(
                "/health/live",
                headers={"Authorization": "Bearer synthetic-token"},
            )
            self.assertEqual(
                response.json()["data"]["service_instance_id"],
                client.app.state.root_registry.service_instance_id,
            )

    def test_lifespan_owns_bounded_visual_state_and_artifact_stores(self):
        with TestClient(app) as client:
            semantic = client.app.state.semantic_state_store.diagnostics()
            visual = client.app.state.visual_state_store.diagnostics()
            artifacts = client.app.state.base_artifact_store.diagnostics()
            config = client.app.state.runtime_config
            self.assertEqual(
                semantic.count_capacity,
                config.semantic_states_global,
            )
            self.assertEqual(semantic.byte_capacity, config.semantic_bytes_max)
            self.assertEqual(visual.count_capacity, config.visual_states_global)
            self.assertEqual(visual.byte_capacity, config.visual_bytes_max)
            self.assertEqual(artifacts.count_capacity, config.visual_states_global)
            self.assertEqual(artifacts.byte_capacity, config.visual_bytes_max)
            self.assertEqual(
                artifacts.staging_count_capacity,
                config.visual_states_global + 1,
            )
            self.assertEqual(
                artifacts.staging_byte_capacity,
                config.visual_bytes_max * 2,
            )

    def test_lifespan_composes_coordinator_and_http_application_service(self):
        with TestClient(app) as client:
            self.assertIsNotNone(client.app.state.reconciler)
            self.assertIsNotNone(client.app.state.mutation_service)
            self.assertIsNotNone(client.app.state.http_service)
            self.assertIsNotNone(client.app.state.artifact_service)
            self.assertIsNotNone(client.app.state.health_service)
            self.assertIsNotNone(client.app.state.diagnostics_service)
            self.assertIsNotNone(client.app.state.successor_service)
            self.assertIsNotNone(client.app.state.coordinator)
            self.assertIsNotNone(client.app.state.idempotency_store)
            self.assertIn("/actions", client.app.openapi()["paths"])

    def test_lifespan_composes_windows_visual_coordinator_binding(self):
        from computer_controller.platforms.windows.native import WINDOWS_PROVIDER
        from computer_controller.platforms.windows.semantic import (
            WINDOWS_UIA_PROVIDER,
        )

        semantic_worker = mock.Mock(slot_id=0, generation=7)

        with (
            mock.patch.object(
                lifespan_module.platform,
                "system",
                return_value="Windows",
            ),
            mock.patch.object(
                lifespan_module,
                "resolve_desktop_resource_key",
                return_value="desktop:windows-session%3A1",
            ),
            mock.patch(
                "computer_controller.platforms.windows.native.WindowsVisualNative"
            ),
            mock.patch(
                "computer_controller.platforms.windows.visual.WindowsVisualAdapter"
            ) as adapter_type,
            mock.patch.object(
                lifespan_module,
                "Slot0SemanticWorkerSupervisor",
                return_value=semantic_worker,
            ),
            TestClient(app) as client,
        ):
            binding = client.app.state.coordinator._visual_source
            self.assertEqual(binding.provider, WINDOWS_PROVIDER)
            self.assertEqual(binding.platform, AdapterPlatform.WINDOWS)
            self.assertIs(binding.adapter, adapter_type.return_value)
            self.assertEqual(
                lifespan_module._WINDOWS_VISUAL_KEY_ALIASES["super"],
                "command",
            )
            self.assertIs(
                client.app.state.coordinator._semantic,
                client.app.state.semantic_service,
            )
            self.assertIs(
                client.app.state.successor_service._semantic_service,
                client.app.state.semantic_service,
            )
            snapshot = client.app.state.reconciler._semantic_worker_source()
            self.assertEqual(snapshot.provider, WINDOWS_UIA_PROVIDER)
            self.assertEqual(snapshot.slot_id, 0)
            self.assertEqual(snapshot.generation, 7)

    def test_lifespan_composes_macos_visual_and_semantic_bindings(self):
        from computer_controller.platforms.macos.semantic import MACOS_AX_PROVIDER
        from computer_controller.platforms.macos.visual import MACOS_PROVIDER

        semantic_worker = mock.Mock(slot_id=0, generation=9)

        with (
            mock.patch.object(
                lifespan_module.platform,
                "system",
                return_value="Darwin",
            ),
            mock.patch.object(
                lifespan_module,
                "resolve_desktop_resource_key",
                return_value="desktop:macos-session%3Atest",
            ),
            mock.patch(
                "computer_controller.platforms.macos.native.MacVisualNative"
            ),
            mock.patch(
                "computer_controller.platforms.macos.visual.MacVisualAdapter"
            ) as adapter_type,
            mock.patch.object(
                lifespan_module,
                "Slot0SemanticWorkerSupervisor",
                return_value=semantic_worker,
            ),
            TestClient(app) as client,
        ):
            binding = client.app.state.coordinator._visual_source
            self.assertEqual(binding.provider, MACOS_PROVIDER)
            self.assertEqual(binding.platform, AdapterPlatform.MACOS)
            self.assertIs(binding.adapter, adapter_type.return_value)
            self.assertIn(
                "option", client.app.state.diagnostics_service._valid_keys
            )
            self.assertEqual(
                client.app.state.diagnostics_service._key_aliases["alt"],
                "option",
            )
            snapshot = client.app.state.reconciler._semantic_worker_source()
            self.assertEqual(snapshot.provider, MACOS_AX_PROVIDER)
            self.assertEqual(snapshot.slot_id, 0)
            self.assertEqual(snapshot.generation, 9)

    def test_readiness_fails_when_required_semantic_probe_is_unavailable(self):
        clock = mock.Mock()
        clock.monotonic_ns.return_value = 1
        clock.wall_timestamp.return_value = "2026-08-28T12:00:00.000Z"
        registry = mock.Mock()
        registry.readiness.return_value = HealthComponent(
            name="root_registry",
            status=ComponentStatus.READY,
            checked_at="2026-08-28T12:00:00.000Z",
        )
        authority = mock.Mock()
        authority.status.return_value = {
            "ready": True,
            "cleanup_unknown": False,
        }

        result = Phase1HealthService(
            clock=clock,
            service_instance_id="svc_semantic_readiness_test",
            root_registry=registry,
            visual_adapter=None,
            physical_authority=authority,
            desktop_resource_key=lambda: "desktop:test",
            input_backend_status=lambda: {
                "mouse_available": True,
                "keyboard_available": True,
            },
            semantic_required=True,
            semantic_probe=lambda: False,
        ).ready()

        self.assertFalse(result.ready)
        semantic = next(
            component
            for component in result.components
            if component.name == "semantic_worker"
        )
        self.assertEqual(semantic.status, ComponentStatus.UNAVAILABLE)
        self.assertEqual(semantic.code, "semantic_worker_unavailable")

    def test_readiness_fails_without_visual_adapter(self):
        clock = mock.Mock()
        clock.monotonic_ns.return_value = 1
        clock.wall_timestamp.return_value = "2026-08-28T12:00:00.000Z"
        registry = mock.Mock()
        registry.readiness.return_value = HealthComponent(
            name="root_registry",
            status=ComponentStatus.READY,
            checked_at="2026-08-28T12:00:00.000Z",
        )
        authority = mock.Mock()
        authority.status.return_value = {
            "ready": True,
            "cleanup_unknown": False,
        }
        legacy_backend = mock.Mock(
            return_value={
                "mouse_available": True,
                "keyboard_available": True,
            }
        )

        result = Phase1HealthService(
            clock=clock,
            service_instance_id="svc_visual_readiness_test",
            root_registry=registry,
            visual_adapter=None,
            physical_authority=authority,
            desktop_resource_key=lambda: "desktop:test",
            input_backend_status=legacy_backend,
        ).ready()

        self.assertFalse(result.ready)
        input_component = next(
            component
            for component in result.components
            if component.name == "input_backend"
        )
        self.assertEqual(input_component.status, ComponentStatus.UNAVAILABLE)
        legacy_backend.assert_not_called()

    def test_lifespan_uses_private_ephemeral_artifact_directory(self):
        with TestClient(app) as client:
            artifact_root = client.app.state.base_artifact_store._root
            self.assertTrue(artifact_root.is_dir())
            self.assertFalse(artifact_root.is_symlink())
            self.assertTrue(
                artifact_root.name.startswith(
                    "noca-computer-interaction-artifacts-"
                )
            )
            if os.name == "posix":
                metadata = artifact_root.stat()
                self.assertEqual(metadata.st_uid, os.geteuid())
                self.assertEqual(stat.S_IMODE(metadata.st_mode), 0o700)
        self.assertFalse(artifact_root.exists())

    def test_default_port_and_validation(self):
        self.assertEqual(DEFAULT_PORT, 8000)
        self.assertEqual(parse_port(None), 8000)
        self.assertEqual(parse_port("18003"), 18003)
        for invalid in ("0", "65536", "abc"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                parse_port(invalid)


if __name__ == "__main__":
    unittest.main()
