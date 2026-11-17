"""Bounded subprocess execution with process-group cleanup and task evidence."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
import signal
import time
from uuid import uuid4

from agent.core.run_context import RunContext


@dataclass(frozen=True)
class CommandResult:
    exit_code: int | None
    stdout: str
    stderr: str
    status: str
    duration_s: float


async def _read_stream(stream: asyncio.StreamReader, exceeded: asyncio.Event) -> bytes:
    chunks: list[bytes] = []
    size, cap = 0, 4 * 1024 * 1024
    while chunk := await stream.read(65536):
        remaining = cap - size
        if remaining > 0:
            chunks.append(chunk[:remaining])
            size += min(len(chunk), remaining)
        if len(chunk) > remaining:
            exceeded.set()
    return b"".join(chunks)


async def _communicate(proc: asyncio.subprocess.Process, exceeded: asyncio.Event) -> tuple[bytes, bytes]:
    out, err = await asyncio.gather(_read_stream(proc.stdout, exceeded),
                                   _read_stream(proc.stderr, exceeded))
    await proc.wait()
    return out, err


async def _stop(proc: asyncio.subprocess.Process, communication: asyncio.Task) -> tuple[bytes, bytes]:
    # The leader may have exited while descendants still hold its stdout pipes.
    # Signal the whole process group even when proc.returncode is already set.
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass
        if sig == signal.SIGTERM:
            try:
                await asyncio.wait_for(asyncio.shield(communication), timeout=0.3)
            except TimeoutError:
                pass
    return await communication


async def run_command(argv: list[str], *, cwd: Path, ctx: RunContext,
                      timeout_s: float | None = None,
                      env: dict[str, str] | None = None) -> CommandResult:
    if not argv or not all(isinstance(arg, str) for arg in argv):
        raise ValueError("argv must be a nonempty string list")
    limit = ctx.remaining_seconds()
    if timeout_s is not None:
        limit = min(limit, timeout_s)
    started = time.monotonic()
    command_id = uuid4().hex
    ctx.emit("command_requested", command_id=command_id, argv=argv, cwd=str(cwd))
    if limit <= 0:
        result = CommandResult(None, "", "", "timeout", 0.0)
        ctx.emit("command_finished", command_id=command_id, status=result.status, exit_code=None)
        return result
    proc = None
    communication = None
    limit_waiter = None
    out, err = b"", b""
    status = "error"
    cancelled = False
    try:
        # A dedicated group makes timeout/cancel include the command's children.
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(cwd), env=env, start_new_session=True,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        ctx.emit("command_started", command_id=command_id, pid=proc.pid)
        exceeded = asyncio.Event()
        communication = asyncio.create_task(_communicate(proc, exceeded))
        limit_waiter = asyncio.create_task(exceeded.wait())
        async with asyncio.timeout(min(limit, ctx.remaining_seconds())):
            await asyncio.wait((communication, limit_waiter), return_when=asyncio.FIRST_COMPLETED)
            if exceeded.is_set():
                status = "output_limit"
                out, err = await _stop(proc, communication)
            else:
                out, err = await communication
                status = "success" if proc.returncode == 0 else "failed"
    except TimeoutError:
        status = "timeout"
        if proc and communication:
            out, err = await _stop(proc, communication)
    except asyncio.CancelledError:
        status, cancelled = "cancelled", True
        if proc and communication:
            out, err = await _stop(proc, communication)
    except OSError as exc:
        err = type(exc).__name__.encode()
    finally:
        if limit_waiter:
            limit_waiter.cancel()
            await asyncio.gather(limit_waiter, return_exceptions=True)
        result = CommandResult(proc.returncode if proc else None,
                               out.decode("utf-8", errors="replace"),
                               err.decode("utf-8", errors="replace"), status,
                               time.monotonic() - started)
        stdout_ref = ctx.write_artifact(f"artifacts/{command_id}.stdout.txt", result.stdout)
        stderr_ref = ctx.write_artifact(f"artifacts/{command_id}.stderr.txt", result.stderr)
        ctx.emit("command_finished", command_id=command_id, exit_code=result.exit_code,
                 status=result.status, duration_s=result.duration_s,
                 stdout_ref=stdout_ref, stderr_ref=stderr_ref)
    if cancelled:
        raise asyncio.CancelledError
    return result
