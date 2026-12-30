# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise the default path through the real SDK, including managed aliases."""

from dataclasses import asdict
import json
from pathlib import Path
import re
import tempfile
import unittest

import httpx2
from pydantic import ValidationError
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import ToolDefinition

from noca_agent.audit import AuditHooks
from noca_agent.clients import ServiceClients
from noca_agent.compatibility import ModelCompatibility, compatibility
from noca_agent.config import ROLES, ModelSettings, Settings, load_settings
from noca_agent.executor import Observation, configured_model, execute_step
from noca_agent.interaction_models import RefTarget
from noca_agent.planner import Plan, create_plan


def entry(identity, **kwargs):
    return ModelSettings(model="noca/general", base_url="https://mock.invalid/v1",
                         profile_model=identity, **kwargs)


class CompatibilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_recommended_configs_match_automatic_selection(self):
        examples = Path(__file__).resolve().parents[1] / "examples" / "models"
        paths = sorted(examples.glob("*.toml"))
        self.assertTrue(paths)
        index = (examples / "README.md").read_text(encoding="utf-8")
        self.assertCountEqual([path.name for path in paths], re.findall(r"\]\(([^)]+\.toml)\)", index))
        defaults = ModelCompatibility()
        for path in paths:
            with self.subTest(example=path.name), tempfile.TemporaryDirectory() as state:
                settings = load_settings(path, environ={}, state_dir=Path(state))
                settings.validate_execution()
                model = settings.models["default"]
                self.assertEqual(path.stem, model.model.rsplit("/", 1)[-1].lower())
                automatic = ModelSettings(model=model.model, base_url=model.base_url)
                expected = compatibility(automatic)
                self.assertNotEqual(expected, defaults)
                # Automatic matching must not hide a missing setting in the example.
                overrides = {key: value for key, value in asdict(expected).items()
                             if key in ModelSettings.model_fields and value != getattr(defaults, key)}
                self.assertEqual(model.model_dump(exclude_unset=True),
                                 {"model": model.model, "base_url": model.base_url, **overrides})
                for role in ROLES:
                    self.assertEqual(settings.compatibility_for(role), expected)
                for planning in (True, False):
                    repair = expected.repair_json_arguments
                    body, _ = await self._request(model, planning=planning, stringified=repair)
                    reference, _ = await self._request(automatic, planning=planning, stringified=repair)
                    self.assertEqual(body, reference)

    def test_role_fallback_and_switching_the_upstream_never_modify_an_alias(self):
        planner = entry("anthropic:claude-opus-5-5")
        general = entry("local:nvidia/Gemma-4-31B-IT-NVFP4")
        settings = Settings(models={"planner": planner, "default": general})
        self.assertEqual(settings.compatibility_for("planner"), ModelCompatibility())
        self.assertEqual(settings.compatibility_for("computer_use").coordinate_scale, 1000)
        self.assertIsNone(general.coordinate_scale)
        for identity in ["openai:gpt-6-luna", "nvidia:openai/openai/gpt-6.2-astra",
                         "local:not-gemma-4-31b-it", "local:unknown", "nvidia:nvidia/zai-org/not-glm-5.3-flash"]:
            general.profile_model = identity
            self.assertEqual(settings.compatibility_for("computer_use"), ModelCompatibility())
        self.assertEqual(general.model, "noca/general")
        self.assertEqual(Settings().compatibility_for("computer_use"), ModelCompatibility())

    def test_release_names_match_across_namespaces_without_changing_routes(self):
        for reference, names in (
            ("z-ai/glm-5.3-flash", ("GLM-5.3-Flash", "zai-org/GLM-5.3-Flash",
                                    "nvidia/zai-org/glm-5.3-flash", "team/models/GlM-5.3-FLASH")),
            ("moonshotai/kimi-k3.1-pro", ("Kimi-K3.1-Pro", "nvidia/moonshotai/Kimi-K3.1-Pro")),
            ("deepseek/deepseek-v4.1-flash-1214", ("deepseek-ai/DeepSeek-V4.1-Flash-1214",
                                                   "DeepSeek-V4.1-Flash-1214")),
            ("nvidia/nemotron-3.5-super-vl", ("lab/Nemotron-3.5-Super-VL",
                                              "nvidia/NVIDIA-Nemotron-3.5-Super-VL-120B-A12B-BF16")),
            ("thinkingmachines/inkling-2-mini", ("team/Inkling-2-Mini",)),
            ("google/gemma-4-31b-it", ("lab/Gemma-4-31B-IT",)),
            ("qwen/qwen4-35b-a3b", ("lab/Qwen4-35B-A3B",)),
            ("qwen/qwen3.5-35b-a3b", ("lab/Qwen3.5-35B-A3B",)),
            ("qwen/qwen3.6-35b-a3b", ("lab/Qwen3.6-35B-A3B",)),
            ("qwen/qwen3.6-27b", ("lab/Qwen3.6-27B",)),
        ):
            expected = compatibility(entry("openai:" + reference))
            self.assertNotEqual(expected, ModelCompatibility())
            for name in names:
                with self.subTest(name=name):
                    direct = ModelSettings(model=name, base_url="http://localhost:8000/v1")
                    managed = entry("local:" + name)
                    self.assertEqual(compatibility(direct), expected)
                    self.assertEqual(compatibility(managed), expected)
                    self.assertEqual(direct.model, name)
                    self.assertEqual(managed.model, "noca/general")

    def test_similar_names_and_routing_aliases_do_not_enable_defaults(self):
        for name in ("lab/my-glm-5.3-flash", "lab/glm-5.3-flash:preview", "lab/deepseeker-v4",
                     "qwen3.8-27b", "lab/Qwen3-8-Flash-Next", "lab/Qwen3.8_flash_next", "lab/Qwen3.8VL",
                     "lab/Qwen30", "lab/Qwen2.5-72b",
                     "team/qwen3.8-flash-next", "GLM-5.3-Flash/gpt-6-luna", "lab/opaque",
                     "https://example.invalid/?id=lab/GLM-5.3-Flash", "unknown:lab/GLM-5.3-Flash"):
            with self.subTest(name=name):
                self.assertEqual(compatibility(entry("local:" + name)), ModelCompatibility())
        for profile in ("anthropic:claude-opus-5-5", "openai:gpt-6-luna", "local:opaque",
                        "unknown:lab/GLM-5.3-Flash"):
            model = ModelSettings(model="lab/GLM-5.3-Flash", profile_model=profile,
                                  base_url="http://host.openshell.internal:8090/v1")
            self.assertEqual(compatibility(model), ModelCompatibility())
        for name in ("Qwen3.8_flash_next", "Qwen-3.8VL", "Qwen3-8_flash-next"):
            direct = ModelSettings(model=name, base_url="http://localhost:8000/v1")
            self.assertEqual(compatibility(direct), ModelCompatibility())
        self.assertFalse(compatibility(entry("local:lab/GLM-5.3-Flash", omit_tool_patterns=False)).omit_tool_patterns)

    def test_other_releases_get_only_conservative_family_defaults(self):
        for name in ("GLM-5.3-FlashX", "glm-5.3-flash-finetune", "GLM-5.4", "Kimi-K3", "Kimi-K2.6",
                     "DeepSeek-V4.1-Flash-1017", "DeepSeek-V4.1-Flash", "deepseek-r1",
                     "Qwen3.5-9B", "qwen3-vl-8b-instruct", "qwen4-27b",
                     "nemotron-3.5-super-vl-preview", "gemma-4-26b-a4b-it"):
            with self.subTest(name=name):
                expected = ModelCompatibility(
                    repair_json_arguments=True,
                    retry_without_patterns=not name.startswith(("nemotron", "gemma")),
                    retry_flat_actions=name.lower().startswith("qwen"),
                )
                self.assertEqual(compatibility(entry("local:lab/" + name)), expected)
                self.assertEqual(compatibility(ModelSettings(model=name, base_url="http://localhost/v1")), expected)
        explicit = entry("local:qwen3.5-9b", flat_actions=False, omit_tool_patterns=False,
                         repair_json_arguments=False)
        self.assertEqual(compatibility(explicit), ModelCompatibility(flat_actions=False))

    def test_qwen35_35b_uses_grid_without_other_release_overrides(self):
        model = entry("openai:qwen/qwen3.5-35b-a3b")
        self.assertEqual(compatibility(model), ModelCompatibility(
            coordinate_scale=1000, repair_json_arguments=True,
            retry_without_patterns=True, retry_flat_actions=True))
        model.coordinate_scale = "pixels"
        self.assertIsNone(compatibility(model).coordinate_scale)
        model.coordinate_scale = 500
        self.assertEqual(compatibility(model).coordinate_scale, 500)
        for name in ("qwen3.5-35b-a3b:tee", "qwen3.5-35b-a3b-fp8", "qwen3.5-35b-a3b/gpt-6-luna"):
            self.assertIsNone(compatibility(entry("local:" + name)).coordinate_scale)

    def test_qwen36_grid_only_applies_to_exact_releases_and_respects_overrides(self):
        for name in ("Qwen3.6-35B-A3B", "Qwen3.6-27B"):
            with self.subTest(name=name):
                model = entry("local:lab/" + name)
                self.assertTrue(compatibility(model).verify_in_place)
                self.assertEqual(compatibility(model).coordinate_scale, 1000)
                self.assertIsNone(model.coordinate_scale)
                model.coordinate_scale = "pixels"
                self.assertIsNone(compatibility(model).coordinate_scale)
                model.coordinate_scale = 500
                self.assertEqual(compatibility(model).coordinate_scale, 500)
        self.assertEqual(compatibility(entry("openai:qwen/qwen3.6-27b")), ModelCompatibility(
            coordinate_scale=1000, verify_in_place=True, repair_json_arguments=True,
            retry_without_patterns=True, retry_flat_actions=True))
        for name in ("qwen3.6-27b:tee", "qwen3.6-27b-preview", "qwen3.6-35b-a3b-fp8", "qwen3.6-flash",
                     "qwen3.8-27b", "qwen4-35b-a3b", "qwen4-35b-a3b-nvfp4", "qwen3.6-27b/gpt-6-luna"):
            with self.subTest(name=name):
                model = entry("local:" + name)
                self.assertFalse(compatibility(model).verify_in_place)
                self.assertIsNone(compatibility(model).coordinate_scale)

    def test_unset_compatibility_options_do_not_appear_in_config(self):
        model = entry("openai:gpt-6-luna")
        options = set(ModelCompatibility.__dataclass_fields__)
        self.assertTrue(options.isdisjoint(model.model_dump(mode="json")))
        model.force_tool_calls = False
        model.coordinate_scale = "pixels"
        saved = model.model_dump(mode="json")
        self.assertIs(saved["force_tool_calls"], False)
        self.assertEqual(saved["coordinate_scale"], "pixels")
        self.assertEqual(ModelSettings.model_validate(saved), model)

    async def test_qwen_flash_next_keeps_default_planner_and_tool_schema(self):
        name = "nvidia/qwen/qwen3.8-flash-next"
        direct = ModelSettings(model=name, base_url="https://inference-api.nvidia.com/v1")
        for model in (direct, entry("nvidia:" + name)):
            with self.subTest(model=model.model):
                self.assertEqual(compatibility(model), ModelCompatibility())
                _, tools = await self._request(model)
                self.assertIn("oneOf", tools["computer_action"]["properties"]["actions"]["items"])
                _, planner = await self._request(model, planning=True)
                self.assertEqual(planner["propose_plan"]["$defs"]["PlanStep"]["required"], ["id"])

    def test_environment_explicit_overrides_and_bounds(self):
        settings = load_settings(environ={
            "NOCA_AGENT_MODELS__DEFAULT__BASE_URL": "http://localhost:8080/v1",
            "NOCA_AGENT_MODELS__DEFAULT__MODEL": "custom",
            "NOCA_AGENT_MODELS__DEFAULT__COORDINATE_SCALE": "1000",
            "NOCA_AGENT_MODELS__DEFAULT__FLAT_ACTIONS": "true",
        })
        self.assertEqual(settings.compatibility_for("computer_use"),
                         ModelCompatibility(coordinate_scale=1000, flat_actions=True))
        self.assertIsNone(compatibility(entry("local:gemma-4-31b-it", coordinate_scale="pixels")).coordinate_scale)
        self.assertFalse(compatibility(entry("local:qwen4-35b-a3b-nvfp4", flat_actions=False)).flat_actions)
        for invalid in [False, True, 0, -1, 1.1, 1_000_001, "automatic"]:
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                entry("local:alias", coordinate_scale=invalid)

    async def test_repair_does_not_change_mcp_authorization(self):
        hooks = AuditHooks()
        hooks.repair_json_arguments = True
        raw = {"items": "[1,2]"}
        call = ToolCallPart("mcp_catalog", raw)
        tool = ToolDefinition(name=call.tool_name, parameters_json_schema={
            "type": "object", "properties": {"items": {"type": "array"}}})
        self.assertIs(await hooks.before_tool_validate(None, call=call, tool_def=tool, args=raw), raw)

    async def _request(self, model, *, planning=False, stringified=False, profile="computer_use",
                       prior_observations=None):
        requests = []

        def provider(request):
            requests.append(json.loads(request.content))
            if planning:
                name = "propose_plan"
                args = {"steps": [{"id": "one", "description": "Check the screen", "profile": "computer_use"}]}
            else:
                name = "terminate"
                args = {"status": "completed", "conclusion": "Finished", "evidence": "[]" if stringified else []}
            message = {"role": "assistant", "content": None, "tool_calls": [
                {"type": "function", "id": "call-1",
                 "function": {"name": name, "arguments": json.dumps(args)}}]}
            return httpx2.Response(200, json={
                "object": "chat.completion", "model": "noca/general", "created": 1, "id": "r1",
                "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls"}]})

        settings = Settings(models={"default": model}, skills={"enabled": False})
        async with configured_model(model, 10, transport=httpx2.MockTransport(provider)) as selected:
            if planning:
                result = await create_plan("Check the screen", settings=settings, request_budget=1, model=selected)
                self.assertIsInstance(result.output, Plan)
            else:
                with tempfile.TemporaryDirectory() as d:
                    async with ServiceClients(settings, transport=httpx2.MockTransport(provider)) as clients:
                        result = await execute_step(step_id="a", instructions="Finish", profile=profile,
                                                    settings=settings, clients=clients, workspace=Path(d),
                                                    prior_observations=prior_observations,
                                                    request_budget=1, approval_required=lambda *a: True, model=selected)
                        self.assertEqual(result.status, "completed", result.error)
        self.assertEqual(len(requests), 1)
        request, = requests
        self.assertEqual(request["model"], model.model)
        return request, {t["function"]["name"]: t["function"]["parameters"] for t in request["tools"]}

    async def test_desktop_verification_guidance_is_scoped_to_qwen36(self):
        prior = {"previous": [Observation("obs-1", "computer_action", "call-1", {})]}
        for name in ("Qwen3.5-35B-A3B", "Qwen3.6-27B", "Qwen3.6-35B-A3B", "Qwen3.8-27B", "Qwen4-35B-A3B",
                     "gpt-6-luna", "claude-opus-5-5", "gemini-3-pro"):
            with self.subTest(name=name):
                model = entry("local:team/" + name)
                enabled = name.startswith("Qwen3.6-")
                plan, tools = await self._request(model, planning=True)
                desktop, _ = await self._request(model, prior_observations=prior)
                plan_text = json.dumps(plan["messages"])
                desktop_text = json.dumps(desktop["messages"])
                steps = tools["propose_plan"]["properties"]["steps"]
                self.assertEqual("For a single desktop change, use one computer_use step" in plan_text, enabled)
                self.assertEqual("One step per distinct goal" in steps.get("description", ""),
                                 name == "Qwen3.6-35B-A3B")
                self.assertEqual("Never repeat a completed action just to verify it" in desktop_text, enabled)
                self.assertEqual("An earlier step already attempted desktop input" in desktop_text, enabled)
        read_only = {"previous": [Observation("obs-1", "computer", "call-1", {})]}
        body, _ = await self._request(entry("local:Qwen3.6-27B"), prior_observations=read_only)
        self.assertNotIn("An earlier step already attempted desktop input", json.dumps(body["messages"]))
        for profile in ("browser_use", "terminal_use"):
            body, _ = await self._request(entry("local:Qwen3.6-27B"), profile=profile, prior_observations=prior)
            self.assertNotIn("Never repeat a completed action just to verify it", json.dumps(body["messages"]))

    async def test_inkling_mini_requires_step_fields_only_for_the_exact_release(self):
        model = entry("local:team/Inkling-2-Mini")
        self.assertEqual(compatibility(model), ModelCompatibility(constrained_planner_schema=True))
        _, tools = await self._request(model, planning=True)
        required = tools["propose_plan"]["$defs"]["PlanStep"]["required"]
        self.assertTrue({"description", "profile"}.issubset(required))
        automatic, _ = await self._request(model)
        model.constrained_planner_schema = False
        self.assertEqual(compatibility(model), ModelCompatibility())
        unchanged, _ = await self._request(model)
        self.assertEqual(automatic, unchanged)
        for name in ("inkling-2-small", "inkling-2-mini-preview", "inkling-2-mini/gpt-6-luna"):
            self.assertEqual(compatibility(entry("openai:" + name)), ModelCompatibility())

    async def test_hosted_pattern_limit_affects_advertisement_only(self):
        for identity in ("openai:moonshotai/kimi-k3.1-pro", "local:deepseek/deepseek-v4.1-flash-1214",
                         "openai:z-ai/glm-5.3-flash", "nvidia:nvidia/zai-org/glm-5.3-flash",
                         "local:lab/GLM-5.3-Flash"):
            for mode in ("native", "tagged_unions"):
                model = entry(identity, schema_compatibility=mode)
                for planning in (True, False):
                    with self.subTest(identity=identity, mode=mode, planning=planning):
                        body, tools = await self._request(model, planning=planning)
                        self.assertEqual(body["tool_choice"], "required")
                        self.assertNotIn('"pattern":', json.dumps(tools))
                        if planning:
                            step = tools["propose_plan"]["$defs"]["PlanStep"]
                            self.assertIn("description", step["required"])
                            self.assertNotIn("skills", step["properties"])
                        else:
                            self.assertEqual(tools["computer_action"]["properties"]["actions"]["maxItems"], 20)
        with self.assertRaises(ValidationError):
            RefTarget(ref="mistyped")
        with self.assertRaises(ValidationError):
            Plan.model_validate({"steps": [{"id": "one", "description": " ", "profile": "computer_use"}]})

    async def test_qwen_flattening_keeps_forced_calls_and_typed_output(self):
        for identity in ("local:Qwen4-35B-A3B-NVFP4", "nvidia:nvidia/qwen/qwen3.6-35b-a3b"):
            request, tools = await self._request(entry(identity), stringified=True)
            self.assertEqual(request["tool_choice"], "required")
            actions = tools["computer_action"]["properties"]["actions"]
            self.assertEqual(actions["items"]["type"], "object")
            self.assertEqual(actions["maxItems"], 20)

    async def test_managed_hub_uses_upstream_identity_and_respects_overrides(self):
        model = ModelSettings(model="noca/general", base_url="http://host.openshell.internal:8090/v1",
                              profile_model="nvidia:nvidia/nvidia/nemotron-3.5-super-vl")
        for override, choice in ((None, "auto"), (True, "required"), (False, "auto")):
            model.force_tool_calls = override
            for planning in (True, False):
                with self.subTest(override=override, planning=planning):
                    request, _ = await self._request(model, planning=planning)
                    self.assertEqual(request["tool_choice"], choice)
                    self.assertIs(request["parallel_tool_calls"], False)
        model.force_tool_calls = None
        model.profile_model = "nvidia:nvidia/nemotron-3.5-super-vl"
        self.assertIsNone(compatibility(model).force_tool_calls)
        model.profile_model = "nvidia:openai/openai/gpt-6.2-astra"
        self.assertEqual(compatibility(model), ModelCompatibility())
        self.assertEqual(model.model, "noca/general")

    async def test_nemotron_and_cloud_use_independent_settings(self):
        hub = ModelSettings(model="nvidia/nvidia/nemotron-3.5-super-vl", base_url="https://inference-api.nvidia.com/v1")
        request, tools = await self._request(hub)
        self.assertEqual(request["tool_choice"], "auto")
        self.assertIs(request["parallel_tool_calls"], False)
        self.assertEqual(tools["zoom_screenshot"]["properties"]["x"]["type"], "number")
        for identity, choice in (("anthropic:claude-opus-5-5", "auto"), ("openai:gpt-6-luna", "required"),
                                 ("nvidia:openai/openai/gpt-6.2-astra", "required"), ("local:opaque", "required")):
            request, tools = await self._request(entry(identity))
            self.assertEqual(request["tool_choice"], choice)
            self.assertNotIn("parallel_tool_calls", request)
            self.assertEqual(tools["zoom_screenshot"]["properties"]["x"]["type"], "integer")
            self.assertIn("oneOf", tools["computer_action"]["properties"]["actions"]["items"])
            self.assertIn("pattern", tools["computer_action"]["$defs"]["RefTarget"]["properties"]["ref"])
            _, planner = await self._request(entry(identity), planning=True)
            self.assertEqual(planner["propose_plan"]["$defs"]["PlanStep"]["required"], ["id"])
