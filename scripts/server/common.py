"""Shared provenance and OpenAI-compatible transport for Stage 5."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import time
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


def resolve_endpoint(port: int | str, api_base: str | None = None) -> str:
    if not api_base:
        return endpoint(port)
    if not api_base.startswith(("http://", "https://")):
        raise ValueError("Expected an HTTP or HTTPS API base")
    return api_base.rstrip("/")


def api_key() -> str | None:
    return os.getenv("OPSGUARD_API_KEY") or os.getenv("OPSGUARD_VLLM_API_KEY") or os.getenv("OPENAI_API_KEY")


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
    *, allow_external: bool = False,
) -> tuple[dict[str, Any], int | None]:
    """Request a single JSON action. Local prices are unknown even when usage is available."""
    import httpx

    if url not in _ENDPOINTS.values() and not (allow_external and url.startswith(("http://", "https://"))):
        raise ValueError("Expected an OpsGuard loopback endpoint on port 18100-18110")
    headers = {}
    if key := api_key():
        headers["Authorization"] = f"Bearer {key}"
    trust_env = allow_external and os.getenv("OPSGUARD_USE_ENV_PROXY") == "1"
    payload = {"model": model, "temperature": 0, "messages": messages, "max_tokens": tokens,
               "response_format": {"type": "json_object"}}
    retries = 0
    while True:
        try:
            response = httpx.post(url + "/chat/completions", trust_env=trust_env, headers=headers,
                                  timeout=timeout, json=payload)
        except httpx.HTTPError:
            if retries >= 2:
                raise
        else:
            if (response.status_code == 400 and "response_format" in payload
                    and "response_format" in response.text.casefold()):
                payload = {k: v for k, v in payload.items() if k != "response_format"}
                continue
            if response.status_code not in (429, 502, 503, 504) or retries >= 2:
                response.raise_for_status()
                break
        retries += 1
        time.sleep(0.25 * retries)
    data = response.json()
    content = data["choices"][0]["message"]["content"]
    try:
        action = json.loads(content)
    except (ValueError, TypeError):
        action = {}
        if isinstance(content, str) and "{" in content:
            try:
                action = json.loads(content[content.index("{"):content.rfind("}") + 1])
            except ValueError:
                pass
    return action if isinstance(action, dict) else {}, (data.get("usage") or {}).get("total_tokens")
