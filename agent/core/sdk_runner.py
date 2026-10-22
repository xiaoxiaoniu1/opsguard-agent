"""把 SDK 异步消息流整理成上层可读取的一次执行结果。"""

import asyncio
import time
from typing import Any

from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query


async def run_sdk(
    prompt: str,
    *,
    options: ClaudeAgentOptions,
    timeout_s: float,
) -> dict[str, Any]:
    started = time.perf_counter()
    result: dict[str, Any] = {
        "raw": None,
        "structured": None,
        "degraded": "missing_result",
        "usage": {},
        "cost_usd": None,
        "num_turns": None,
        "latency_s": 0.0,
    }
    try:
        async with asyncio.timeout(timeout_s):
            async for message in query(prompt=prompt, options=options):
                if isinstance(message, ResultMessage):
                    if message.subtype != "success":
                        degraded = message.subtype
                    elif message.is_error:
                        degraded = "result_error"
                    else:
                        degraded = None
                    result.update(
                        raw=message.result,
                        structured=message.structured_output,
                        usage=message.usage if message.usage is not None else {},
                        cost_usd=message.total_cost_usd,
                        num_turns=message.num_turns,
                        degraded=degraded,
                    )
    except TimeoutError:
        result["degraded"] = "timeout"
    except Exception as exc:
        result["degraded"] = f"sdk_error:{type(exc).__name__}"
    result["latency_s"] = time.perf_counter() - started
    return result
