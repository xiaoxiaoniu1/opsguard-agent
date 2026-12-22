import asyncio
import json
import os
from pathlib import Path
import sys
from secrets import token_hex
import tempfile
import unittest
from unittest.mock import patch

from agent.core.execution import run_command
from agent.core.run_context import RunContext


class TestExecution(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.ctx = RunContext.create(self.root)

    async def test_real_command_output_and_failure(self):
        result = await run_command([sys.executable, "-c", "import sys;print('out');print('err',file=sys.stderr);sys.exit(3)"],
                                   cwd=self.ctx.workspace, ctx=self.ctx)
        self.assertEqual((result.status, result.exit_code), ("failed", 3))
        self.assertEqual(result.stdout, "out\n")
        self.assertEqual(result.stderr, "err\n")
        events = [json.loads(line) for line in (self.ctx.artifacts_dir / "events.jsonl").read_text().splitlines()]
        self.assertEqual(events[-1]["event"], "command_finished")
        self.assertTrue((self.ctx.artifacts_dir / events[-1]["stdout_ref"]).exists())

    async def test_provided_environment_is_replacement(self):
        with patch.dict("os.environ", {"EXAMPLE_PARENT_SECRET": token_hex()}):
            result = await run_command([sys.executable, "-c", "import os;print(os.getenv('EXAMPLE_PARENT_SECRET','absent'))"],
                                       cwd=self.ctx.workspace, ctx=self.ctx, env={})
        self.assertEqual(result.stdout.strip(), "absent")

    async def test_concurrent_tasks_keep_their_files(self):
        second = RunContext.create(self.root)
        command = [sys.executable, "-c", "from pathlib import Path;Path('marker').write_text(str(Path.cwd()))"]
        results = await asyncio.gather(run_command(command, cwd=self.ctx.workspace, ctx=self.ctx),
                                       run_command(command, cwd=second.workspace, ctx=second))
        self.assertTrue(all(result.status == "success" for result in results))
        self.assertEqual((self.ctx.workspace / "marker").read_text(), str(self.ctx.workspace))
        self.assertEqual((second.workspace / "marker").read_text(), str(second.workspace))

    async def test_expired_task_does_not_spawn_process(self):
        self.ctx.deadline = 0
        with patch("agent.core.execution.asyncio.create_subprocess_exec") as spawn:
            result = await run_command([sys.executable, "-c", "pass"], cwd=self.ctx.workspace, ctx=self.ctx)
        spawn.assert_not_called()
        self.assertEqual(result.status, "timeout")

    async def test_output_limit_stops_process(self):
        result = await run_command([sys.executable, "-c", "import sys,time;sys.stdout.write('x'*(5*1024*1024));sys.stdout.flush();time.sleep(30)"],
                                   cwd=self.ctx.workspace, ctx=self.ctx, timeout_s=5)
        self.assertEqual(result.status, "output_limit")
        self.assertEqual(len(result.stdout), 4*1024*1024)
        self.assertLess(result.duration_s, 5)

    async def _start_family(self):
        child_pid = self.ctx.workspace / "child.pid"
        heartbeat = self.ctx.workspace / "heartbeat"
        child = ("import time;from pathlib import Path;\n"
                 f"while True: Path({str(heartbeat)!r}).write_text(str(time.monotonic()));time.sleep(0.02)")
        script = ("import subprocess,sys,time;from pathlib import Path;"
                  f"p=subprocess.Popen([sys.executable,'-c',{child!r}]);"
                  f"Path({str(child_pid)!r}).write_text(str(p.pid));time.sleep(60)")
        task = asyncio.create_task(run_command([sys.executable, "-c", script],
                                               cwd=self.ctx.workspace, ctx=self.ctx, timeout_s=0.3))
        for _ in range(100):
            if child_pid.exists() and heartbeat.exists():
                return task, int(child_pid.read_text())
            await asyncio.sleep(0.01)
        self.fail("child process did not start")

    async def _assert_not_running(self, pid):
        heartbeat = self.ctx.workspace / "heartbeat"
        before = heartbeat.read_text()
        await asyncio.sleep(0.12)
        self.assertEqual(heartbeat.read_text(), before, "child process kept writing after cleanup")

    async def test_timeout_reaps_process_family(self):
        task, child_pid = await self._start_family()
        result = await task
        self.assertEqual(result.status, "timeout")
        await self._assert_not_running(child_pid)

    async def test_cancel_reaps_process_family_and_preserves_trace(self):
        task, child_pid = await self._start_family()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        await self._assert_not_running(child_pid)
        events = [json.loads(line) for line in (self.ctx.artifacts_dir / "events.jsonl").read_text().splitlines()]
        self.assertEqual(events[-1]["status"], "cancelled")

    async def test_missing_command_has_explicit_error(self):
        result = await run_command([str(self.ctx.workspace / "does-not-exist")], cwd=self.ctx.workspace, ctx=self.ctx)
        self.assertEqual(result.status, "error")
        self.assertEqual(result.stderr, "FileNotFoundError")
