# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import unittest

from pydantic import TypeAdapter, ValidationError
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.tools import ToolDefinition

from noca_agent.argument_repair import decode_json_strings
from noca_agent.audit import AuditHooks
from noca_agent.interaction_models import Action
from test_model_compat import computer_action_schema


class ArgumentRepairTests(unittest.IsolatedAsyncioTestCase):
    async def test_tool_repairs_are_opt_in_preserve_text_and_only_log_paths(self):
        events = []
        hooks = AuditHooks(audit=events.append)
        tool = ToolDefinition(name="computer_action", parameters_json_schema=computer_action_schema())
        text = '{"typed": "sensitive"}'
        action = {"action": "type_text", "target": '{"focused": true}', "text": text}
        raw = json.dumps({"state_id": "s1", "actions": json.dumps([action])})

        async def validate(args):
            call = ToolCallPart("computer_action", args)
            return await hooks.before_tool_validate(None, call=call, tool_def=tool, args=args)

        self.assertIs(await validate(raw), raw)
        hooks.repair_json_arguments = True
        fixed = await validate(raw)
        typed = TypeAdapter(list[Action]).validate_python(fixed["actions"])
        self.assertEqual(typed[0].text, text)
        self.assertTrue(typed[0].target.focused)
        valid = json.dumps(fixed)
        self.assertIs(await validate(valid), valid)
        self.assertEqual([(e["event"], e["paths"]) for e in events],
                         [("tool_args_repaired", ["$.actions", "$.actions[0].target"])])
        self.assertNotIn("sensitive", str(events))
        invalid = await validate({"actions": '[{"action": "click"}]'})
        with self.assertRaises(ValidationError):
            TypeAdapter(list[Action]).validate_python(invalid["actions"])

    def test_invalid_or_conflicting_containers_are_never_split_or_truncated(self):
        schema = {"type": "object", "properties": {"steps": {"type": "array"},
                                                   "requirements": {"type": "array"}}}
        for invalid in ('[], "requirements": ["y"]', '[]}', '[] trailing', '{}', '[{"a":1,"a":2}]',
                        '[NaN]', '[1e999]', '[' * 1500):
            original = {"steps": invalid, "requirements": ["x"]}
            self.assertIs(decode_json_strings(original, schema)[0], original)
        duplicate = '{"steps":"[]","steps":"[{}]"}'
        self.assertIs(decode_json_strings(duplicate, schema)[0], duplicate)

    def test_ambiguous_schema_and_recursive_references_are_left_for_validation(self):
        ref = {"$ref": "#/$defs/Loop"}
        array = {"type": "array"}
        for form in ({}, {"type": "integer"}, {"type": ["string", "array"]},
                     {"anyOf": [array, {"type": "string"}]}, {"oneOf": [array, {}]},
                     {"anyOf": [array, {"$ref": "other#/$defs/Unknown"}]}, ref):
            schema = {"type": "object", "$defs": {"Loop": {"anyOf": [ref, array]}},
                      "properties": {"value": form}}
            self.assertEqual(decode_json_strings({"value": "[]"}, schema), ({"value": "[]"}, []))

    def test_unconstrained_object_keys_do_not_become_audit_paths(self):
        schema = {"type": "object", "properties": {"steps": {"type": "array"}}}
        fixed, paths = decode_json_strings({"sensitive": "[]", "steps": "[]"}, schema)
        self.assertEqual(fixed, {"sensitive": "[]", "steps": []})
        self.assertEqual(paths, ["$.steps"])
