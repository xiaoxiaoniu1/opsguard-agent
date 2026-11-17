"""离线验证；所有 query 调用均被模拟异步生成器替换。"""

import asyncio
import math
import unittest
from unittest.mock import patch

from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, SystemMessage

from agent.core.sdk_runner import run_sdk


def terminal(**overrides):
    fields = {
        "subtype": "success",
        "duration_ms": 1,
        "duration_api_ms": 1,
        "is_error": False,
        "num_turns": 1,
        "session_id": "offline-test",
        "result": "模拟诊断完成",
    }
    fields.update(overrides)
    return ResultMessage(**fields)


class TestSdkRunner(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.options = ClaudeAgentOptions(
            tools=[], allowed_tools=[], setting_sources=[], max_turns=3,
            max_budget_usd=0.1,
        )

    async def run_messages(self, *messages):
        async def fake_query(*, prompt, options):
            for message in messages:
                yield message

        with patch("agent.core.sdk_runner.query", side_effect=fake_query):
            return await run_sdk(
                "模拟告警", options=self.options, timeout_s=1.0,
            )

    async def test_success_preserves_terminal_payload_and_stats(self):
        structured = {"category": "memory", "confidence": 0.9}
        usage = {"input_tokens": 12, "output_tokens": 5}
        result = await self.run_messages(terminal(
            structured_output=structured, usage=usage,
            total_cost_usd=0.002, num_turns=2,
        ))
        self.assertEqual(set(result), {
            "raw", "structured", "degraded", "usage", "cost_usd",
            "num_turns", "latency_s",
        })
        self.assertEqual(result["raw"], "模拟诊断完成")
        self.assertEqual(result["structured"], structured)
        self.assertIsNone(result["degraded"])
        self.assertEqual(result["usage"], usage)
        self.assertEqual(result["cost_usd"], 0.002)
        self.assertEqual(result["num_turns"], 2)
        self.assertTrue(math.isfinite(result["latency_s"]))
        self.assertGreaterEqual(result["latency_s"], 0)

    async def test_missing_stats_remain_unknown(self):
        result = await self.run_messages(terminal(
            usage=None, total_cost_usd=None, num_turns=None,
        ))
        self.assertEqual(result["usage"], {})
        self.assertIsNone(result["cost_usd"])
        self.assertIsNone(result["num_turns"])

    async def test_zero_stats_are_preserved(self):
        result = await self.run_messages(terminal(
            usage={"input_tokens": 0}, total_cost_usd=0.0, num_turns=0,
        ))
        self.assertEqual(result["usage"], {"input_tokens": 0})
        self.assertEqual(result["cost_usd"], 0.0)
        self.assertEqual(result["num_turns"], 0)

    async def test_intermediate_messages_do_not_change_terminal_stats(self):
        result = await self.run_messages(
            SystemMessage(subtype="init", data={"usage": {"input_tokens": 999}}),
            terminal(usage={"input_tokens": 3}, total_cost_usd=0.0),
        )
        self.assertEqual(result["usage"], {"input_tokens": 3})
        self.assertEqual(result["cost_usd"], 0.0)

    async def test_success_with_is_error_is_degraded(self):
        result = await self.run_messages(terminal(is_error=True))
        self.assertEqual(result["degraded"], "result_error")

    async def test_error_terminal_preserves_payload_and_stats(self):
        result = await self.run_messages(terminal(
            subtype="error_during_execution", is_error=True,
            result="模拟的部分结果", structured_output={"partial": True},
            usage={"output_tokens": 2}, total_cost_usd=0.001,
        ))
        self.assertEqual(result["degraded"], "error_during_execution")
        self.assertEqual(result["raw"], "模拟的部分结果")
        self.assertEqual(result["structured"], {"partial": True})
        self.assertEqual(result["usage"], {"output_tokens": 2})
        self.assertEqual(result["cost_usd"], 0.001)
        self.assertEqual(result["num_turns"], 1)

    async def test_timeout_returns_degraded_result(self):
        async def waiting_query(*, prompt, options):
            await asyncio.Event().wait()
            yield terminal()

        with patch("agent.core.sdk_runner.query", side_effect=waiting_query):
            result = await run_sdk(
                "模拟超时", options=self.options, timeout_s=0.01,
            )
        self.assertEqual(result["degraded"], "timeout")
        self.assertIsNone(result["raw"])

    async def test_sdk_error_records_only_exception_type(self):
        marker = "simulated-secret-must-not-be-returned"

        async def failing_query(*, prompt, options):
            yield SystemMessage(subtype="init", data={})
            raise RuntimeError(marker)

        with patch("agent.core.sdk_runner.query", side_effect=failing_query):
            result = await run_sdk(
                "模拟执行错误", options=self.options, timeout_s=1.0,
            )
        self.assertEqual(result["degraded"], "sdk_error:RuntimeError")
        self.assertNotIn(marker, repr(result))

    async def test_failure_does_not_poison_next_run(self):
        calls = 0

        async def failing_then_successful_query(*, prompt, options):
            nonlocal calls
            calls += 1
            yield SystemMessage(subtype="init", data={})
            if calls == 1:
                raise RuntimeError("模拟第一次失败")
            yield terminal(result="第二次成功")

        with patch("agent.core.sdk_runner.query",
                   side_effect=failing_then_successful_query):
            first = await run_sdk("告警", options=self.options, timeout_s=1.0)
            second = await run_sdk("告警", options=self.options, timeout_s=1.0)
        self.assertEqual(first["degraded"], "sdk_error:RuntimeError")
        self.assertIsNone(second["degraded"])
        self.assertEqual(second["raw"], "第二次成功")

    async def test_limits_and_options_are_forwarded(self):
        for subtype in ("error_max_turns", "error_max_budget_usd"):
            with self.subTest(subtype=subtype):
                async def limited_query(*, prompt, options):
                    self.assertEqual(prompt, "受限请求")
                    self.assertIs(options, self.options)
                    self.assertEqual(options.max_turns, 3)
                    self.assertEqual(options.max_budget_usd, 0.1)
                    yield terminal(subtype=subtype, is_error=True)

                with patch("agent.core.sdk_runner.query",
                           side_effect=limited_query) as query_mock:
                    result = await run_sdk(
                        "受限请求", options=self.options, timeout_s=1.0,
                    )
                query_mock.assert_called_once_with(
                    prompt="受限请求", options=self.options,
                )
                self.assertEqual(result["degraded"], subtype)

    async def test_missing_result_is_degraded(self):
        for messages in ((), (SystemMessage(subtype="init", data={}),)):
            with self.subTest(messages=messages):
                result = await self.run_messages(*messages)
                self.assertEqual(result["degraded"], "missing_result")
                self.assertIsNone(result["raw"])

    async def test_external_cancellation_propagates(self):
        started = asyncio.Event()

        async def waiting_query(*, prompt, options):
            started.set()
            await asyncio.Event().wait()
            yield terminal()

        with patch("agent.core.sdk_runner.query", side_effect=waiting_query):
            task = asyncio.create_task(run_sdk(
                "模拟外部取消", options=self.options, timeout_s=10.0,
            ))
            await asyncio.wait_for(started.wait(), timeout=1.0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task



class TestTaskSdkRunner(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path
        from agent.core.run_context import RunContext
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ctx = RunContext.create(Path(self.temp.name), max_turns=5, max_budget_usd=0.2)
        self.options = ClaudeAgentOptions(tools=[], allowed_tools=[], setting_sources=[],
                                         max_turns=3, max_budget_usd=0.2)

    async def test_shared_limits_reduce_for_next_role_without_mutating_options(self):
        limits = []
        async def fake(*, prompt, options):
            limits.append((options.max_turns, options.max_budget_usd))
            yield terminal(num_turns=2, total_cost_usd=0.05)
        with patch("agent.core.sdk_runner.query", side_effect=fake):
            await run_sdk("diagnose", options=self.options, timeout_s=1, ctx=self.ctx, role="diagnose")
            await run_sdk("repair", options=self.options, timeout_s=1, ctx=self.ctx, role="repair")
        self.assertEqual([row[0] for row in limits], [3, 3])
        self.assertAlmostEqual(limits[1][1], 0.15)
        self.assertEqual(self.ctx.used_turns, 4)
        self.assertEqual(self.options.max_budget_usd, 0.2)

    async def test_unknown_cost_prevents_next_query(self):
        async def fake(*, prompt, options):
            yield terminal(num_turns=1, total_cost_usd=None)
        with patch("agent.core.sdk_runner.query", side_effect=fake) as query_mock:
            first = await run_sdk("first", options=self.options, timeout_s=1, ctx=self.ctx)
            second = await run_sdk("second", options=self.options, timeout_s=1, ctx=self.ctx)
        self.assertIsNone(first["degraded"])
        self.assertEqual(second["degraded"], "cost_unknown")
        self.assertEqual(query_mock.call_count, 1)

    async def test_first_terminal_wins_and_settles_once(self):
        async def fake(*, prompt, options):
            yield terminal(subtype="error_max_turns", num_turns=1, total_cost_usd=0.01)
            yield terminal(num_turns=2, total_cost_usd=0.1)
        with patch("agent.core.sdk_runner.query", side_effect=fake):
            result = await run_sdk("first", options=self.options, timeout_s=1, ctx=self.ctx)
        self.assertEqual(result["degraded"], "error_max_turns")
        self.assertEqual(self.ctx.used_turns, 1)
        self.assertAlmostEqual(self.ctx.spent_usd, 0.01)

    async def test_trace_includes_tools_failure_and_terminal(self):
        import json
        from claude_agent_sdk import AssistantMessage, UserMessage, ToolUseBlock, ToolResultBlock
        async def fake(*, prompt, options):
            yield AssistantMessage(content=[ToolUseBlock(id="call-1", name="Read", input={"file_path":"x"})], model="fake")
            yield UserMessage(content=[ToolResultBlock(tool_use_id="call-1", content="missing", is_error=True)])
            yield terminal(total_cost_usd=0.01)
        with patch("agent.core.sdk_runner.query", side_effect=fake):
            await run_sdk("first", options=self.options, timeout_s=1, ctx=self.ctx)
        rows = [json.loads(line) for line in (self.ctx.artifacts_dir / "events.jsonl").read_text().splitlines()]
        self.assertEqual(len([row for row in rows if row["event"] == "tool_requested"]), 1)
        tool_result = next(row for row in rows if row["event"] == "tool_result")
        self.assertEqual(tool_result["tool_use_id"], "call-1")
        self.assertTrue(tool_result["is_error"])
        self.assertEqual(rows[-1]["event"], "sdk_finished")

    async def test_cancel_preserves_trace_and_marks_unknown_usage(self):
        import json
        started = asyncio.Event()
        async def fake(*, prompt, options):
            started.set()
            await asyncio.Event().wait()
            yield terminal()
        with patch("agent.core.sdk_runner.query", side_effect=fake):
            task = asyncio.create_task(run_sdk("first", options=self.options, timeout_s=2, ctx=self.ctx))
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(self.ctx.cost_known)
        self.assertFalse(self.ctx.turns_known)
        rows = [json.loads(line) for line in (self.ctx.artifacts_dir / "events.jsonl").read_text().splitlines()]
        self.assertEqual(rows[-1]["degraded"], "cancelled")

    async def test_concurrent_calls_do_not_oversubscribe_shared_turns(self):
        self.ctx.max_turns = 1
        async def fake(*, prompt, options):
            await asyncio.sleep(0.01)
            yield terminal(num_turns=1, total_cost_usd=0.01)
        with patch("agent.core.sdk_runner.query", side_effect=fake) as query_mock:
            results = await asyncio.gather(*(run_sdk(str(i), options=self.options, timeout_s=1, ctx=self.ctx) for i in range(2)))
        self.assertEqual(query_mock.call_count, 1)
        self.assertCountEqual([r["degraded"] for r in results], [None, "turn_budget_exhausted"])


if __name__ == "__main__":
    unittest.main()
