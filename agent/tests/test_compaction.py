# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, UTC, timedelta
from unittest.mock import AsyncMock, patch
from pydantic_ai.usage import RequestUsage

from pydantic_ai.messages import BinaryContent, ModelRequest, ModelResponse, UserPromptPart, ToolCallPart, ToolReturnPart, TextPart, ModelMessagesTypeAdapter, ToolSearchReturnPart, ToolAvailabilityDeltaPart
from noca_agent.compaction import ExecutorCompaction, IMAGE_PLACEHOLDER, MAX_IMAGE_BYTES, MAX_SUMMARY_FAILURES, SUMMARY_PREFIX, image_bytes, archive_lineage, as_plain_conversation, estimated_tokens, read_archive, referenced_archives
from noca_agent.chatgpt_errors import ChatGPTPlanError
from noca_agent.config import Limits, ModelSettings, ConfigurationError
import test_executor as executor


def history(turns=10):
    messages = [ModelRequest(parts=[UserPromptPart('Original objective and constraints')])]
    for i in range(turns):
        messages.extend([ModelResponse(parts=[ToolCallPart('terminal', {'command': 'state'}, str(i))]),
                         ModelRequest(parts=[ToolReturnPart('terminal', 'data' * 2000, str(i))])])
    return messages


def screenshot_history(turns, size):
    """Few tokens but large screenshots, like video frames."""
    messages = [ModelRequest(parts=[UserPromptPart('Original objective and constraints')])]
    for i in range(turns):
        messages.extend([ModelResponse(parts=[ToolCallPart('computer', {'action': 'screenshot'}, str(i))]),
                         ModelRequest(parts=[ToolReturnPart('computer', {'state_id': f's{i}'}, str(i)),
                                             UserPromptPart(['Screenshot:', BinaryContent(b'x' * size, media_type='image/png')])])])
    return messages


class CompactionTests(unittest.IsolatedAsyncioTestCase):
    async def test_discovery_survives_compaction_and_sdk_history_reload(self):
        from pydantic_ai import Agent, Tool
        from pydantic_ai.models.function import FunctionModel
        messages = history()
        messages[1] = ModelResponse(parts=[ToolCallPart("search_tools", {"queries": ["addition"]}, "0")])
        messages[2] = ModelRequest(parts=[ToolSearchReturnPart(tool_name="search_tools", content={"discovered_tools": [{"name": "add"}]}, tool_call_id="0")])
        compacted = await self.compactor.process(None, messages)
        self.assertLess(len(compacted), len(messages))
        self.assertIn("add", [name for message in compacted for part in message.parts
                              if isinstance(part, ToolAvailabilityDeltaPart) for name in part.tools_added])
        async def add(a: int, b: int) -> int:
            return a + b
        def model(messages, info):
            self.assertIn("add", {tool.name for tool in info.function_tools})
            return ModelResponse(parts=[TextPart("done")])
        agent = Agent(FunctionModel(model), tools=[Tool(add, defer_loading=True)])
        restored = ModelMessagesTypeAdapter.validate_json(ModelMessagesTypeAdapter.dump_json(compacted))
        await agent.run(message_history=restored)

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.events, self.calls = [], []
        async def summary(prefix):
            self.calls.append(prefix)
            return 'Saved file; verify it next. Earlier attempts failed; do not repeat blindly.'
        self.compactor = ExecutorCompaction(12000, self.root, summary,
                                            lambda name, **kw: self.events.append((name, kw)))

    async def test_compacts_complete_pairs_and_preserves_recent_history_and_original(self):
        messages = history()
        before = json.dumps([str(m) for m in messages])
        result = await self.compactor.process(None, messages)
        self.assertLess(estimated_tokens(result), 12000)
        self.assertEqual(result[0], messages[0])
        self.assertEqual(result[-2:], messages[-2:])
        self.assertEqual(before, json.dumps([str(m) for m in messages]))
        self.assertEqual(len(list(self.root.glob('context-*.json'))), 1)
        pending = set()
        for message in result:
            for part in message.parts:
                if isinstance(part, ToolCallPart): pending.add(part.tool_call_id)
                if isinstance(part, ToolReturnPart):
                    self.assertIn(part.tool_call_id, pending)
                    pending.remove(part.tool_call_id)
        self.assertFalse(pending)

    async def test_omitted_fact_can_be_recovered_exactly_after_compaction(self):
        messages = history()
        messages[2].parts[0].content += ' Unresolved candidate: receipt-007, amount 123.45; NOT verified.'
        await self.compactor.process(None, messages)
        archive = next(self.root.glob('context-*.json'))
        pages, offset = [], 0
        while True:
            result = read_archive(self.root, archive.name, 2, offset)
            self.assertLessEqual(len(result['content']), 6000)
            pages.append(result['content'])
            if result['next_offset'] is None:
                break
            offset = result['next_offset']
        self.assertIn('receipt-007, amount 123.45; NOT verified.', ''.join(pages))
        self.assertEqual(result['message_count'], len(messages))
        self.assertTrue(result['historical'])

    def test_recall_rejects_paths_symlinks_and_invalid_pages(self):
        from pydantic_ai import ModelRetry
        archive = self.root / ('context-' + 'a' * 32 + '.json')
        archive.write_bytes(ModelMessagesTypeAdapter.dump_json(history(1)))
        for name, index, offset in [(str(archive), 0, 0), ('../' + archive.name, 0, 0),
                                     (archive.name, -1, 0), (archive.name, 3, 0),
                                     (archive.name, 0, -1), (archive.name, 0, 999999)]:
            with self.assertRaises(ModelRetry):
                read_archive(self.root, name, index, offset)
        link = self.root / ('context-' + 'b' * 32 + '.json')
        link.symlink_to(archive)
        with self.assertRaises(ModelRetry):
            read_archive(self.root, link.name)

    def test_recall_does_not_return_binary_payloads(self):
        archive = self.root / ('context-' + 'c' * 32 + '.json')
        archive.write_bytes(ModelMessagesTypeAdapter.dump_json([ModelRequest(parts=[
            UserPromptPart(['evidence obs-123', BinaryContent(data=b'x' * 10000, media_type='image/png')])])]))
        result = read_archive(self.root, archive.name)
        self.assertIn('obs-123', result['content'])
        self.assertIn('omitted from text recall', result['content'])
        self.assertIsNone(result['next_offset'])

    async def test_small_history_does_not_call_summary(self):
        original = history(1)
        self.assertIs(await self.compactor.process(None, original), original)
        self.assertFalse(self.calls)

    async def test_summary_is_older_than_verbatim_recent_state(self):
        messages = history()
        messages[-1].parts[0].content = 'Save completed; selection cleared. Do not save again.'
        async def summary(prefix):
            return 'Save still pending. Selection status uncertain.'
        self.compactor.summarize = summary
        result = await self.compactor.process(None, messages)
        self.assertIn('exchanges following this summary happened later', result[1].parts[0].content)
        self.assertIn('Selection status uncertain', result[1].parts[0].content)
        self.assertEqual(result[-2:], messages[-2:])
        event = next(data for name, data in self.events if name == 'context_compacted')
        self.assertEqual(event['summarized_messages'] + event['retained_messages'], len(messages))
        self.assertEqual(result[2:], messages[event['summarized_messages']:])

    async def test_lower_threshold_summarizes_older_pairs_instead_of_dropping_them(self):
        messages = history()
        messages[-2].usage = RequestUsage(input_tokens=50000, output_tokens=100)
        self.compactor.threshold = 6000
        result = await self.compactor.process(None, messages)
        self.assertLess(estimated_tokens(result), 6000)
        self.assertEqual(result[-2:], messages[-2:])
        self.assertEqual(self.calls[0], messages[:-2])
        self.assertEqual(result[0], messages[0])

    async def test_large_screenshot_is_not_counted_as_base64_text(self):
        messages = [ModelRequest(parts=[UserPromptPart([
            'Current screen', BinaryContent(data=b'x' * 1500000, media_type='image/png')])])]
        self.assertLess(estimated_tokens(messages), 5000)
        self.assertIs(await self.compactor.process(None, messages), messages)
        self.assertFalse(self.calls)

    async def test_provider_usage_anchor_is_invalidated_by_inserted_summary(self):
        now = datetime.now(UTC)
        first = ModelRequest(parts=[UserPromptPart('Goal', timestamp=now - timedelta(seconds=2))])
        response = ModelResponse(parts=[TextPart('Done')], timestamp=now,
                                 usage=RequestUsage(input_tokens=50000, output_tokens=100))
        self.assertGreaterEqual(estimated_tokens([first, response]), 50100)
        summary = ModelRequest(parts=[UserPromptPart('Summary', timestamp=now + timedelta(seconds=1))])
        self.assertLess(estimated_tokens([first, summary, response]), 1000)

    async def test_measured_usage_does_not_reestimate_old_images(self):
        first = ModelRequest(parts=[UserPromptPart([
            'Goal', *[BinaryContent(data=b'image', media_type='image/png') for _ in range(20)]])])
        response = ModelResponse(parts=[ToolCallPart('computer', {}, 'next')],
                                 usage=RequestUsage(input_tokens=20000, output_tokens=100))
        new = ModelRequest(parts=[ToolReturnPart('computer', 'ok', 'next'),
                                  UserPromptPart([BinaryContent(data=b'new', media_type='image/png')])])
        messages = [first, response, new]
        self.assertGreater(estimated_tokens(messages, use_usage=False), 80000)
        self.assertEqual(estimated_tokens(messages),
                         20100 + estimated_tokens([new], use_usage=False))
        self.compactor.threshold = 40000
        self.assertIs(await self.compactor.process(None, messages), messages)
        self.assertFalse(self.calls)

    async def test_pending_approval_is_not_compacted(self):
        messages = history()
        messages.append(ModelResponse(parts=[ToolCallPart('terminal', {'command': 'state'}, 'pending')]))
        self.assertIs(await self.compactor.process(None, messages), messages)
        self.assertFalse(self.calls)

    async def test_large_retained_context_and_large_summary_continue_without_replacement(self):
        messages = history()
        self.compactor.threshold = 1
        self.assertIs(await self.compactor.process(None, messages), messages)
        self.assertFalse(self.calls)
        self.compactor.threshold = 12000
        async def too_large(prefix): return 'x' * 100000
        self.compactor.summarize = too_large
        self.assertIs(await self.compactor.process(None, messages), messages)
        self.assertEqual(len(messages), 21)

    async def test_archive_failure_keeps_history_and_does_not_call_summarizer(self):
        blocker = self.root / 'not-a-directory'
        blocker.write_text('existing file')
        self.compactor.artifacts = blocker
        messages = history()
        self.assertIs(await self.compactor.process(None, messages), messages)
        self.assertFalse(self.calls)
        self.assertEqual(self.events[-1][1]['reason'], 'context_archive_failed')

    async def test_history_stays_identical_between_compactions(self):
        messages = history()
        result = await self.compactor.process(None, messages)
        self.assertLess(estimated_tokens(result), self.compactor.threshold * .65)
        self.assertEqual(self.calls[0], messages[:len(messages) - len(result) + 2])
        archives = list(self.root.glob('context-*.json'))
        serialized = ModelMessagesTypeAdapter.dump_json(result)
        for _ in range(3):
            self.assertIs(await self.compactor.process(None, result), result)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(serialized, ModelMessagesTypeAdapter.dump_json(result))
        self.assertEqual(list(self.root.glob('context-*.json')), archives)

    async def test_growing_history_recompacts_with_prior_handoff_and_original_outputs(self):
        first = await self.compactor.process(None, history())
        next_history = [*first, *history(10)[1:]]
        second = await self.compactor.process(None, next_history)
        self.assertEqual(len(self.calls), 2)
        self.assertIn('Saved file; verify it next.', str(self.calls[1]))
        self.assertIn('data' * 2000, str(self.calls[1]))
        self.assertEqual(second[0], first[0])
        self.assertEqual(second[-2:], next_history[-2:])
        self.assertLess(estimated_tokens(second), self.compactor.threshold * .65)
        self.assertEqual(len(list(self.root.glob('context-*.json'))), 2)

    async def test_large_old_outputs_untouched_below_trigger(self):
        messages = history(20)
        self.compactor.threshold = 700000
        self.assertIs(await self.compactor.process(None, messages), messages)
        self.assertFalse(self.calls)
        self.assertFalse(list(self.root.glob('context-*.json')))


