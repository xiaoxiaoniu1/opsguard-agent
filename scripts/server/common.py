"""Shared provenance and loopback-only vLLM transport for Stage 5."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
GEMMA = "gemma-4-31b-it-qat-w4a16-ct"
_ENDPOINTS = {port: f"http://127.0.0.1:{port}/v1" for port in range(18100, 18111)}


def endpoint(port: int | str) -> str:
    """Use only the loopback ports reserved for OpsGuard jobs."""
    number = int(port)
    if number not in _ENDPOINTS:
        raise ValueError("Expected port 18100-18110")
    return _ENDPOINTS[number]


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def file_hash(path: str | Path) -> str:
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write(path: Path, value: object) -> None:
    """Publish a complete UTF-8 checkpoint without sharing a staging file."""
    payload = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            stream.write(payload)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def freeze(output: Path, plan: dict[str, Any], resume: bool) -> dict[str, Any]:
    """Bind all resumed work to the identical, typed JSON experiment plan."""
    path = output / "manifest.json"
    plan = dict(plan, manifest_id=digest(plan))
    if path.exists():
        # Python equality alone would accept a boolean substituted for 0 or 1.
        if not resume or digest(json.loads(path.read_bytes())) != digest(plan):
            raise ValueError("Existing experiment: use --resume with an identical manifest or a new directory")
    else:
        if output.exists() and any(output.iterdir()):
            raise ValueError("Refusing a nonempty directory without manifest.json")
        write(path, plan)
    return plan


def chat(
    url: str, model: str, messages: list[dict[str, str]], tokens: int, timeout: float,
) -> tuple[dict[str, Any], int | None]:
    """Request a single JSON action. Local prices are unknown even when usage is available."""
    import httpx

    if url not in _ENDPOINTS.values():
        raise ValueError("Expected an OpsGuard loopback endpoint on port 18100-18110")
    headers = {}
    if key := os.getenv("OPSGUARD_VLLM_API_KEY"):
        headers["Authorization"] = f"Bearer {key}"
    response = httpx.post(url + "/chat/completions", trust_env=False, headers=headers, timeout=timeout,
                          json={"model": model, "temperature": 0, "messages": messages, "max_tokens": tokens,
                                "response_format": {"type": "json_object"}})
    response.raise_for_status()
    data = response.json()
    try:
        action = json.loads(data["choices"][0]["message"]["content"])
    except (ValueError, TypeError):
        action = None
    return action if isinstance(action, dict) else {}, (data.get("usage") or {}).get("total_tokens")
