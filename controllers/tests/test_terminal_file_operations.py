import asyncio
import codecs
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from terminal_controller import models
from terminal_controller.models import schemas

# Each standalone controller imports its own top-level models package.
with mock.patch.dict(sys.modules, {"models": models, "models.schemas": schemas}):
    from terminal_controller.services import terminal_service

TerminalService = terminal_service.TerminalService


class TerminalFilePredicateTests(unittest.TestCase):
    def make_service(self, working_directory: Path) -> TerminalService:
        service = TerminalService.__new__(TerminalService)
        service._working_directory = str(working_directory)
        service._process = None
        service._operation_count = 0
        service.encoding = "utf-8"

        async def fail_run_command(*_args, **_kwargs):
            raise AssertionError("file predicates should not shell out")

        service.run_command = fail_run_command
        return service

    def test_exact_unicode_roundtrip_without_shell_interpolation(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            service = self.make_service(root)
            content = 'café ✓ "quoted" $HOME $(echo danger)\r\nnext\n'
            written = asyncio.run(service.write_file("unicode.txt", content, "utf-8"))
            self.assertTrue(written.success, written.error)
            self.assertEqual((root / "unicode.txt").read_bytes(), content.encode("utf-8"))
            read = asyncio.run(service.read_file("unicode.txt", "utf-8"))
            self.assertTrue(read.success)
            self.assertEqual(read.output, content)

    def test_missing_file_and_invalid_encoding_report_failure(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            service = self.make_service(root)
            missing = asyncio.run(service.read_file("absent.txt"))
            self.assertFalse(missing.success)
            self.assertNotEqual(missing.return_code, 0)
            (root / "existing.txt").write_bytes(b"keep")
            bad = asyncio.run(service.write_file("existing.txt", "✓", "ascii"))
            self.assertFalse(bad.success)
            self.assertEqual((root / "existing.txt").read_bytes(), b"keep")

    def test_file_read_preserves_locale_and_byte_order_rules(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            service = self.make_service(root)
            path = root / "sample.txt"
            path.write_bytes(b"ok\r\n")
            self.assertEqual(asyncio.run(service.read_file(path, "locale")).output, "ok\r\n")
            for encoding, bom in (("utf-16", codecs.BOM_UTF16_BE), ("utf-32", codecs.BOM_UTF32_BE)):
                with self.subTest(encoding=encoding):
                    text = "café\r\n"
                    raw = text.encode(encoding + "-be")
                    path.write_bytes(raw)
                    self.assertFalse(asyncio.run(service.read_file(path, encoding)).success)
                    self.assertEqual(asyncio.run(service.read_file(path, encoding + "-be")).output, text)
                    path.write_bytes(bom + raw)
                    self.assertEqual(asyncio.run(service.read_file(path, encoding)).output, text)

    @mock.patch.object(terminal_service, "OUTPUT_LIMIT", 4)
    def test_file_read_limits_source_and_decoded_utf8_without_partial_text(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            service = self.make_service(root)
            path = root / "sample.txt"
            path.write_bytes("é\r\n".encode())
            exact = asyncio.run(service.read_file(path))
            self.assertEqual(exact.output, "é\r\n")
            for raw, encoding in (
                (b"12345", "utf-8"),
                ("abc".encode("utf-16-le"), "utf-16-le"),
                ("ééé".encode("latin-1"), "latin-1"),
            ):
                with self.subTest(encoding=encoding):
                    path.write_bytes(raw)
                    result = asyncio.run(service.read_file(path, encoding))
                    self.assertFalse(result.success)
                    self.assertIsNone(result.output)
                    self.assertTrue(result.output_truncated)
                    self.assertIn("limit", result.error)

    def test_exists_uses_filesystem_result_without_shell_output_parsing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            sample = root / "sample.txt"
            sample.write_text("ok", encoding="utf-8")
            service = self.make_service(root)

            result = asyncio.run(service.exists(sample))

        self.assertTrue(result.success)
        self.assertEqual(result.output, "True")
        self.assertEqual(result.return_code, 0)

    def test_exists_resolves_relative_paths_against_working_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "relative.txt").write_text("ok", encoding="utf-8")
            service = self.make_service(root)

            result = asyncio.run(service.exists("relative.txt"))

        self.assertTrue(result.success)
        self.assertEqual(result.output, "True")

    def test_is_directory_uses_filesystem_result_without_shell_output_parsing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            child_dir = root / "child"
            child_dir.mkdir()
            service = self.make_service(root)

            directory_result = asyncio.run(service.is_directory(child_dir))
            file_result = asyncio.run(service.is_directory(root / "missing"))

        self.assertTrue(directory_result.success)
        self.assertEqual(directory_result.output, "True")
        self.assertTrue(file_result.success)
        self.assertEqual(file_result.output, "False")


class TerminalCaptureTests(unittest.TestCase):
    def test_traced_marker_is_output_until_the_real_status_arrives(self):
        trace = b"+ printf '%s%s %s\\n' ___DONE___ 0 /tmp\n"
        raw = trace + b"___DONE___0 /tmp\n"
        for cut in range(len(raw)):
            with self.subTest(cut=cut):
                capture = terminal_service._CommandOutput("___DONE___")
                self.assertIsNone(capture.feed(raw[:cut]))
                self.assertEqual(capture.feed(raw[cut:]), (0, "/tmp"))
                self.assertEqual(capture.finish(), (trace.decode().rstrip(), None))

    def test_all_byte_splits_preserve_newlines_unicode_and_status(self):
        raw = "café\r\n\r\n✓\rnext___DONE___7 /tmp/café\r\n".encode()
        for cut in range(1, len(raw)):
            with self.subTest(cut=cut):
                capture = terminal_service._CommandOutput("___DONE___")
                self.assertIsNone(capture.feed(raw[:cut]))
                self.assertEqual(capture.feed(raw[cut:]), (7, "/tmp/café"))
                self.assertEqual(capture.finish(), ("café\n\n✓\nnext", None))

    @mock.patch.object(terminal_service, "OUTPUT_LIMIT", 12)
    @mock.patch.object(terminal_service, "TAIL_LIMIT", 4)
    def test_invalid_utf8_counts_replacement_bytes_before_truncation(self):
        for raw, expected in (
            (b"\xe2\x82\xac\xff\x80\xe2\x82", ("€\ufffd\ufffd\ufffd", None)),
            (b"\xffabcdefg\x80", ("\ufffdabcde", "g\ufffd")),
            (b"\xff" + b"x" * 100 + b"\x80!", ("\ufffdxxxxx", "\ufffd!")),
        ):
            # Split even valid characters and incomplete sequences across pipe reads.
            capture = terminal_service._CommandOutput("DONE")
            for byte in raw + b"DONE0 /tmp\n":
                completion = capture.feed(bytes([byte]))
            self.assertEqual(completion, (0, "/tmp"))
            self.assertEqual(capture.finish(), expected)

    @mock.patch.object(terminal_service, "OUTPUT_LIMIT", 12)
    @mock.patch.object(terminal_service, "TAIL_LIMIT", 5)
    def test_preserves_last_diagnostic_without_splitting_utf8(self):
        for middle in ("", "noise" * 2048):
            raw = ("123456✓" + middle + "✓FAIL\r\nDONE0\n").encode()
            capture = terminal_service._CommandOutput("DONE")
            for idx in range(0, len(raw), 3):
                completion = capture.feed(raw[idx:idx + 3])
                self.assertLessEqual(len(capture.data), 13)
                self.assertLessEqual(len(capture.tail or b""), 6)
            self.assertEqual(completion, (0, ""))
            self.assertEqual(capture.finish(), ("123456", "FAIL"))


class TerminalCommandStatusTests(unittest.TestCase):
    @unittest.skipIf(sys.platform == "win32", "uses Bash printf to emit raw bytes")
    @mock.patch.object(terminal_service, "OUTPUT_LIMIT", 12)
    @mock.patch.object(terminal_service, "TAIL_LIMIT", 4)
    def test_invalid_utf8_preserves_status_and_updates_latest_output(self):
        async def exercise():
            service = TerminalService()
            self.addCleanup(service._close_session)
            await service.run_command("saved=kept; echo stale")
            with self.subTest(mode="async"):
                operation_id = await service.start_async_command(
                    r"printf '\377%09d' 0; printf '\200!' >&2", timeout=5,
                )
                await service._background_tasks[operation_id]
                operation = service.get_operation_status(operation_id)
                self.assertEqual(operation.status, "completed")
                self.assertEqual(operation.result.return_code, 0)
                self.assertTrue(operation.result.output_truncated)
                self.assertEqual(operation.result.output, "\ufffd00000")
                self.assertEqual(operation.result.output_tail, "\ufffd!")
                self.assertEqual(service._last_output, "\ufffd00000")
                self.assertEqual(service._last_output_tail, "\ufffd!")
            with self.subTest(mode="sync"):
                result = await service.run_command(r"printf 'A\377B'; printf '\342\202' >&2; (exit 7)")
                self.assertEqual(result.return_code, 7)
                self.assertFalse(result.success)
                self.assertEqual(result.output, "A\ufffdB\ufffd")
                self.assertFalse(result.output_truncated)
                self.assertEqual(service._last_output, "A\ufffdB\ufffd")
                self.assertIsNone(service._last_output_tail)
            self.assertEqual((await service.run_command("echo $saved")).output, "kept")

        asyncio.run(exercise())

    @unittest.skipIf(sys.platform == "win32", "uses a Bash here-document")
    def test_drains_build_report_while_submitting_generated_settings(self):
        # A blocked pipe write can also block the event loop and its timeout.
        # Give the test its own deadline outside the controller process.
        script = """\
import asyncio, sys
from services.terminal_service import TerminalService
service = TerminalService()
try:
    result = asyncio.run(service.run_command(sys.stdin.read(), timeout=10))
    if not result.success or result.output_truncated:
        raise RuntimeError(result.error or "unexpected truncation")
    print(result.output)
finally:
    service._close_session()
"""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            report = "Build step completed successfully.\n" * 8192
            settings = "".join(f"setting_{i}={i}\n" for i in range(8192))
            (root / "report.txt").write_text(report)
            controllers = Path(__file__).resolve().parents[1]
            paths = os.pathsep.join((str(controllers / "terminal_controller"), str(controllers)))
            child = subprocess.run(
                [sys.executable, "-c", script], cwd=root, env=dict(os.environ, PYTHONPATH=paths),
                input=f"cat report.txt\ncat > settings.txt <<'END'\n{settings}END\n",
                capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(child.returncode, 0, child.stderr)
            self.assertEqual(child.stdout, report)
            self.assertEqual((root / "settings.txt").read_text(), settings)

    @unittest.skipIf(sys.platform == "win32", "uses Bash for the file handshake")
    @mock.patch.object(terminal_service, "OUTPUT_LIMIT", 4)
    def test_cancel_during_output_drains_running_command_and_skips_queued_command(self):
        async def exercise(root):
            service = TerminalService()
            self.addCleanup(service._close_session)
            ready = await service.run_command("saved=old; echo ok", working_directory=str(root))
            self.assertEqual(ready.output, "ok")
            # Only the event loop can release this command while it produces output.
            running = await service.start_async_command(
                "echo working; : > started; for i in {1..500}; do "
                "if [[ -f release ]]; then saved=ok; break; fi; "
                "echo working; sleep 0.02; done; echo stale", timeout=15,
            )
            while not (root / "started").exists():
                await asyncio.sleep(0.01)
            queued = await service.start_async_command("saved=bad")
            await asyncio.sleep(0)  # Let the second command wait for the shared shell.
            self.assertTrue(service.cancel_operation(queued))
            self.assertTrue(service.cancel_operation(running))
            (root / "release").touch()
            async with service._command_lock:
                self.assertEqual(service._last_output, "ok")
                self.assertIsNone(service._last_output_tail)
            for operation_id in (running, queued):
                operation = service.get_operation_status(operation_id)
                self.assertEqual(operation.status, "cancelled")
                self.assertIsNone(operation.result.output)
            follow_up = await service.run_command("echo $saved")
            self.assertEqual(follow_up.output, "ok")

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        asyncio.run(asyncio.wait_for(exercise(Path(temp.name)), timeout=20))

    @mock.patch.object(terminal_service, "OUTPUT_LIMIT", 4)
    def test_command_limit_counts_normalized_utf8_bytes(self):
        async def exercise():
            service = TerminalService()
            windows = sys.platform == "win32"
            cases = [
                ("Write-Output abc" if windows else "echo abc", "abc", None),
                ("Write-Output abcd" if windows else "echo abcd", "abcd", None),
                ("Write-Output abcde" if windows else "echo abcde", "ab", "de"),
                ("Write-Host -NoNewline 'aé✓'" if windows else "printf 'aé✓'", "aé", ""),
                ("Write-Output a; Write-Output ''; Write-Output bc" if windows else
                 "printf 'a\\n\\n'; printf 'bc\\n' >&2", "a\n", "bc"),
            ]
            try:
                for command, expected, tail in cases:
                    with self.subTest(command=command):
                        result = await service.run_command(command, timeout=30 if windows else 5)
                        self.assertTrue(result.success, result)
                        self.assertEqual(result.output, expected)
                        self.assertEqual(result.output_truncated, tail is not None)
                        self.assertEqual(result.output_tail, tail)
                        self.assertEqual(service._last_output, expected)
            finally:
                service._close_session()
        asyncio.run(exercise())

    @mock.patch.object(terminal_service, "OUTPUT_LIMIT", 4)
    def test_truncation_drains_unterminated_output_and_keeps_session(self):
        async def exercise():
            windows = sys.platform == "win32"
            width = terminal_service.READ_BYTES + 1
            command = (
                f"$saved = 'kept'; [Console]::Write(('0' * {width})); cmd /c exit 7"
                if windows else f"saved=kept; printf '%0{width}d' 0; (exit 7)"
            )
            service = TerminalService()
            try:
                result = await service.run_command(command, timeout=30 if windows else 5)
                self.assertFalse(result.success)
                self.assertEqual(result.return_code, 7)
                self.assertEqual(result.output, "00")
                self.assertEqual(result.output_tail, "00")
                self.assertTrue(result.output_truncated)
                next_result = await service.run_command("echo $saved", timeout=30 if windows else 5)
                self.assertEqual(next_result.output, "kept")
                self.assertFalse(next_result.output_truncated)
            finally:
                service._close_session()
        asyncio.run(exercise())

    def test_exact_output_without_newline_and_persistent_shell(self):
        async def exercise():
            service = TerminalService()
            windows = sys.platform == 'win32'
            cases = [
                ('Write-Host -NoNewline "café ✓"' if windows else "printf 'café ✓'", 'café ✓'),
                ('Write-Output "one"; Write-Output ""; Write-Output "two"' if windows else "printf 'one\\n\\ntwo\\n'", 'one\n\ntwo'),
                ('$noca_test_value = "kept"' if windows else 'noca_test_value=kept', ''),
                ('Write-Output $noca_test_value' if windows else 'printf "$noca_test_value"', 'kept'),
                ('Write-Output recovered' if windows else 'echo recovered', 'recovered'),
            ]
            try:
                for command, expected in cases:
                    with self.subTest(command=command):
                        # Use the normal service budget on Windows CI, where
                        # even an established PowerShell session can be delayed.
                        timeout = 30 if windows else 5
                        result = await service.run_command(command, timeout=timeout)
                        self.assertTrue(result.success, result)
                        self.assertEqual(result.output, expected)
                        self.assertEqual(result.return_code, 0)
            finally:
                service.__del__()
        asyncio.run(exercise())

    def test_timeout_discards_session_and_late_output(self):
        async def exercise():
            service = TerminalService()
            windows = sys.platform == 'win32'
            try:
                ready = await service.run_command('echo ready', timeout=30)
                self.assertTrue(ready.success, ready)
                previous_shell = service._process
                previous_reader = service._reader_thread
                command = ('Start-Sleep -Seconds 1; Write-Output stale' if windows
                           else 'sleep 1; echo stale')
                result = await service.run_command(command, timeout=0.2)
                self.assertFalse(result.success, result)
                self.assertIn('timed out', result.error)
                self.assertIsNone(service._process)
                self.assertFalse(previous_reader.is_alive())
                self.assertIsNotNone(previous_shell.poll())
                recovered = await service.run_command('echo recovered', timeout=30)
                self.assertTrue(recovered.success, recovered)
                self.assertEqual(recovered.output, 'recovered')
                self.assertIsNot(service._process, previous_shell)
                self.assertIsNot(service._reader_thread, previous_reader)
                self.assertTrue(service._reader_thread.is_alive())
            finally:
                service.__del__()
        asyncio.run(exercise())

    def test_exit_status_shell_exit_recovery_and_serialization(self):
        async def exercise():
            service = TerminalService()
            try:
                # Use the normal service budget for all Windows commands,
                # including commands in a recovered PowerShell session.
                command_timeout = 30 if sys.platform == 'win32' else 5
                command = 'cmd /c exit 7' if sys.platform == 'win32' else 'false'
                expected = 7 if sys.platform == 'win32' else 1
                failed = await service.run_command(command, timeout=command_timeout)
                self.assertFalse(failed.success, failed)
                self.assertEqual(failed.return_code, expected, failed)
                exited = await service.run_command('exit 7', timeout=command_timeout)
                self.assertEqual(exited.return_code, 7, exited)
                command = 'Write-Output recovered' if sys.platform == 'win32' else 'echo recovered'
                # Recovery also starts a fresh shell before running commands.
                results = await asyncio.gather(*(service.run_command(command, timeout=command_timeout) for _ in range(2)))
                self.assertTrue(all(result.success and 'recovered' in result.output for result in results), results)
                if sys.platform == 'win32':
                    result = await service.run_command('Write-Output "café ✓"', timeout=command_timeout)
                    self.assertTrue(result.success, result)
                    self.assertEqual(result.output, 'café ✓', result)
                    result = await service.run_command('Get-Item C:\\nonexistent-noca-unit-file', timeout=command_timeout)
                    self.assertFalse(result.success, result)
                    self.assertEqual(result.error, 'Command exited with status 1', result)
            finally:
                service.__del__()
        asyncio.run(exercise())

    @unittest.skipIf(sys.platform == 'win32', 'the bash session is Unix-only')
    def test_per_command_working_directory_is_validated_and_quoted(self):
        async def exercise():
            with tempfile.TemporaryDirectory() as temp_dir:
                root = Path(temp_dir).resolve()
                quoted = root / "it's here"
                quoted.mkdir()
                (root / 'child').mkdir()
                service = TerminalService()
                try:
                    service._working_directory = str(root)
                    missing = await service.run_command('pwd', timeout=5, working_directory=str(root / 'missing'))
                    self.assertFalse(missing.success)
                    self.assertIn('does not exist', missing.error)
                    self.assertEqual(service._working_directory, str(root))

                    result = await service.run_command('pwd', timeout=5, working_directory=str(quoted))
                    self.assertEqual(result.output, str(quoted))
                    result = await service.run_command('pwd', timeout=5, working_directory='../child')
                    self.assertEqual(result.output, str(root / 'child'))
                    self.assertEqual(service._working_directory, str(root / 'child'))

                    # A cd inside a command moves the session, so relative paths follow it.
                    result = await service.run_command(f'cd {shlex.quote(str(root))}', timeout=5)
                    self.assertEqual(result.working_directory, str(root))
                    result = await service.run_command('pwd', timeout=5, working_directory='child')
                    self.assertEqual(result.output, str(root / 'child'))

                    with mock.patch.dict('os.environ', {'HOME': str(root)}):
                        result = await service.run_command('pwd', timeout=5, working_directory='~/child')
                    self.assertEqual(result.output, str(root / 'child'))

                    # Setting the session directory moves the shell before its next command.
                    self.assertTrue(service.set_working_directory(str(quoted)))
                    result = await service.run_command('pwd', timeout=5)
                    self.assertEqual(result.output, str(quoted))
                    self.assertEqual(result.working_directory, str(quoted))
                    await service.run_command('cd child-of-nothing 2>/dev/null; true', timeout=5)
                    result = await service.run_command('pwd', timeout=5, working_directory=str(root / 'child'))
                    self.assertEqual(result.output, str(root / 'child'))

                    locked = root / 'locked'
                    locked.mkdir(mode=0o600)
                    if os.geteuid() != 0:  # root may enter any directory
                        refused = await service.run_command('pwd', timeout=5, working_directory=str(locked))
                        self.assertFalse(refused.success)
                        self.assertIn('not accessible', refused.error)
                        self.assertEqual(service._working_directory, str(root / 'child'))
                finally:
                    service.__del__()
        asyncio.run(exercise())

    @unittest.skipIf(sys.platform == 'win32', 'the bash session is Unix-only')
    def test_session_restart_survives_a_removed_working_directory(self):
        async def exercise():
            service = TerminalService()
            try:
                with tempfile.TemporaryDirectory() as temp_dir:
                    await service.run_command('true', timeout=5, working_directory=temp_dir)
                # The directory is gone; a restart (after a timeout here) must still work.
                timed_out = await service.run_command('sleep 1', timeout=0.2)
                self.assertFalse(timed_out.success)
                result = await service.run_command('echo alive', timeout=10)
                self.assertTrue(result.success, result)
                self.assertEqual(result.output, 'alive')
                self.assertEqual(service._working_directory, str(Path.home()))
            finally:
                service.__del__()
        asyncio.run(exercise())

    @unittest.skipIf(sys.platform == 'win32', 'the bash session is Unix-only')
    def test_frozen_shell_gets_the_hosts_library_path(self):
        bundle_env = {
            'LD_LIBRARY_PATH': '/tmp/_MEIbundle',
            'LD_LIBRARY_PATH_ORIG': '/opt/host-lib',
            '_PYI_APPLICATION_HOME_DIR': '/tmp/_MEIbundle',
        }

        async def exercise():
            with mock.patch.dict('os.environ', bundle_env), \
                    mock.patch.object(sys, 'frozen', True, create=True):
                service = TerminalService()
            try:
                result = await service.run_command(
                    'printf "%s|%s" "$LD_LIBRARY_PATH" "${_PYI_APPLICATION_HOME_DIR-unset}"', timeout=5)
                self.assertEqual(result.output, '/opt/host-lib|unset')
            finally:
                service.__del__()
        asyncio.run(exercise())


class TerminalOutputRouteTests(unittest.TestCase):
    def test_polling_a_validated_response_does_not_reencode_its_output(self):
        with mock.patch.object(schemas, "OUTPUT_LIMIT", 12):
            text = "✓" * 4
            result = schemas.TerminalResponse(output=text)
            with mock.patch.object(schemas, "utf8_size", wraps=schemas.utf8_size) as size:
                self.assertIs(schemas.TerminalResponse.model_validate(result), result)
                size.assert_not_called()

    def test_response_schema_limits_utf8_bytes(self):
        with mock.patch.object(schemas, "OUTPUT_LIMIT", 4):
            self.assertEqual(schemas.TerminalResponse(output="éé").output, "éé")
            with self.assertRaises(ValidationError):
                schemas.TerminalResponse(output="ééx")
            with self.assertRaises(ValidationError):
                schemas.TerminalResponse(output="é", output_tail="éx", output_truncated=True)

    @mock.patch.object(terminal_service, "OUTPUT_LIMIT", 4)
    def test_async_and_latest_output_preserve_flag_and_file_read_refuses_partial_text(self):
        service = TerminalService()
        self.addCleanup(service._close_session)
        # Mount the real routes with this test's service instead of a global shell.
        lifespan = mock.Mock(get_terminal_service=lambda: service)
        with mock.patch.dict(sys.modules, {
            "models.schemas": schemas, "core.lifespan": lifespan,
        }):
            from terminal_controller.api import command_routes, file_routes, operation_routes

        app = FastAPI()
        for module in (command_routes, operation_routes, file_routes):
            app.include_router(module.router)
        with TestClient(app) as client, tempfile.TemporaryDirectory() as temp:
            command = "Write-Output abcde" if sys.platform == "win32" else "echo abcde"
            started = client.post("/command/execute-async", json={"command": command})
            operation_id = started.json()["operation_id"]
            deadline = time.monotonic() + 30
            while True:
                status = client.get(f"/operation/{operation_id}").json()
                if status["result"] is not None:
                    break
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
            self.assertEqual(status["status"], "completed")
            for result in (status["result"], client.post("/operation/output").json()):
                self.assertEqual(result["output"], "ab")
                self.assertEqual(result["output_tail"], "de")
                self.assertTrue(result["output_truncated"])
            path = Path(temp) / "test.txt"
            path.write_bytes(b"abcde")
            response = client.post("/file/read", json={"path": str(path)})
            self.assertEqual(response.status_code, 413)
            self.assertIn("limit", response.json()["detail"])
            self.assertNotIn("output", response.json())


if __name__ == "__main__":
    unittest.main()
