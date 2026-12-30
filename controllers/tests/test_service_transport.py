import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from service_transport import (
    TLS_CERT_FILE_ENV,
    TLS_KEY_FILE_ENV,
    uvicorn_tls_kwargs,
)


class ServiceTransportTests(unittest.TestCase):
    def test_tls_files_are_required(self):
        with self.assertRaisesRegex(RuntimeError, "are required"):
            uvicorn_tls_kwargs({})
        with self.assertRaisesRegex(RuntimeError, "are required"):
            uvicorn_tls_kwargs({TLS_CERT_FILE_ENV: "/tmp/server.pem"})
        with self.assertRaisesRegex(RuntimeError, "are required"):
            uvicorn_tls_kwargs({TLS_KEY_FILE_ENV: "/tmp/server-key.pem"})

    def test_tls_files_must_exist(self):
        with self.assertRaisesRegex(RuntimeError, TLS_CERT_FILE_ENV):
            uvicorn_tls_kwargs(
                {
                    TLS_CERT_FILE_ENV: "/missing/server.pem",
                    TLS_KEY_FILE_ENV: "/missing/server-key.pem",
                }
            )

    def test_returns_uvicorn_builtin_tls_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            cert_file = Path(tmp) / "server.pem"
            key_file = Path(tmp) / "server-key.pem"
            cert_file.write_text("certificate", encoding="utf-8")
            key_file.write_text("private key", encoding="utf-8")

            self.assertEqual(
                uvicorn_tls_kwargs(
                    {
                        TLS_CERT_FILE_ENV: str(cert_file),
                        TLS_KEY_FILE_ENV: str(key_file),
                    }
                ),
                {
                    "ssl_certfile": str(cert_file),
                    "ssl_keyfile": str(key_file),
                },
            )


    def test_terminal_source_entrypoint_passes_tls_to_uvicorn(self):
        root = Path(__file__).resolve().parents[1]
        script = """
import runpy
from unittest.mock import patch
with patch('uvicorn.run') as run, patch('service_transport.uvicorn_tls_kwargs', return_value={'ssl_certfile':'cert.pem','ssl_keyfile':'key.pem'}):
    runpy.run_path('terminal_controller/run_server.py',run_name='__main__')
    assert run.call_args.kwargs['ssl_certfile']=='cert.pem'
    assert run.call_args.kwargs['ssl_keyfile']=='key.pem'
"""
        result = subprocess.run([sys.executable, '-c', script], cwd=root,
            env={**os.environ, 'PYTHONPATH':str(root)}, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class PackagedListenerTests(unittest.TestCase):
    def run_launcher(self, service, **overrides):
        # Both controllers use top-level "core" imports and cache their settings.
        # Exercise each startup in a fresh process without starting a web server.
        root = Path(__file__).resolve().parents[1]
        controller = root / f"{service}_controller"
        script = """
import json, sys
from pathlib import Path
from unittest.mock import patch
import launcher

sys.frozen = True
sys._MEIPASS = str(Path.cwd())
with patch("uvicorn.run") as run:
    launcher.main()
    run.assert_called_once()
    print(json.dumps(run.call_args.kwargs))
"""
        env = {
            name: value for name, value in os.environ.items()
            if not name.startswith(("BROWSER_", "TERMINAL_", "NOCA_"))
        }
        env["PYTHONPATH"] = os.pathsep.join([str(controller), str(root)])
        with tempfile.TemporaryDirectory() as directory:
            # Simulate browser-use loading a local .env when main is imported.
            # Neither setting may change the listener selected at startup.
            Path(directory, "main.py").write_text(
                'import os\n'
                'os.environ.setdefault("BROWSER_HOST", "127.0.0.2")\n'
                'os.environ.setdefault("BROWSER_PORT", "19999")\n'
                'app = object()\n',
                encoding="utf-8",
            )
            for name in (TLS_CERT_FILE_ENV, TLS_KEY_FILE_ENV):
                Path(directory, name).touch()
                env[name] = name
            env.update(overrides)
            return subprocess.run(
                [sys.executable, "-c", script], cwd=directory, env=env,
                capture_output=True, text=True, timeout=30,
            )

    def test_packaged_listeners_pass_address_and_tls_to_uvicorn(self):
        for service, default in (("browser", 8001), ("terminal", 8002)):
            prefix = service.upper()
            for host, port, env in (
                ("0.0.0.0", default, {}),
                ("::1", default, {f"{prefix}_HOST": "::1"}),
                ("0.0.0.0", 65535, {f"{prefix}_PORT": "65535"}),
                ("127.0.0.1", 18001, {
                    f"{prefix}_HOST": "127.0.0.1", f"{prefix}_PORT": "18001",
                }),
            ):
                with self.subTest(service=service, host=host, port=port):
                    result = self.run_launcher(service, **env)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    args = json.loads(result.stdout)
                    self.assertEqual((args["host"], args["port"]), (host, port))
                    self.assertEqual(args["ssl_certfile"], TLS_CERT_FILE_ENV)
                    self.assertEqual(args["ssl_keyfile"], TLS_KEY_FILE_ENV)
                    log_host = "[::1]" if host == "::1" else host
                    self.assertIn(f"https://{log_host}:{port}", result.stderr)

    def test_invalid_listener_overrides_prevent_startup(self):
        for service in ("browser", "terminal"):
            for field, values in (
                ("HOST", ("", "  ", "\t", " \t ")),
                ("PORT", ("", "invalid", "0", "65536")),
            ):
                variable = f"{service.upper()}_{field}"
                for value in values:
                    with self.subTest(variable=variable, value=value):
                        result = self.run_launcher(service, **{variable: value})
                        self.assertEqual(result.returncode, 1, result.stderr)
                        self.assertIn(f"{variable} must be", result.stderr)


if __name__ == "__main__":
    unittest.main()
