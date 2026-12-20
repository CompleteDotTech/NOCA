# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Per-model adjustments to how tools are presented, without changing validation."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import json

from pydantic_ai.capabilities import AbstractCapability


def needs_flat_actions(model_name: str) -> bool:
    """Gemini behind an OpenAI-compatible gateway drops large unions inside arrays,
    so it never sees the action types and sends strings instead of objects."""
    return "gemini" in model_name.lower()


def _merge(forms: list[dict]) -> dict:
    """One property schema accepting what any action variant accepts for it."""
    unique = list({json.dumps(f, sort_keys=True): f for f in forms}.values())
    if len(unique) == 1:
        return unique[0]
    if all(f.get("type") in ("integer", "number") for f in unique):
        merged = {k: v for k, v in unique[0].items() if k not in ("default", "minimum", "maximum")}
        if all("minimum" in f for f in unique):
            merged["minimum"] = min(f["minimum"] for f in unique)
        if all("maximum" in f for f in unique):
            merged["maximum"] = max(f["maximum"] for f in unique)
        return merged
    options = []
    for form in unique:
        for option in form.get("anyOf", [form]):
            if option not in options:
                options.append({k: v for k, v in option.items() if k not in ("title", "default")})
    return {"anyOf": options}


def flatten_actions(schema: dict) -> dict:
    """Present computer_action's actions as one object type keyed by `action`.

    The discriminated union is unchanged for validation, which still applies each
    action's exact fields and limits; only the advertised schema is flattened.
    """
    items = schema.get("properties", {}).get("actions", {}).get("items", {})
    variants = items.get("oneOf") or items.get("anyOf")
    if not variants:
        return schema
    defs = schema.get("$defs", {})
    resolve = lambda s: defs[s["$ref"].rsplit("/", 1)[-1]] if "$ref" in s else s
    kinds, fields, usage = [], {}, []
    for variant in map(resolve, variants):
        names = []
        for name, prop in variant.get("properties", {}).items():
            if name == "action":
                values = prop.get("enum") or ([prop["const"]] if "const" in prop else [])
                kinds += values
                label = "/".join(values)
                continue
            fields.setdefault(name, []).append(prop)
            names.append(name + ("*" if name in variant.get("required", ()) else ""))
        usage.append(f"{label}: {', '.join(names) or 'no fields'}")
    flattened = deepcopy(schema)
    flattened["properties"]["actions"]["items"] = {
        "type": "object",
        "properties": {"action": {"type": "string", "enum": list(dict.fromkeys(kinds))},
                       **{name: _merge(forms) for name, forms in fields.items()}},
        "required": ["action"],
        "description": "One action object. Include only the fields its action uses "
                       "(* = required): " + "; ".join(usage),
    }
    return flattened


# Vertex rejects tool schemas with length limits nested in this one (HTTP 400).
_UNSUPPORTED = {"minLength", "maxLength", "minItems", "maxItems"}


def without_length_limits(schema):
    """Drop length limits from the advertised schema; validation still enforces them."""
    if isinstance(schema, dict):
        return {k: without_length_limits(v) for k, v in schema.items() if k not in _UNSUPPORTED}
    if isinstance(schema, list):
        return [without_length_limits(v) for v in schema]
    return schema


class FlatActionSchema(AbstractCapability):
    async def prepare_tools(self, ctx, tool_defs):
        prepared = []
        for tool in tool_defs:
            if tool.name == "computer_action":
                schema = flatten_actions(tool.parameters_json_schema)
            elif tool.name.startswith("jev_"):
                # Preserve nested constraints for local validation while advertising
                # only the subset accepted by Gemini's OpenAI-compatible gateway.
                schema = tool.parameters_json_schema
            else:
                prepared.append(tool)
                continue
            prepared.append(replace(tool, parameters_json_schema=without_length_limits(schema)))
        return prepared

    async def before_tool_validate(self, ctx, *, call, tool_def, args):
        if call.tool_name != "computer_action":
            return args
        decoded = json.loads(args) if isinstance(args, str) else args
        if not isinstance(decoded, dict) or not isinstance(decoded.get("actions"), list):
            return args
        actions = []
        for action in decoded["actions"]:
            if isinstance(action, str):
                try:
                    action = json.loads(action)
                except ValueError:
                    pass  # Validation reports it.
            if isinstance(action, dict):
                # Flattened fields a model fills with null are not part of that action.
                action = {k: v for k, v in action.items() if v is not None}
            actions.append(action)
        return {**decoded, "actions": actions}
