import os
import hashlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from http_auth import install_bearer_auth_openapi, require_service_auth
except ModuleNotFoundError as exc:
    if exc.name == "fastapi":
        FASTAPI_AVAILABLE = False
    else:
        raise
else:
    FASTAPI_AVAILABLE = True


def auth_test_app():
    app = FastAPI()
    app.middleware("http")(require_service_auth)
    install_bearer_auth_openapi(app)

    @app.get("/health")
    def health():
        return {"status": "healthy"}

    return app


@unittest.skipUnless(FASTAPI_AVAILABLE, "fastapi is not installed")
class ServiceAuthTests(unittest.TestCase):
    def test_verifier_authentication_and_strict_rejection_of_legacy_tokens(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "verifiers"
            marker = "synthetic-verifier-token"
            path.write_text("sha256:" + hashlib.sha256(marker.encode()).hexdigest() + "\n")
            with patch.dict(os.environ, {"NOCA_SERVICE_AUTH_TOKEN_FILE": str(path), "NOCA_SERVICE_CREDENTIAL_FORMAT": "sha256-v1"}, clear=True):
                client = TestClient(auth_test_app())
                self.assertEqual(client.get("/health", headers={"Authorization": "Bearer " + marker}).status_code, 200)
                self.assertEqual(client.get("/health", headers={"Authorization": "Bearer wrong"}).status_code, 403)
                self.assertNotIn(marker, path.read_text())
                path.write_text(marker + "\n")
                self.assertEqual(client.get("/health", headers={"Authorization": "Bearer " + marker}).status_code, 403)

    def test_fails_closed_without_token_file(self):
        with patch.dict(os.environ, {}, clear=True):
            response = TestClient(auth_test_app()).get("/health")

        self.assertEqual(response.status_code, 503)

    def test_docs_are_public_by_default(self):
        with patch.dict(os.environ, {}, clear=True):
            client = TestClient(auth_test_app())

            self.assertEqual(client.get("/docs").status_code, 200)
            self.assertEqual(client.get("/openapi.json").status_code, 200)
            self.assertEqual(client.get("/health").status_code, 503)

    def test_docs_exemption_matches_routes_under_a_root_path(self):
        with patch.dict(os.environ, {}, clear=True):
            client = TestClient(auth_test_app(), root_path="/controller")
            self.assertEqual(client.get("/controller/docs").status_code, 200)
            self.assertEqual(client.get("/controller/health").status_code, 503)

    def test_host_header_cannot_make_controller_operations_public(self):
        # Run the real applications separately because they use local top-level imports.
        script = """
import sys
from fastapi.testclient import TestClient
from main import app

client = TestClient(app)
route = sys.argv[1]
# An empty body keeps the test from executing a command or a browser action.
denied = client.post(route, json={}, headers={"Host": "testserver/docs?"})
assert denied.status_code == 401, denied.text
assert denied.json() == {"detail": "missing bearer authorization"}
assert client.get("/docs").status_code == 200
assert client.get("/health", headers={"Authorization": "Bearer synthetic-token"}).status_code == 200
"""
        controllers = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            token_file = Path(tmp) / "service-auth-token"
            token_file.write_text("synthetic-token\n", encoding="utf-8")
            env = {
                **os.environ,
                "PYTHONPATH": str(controllers),
                "NOCA_SERVICE_AUTH_TOKEN_FILE": str(token_file),
                "NOCA_SERVICE_AUTH_PUBLIC_DOCS": "true",
                "NOCA_SERVICE_CREDENTIAL_FORMAT": "",
            }
            for name, route in (
                ("terminal_controller", "/command/execute"),
                ("browser_controller", "/interaction/click_element"),
            ):
                with self.subTest(controller=name):
                    result = subprocess.run(
                        [sys.executable, "-c", script, route],
                        cwd=controllers / name,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_docs_can_be_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            token_file = Path(tmp) / "service-auth-token"
            token_file.write_text("secret-token\n", encoding="utf-8")
            with patch.dict(
                os.environ,
                {
                    "NOCA_SERVICE_AUTH_TOKEN_FILE": str(token_file),
                    "NOCA_SERVICE_AUTH_PUBLIC_DOCS": "0",
                },
                clear=True,
            ):
                client = TestClient(auth_test_app())

                self.assertEqual(client.get("/docs").status_code, 401)
                self.assertEqual(client.get("/openapi.json").status_code, 401)

    def test_rejects_missing_and_wrong_bearer(self):
        with tempfile.TemporaryDirectory() as tmp:
            token_file = Path(tmp) / "service-auth-token"
            token_file.write_text("secret-token\n", encoding="utf-8")
            with patch.dict(
                os.environ,
                {"NOCA_SERVICE_AUTH_TOKEN_FILE": str(token_file)},
                clear=True,
            ):
                client = TestClient(auth_test_app())
                self.assertEqual(client.get("/health").status_code, 401)
                self.assertEqual(
                    client.get(
                        "/health", headers={"Authorization": "Bearer wrong"}
                    ).status_code,
                    403,
                )

    def test_accepts_configured_bearer(self):
        with tempfile.TemporaryDirectory() as tmp:
            token_file = Path(tmp) / "service-auth-token"
            token_file.write_text("\nsecret-token\n", encoding="utf-8")
            with patch.dict(
                os.environ,
                {"NOCA_SERVICE_AUTH_TOKEN_FILE": str(token_file)},
                clear=True,
            ):
                response = TestClient(auth_test_app()).get(
                    "/health", headers={"Authorization": "Bearer secret-token"}
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "healthy"})

    def test_docs_can_be_public_when_explicitly_enabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            token_file = Path(tmp) / "service-auth-token"
            token_file.write_text("secret-token\n", encoding="utf-8")
            with patch.dict(
                os.environ,
                {
                    "NOCA_SERVICE_AUTH_TOKEN_FILE": str(token_file),
                    "NOCA_SERVICE_AUTH_PUBLIC_DOCS": "1",
                },
                clear=True,
            ):
                client = TestClient(auth_test_app())

                self.assertEqual(client.get("/docs").status_code, 200)
                self.assertEqual(client.get("/openapi.json").status_code, 200)
                self.assertEqual(client.get("/health").status_code, 401)

    def test_openapi_includes_bearer_security_scheme(self):
        with tempfile.TemporaryDirectory() as tmp:
            token_file = Path(tmp) / "service-auth-token"
            token_file.write_text("secret-token\n", encoding="utf-8")
            with patch.dict(
                os.environ,
                {
                    "NOCA_SERVICE_AUTH_TOKEN_FILE": str(token_file),
                    "NOCA_SERVICE_AUTH_PUBLIC_DOCS": "1",
                },
                clear=True,
            ):
                response = TestClient(auth_test_app()).get("/openapi.json")

        security_schemes = response.json()["components"]["securitySchemes"]
        self.assertEqual(
            security_schemes["LuminaServiceBearerAuth"]["scheme"],
            "bearer",
        )


if __name__ == "__main__":
    unittest.main()
