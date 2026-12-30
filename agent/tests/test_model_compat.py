# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Flat computer_action schemas still use the original action validator."""
import asyncio
from copy import deepcopy
import json
import unittest
from types import SimpleNamespace

from jsonschema import Draft202012Validator
from pydantic import TypeAdapter, ValidationError
from pydantic_ai import Tool
from pydantic_ai.tools import ToolDefinition

from noca_agent.interaction import ComputerInteraction
from noca_agent.interaction_models import Action
from noca_agent.model_compat import (CompactActionSchema, FlatActionSchema, flatten_actions, needs_flat_actions,
                                     without_length_limits)


def computer_action_schema():
    actions = TypeAdapter(list[Action]).json_schema()
    return {"type": "object", "$defs": actions.pop("$defs"),
            "properties": {"state_id": {"type": "string"}, "actions": actions}, "required": ["state_id", "actions"]}


class FlatActionTests(unittest.TestCase):
    def test_gemini_workaround_matches_only_gemini_model_names(self):
        for name in ("gcp/google/gemini-3.8-flash", "Gemini-Pro", "vertex/my-GEMINI-alias"):
            self.assertTrue(needs_flat_actions(name))
        for name in ("openai/openai/gpt-6-astra", "azure/anthropic/claude-opus-5",
                     "vertex/google/gemma-4-31b-it", "vertex/qwen4-35b-a3b"):
            self.assertFalse(needs_flat_actions(name))

    def test_flat_schema_lists_every_action_and_no_union_in_items(self):
        schema = computer_action_schema()
        items = flatten_actions(schema)["properties"]["actions"]["items"]
        variants = schema["properties"]["actions"]["items"]["oneOf"]
        kinds = {k for v in variants for k in
                 (schema["$defs"][v["$ref"].rsplit("/", 1)[-1]]["properties"]["action"].get("enum")
                  or [schema["$defs"][v["$ref"].rsplit("/", 1)[-1]]["properties"]["action"]["const"]])}
        self.assertEqual(set(items["properties"]["action"]["enum"]), kinds)
        self.assertNotIn("oneOf", items)
        self.assertEqual(items["required"], ["action"])
        self.assertIn("click:", items["description"])
        self.assertIn("hotkey: target*", items["description"])  # Required fields are marked.
        # Fields that differ between actions accept every variant's form.
        self.assertIn("anyOf", items["properties"]["target"])
        self.assertNotIn("default", items["properties"]["duration_ms"])
        # The original schema is untouched; validation still uses it.
        self.assertIn("oneOf", schema["properties"]["actions"]["items"])

    def test_arguments_from_the_flat_schema_still_validate_as_exact_actions(self):
        capability = FlatActionSchema()
        call = SimpleNamespace(tool_name="computer_action")
        raw = {"state_id": "s1", "actions": [
            {"action": "click", "target": {"point": {"space": "capture_px", "x": 1, "y": 2}},
             "count": 2, "text": None, "keys": None},
            json.dumps({"action": "hotkey", "keys": ["ctrl", "s"], "target": {"focused": True}})]}
        args = asyncio.run(capability.before_tool_validate(None, call=call, tool_def=None, args=json.dumps(raw)))
        actions = TypeAdapter(list[Action]).validate_python(args["actions"])
        self.assertEqual([type(a).__name__ for a in actions], ["Click", "Hotkey"])
        # Other tools are left alone.
        other = SimpleNamespace(tool_name="computer")
        self.assertEqual(asyncio.run(capability.before_tool_validate(None, call=other, tool_def=None, args=raw)), raw)

    def test_prepare_tools_changes_only_computer_action(self):
        tools = [ToolDefinition(name="computer_action", parameters_json_schema=computer_action_schema()),
                 ToolDefinition(name="computer", parameters_json_schema={"type": "object", "properties": {}})]
        prepared = asyncio.run(FlatActionSchema().prepare_tools(None, tools))
        advertised = prepared[0].parameters_json_schema
        self.assertNotIn("oneOf", advertised["properties"]["actions"]["items"])
        # Vertex rejects nested length limits; validation still enforces them.
        for limit in ("minLength", "maxLength", "minItems", "maxItems"):
            self.assertNotIn(f'"{limit}"', json.dumps(advertised))
        self.assertIn("maxItems", json.dumps(tools[0].parameters_json_schema))
        self.assertIs(prepared[1], tools[1])

    def test_gemini_preserves_explicit_null_only_for_set_value(self):
        tool = Tool(ComputerInteraction(object()).computer_action)
        call = SimpleNamespace(tool_name="computer_action")
        target = {"ref": "@e3"}

        def validate(action):
            args = asyncio.run(FlatActionSchema().before_tool_validate(
                None, call=call, tool_def=tool.tool_def, args={"state_id": "s1", "actions": [action]}))
            return tool.function_schema.validator.validate_python(args)["actions"][0]

        action = {"action": "set_value", "target": target, "value": None, "count": None}
        self.assertIsNone(validate(action).value)
        self.assertIsNone(validate(json.dumps(action)).value)
        self.assertEqual(validate({"action": "click", "target": target, "value": None}).count, 1)
        with self.assertRaises(ValidationError):
            validate({"action": "set_value", "target": target})

    def test_compact_schema_keeps_bounds_and_only_reachable_definitions(self):
        interaction = ComputerInteraction(object())
        tool = Tool(interaction.computer_action)
        original = deepcopy(tool.function_schema.json_schema)
        tools = [tool.tool_def, Tool(interaction.computer).tool_def]
        prepared = asyncio.run(CompactActionSchema().prepare_tools(None, tools))
        self.assertIs(prepared[1], tools[1])
        schema = prepared[0].parameters_json_schema
        Draft202012Validator.check_schema(schema)
        self.assertEqual(set(schema["$defs"]), {
            "ClipboardText", "FocusedTarget", "RefTarget", "PointTarget", "Point", "RegionTarget", "Region"})
        actions = schema["properties"]["actions"]
        self.assertEqual((actions["minItems"], actions["maxItems"]), (1, 20))
        self.assertEqual(actions["items"]["type"], "object")
        self.assertNotIn("oneOf", actions["items"])
        keys = actions["items"]["properties"]["keys"]
        self.assertEqual((keys["minItems"], keys["maxItems"]), (1, 32))
        self.assertEqual((keys["items"]["minLength"], keys["items"]["maxLength"]), (1, 64))
        self.assertEqual(schema["$defs"]["RefTarget"]["properties"]["ref"]["maxLength"], 128)
        self.assertLess(len(json.dumps(schema)), len(json.dumps(original)))
        self.assertEqual(tool.function_schema.json_schema, original)
        gemini = asyncio.run(FlatActionSchema().prepare_tools(None, tools))
        self.assertEqual(gemini[0].parameters_json_schema, without_length_limits(flatten_actions(original)))

    def test_compact_schema_uses_exact_tool_validation(self):
        tool = Tool(ComputerInteraction(object()).computer_action)
        capability = CompactActionSchema()
        prepared, = asyncio.run(capability.prepare_tools(None, [tool.tool_def]))
        advertised = Draft202012Validator(prepared.parameters_json_schema)

        def validate(actions):
            raw = json.dumps({"state_id": "s1", "actions": actions})
            args = asyncio.run(capability.before_tool_validate(
                None, call=SimpleNamespace(tool_name="computer_action"), tool_def=prepared, args=raw))
            self.assertIs(args, raw)
            return tool.function_schema.validator.validate_json(args)["actions"]

        click = {"action": "click", "target": {"point": {"space": "capture_px", "x": 1, "y": 2}}}
        advertised.validate({"state_id": "s1", "actions": [click]})
        self.assertEqual(validate([click])[0].target.point.x, 1)
        self.assertIsNone(validate([{"action": "set_value", "target": {"ref": "@e1"}, "value": None}])[0].value)
        # The flat object cannot require a target for just the actions that need one.
        advertised.validate({"state_id": "s1", "actions": [{"action": "click"}]})
        for invalid in ([], [click] * 21, [json.dumps(click)], [{"action": "click"}], [{**click, "count": 4}],
                        [{**click, "count": None}], [{**click, "text": "extra"}], ["{broken"]):
            with self.subTest(actions=invalid), self.assertRaises(ValidationError):
                validate(invalid)

    def test_invalid_json_reaches_the_tool_validator(self):
        tool = Tool(ComputerInteraction(object()).computer_action)
        call = SimpleNamespace(tool_name="computer_action")
        raw = '{"state_id":"s1","actions":['
        args = dict(call=call, tool_def=tool.tool_def, args=raw)
        for capability in (FlatActionSchema(), CompactActionSchema()):
            result = asyncio.run(capability.before_tool_validate(None, **args))
            self.assertIs(result, raw)
            with self.assertRaises(ValidationError):
                tool.function_schema.validator.validate_json(result)


if __name__ == "__main__":
    unittest.main()
