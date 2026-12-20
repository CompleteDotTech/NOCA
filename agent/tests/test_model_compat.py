# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Gemini sees computer_action's actions as one flat object; validation is unchanged."""
import asyncio
import json
import unittest
from types import SimpleNamespace

from pydantic import TypeAdapter
from pydantic_ai.tools import ToolDefinition

from noca_agent.interaction_models import Action
from noca_agent.model_compat import FlatActionSchema, flatten_actions, needs_flat_actions


def computer_action_schema():
    actions = TypeAdapter(list[Action]).json_schema()
    return {"type": "object", "$defs": actions.pop("$defs"),
            "properties": {"state_id": {"type": "string"}, "actions": actions}, "required": ["state_id", "actions"]}


class FlatActionTests(unittest.TestCase):
    def test_only_gemini_models_get_the_flat_schema(self):
        for name in ("gcp/google/gemini-3.8-flash", "Gemini-Pro"):
            self.assertTrue(needs_flat_actions(name))
        for name in ("openai/openai/gpt-6-astra", "azure/anthropic/claude-opus-5"):
            self.assertFalse(needs_flat_actions(name))

    def test_jev_limits_stay_in_local_schema_only(self):
        schema = {"type": "object", "properties": {
            "items": {"type": "array", "minItems": 1, "maxItems": 8,
                      "items": {"type": "string", "minLength": 1, "maxLength": 300}},
        }}
        advisory = ToolDefinition(name="jev_check_evidence", parameters_json_schema=schema)
        unrelated = ToolDefinition(name="other", parameters_json_schema=schema)
        presented, unchanged = asyncio.run(FlatActionSchema().prepare_tools(None, [advisory, unrelated]))
        self.assertIs(unchanged, unrelated)
        self.assertEqual(advisory.parameters_json_schema["properties"]["items"]["maxItems"], 8)
        self.assertEqual(presented.parameters_json_schema["properties"]["items"],
                         {"type": "array", "items": {"type": "string"}})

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


if __name__ == "__main__":
    unittest.main()
