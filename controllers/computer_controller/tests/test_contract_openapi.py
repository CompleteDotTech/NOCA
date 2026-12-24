import unittest
from pathlib import Path

from computer_controller.schema.openapi_app import app
from computer_controller.scripts.generate_openapi import (
    DEFAULT_OUTPUT,
    openapi_bytes,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
SERVICE_ROOT = REPO_ROOT / "computer_controller"


class ContractOpenApiTests(unittest.TestCase):
    def test_snapshot_is_byte_deterministic(self):
        self.assertTrue(DEFAULT_OUTPUT.is_file())
        self.assertEqual(DEFAULT_OUTPUT.read_bytes(), openapi_bytes())

    def test_contract_snapshots_are_checked_out_with_lf_endings(self):
        attributes = (SERVICE_ROOT / ".gitattributes").read_text(
            encoding="utf-8"
        )
        self.assertIn(
            "tests/fixtures/contracts/** text eol=lf",
            attributes.splitlines(),
        )
        self.assertIn(
            "tests/fixtures/legacy/** text eol=lf",
            attributes.splitlines(),
        )
        self.assertNotIn(b"\r\n", DEFAULT_OUTPUT.read_bytes())

        for script in (
            SERVICE_ROOT / "run_service.bat",
            SERVICE_ROOT / "scripts" / "build.bat",
        ):
            contents = script.read_bytes()
            with self.subTest(script=script.name):
                self.assertIn(b"\r\n", contents)
                self.assertNotIn(b"\n", contents.replace(b"\r\n", b""))

    def test_schema_is_openapi_31_bearer_secured_and_phase1_only(self):
        schema = app.openapi()
        self.assertEqual(schema["openapi"], "3.1.0")
        self.assertEqual(
            schema["components"]["securitySchemes"]["BearerAuth"]["scheme"],
            "bearer",
        )
        expected = {
            "/health/live",
            "/health/ready",
            "/accessibility/capabilities",
            "/screenshot/capabilities",
            "/accessibility/diagnostics",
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
        }
        self.assertEqual(set(schema["paths"]), expected)
        for unavailable in (
            "/accessibility/wait",
            "/screenshot/zoom",
            "/screenshot/node-crop",
            "/clipboard/read",
            "/recording/start",
            "/keyboard/keyDown",
            "/keyboard/keyUp",
        ):
            self.assertNotIn(unavailable, schema["paths"])
        for path_item in schema["paths"].values():
            for operation in path_item.values():
                if (
                    not isinstance(operation, dict)
                    or "responses" not in operation
                ):
                    continue
                for status in ("410", "413", "415"):
                    self.assertIn(status, operation["responses"])
        self.assertEqual(
            schema["components"]["schemas"]["InlinePayload"][
                "properties"
            ]["decoded_bytes"]["maximum"],
            100_663_296,
        )

    def test_convenience_confidence_and_artifact_bytes_are_documented(self):
        schema = app.openapi()
        components = schema["components"]["schemas"]
        for name in (
            "KeyboardHotkeyRequest",
            "KeyboardKeyDownUpRequest",
            "KeyboardKeyPressRequest",
            "KeyboardTypeRequest",
            "MouseClickRequest",
            "MouseDragRequest",
            "MouseMoveToRequest",
            "MouseScrollRequest",
        ):
            with self.subTest(component=name):
                confidence = components[name]["properties"]["confidence"]
                self.assertEqual(confidence["minimum"], 0)
                self.assertEqual(confidence["maximum"], 1)

        content = schema["paths"]["/artifacts/{artifact_id}"]["get"][
            "responses"
        ]["200"]["content"]
        self.assertEqual(set(content), {"image/png", "image/jpeg"})
        for media_type, definition in content.items():
            with self.subTest(media_type=media_type):
                self.assertEqual(
                    definition["schema"],
                    {"type": "string", "format": "binary"},
                )

    def test_schema_identity_is_computer_interaction(self):
        self.assertEqual(app.title, "Computer Interaction API")

    def test_reusable_wrapper_components_have_stable_names(self):
        schemas = app.openapi()["components"]["schemas"]
        self.assertTrue(
            {
                "SemanticFieldBoundedText4096",
                "SemanticFieldBoundedText65536",
                "SemanticFieldJsonSafeScalar",
                "SuccessEnvelopeSemanticObserveData",
            }.issubset(schemas)
        )
        self.assertFalse(
            any(
                "FieldInfo" in name or "AfterValidator" in name
                for name in schemas
            )
        )

    def test_verification_schema_discriminates_all_conditions_by_type(self):
        expectation = app.openapi()["components"]["schemas"]["Expectation"]
        condition = expectation["properties"]["all"]["items"]
        discriminator = condition["discriminator"]
        self.assertEqual(discriminator["propertyName"], "type")
        self.assertEqual(
            set(discriminator["mapping"]),
            {
                "text",
                "role",
                "node",
                "state",
                "value",
                "focus",
                "selection",
                "root",
                "region_changed",
                "template",
                "region_stable",
                "url",
                "dom_exists",
                "dom_text",
                "attribute",
                "page_load",
            },
        )
        self.assertEqual(len(condition["oneOf"]), 16)

    def test_every_discriminated_union_requires_its_runtime_tag(self):
        document = app.openapi()
        schemas = document["components"]["schemas"]
        discovered = []

        def visit(value, path=()):
            if isinstance(value, dict):
                discriminator = value.get("discriminator")
                if discriminator:
                    property_name = discriminator["propertyName"]
                    mapping = discriminator["mapping"]
                    self.assertEqual(len(value.get("oneOf", [])), len(mapping), path)
                    self.assertEqual(len(mapping), len(set(mapping.values())), path)
                    for reference in mapping.values():
                        prefix = "#/components/schemas/"
                        self.assertTrue(reference.startswith(prefix), reference)
                        branch = schemas[reference.removeprefix(prefix)]
                        self.assertIn(property_name, branch.get("required", []), reference)
                        self.assertIn(property_name, branch.get("properties", {}), reference)
                    discovered.append(path)
                for key, child in value.items():
                    visit(child, (*path, str(key)))
            elif isinstance(value, list):
                for index, child in enumerate(value):
                    visit(child, (*path, str(index)))

        visit(document)
        self.assertGreaterEqual(len(discovered), 9)


class ContractPackagingTests(unittest.TestCase):
    def test_linux_executable_includes_atspi_python_binding(self):
        spec = (
            SERVICE_ROOT / "packaging" / "computer_controller.spec"
        ).read_text(encoding="utf-8")
        self.assertIn('f"_gi{extension_suffix}"', spec)
        self.assertIn('"gi"', spec)
        self.assertIn('"gi.repository"', spec)
        self.assertIn('GiModuleInfo("Atspi", "2.0")', spec)
        self.assertIn("collect_typelib_data()", spec)
        self.assertIn("pygobject", spec.lower())

    def test_runtime_and_executable_include_canonicalizer_and_contract_package(self):
        requirements = (SERVICE_ROOT / "requirements.txt").read_text(
            encoding="utf-8"
        )
        spec = (
            SERVICE_ROOT / "packaging" / "computer_controller.spec"
        ).read_text(encoding="utf-8")
        self.assertIn("rfc8785==0.1.4", requirements)
        self.assertIn("google-re2==1.1.20251105", requirements)
        self.assertIn("computer_controller", spec)
        self.assertIn("rfc8785", spec)
        self.assertIn('"re2"', spec)
        self.assertIn("name='computer_controller'", spec)
        self.assertIn("uvicorn.protocols.http.h11_impl", spec)
        self.assertNotIn("websockets_impl", spec)
        self.assertNotIn("httptools_impl", spec)
        for legacy_package in (
            "browser_controller",
            "computer_controller.legacy",
            "http_auth",
            "terminal_controller",
        ):
            self.assertIn(f'"{legacy_package}"', spec)

    def test_runtime_uses_only_declared_http_transport(self):
        for path in (
            SERVICE_ROOT / "launcher.py",
            SERVICE_ROOT / "run_server.py",
        ):
            source = path.read_text(encoding="utf-8")
            with self.subTest(path=path.name):
                self.assertIn('http="h11"', source)
                self.assertIn('ws="none"', source)
                self.assertNotIn('ws="websockets"', source)

    def test_ci_runs_contract_tests_on_every_platform(self):
        import yaml
        path = REPO_ROOT.parent / ".github/workflows/ci-controllers.yml"
        pipeline = yaml.safe_load(path.read_text(encoding="utf-8"))
        job = pipeline["jobs"]["test"]
        platforms = {item["platform"] for item in job["strategy"]["matrix"]["include"]}
        self.assertTrue({"windows-amd64", "linux-amd64", "linux-arm64", "macos-arm64"} <= platforms)
        script = "\n".join(step.get("run", "") for step in job["steps"])
        self.assertIn("unittest discover -s computer_controller/tests", script)
        self.assertIn("computer_controller.scripts.generate_openapi --check", script)
        self.assertNotIn("computer_controller.scripts.smoke_scheduler", script)
        self.assertEqual(job["defaults"]["run"]["working-directory"], "controllers")


if __name__ == "__main__":
    unittest.main()
