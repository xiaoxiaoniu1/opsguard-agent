"""Explicit, deterministic publication of the exact independently verified commit."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Awaitable, Callable

from agent.core.execution import run_command
from agent.core.run_context import RunContext
from agent.core.schema import PublicationResult, VerificationResult
from agent.core.verification import _environment, _git


class GitHubPublisher:
    """Disabled by default. Credentials belong here, never in the model workspace."""

    def __init__(self, *, owner: str, fork_owner: str, repo: str, base: str,
                 token: str, enabled: bool = False,
                 request_json: Callable[..., Awaitable[dict | list]] | None = None):
        if not all(re.fullmatch(r"[A-Za-z0-9_.-]+", s) for s in (owner, fork_owner, repo)):
            raise ValueError("invalid repository identity")
        self.owner, self.fork_owner, self.repo, self.base = owner, fork_owner, repo, base
        self.token, self.enabled = token, enabled
        self.request_json = request_json or self._request

    async def _request(self, method: str, path: str, body: dict | None, *, timeout_s: float):
        def request():
            data = json.dumps(body).encode() if body is not None else None
            req = urllib.request.Request("https://api.github.com" + path, data=data, method=method,
                                         headers={"Authorization": "Bearer " + self.token,
                                                  "Accept": "application/vnd.github+json",
                                                  "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout_s) as response:
                return json.load(response)
        if timeout_s <= 0:
            raise TimeoutError("publication deadline exceeded")
        async with asyncio.timeout(timeout_s):
            return await asyncio.to_thread(request)

    async def publish(self, verification: VerificationResult, *, repo: Path,
                      ctx: RunContext) -> PublicationResult:
        if not self.enabled:
            return PublicationResult(reason="publication_disabled")
        if (verification.status != "passed" or not verification.verified_commit
                or not verification.patch_sha256 or not verification.base_commit):
            return PublicationResult(status="failed", reason="verification_required")
        if not self.token:
            return PublicationResult(status="failed", reason="publisher_credentials_missing")
        try:
            head = await _git(["rev-parse", "HEAD"], repo, ctx)
            dirty = await _git(["status", "--porcelain", "--untracked-files=all"], repo, ctx)
            diff = await _git(["diff", "--binary", "--no-ext-diff", verification.base_commit, head], repo, ctx)
            if (head != verification.verified_commit or dirty
                    or hashlib.sha256((diff + "\n").encode()).hexdigest() != verification.patch_sha256):
                return PublicationResult(status="failed", reason="verified_artifact_changed")
            branch = "opsguard/" + ctx.run_id
            remote = f"https://github.com/{self.fork_owner}/{self.repo}.git"
            authorization = base64.b64encode(("x-access-token:" + self.token).encode()).decode()
            env = _environment(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.extraHeader",
                               GIT_CONFIG_VALUE_0="Authorization: Basic " + authorization)
            result = await run_command(["git", "-c", "core.hooksPath=/dev/null", "push", remote,
                                        f"{head}:refs/heads/{branch}"], cwd=repo, ctx=ctx,
                                       timeout_s=min(60, ctx.remaining_seconds()), env=env)
            if result.exit_code != 0 or result.status != "success":
                return PublicationResult(status="unknown", reason="push_unconfirmed")
            remote_head = await run_command(["git", "ls-remote", remote, "refs/heads/" + branch],
                                            cwd=repo, ctx=ctx, timeout_s=min(30, ctx.remaining_seconds()), env=env)
            if (remote_head.exit_code != 0 or remote_head.status != "success"
                    or remote_head.stdout.split()[:1] != [head]):
                return PublicationResult(status="unknown", reason="remote_head_unconfirmed")
            head_ref = f"{self.fork_owner}:{branch}"
            query = urllib.parse.urlencode({"head": head_ref, "base": self.base, "state": "open"})
            path = f"/repos/{self.owner}/{self.repo}/pulls"
            existing = await self.request_json("GET", path + "?" + query, None,
                                               timeout_s=min(10, ctx.remaining_seconds()))
            if existing:
                pr = existing[0]
            else:
                pr = await self.request_json("POST", path,
                    {"title": "OpsGuard verified repair", "head": head_ref, "base": self.base,
                     "body": f"Independent verification passed.\nBase: {verification.base_commit}\n"
                             f"Patch SHA256: {verification.patch_sha256}\nVerified commit: {head}"},
                    timeout_s=min(10, ctx.remaining_seconds()))
            # Read the authoritative PR after create/reuse; do not trust a model or URL string.
            number = int(pr["number"])
            pr = await self.request_json("GET", path + f"/{number}", None,
                                         timeout_s=min(10, ctx.remaining_seconds()))
            expected_url = f"https://github.com/{self.owner}/{self.repo}/pull/{number}"
            if (pr.get("html_url") != expected_url or pr.get("state") != "open"
                    or pr.get("head", {}).get("sha") != head
                    or pr.get("head", {}).get("ref") != branch
                    or pr.get("head", {}).get("repo", {}).get("full_name") != f"{self.fork_owner}/{self.repo}"
                    or pr.get("base", {}).get("ref") != self.base
                    or pr.get("base", {}).get("repo", {}).get("full_name") != f"{self.owner}/{self.repo}"):
                return PublicationResult(status="unknown", reason="pr_identity_or_head_mismatch")
            return PublicationResult(status="published", pr_url=expected_url, head_sha=head)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Publication may have succeeded remotely before a timeout. Never mislabel it as confirmed.
            return PublicationResult(status="unknown", reason="publication_unconfirmed:" + type(exc).__name__)