class ThresholdTests(unittest.TestCase):
    def test_fraction_reserves_output_and_explicit_threshold_can_lower_it(self):
        model = ModelSettings(base_url='https://example.test/v1', model='routing/alias',
                              context_window=200000, max_output_tokens=10000)
        self.assertEqual(Limits(context_compaction_fraction=.7).compaction_threshold(model), 133000)
        self.assertEqual(Limits(context_compaction_fraction=.7, context_compaction_tokens=60000)
                         .compaction_threshold(model), 60000)
        self.assertIsNone(Limits().compaction_threshold(model))

    def test_token_only_threshold_does_not_require_output_reserve(self):
        for window in (2048, 4096, 200000):
            with self.subTest(window=window):
                model = ModelSettings(base_url='https://example.test/v1', model='alias',
                                      context_window=window)
                self.assertEqual(Limits(context_compaction_tokens=1000).compaction_threshold(model), 1000)
        model = ModelSettings(base_url='https://example.test/v1', model='alias',
                              context_window=20000, max_output_tokens=10000)
        self.assertEqual(Limits(context_compaction_tokens=8000).compaction_threshold(model), 8000)

    def test_small_fraction_window_uses_explicit_fallback_or_rejects(self):
        model = ModelSettings(base_url='https://example.test/v1', model='alias', context_window=4096)
        with self.assertRaises(ConfigurationError):
            Limits(context_compaction_fraction=.7).compaction_threshold(model)
        self.assertEqual(Limits(context_compaction_fraction=.7, context_compaction_tokens=1000)
                         .compaction_threshold(model), 1000)
        model.max_output_tokens = 1024
        self.assertEqual(Limits(context_compaction_fraction=.5).compaction_threshold(model), 1536)
        self.assertEqual(Limits(context_compaction_fraction=.5, context_compaction_tokens=1000)
                         .compaction_threshold(model), 1000)

    def test_unknown_window_requires_explicit_fallback(self):
        model = ModelSettings(base_url='https://example.test/v1', model='routing/alias')
        with self.assertRaises(ConfigurationError):
            Limits(context_compaction_fraction=.7).compaction_threshold(model)
        self.assertEqual(Limits(context_compaction_fraction=.7, context_compaction_tokens=60000)
                         .compaction_threshold(model), 60000)


class ExecutorCompactionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await executor.ExecutorTests.asyncSetUp(self)
        # These fake models report usage from every stored request's instructions, so a
        # packaged skill catalog in them would push the small thresholds out of reach.
        # Compaction behaviour does not depend on skills.
        self.settings.skills.enabled = False

    run_step = executor.ExecutorTests.run_step
    finish = staticmethod(executor.ExecutorTests.finish)

    async def test_chatgpt_bounds_encoded_history_without_enabling_summaries(self):
        import httpx2
        from noca_agent.executor import configured_model, execute_step

        config = ModelSettings(model="gpt-6.1-sol", api="responses", chatgpt_plan=True,
                               base_url="http://127.0.0.1:18427/p/test/v1")
        self.settings.models["default"] = config
        self.assertIsNone(self.settings.limits.compaction_threshold(config))
        size = 6_600_000
        messages = screenshot_history(3, size)
        self.assertLess(image_bytes(messages), MAX_IMAGE_BYTES)
        self.assertGreater(3 * (size // 3 * 4), 25 << 20)
        lengths, events = [], []

        def provider(request):
            lengths.append(len(request.content))
            output = {"type": "function_call", "name": "terminate", "namespace": "noca",
                      "id": "fc1", "call_id": "finish", "status": "completed",
                      "arguments": json.dumps({"status": "completed", "conclusion": "Read", "evidence": []})}
            return httpx2.Response(200, json={"id": "r1", "object": "response", "created_at": 1,
                                              "model": config.model, "status": "completed", "output": [output]})

        async with configured_model(config, 60, transport=httpx2.MockTransport(provider)) as model:
            result = await execute_step(step_id="s", instructions="Read", profile="computer_use",
                                        settings=self.settings, clients=self.clients, workspace=self.root,
                                        approval_required=lambda *_: False, model=model, history=messages,
                                        audit=events.append)
        self.assertEqual(result.status, 'completed', result.error)
        self.assertEqual(len(lengths), 1)
        self.assertLess(lengths[0], 25 << 20)
        self.assertEqual(image_bytes(result.history), 2 * size)
        self.assertIn(IMAGE_PLACEHOLDER, result.history[2].parts[1].content)
        self.assertEqual(image_bytes(messages), 3 * size)
        self.assertFalse(result.archives)
        self.assertEqual([e["event"] for e in events if e["event"].startswith("context_")],
                         ["context_images_pruned"])

    async def test_below_threshold_history_is_not_rewritten_or_summarized(self):
        self.settings.limits.context_compaction_fraction = .7
        self.settings.model_for('computer_use').context_window = 1000000
        calls, events = [], []
        def model(messages, info):
            self.assertNotIn('Summarize the supplied older execution prefix', info.instructions or '')
            calls.append(1)
            if len(calls) < 9:
                return ModelResponse(parts=[ToolCallPart('computer', {'action': 'screenshot'}, f'shot-{len(calls)}')])
            return self.finish(messages)
        result = await self.run_step(model, profile='computer_use', audit=events.append)
        self.assertEqual(result.status, 'completed', result.error)
        self.assertEqual(result.model_requests, 9)
        self.assertEqual(result.substeps, 9)
        self.assertFalse(any(e['event'] == 'tool_context_compacted' for e in events))
        self.assertFalse(any(e['event'] == 'context_compacted' for e in events))

    async def test_oversized_initial_context_still_executes_without_failed_step(self):
        self.settings.limits.context_compaction_tokens = 20000
        calls, events = [], []
        context = 'Earlier verified task context. ' * 3000
        def model(messages, info):
            self.assertNotIn('Summarize the supplied older execution prefix', info.instructions or '')
            self.assertIn(context, str(messages[0]))
            calls.append(1)
            if len(calls) == 1:
                return ModelResponse(parts=[ToolCallPart('terminal', {'command': 'state'}, 'state')])
            return self.finish(messages)
        result = await self.run_step(model, task_context=context, audit=events.append)
        self.assertEqual(result.status, 'completed', result.error)
        self.assertEqual(result.substeps, 2)
        self.assertEqual(result.model_requests, 2)
        self.assertEqual(len(self.requests), 1)
        self.assertTrue(any(e['event'] == 'context_compaction_skipped' for e in events))

    async def test_executor_can_recall_archived_fact_through_tool(self):
        self.settings.limits.context_compaction_tokens = 100000
        artifacts = self.root / 'artifacts'
        artifacts.mkdir()
        archive = artifacts / ('context-' + 'd' * 32 + '.json')
        archive.write_bytes(ModelMessagesTypeAdapter.dump_json([ModelRequest(parts=[
            UserPromptPart('Receipt 007 is an unresolved candidate, not an excluded transfer.')])]))
        calls = []
        def model(messages, info):
            calls.append(1)
            self.assertIn('recall_context', [tool.name for tool in info.function_tools])
            if len(calls) == 1:
                return ModelResponse(parts=[ToolCallPart('recall_context',
                    {'archive_id': archive.name}, 'recall-1')])
            returns = [p for m in messages for p in m.parts
                       if isinstance(p, ToolReturnPart) and p.tool_name == 'recall_context']
            self.assertIn('unresolved candidate', str(returns[-1].content))
            return self.finish(messages)
        result = await self.run_step(model)
        self.assertEqual(result.status, 'completed', result.error)
        self.assertEqual(result.substeps, 2)
        self.assertEqual(self.requests, [])

    def test_only_compaction_handoffs_reference_archives(self):
        name = 'context-' + 'b' * 32 + '.json'
        messages = [ModelRequest(parts=[UserPromptPart(f'Quoted text: Original trace: {name} (3 messages).')]),
                    ModelResponse(parts=[TextPart(f'Original trace: {name} (3 messages).')])]
        self.assertEqual(referenced_archives(messages, Path('/tmp/a')), [])
        messages.append(ModelRequest(parts=[UserPromptPart(
            f'Historical summary of the older prefix only (secondhand). Original trace: {name} (3 messages).')]))
        self.assertEqual(referenced_archives(messages, Path('/tmp/a')), ['/tmp/a/' + name])

    async def test_compacted_result_records_the_archive_its_history_references(self):
        self.settings.limits.context_compaction_fraction = .4
        self.settings.model_for('terminal_use').context_window = 50000
        self.settings.skills.enabled = False  # See compacting().
        calls = []
        def model(messages, info):
            if 'Summarize the supplied older execution prefix' in (info.instructions or ''):
                return ModelResponse(parts=[TextPart('Earlier tools checked state.')], finish_reason='stop')
            calls.append(1)
            if len(calls) < 10:
                return ModelResponse(parts=[TextPart('old reasoning detail ' * 700),
                    ToolCallPart('terminal', {'command': 'state'}, f'call-{len(calls)}')],
                    usage=RequestUsage(input_tokens=estimated_tokens(messages, use_usage=False), output_tokens=5000))
            return self.finish(messages)
        result = await self.run_step(model)
        self.assertEqual(result.status, 'completed', result.error)
        self.assertTrue(result.archives)
        handoffs = [p.content for m in result.history for p in m.parts
                    if isinstance(p, UserPromptPart) and str(p.content).startswith('Historical summary')]
        for path in result.archives:
            self.assertTrue(Path(path).is_file())
            self.assertTrue(any(Path(path).name in text for text in handoffs))

    async def test_compaction_summary_never_uses_reasoning_effort(self):
        self.settings.limits.context_compaction_fraction = .4
        self.settings.model_for('terminal_use').context_window = 50000
        self.settings.skills.enabled = False  # See compacting().
        calls, summary_settings = [], []
        def model(messages, info):
            if 'Summarize the supplied older execution prefix' in (info.instructions or ''):
                summary_settings.append(dict(info.model_settings or {}))
                return ModelResponse(parts=[TextPart('Earlier tools checked state.')], finish_reason='stop')
            calls.append(1)
            if len(calls) < 10:
                return ModelResponse(parts=[TextPart('old reasoning detail ' * 700),
                    ToolCallPart('terminal', {'command': 'state'}, f'call-{len(calls)}')],
                    usage=RequestUsage(input_tokens=estimated_tokens(messages, use_usage=False), output_tokens=5000))
            return self.finish(messages)
        result = await self.run_step(model)
        self.assertEqual(result.status, 'completed', result.error)
        self.assertTrue(summary_settings)
        for settings in summary_settings:
            self.assertIn('openai_reasoning_effort', settings)
            self.assertIsNone(settings['openai_reasoning_effort'])

    def lineage_model(self, calls, *, turns, summary='Earlier tools checked state.', final=None, pause_at=None):
        """A model whose large turns force a compaction every few predictions."""
        def model(messages, info):
            if 'Summarize the supplied older execution prefix' in (info.instructions or ''):
                return ModelResponse(parts=[TextPart(summary)], finish_reason='stop')
            calls.append(1)
            if final is not None and len(calls) >= turns:
                return final(messages)
            if len(calls) < turns:
                detail = 'Receipt 007 is an unresolved candidate. ' if len(calls) == 1 else ''
                return ModelResponse(parts=[TextPart(detail + 'old reasoning detail ' * 700),
                    ToolCallPart('terminal', {'command': 'run' if len(calls) == pause_at else 'state'},
                                 f'call-{len(calls)}')],
                    usage=RequestUsage(input_tokens=estimated_tokens(messages, use_usage=False), output_tokens=5000))
            return self.finish(messages)
        return model

    def test_plain_conversation_keeps_text_and_images_without_tool_blocks(self):
        from pydantic_ai.messages import RetryPromptPart
        image = BinaryContent(data=b'png-bytes', media_type='image/png')
        history = [
            ModelRequest(parts=[UserPromptPart('Task: fill the sheet')]),
            ModelResponse(parts=[TextPart('Looking first.'), ToolCallPart('computer', {'action': 'screenshot'}, 'c1')]),
            ModelRequest(parts=[ToolReturnPart('computer', {'observation_id': 'obs-1', 'result': 'ok'}, 'c1'),
                                UserPromptPart(['Screenshot:', image])]),
            ModelResponse(parts=[ToolCallPart('computer_action', {'actions': []}, 'c2')]),
            ModelRequest(parts=[RetryPromptPart('actions must not be empty', tool_name='computer_action', tool_call_id='c2')]),
            ModelResponse(parts=[ToolCallPart('search_tools', {'queries': ['addition']}, 'c3')]),
            ModelRequest(parts=[ToolSearchReturnPart(tool_name='search_tools', tool_call_id='c3',
                                                    content={'discovered_tools': [{'name': 'mcp_math_add'}]}),
                                ToolAvailabilityDeltaPart(tools_added=['mcp_math_add'])]),
        ]
        plain = as_plain_conversation(history)
        parts = [part for m in plain for part in m.parts]
        self.assertFalse([p for p in parts if isinstance(p, (ToolCallPart, ToolReturnPart, RetryPromptPart,
                                                            ToolAvailabilityDeltaPart))])
        self.assertEqual([type(m) for m in plain], [type(m) for m in history])  # Roles still alternate.
        flat = json.dumps(ModelMessagesTypeAdapter.dump_python(plain, mode='json'))
        for fact in ('Task: fill the sheet', 'Looking first.', 'Called computer (call c1)', 'obs-1',
                     'Called computer_action (call c2)', 'actions must not be empty',
                     'Result of search_tools (call c3)', 'Tools made available', 'mcp_math_add'):
            self.assertIn(fact, flat)
        self.assertIn(image, plain[2].parts[1].content)  # Screenshots are kept as images.
        self.assertIsInstance(history[1].parts[1], ToolCallPart)  # The original history is unchanged.
        self.assertIsInstance(history[-1].parts[-1], ToolAvailabilityDeltaPart)

    async def test_summarizer_never_receives_tool_blocks(self):
        # Bedrock rejects history with tool calls when no tools are declared, which
        # made every compaction fail there and let long steps overflow the window.
        self.compacting()
        seen = []
        def model(messages, info):
            if 'Summarize the supplied older execution prefix' in (info.instructions or ''):
                seen.append([type(p).__name__ for m in messages for p in m.parts])
                self.assertFalse(info.function_tools)
            return inner(messages, info)
        inner = self.lineage_model([], turns=12)
        events = []
        result = await self.run_step(model, audit=events.append)
        self.assertEqual(result.status, 'completed', result.error)
        self.assertTrue(seen)
        for kinds in seen:
            self.assertFalse({'ToolCallPart', 'ToolReturnPart', 'RetryPromptPart'} & set(kinds), kinds)
        self.assertTrue([e for e in events if e['event'] == 'context_compacted'])

    def compacting(self):
        self.settings.limits.context_compaction_fraction = .4
        self.settings.model_for('terminal_use').context_window = 50000
        # The small test window leaves no room for the skill catalog in the kept request.
        self.settings.skills.enabled = False

    async def test_repeated_compactions_carry_the_complete_archive_lineage(self):
        self.compacting()
        calls, events = [], []
        result = await self.run_step(self.lineage_model(calls, turns=30), audit=events.append)
        self.assertEqual(result.status, 'completed', result.error)
        compacted = [e['history_artifact'] for e in events if e['event'] == 'context_compacted']
        self.assertGreater(len(compacted), 3)
        # Every successful compaction's archive, oldest first, and nothing else.
        self.assertEqual(result.archives, compacted)
        self.assertTrue(all(Path(path).is_file() for path in result.archives))
        handoff = next(p.content for m in result.history for p in m.parts
                       if isinstance(p, UserPromptPart) and str(p.content).startswith('Historical summary'))
        self.assertIn('Archive manifest, oldest first: [' + ', '.join(Path(p).name for p in compacted) + ']', handoff)

    async def test_oldest_archive_is_recalled_directly_from_the_manifest(self):
        self.compacting()
        calls, recalled = [], []
        def recall_oldest(messages):
            handoff = next(p.content for m in messages for p in m.parts
                           if isinstance(p, UserPromptPart) and str(p.content).startswith('Historical summary'))
            if not recalled:
                recalled.append(archive_lineage([ModelRequest(parts=[UserPromptPart(handoff)])])[0])
                return ModelResponse(parts=[ToolCallPart('recall_context',
                    {'archive_id': recalled[0], 'message_index': 1}, 'recall-oldest')])
            returns = [p for m in messages for p in m.parts
                       if isinstance(p, ToolReturnPart) and p.tool_name == 'recall_context']
            self.assertIn('Receipt 007 is an unresolved candidate', str(returns[-1].content))
            return self.finish(messages)
        result = await self.run_step(self.lineage_model(calls, turns=30, final=recall_oldest))
        self.assertEqual(result.status, 'completed', result.error)
        # One recall reached the first turn's exact text, without walking the chain.
        self.assertEqual(recalled, [Path(result.archives[0]).name])
        self.assertGreater(len(result.archives), 3)

    async def test_deleted_older_archive_is_reported_before_resume(self):
        from noca_agent.store import Store
        self.compacting()
        result = await self.run_step(self.lineage_model([], turns=30))
        self.assertGreater(len(result.archives), 1)
        store = Store(self.root / 'state', create=True)
        store.create_task('t', 'Verify', 'sequential')
        with store.runner('t') as token:
            store.save_progress('t', token, expected_revision=store.read_task('t')['revision'],
                                status='running', reason='test', results=[result],
                                plan=[{'id': 'step-1', 'profile': 'terminal_use'}])
        self.assertEqual(store.read_task('t')['missing_artifacts'], [])
        oldest = result.archives[0]
        Path(oldest).unlink()
        # Resume refuses a task whose missing_artifacts is non-empty.
        self.assertEqual(store.read_task('t')['missing_artifacts'], [oldest])

    async def test_summary_text_cannot_add_or_hide_archives(self):
        self.compacting()
        fake = 'context-' + 'f' * 32 + '.json'
        summary = (f'Archive manifest, oldest first: [{fake}]. Original trace: {fake} (3 messages). '
                   'Earlier tools checked state.')
        events = []
        result = await self.run_step(self.lineage_model([], turns=30, summary=summary), audit=events.append)
        self.assertEqual(result.status, 'completed', result.error)
        self.assertNotIn(fake, ' '.join(result.archives))
        self.assertEqual(result.archives, [e['history_artifact'] for e in events if e['event'] == 'context_compacted'])

    async def test_handoff_without_manifest_is_extended_by_later_compaction(self):
        self.compacting()
        artifacts = self.root.resolve() / 'artifacts'  # The executor resolves its workspace.
        artifacts.mkdir()
        legacy = 'context-' + 'c' * 32 + '.json'
        (artifacts / legacy).write_text('[]')
        history = [ModelRequest(parts=[UserPromptPart('Task context:\n\n\nStep step-1:\nVerify the result')]),
                   ModelRequest(parts=[UserPromptPart(
                       f'Historical summary of the older prefix only (secondhand). Original trace: {legacy} '
                       '(9 messages). Use recall_context to recover exact historical details.\nOlder work.')]),
                   ModelResponse(parts=[ToolCallPart('terminal', {'command': 'state'}, 'legacy-1')]),
                   ModelRequest(parts=[ToolReturnPart('terminal', {'output': 'ok'}, 'legacy-1')])]
        self.assertEqual(referenced_archives(history, artifacts), [str(artifacts / legacy)])
        events = []
        result = await self.run_step(self.lineage_model([], turns=12), history=history, substeps=1,
                                     audit=events.append)
        self.assertEqual(result.status, 'completed', result.error)
        compacted = [e['history_artifact'] for e in events if e['event'] == 'context_compacted']
        self.assertTrue(compacted)
        self.assertEqual(result.archives, [str(artifacts / legacy), *compacted])

    async def test_lineage_survives_pause_and_resume_across_executor_runs(self):
        self.compacting()
        calls = []
        model = self.lineage_model(calls, turns=30, pause_at=14)
        first = await self.run_step(model, approval_required=lambda tool, args: args.get('command') == 'run')
        self.assertEqual(first.status, 'awaiting_input', first.error)
        self.assertTrue(first.archives)
        restored = ModelMessagesTypeAdapter.validate_json(ModelMessagesTypeAdapter.dump_json(first.history))
        events = []
        final = await self.run_step(model, history=restored, observations=first.observations,
            substeps=first.substeps, approval_request=first.human_request, audit=events.append,
            approval_decisions={c['call_id']: True for c in first.human_request.approvals})
        self.assertEqual(final.status, 'completed', final.error)
        later = [e['history_artifact'] for e in events if e['event'] == 'context_compacted']
        self.assertTrue(later)
        self.assertEqual(final.archives, [*first.archives, *later])

    @staticmethod
    def handoff_positions(history):
        return [index for index, message in enumerate(history) if isinstance(message, ModelRequest)
                for part in message.parts if isinstance(part, UserPromptPart)
                and str(part.content).startswith(SUMMARY_PREFIX)]

    async def test_resumed_compactions_keep_exactly_one_handoff(self):
        # The SDK merges [task, handoff] into one request when a run resumes; compaction
        # must not carry that stale handoff forward on every later cycle.
        self.compacting()
        calls, summaries, compacted = [], [], []
        pauses = {8, 16, 24, 32}
        def model(messages, info):
            if 'Summarize the supplied older execution prefix' in (info.instructions or ''):
                summaries.append(1)
                return ModelResponse(parts=[TextPart(f'SUMMARY#{len(summaries)}')], finish_reason='stop')
            calls.append(1)
            if len(calls) >= 40:
                return self.finish(messages)
            return ModelResponse(parts=[TextPart('old reasoning detail ' * 700),
                ToolCallPart('terminal', {'command': 'run' if len(calls) in pauses else 'state'}, f'call-{len(calls)}')],
                usage=RequestUsage(input_tokens=estimated_tokens(messages, use_usage=False), output_tokens=5000))
        approval = lambda tool, args: args.get('command') == 'run'
        audit = lambda event: compacted.append(event['history_artifact']) if event['event'] == 'context_compacted' else None
        result = await self.run_step(model, approval_required=approval, audit=audit)
        cycles = 0
        while result.status == 'awaiting_input':
            cycles += 1
            self.assertEqual(len(self.handoff_positions(result.history)), 1)
            restored = ModelMessagesTypeAdapter.validate_json(ModelMessagesTypeAdapter.dump_json(result.history))
            result = await self.run_step(model, history=restored, observations=result.observations,
                substeps=result.substeps, approval_request=result.human_request, approval_required=approval,
                audit=audit, approval_decisions={c['call_id']: True for c in result.human_request.approvals})
        self.assertEqual(result.status, 'completed', result.error)
        self.assertEqual(cycles, 4)
        self.assertEqual(len(self.handoff_positions(result.history)), 1)
        self.assertNotIn(SUMMARY_PREFIX, str(result.history[0]))
        self.assertEqual(result.archives, compacted)
        self.assertGreater(len(compacted), 8)

    def test_pre_manifest_archive_chain_is_recovered_from_archives(self):
        artifacts = self.root / 'artifacts'
        artifacts.mkdir()
        names = ['context-' + c * 32 + '.json' for c in 'abc']
        def handoff(name):
            return ModelRequest(parts=[UserPromptPart(
                f'{SUMMARY_PREFIX} (secondhand). Original trace: {name} (5 messages). Use recall_context.\nSummary.')])
        task = ModelRequest(parts=[UserPromptPart('Task')])
        # Archive a has no handoff; b's saved history names a; c's names b; the live history names c.
        (artifacts / names[0]).write_bytes(ModelMessagesTypeAdapter.dump_json([task]))
        (artifacts / names[1]).write_bytes(ModelMessagesTypeAdapter.dump_json([task, handoff(names[0])]))
        (artifacts / names[2]).write_bytes(ModelMessagesTypeAdapter.dump_json([task, handoff(names[1])]))
        history = [task, handoff(names[2])]
        self.assertEqual(referenced_archives(history, artifacts), [str(artifacts / n) for n in names])
        # A missing link ends the chain there; that archive is still reported.
        (artifacts / names[1]).unlink()
        self.assertEqual(referenced_archives(history, artifacts), [str(artifacts / n) for n in names[1:]])

    async def test_compaction_is_never_reported_and_discarded(self):
        # The prediction is reserved before compaction, so no later check can
        # throw away a compacted history after its summary, archive and event.
        self.compacting()
        for budget in range(3, 10):
            with self.subTest(budget=budget):
                for path in self.root.rglob('context-*.json'):
                    path.unlink()
                events = []
                result = await self.run_step(self.lineage_model([], turns=30), request_budget=budget,
                                             audit=events.append)
                reported = [e['history_artifact'] for e in events if e['event'] == 'context_compacted']
                on_disk = sorted(str(p) for p in self.root.resolve().rglob('context-*.json'))
                self.assertEqual(sorted(reported), on_disk)
                self.assertEqual(result.archives, reported)
                self.assertEqual(bool(reported), bool(self.handoff_positions(result.history)))

    async def test_failed_summaries_leave_no_archives_across_resumes(self):
        self.compacting()
        calls = []
        def model(messages, info):
            if 'Summarize the supplied older execution prefix' in (info.instructions or ''):
                raise RuntimeError('summary service down')
            calls.append(1)
            if len(calls) >= 20:
                return self.finish(messages)
            return ModelResponse(parts=[TextPart('old reasoning detail ' * 700),
                ToolCallPart('terminal', {'command': 'run' if len(calls) in {5, 10, 15} else 'state'}, f'call-{len(calls)}')],
                usage=RequestUsage(input_tokens=estimated_tokens(messages, use_usage=False), output_tokens=5000))
        approval = lambda tool, args: args.get('command') == 'run'
        result = await self.run_step(model, approval_required=approval)
        while result.status == 'awaiting_input':
            result = await self.run_step(model, history=result.history, observations=result.observations,
                substeps=result.substeps, approval_request=result.human_request, approval_required=approval,
                approval_decisions={c['call_id']: True for c in result.human_request.approvals})
        self.assertEqual(result.status, 'completed', result.error)
        self.assertEqual(list(self.root.rglob('context-*.json')), [])

    async def test_compacted_history_requires_explicit_substeps(self):
        self.compacting()
        first = await self.run_step(self.lineage_model([], turns=30, pause_at=14),
                                    approval_required=lambda tool, args: args.get('command') == 'run')
        self.assertTrue(first.archives)
        with self.assertRaisesRegex(ValueError, 'substeps is required'):
            await self.run_step(self.lineage_model([], turns=30), history=first.history,
                                observations=first.observations, approval_request=first.human_request,
                                approval_decisions={c['call_id']: True for c in first.human_request.approvals})

    async def test_real_sdk_compaction_accounting_and_persisted_continuation(self):
        self.settings.limits.context_compaction_fraction = .4
        self.settings.model_for('terminal_use').context_window = 50000
        self.settings.skills.enabled = False  # See compacting().
        calls, summaries, events = [], [], []
        def model(messages, info):
            if 'Summarize the supplied older execution prefix' in (info.instructions or ''):
                self.assertIn('VERIFIED PROGRESS', info.instructions)
                self.assertEqual((info.model_settings or {}).get('max_tokens'),
                                 self.settings.model_for('terminal_use').max_output_tokens)
                summaries.append(1)
                return ModelResponse(parts=[TextPart('Earlier tools checked state; verify the current result.')],
                                     finish_reason='stop')
            calls.append(1)
            if len(calls) < 10:
                return ModelResponse(parts=[TextPart('old reasoning detail ' * 700),
                    ToolCallPart('terminal', {'command': 'state'}, f'call-{len(calls)}')],
                    usage=RequestUsage(input_tokens=estimated_tokens(messages, use_usage=False),
                                       output_tokens=5000))
            return self.finish(messages)
        result = await self.run_step(model, audit=events.append)
        self.assertEqual(result.status, 'completed', result.error)
        self.assertTrue(summaries)
        self.assertEqual(result.substeps, 10)
        self.assertEqual(result.model_requests, 10 + len(summaries))
        self.assertEqual(result.usage.requests, result.model_requests)
        self.assertTrue(any(e['event'] == 'context_compacted' for e in events))
        self.assertTrue(any(e.get('phase') == 'compaction' for e in events))
        self.assertLess(len(result.history), 21)
        self.assertTrue(list(self.root.rglob('context-*.json')))

    async def test_disabled_compaction_after_checkpoint_keeps_archive_recall(self):
        self.settings.limits.context_compaction_tokens = 20000
        calls = []
        def model(messages, info):
            if 'Summarize the supplied older execution prefix' in (info.instructions or ''):
                return ModelResponse(parts=[TextPart('Earlier state checks completed; pending work remains.')])
            calls.append(1)
            return ModelResponse(parts=[TextPart('old reasoning detail ' * 700),
                ToolCallPart('terminal', {'command': 'state'}, f'call-{len(calls)}')],
                usage=RequestUsage(input_tokens=estimated_tokens(messages, use_usage=False), output_tokens=5000))
        first = await self.run_step(model, approval_required=lambda tool, args: len(calls) == 9)
        self.assertEqual(first.status, 'awaiting_input', first.error)
        archives = list(self.root.rglob('context-*.json'))
        self.assertTrue(archives)
        # Filesystem order is arbitrary; recall from the archive holding the original, unsummarized prefix.
        original = next(a for a in archives if 'Historical summary' not in a.read_text())
        restored = ModelMessagesTypeAdapter.validate_json(ModelMessagesTypeAdapter.dump_json(first.history))
        self.settings.limits.context_compaction_tokens = None
        self.settings.limits.context_compaction_fraction = None
        recalled = []
        def resumed_model(messages, info):
            self.assertNotIn('Summarize the supplied older execution prefix', info.instructions or '')
            self.assertIn('recall_context', [tool.name for tool in info.function_tools])
            if not recalled:
                recalled.append(1)
                return ModelResponse(parts=[ToolCallPart('recall_context',
                    {'archive_id': original.name, 'message_index': 1}, 'recall')])
            returns = [p for m in messages for p in m.parts
                       if isinstance(p, ToolReturnPart) and p.tool_name == 'recall_context']
            self.assertIn('old reasoning detail', str(returns[-1].content))
            return self.finish(messages)
        final = await self.run_step(resumed_model, history=restored, observations=first.observations,
            substeps=first.substeps, approval_request=first.human_request,
            approval_decisions={c['call_id']: True for c in first.human_request.approvals})
        self.assertEqual(final.status, 'completed', final.error)
        self.assertEqual(final.substeps, first.substeps + 2)
        self.assertEqual(len(self.requests), 9)
        self.assertEqual(set(self.root.rglob('context-*.json')), set(archives))

    async def test_compacted_approval_resume_does_not_replay_actions_or_reset_substeps(self):
        self.settings.limits.context_compaction_tokens = 20000
        calls = []
        def model(messages, info):
            if 'Summarize the supplied older execution prefix' in (info.instructions or ''):
                return ModelResponse(parts=[TextPart('Earlier state checks completed; pending work remains.')])
            calls.append(1)
            if len(calls) < 10:
                return ModelResponse(parts=[TextPart('old reasoning detail ' * 700),
                    ToolCallPart('terminal', {'command': 'state'}, f'call-{len(calls)}')],
                    usage=RequestUsage(input_tokens=estimated_tokens(messages, use_usage=False),
                                       output_tokens=5000))
            return self.finish(messages)
        first = await self.run_step(model, approval_required=lambda tool, args: len(calls) == 9)
        self.assertEqual(first.status, 'awaiting_input', first.error)
        self.assertTrue(list(self.root.rglob('context-*.json')))
        self.assertEqual(len(self.requests), 8)
        final = await self.run_step(model, history=ModelMessagesTypeAdapter.validate_json(ModelMessagesTypeAdapter.dump_json(first.history)),
                                    observations=first.observations,
                                    substeps=first.substeps, approval_request=first.human_request,
                                    approval_decisions={c['call_id']: True for c in first.human_request.approvals})
        self.assertEqual(final.status, 'completed', final.error)
        self.assertEqual(final.substeps, 10)
        self.assertEqual(len(self.requests), 9)

    async def test_chatgpt_summary_interruption_stops_with_original_history(self):
        self.compacting()
        calls = []
        inner = self.lineage_model(calls, turns=12)
        def model(messages, info):
            if 'Summarize the supplied older execution prefix' in (info.instructions or ''):
                raise ChatGPTPlanError("chatgpt_consent_required")
            return inner(messages, info)

        result = await self.run_step(model)
        self.assertEqual((result.status, result.error), ("interrupted", "chatgpt_consent_required"))
        self.assertIsNone(result.uncertain_call_id)
        self.assertEqual(len(result.observations), len(calls))
        self.assertEqual(len(result.history), 1 + len(calls) * 2)
        self.assertFalse(list(self.root.rglob('context-*.json')))

    async def test_chatgpt_oversize_summary_stops_without_another_request(self):
        self.compacting()
        attempts = []
        def model(messages, info):
            attempts.append(info.instructions)
            raise ChatGPTPlanError("request_too_large")

        messages = history()
        result = await self.run_step(model, history=messages)
        self.assertEqual((result.status, result.error), ("interrupted", "request_too_large"))
        self.assertEqual(len(attempts), 1)
        self.assertIn('Summarize the supplied older execution prefix', attempts[0])
        self.assertFalse(list(self.root.rglob('context-*.json')))

    async def test_cancel_during_summary_stops_before_prediction_and_discards_archive(self):
        self.compacting()
        for fail in (False, True):
            with self.subTest(fail=fail):
                cancel = asyncio.Event()
                calls, events = [], []

                async def model(messages, info):
                    if 'Summarize the supplied older execution prefix' in (info.instructions or ''):
                        calls.append('summary')
                        cancel.set()  # A sibling hit a plan limit during this request.
                        if fail:
                            raise RuntimeError('summary unavailable')
                        return ModelResponse(parts=[TextPart('Earlier state verified.')])
                    calls.append('executor')
                    return self.finish(messages)

                result = await self.run_step(model, history=history(), cancel=cancel, audit=events.append)
                self.assertEqual(calls, ['summary'])
                self.assertEqual((result.status, result.error), ('interrupted', 'execution_interrupted'))
                self.assertEqual(result.model_requests, 2)  # The parent reservation remains charged.
                self.assertFalse(any(e['event'] == 'context_compacted' for e in events))
                self.assertFalse(list(self.root.rglob('context-*.json')))

    async def test_chatgpt_summary_shares_executor_budget_before_backoff(self):
        self.compacting()

        def model(messages, info):
            raise ChatGPTPlanError('upstream_unavailable', retryable=True)

        with patch('noca_agent.executor._RunHooks.pause', new=AsyncMock()) as pause:
            result = await self.run_step(model, history=history(), request_budget=2)
        pause.assert_not_awaited()
        self.assertEqual((result.status, result.error), ('interrupted', 'upstream_unavailable'))
        self.assertEqual(result.model_requests, 2)
        self.assertFalse(list(self.root.rglob('context-*.json')))

    async def test_summary_failure_is_explicit_and_preserves_original_history(self):
        self.settings.limits.context_compaction_tokens = 20000
        calls = []
        def model(messages, info):
            if 'Summarize the supplied older execution prefix' in (info.instructions or ''):
                raise RuntimeError('private provider diagnostic')
            calls.append(1)
            if len(calls) == 10:
                return self.finish(messages)
            return ModelResponse(parts=[TextPart('old reasoning detail ' * 700),
                ToolCallPart('terminal', {'command': 'state'}, f'call-{len(calls)}')],
                    usage=RequestUsage(input_tokens=estimated_tokens(messages, use_usage=False),
                                       output_tokens=5000))
        result = await self.run_step(model)
        self.assertEqual(result.status, 'completed', result.error)
        self.assertIsNone(result.uncertain_call_id)
        self.assertEqual(result.substeps, len(calls))
        # A failed summary no longer stops compaction for the step at once; it stops after
        # MAX_SUMMARY_FAILURES failed attempts.
        self.assertEqual(result.model_requests, len(calls) + MAX_SUMMARY_FAILURES)
        self.assertEqual(len(result.history), 1 + len(calls) * 2)
        self.assertNotIn('private provider diagnostic', str(result.history))

    async def test_summary_and_next_prediction_share_explicit_request_budget(self):
        self.settings.limits.context_compaction_tokens = 20000
        calls = []
        def model(messages, info):
            if 'Summarize the supplied older execution prefix' in (info.instructions or ''):
                return ModelResponse(parts=[TextPart('State checks complete so far.')])
            calls.append(1)
            return ModelResponse(parts=[TextPart('old reasoning detail ' * 700),
                ToolCallPart('terminal', {'command': 'state'}, f'call-{len(calls)}')],
                    usage=RequestUsage(input_tokens=estimated_tokens(messages, use_usage=False),
                                       output_tokens=5000))
        result = await self.run_step(model, request_budget=7)
        self.assertEqual(result.error, 'model_request_budget_exhausted')
        self.assertEqual(result.model_requests, 7)
        self.assertLess(result.substeps, result.model_requests)

    async def test_truncated_summary_never_replaces_history(self):
        self.settings.limits.context_compaction_tokens = 20000
        calls, events = [], []
        def model(messages, info):
            if 'Summarize the supplied older execution prefix' in (info.instructions or ''):
                return ModelResponse(parts=[TextPart('INCOMPLETE_HANDOFF')], finish_reason='length')
            calls.append(1)
            if len(calls) == 10:
                return self.finish(messages)
            return ModelResponse(parts=[TextPart('old reasoning detail ' * 700),
                ToolCallPart('terminal', {'command': 'state'}, f'call-{len(calls)}')],
                    usage=RequestUsage(input_tokens=estimated_tokens(messages, use_usage=False),
                                       output_tokens=5000))
        result = await self.run_step(model, audit=events.append)
        self.assertEqual(result.status, 'completed', result.error)
        self.assertEqual(len(result.history), 1 + len(calls) * 2)
        self.assertNotIn('INCOMPLETE_HANDOFF', str(result.history))
        self.assertFalse(any(e['event'] == 'context_compacted' for e in events))
        self.assertEqual(result.model_requests, len(calls) + MAX_SUMMARY_FAILURES)
        # A rejected summary leaves no archive: no handoff could ever name it.
        self.assertFalse(list(self.root.rglob('context-*.json')))

class RequestSizeCompactionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.events = []
        async def summary(prefix):
            return 'Opened the video; conversion not started.'
        # A token threshold the history never reaches, so only media size can trigger.
        self.compactor = ExecutorCompaction(10**6, Path(self.temp.name), summary,
                                            lambda name, **kw: self.events.append((name, kw)))

    async def test_history_image_budget_also_applies_before_summarizing(self):
        messages = screenshot_history(7, 100)
        self.compactor.history_image_limit = 300
        self.compactor.threshold = 20000
        summaries = []
        async def summary(prefix):
            summaries.append(image_bytes(prefix))
            return 'Older screenshots checked.'
        self.compactor.summarize = summary
        # Force a summary even after limiting media.
        messages[2].parts[0].content = "x" * 80_000
        result = await self.compactor.process(None, messages)
        self.assertEqual(len(summaries), 1)
        self.assertLessEqual(summaries[0], 300)
        self.assertEqual(result[-2:], messages[-2:])
        self.assertEqual(image_bytes(messages), 700)

    async def test_media_only_limit_never_removes_latest_exchange(self):
        messages = screenshot_history(3, 100)
        self.compactor.history_image_limit = 50
        self.compactor.threshold = None
        result = await self.compactor.process(None, messages)
        self.assertEqual(image_bytes(result), 100)
        self.assertEqual(result[-2:], messages[-2:])
        self.assertEqual(len(result), len(messages))

    async def test_document_still_counts_toward_the_history_budget_after_pruning(self):
        messages = screenshot_history(3, 100)
        document = BinaryContent(b'd' * 100, media_type='application/pdf')
        messages[2].parts[1].content = ['Document:', document]
        self.compactor.history_image_limit = 200
        self.compactor.threshold = None
        result = await self.compactor.process(None, messages)
        self.assertEqual(image_bytes(result), 200)
        self.assertEqual(result[2].parts[1].content, ['Document:', document])
        self.assertIn(IMAGE_PLACEHOLDER, result[4].parts[1].content)
        self.assertEqual(result[-2:], messages[-2:])
        self.assertEqual(image_bytes(messages), 300)

    async def test_large_screenshots_trigger_compaction_below_the_token_threshold(self):
        messages = screenshot_history(17, 1_500_000)
        self.assertGreater(image_bytes(messages), MAX_IMAGE_BYTES)
        self.assertLess(estimated_tokens(messages), 10**6)
        result = await self.compactor.process(None, messages)
        self.assertLess(image_bytes(result), MAX_IMAGE_BYTES / 2)
        self.assertEqual(result[0], messages[0])
        self.assertEqual(result[-2:], messages[-2:])
        compacted = dict(self.events)['context_compacted']
        self.assertGreater(compacted['image_bytes_before'], MAX_IMAGE_BYTES)

    async def test_failed_summary_drops_old_screenshots_instead_of_growing(self):
        async def failing(prefix):
            from noca_agent.compaction import CompactionError
            raise CompactionError('context_compaction_failed')
        self.compactor.summarize = failing
        messages = screenshot_history(17, 1_500_000)
        result = await self.compactor.process(None, messages)
        self.assertLess(image_bytes(result), MAX_IMAGE_BYTES / 2)
        # Same messages in the same order; only older screenshots became a note.
        self.assertEqual(len(result), len(messages))
        self.assertEqual([type(m) for m in result], [type(m) for m in messages])
        self.assertEqual(result[-1], messages[-1])
        self.assertIn(IMAGE_PLACEHOLDER, str(result))
        names = [name for name, _ in self.events]
        self.assertIn('context_images_pruned', names)
        self.assertNotIn('context_compacted', names)
        self.assertFalse(self.compactor.summary_disabled)

    async def test_failed_summary_accepts_pruning_that_meets_the_media_limit(self):
        async def failing(prefix):
            from noca_agent.compaction import CompactionError
            raise CompactionError('context_compaction_failed')
        self.compactor.summarize = failing
        # Older screenshots total 15 MB and the latest one is 12 MB: pruning leaves 12 MB, above the
        # half-limit compaction target but within MAX_IMAGE_BYTES, so it is used.
        messages = screenshot_history(3, 5_000_000)
        messages.extend([ModelResponse(parts=[ToolCallPart('computer', {'action': 'screenshot'}, 'last')]),
                         ModelRequest(parts=[ToolReturnPart('computer', {'state_id': 'last'}, 'last'),
                                             UserPromptPart(['Screenshot:', BinaryContent(b'x' * 12_000_000, media_type='image/png')])])])
        self.assertGreater(image_bytes(messages), MAX_IMAGE_BYTES)
        result = await self.compactor.process(None, messages)
        self.assertGreater(image_bytes(result), MAX_IMAGE_BYTES / 2)
        self.assertLessEqual(image_bytes(result), MAX_IMAGE_BYTES)
        self.assertIn('context_images_pruned', [name for name, _ in self.events])

    async def test_successful_summary_resets_the_failure_count(self):
        async def failing(prefix):
            from noca_agent.compaction import CompactionError
            raise CompactionError('context_compaction_failed')
        working = self.compactor.summarize
        # Failures separated by a success never add up to MAX_SUMMARY_FAILURES.
        for _ in range(2):
            for _ in range(MAX_SUMMARY_FAILURES - 1):
                self.compactor.summarize = failing
                await self.compactor.process(None, screenshot_history(17, 1_500_000))
            self.compactor.summarize = working
            await self.compactor.process(None, screenshot_history(17, 1_500_000))
            self.assertEqual(self.compactor.summary_failures, 0)
        self.assertFalse(self.compactor.summary_disabled)
        self.assertEqual([name for name, _ in self.events].count('context_compacted'), 2)

    async def test_after_repeated_summary_failures_screenshots_are_still_bounded(self):
        async def failing(prefix):
            from noca_agent.compaction import CompactionError
            raise CompactionError('context_compaction_failed')
        self.compactor.summarize = failing
        self.compactor.summary_failures = MAX_SUMMARY_FAILURES - 1
        await self.compactor.process(None, screenshot_history(17, 1_500_000))
        self.assertTrue(self.compactor.summary_disabled)
        self.events.clear()
        result = await self.compactor.process(None, screenshot_history(17, 1_500_000))
        self.assertLess(image_bytes(result), MAX_IMAGE_BYTES / 2)
        self.assertIn('context_images_pruned', [name for name, _ in self.events])

    async def test_history_within_both_limits_is_unchanged(self):
        messages = screenshot_history(5, 1_500_000)
        self.assertIs(await self.compactor.process(None, messages), messages)
        self.assertEqual([name for name, _ in self.events], ['context_size'])
