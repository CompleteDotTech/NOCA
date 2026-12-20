# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import math
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from pydantic import ValidationError
from pydantic_ai import ModelRetry, Tool

from noca_agent.jev_alerts import tools


def answer(value):
    return {'type': 'noul', 'noul': value}


class AlertTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ctx = SimpleNamespace(
            artifact_index=Mock(side_effect=lambda _, index: 1 if index is None else index),
            image=Mock(return_value=b'png'), ask=AsyncMock(), threshold=0.9,
        )
        self.detect, = tools(self.ctx)

    async def test_batched_assessment_and_thresholds(self):
        self.ctx.ask.return_value = {
            'error': answer(0.99), 'dialog': answer(0.05), 'unexpected_state': answer(0.5),
        }
        result = await self.detect('obs-1', 2, 'Settings page')
        self.assertEqual(result, {'source_observation': 'obs-1', 'source_artifact_index': 2,
                                  'error': 'detected', 'dialog': 'not_detected',
                                  'unexpected_state': 'uncertain'})
        self.ctx.artifact_index.assert_called_once_with('obs-1', 2)
        self.ctx.image.assert_called_once_with('obs-1', 2)
        args, kwargs = self.ctx.ask.call_args
        self.assertEqual(args[0], {'expected_state': 'Settings page'})
        self.assertEqual(set(args[1]), {'error', 'dialog', 'unexpected_state'})
        self.assertEqual(kwargs['images'], {'screen': b'png'})

    async def test_optional_state_and_unavailable_provider(self):
        self.ctx.ask.return_value = None
        result = await self.detect('obs-2')
        self.assertEqual((result['error'], result['dialog'], result['unexpected_state']),
                         ('uncertain', 'uncertain', 'not_checked'))
        self.assertEqual(result['source_artifact_index'], 1)
        self.assertEqual(set(self.ctx.ask.call_args.args[1]), {'error', 'dialog'})
        self.ctx.artifact_index.assert_called_once_with('obs-2', None)
        self.ctx.image.assert_called_once_with('obs-2', 1)

    async def test_invalid_input_and_missing_observation(self):
        for args in [('',), ('x' * 201,), ('id', -1), ('id', True), ('id', None, ''),
                     ('id', None, 'x' * 501), ('id', None, 7)]:
            with self.subTest(args=args), self.assertRaises(ModelRetry):
                await self.detect(*args)
        self.ctx.artifact_index.side_effect = ModelRetry('missing')
        with self.assertRaises(ModelRetry):
            await self.detect('missing')
        self.ctx.image.assert_not_called()
        self.ctx.ask.assert_not_awaited()

    async def test_boundary_and_uncertainty(self):
        self.ctx.ask.return_value = {
            'error': answer(0.9), 'dialog': answer(0.1), 'unexpected_state': answer(0.11),
        }
        result = await self.detect('obs-1', expected_state='Settings page')
        self.assertEqual(result['error'], 'detected')
        self.assertEqual(result['dialog'], 'not_detected')
        self.assertEqual(result['unexpected_state'], 'uncertain')

    async def test_custom_thresholds_preserve_exact_negative_boundary(self):
        for threshold, boundary, above in ((0.67, 0.33, math.nextafter(0.33, 1)), (1.0, 0, 1e-18)):
            with self.subTest(threshold=threshold):
                self.ctx.threshold = threshold
                self.ctx.ask.return_value = {'error': answer(boundary), 'dialog': answer(above)}
                result = await self.detect('obs-1')
                self.assertEqual(result['error'], 'not_detected')
                self.assertEqual(result['dialog'], 'uncertain')

    def test_tool_schema_rejects_coerced_artifact_indices(self):
        validator = Tool(self.detect).function_schema.validator
        for index in (True, 1.0, '1'):
            with self.subTest(index=index), self.assertRaises(ValidationError):
                validator.validate_python({'observation_id': 'obs-1', 'artifact_index': index})
        for index in (0, None):
            with self.subTest(index=index):
                args = validator.validate_python({'observation_id': 'obs-1', 'artifact_index': index})
                self.assertEqual(args['artifact_index'], index)


def test_profile_and_approval_registration():
    from types import SimpleNamespace
    from noca_agent.config import load_settings
    from noca_agent.executor import NON_EVIDENCE_TOOLS, needs_approval, read_only_call
    from noca_agent.jev import JevContext

    expected = {'computer_use': 'jev_detect_alerts', 'browser_use': 'jev_detect_alerts'}
    for enabled in (False, True):
        settings = load_settings(environ={"NOCA_AGENT_JEV__ALERTS": str(enabled)})
        clients = SimpleNamespace(settings=settings)
        hooks = SimpleNamespace(clients=clients, observations=[], check_cancel=None, pause=None)
        for profile in ("computer_use", "browser_use", "terminal_use"):
            registered = [tool.__name__ for tool in JevContext(hooks, profile, None).tools()]
            assert registered == ([expected[profile]] if enabled and profile in expected else [])
    for tool in expected.values():
        assert read_only_call(tool, {})
        assert needs_approval(tool, {}) is False
        assert tool in NON_EVIDENCE_TOOLS
