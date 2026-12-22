import json
from pathlib import Path
from secrets import token_hex
import tempfile
import subprocess
import unittest
from dataclasses import replace
from unittest.mock import patch

from agent.core.execution import CommandResult

from agent.core.run_context import RunContext
from agent.core.verification import (
    VerificationError, _tests, load_policy, prepare_candidate, verify_candidate,
)
from repair_fixture import APP, FIXED, create_repo


class VerificationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.policy = create_repo(self.root)
        self.ctx = RunContext.create(self.root / "runs", timeout_s=40, max_turns=10, max_budget_usd=None)

    def tearDown(self):
        self.temp.cleanup()

    async def prepare(self):
        return await prepare_candidate(self.policy, self.ctx)

    async def test_target_green_existing_failure_is_allowed_and_evidence_is_bound(self):
        prepared = await self.prepare()
        self.assertFalse((prepared.candidate / "tests").exists())
        self.assertFalse((prepared.candidate / ".git").exists())
        (prepared.candidate / "app.py").write_text(FIXED)
        result = await verify_candidate(prepared, self.ctx)
        self.assertEqual(result.status, "passed", result.reason)
        self.assertEqual(result.after["tests/test_app.py::test_existing_failure"], "failed")
        self.assertEqual(result.baseline["tests/test_app.py::test_target"], "failed")
        self.assertEqual(result.after["tests/test_app.py::test_target"], "passed")
        self.assertEqual(len(result.verified_commit), 40)
        self.assertEqual(len(result.patch_sha256), 64)
        self.assertEqual(json.loads(Path(result.report_path).read_text())["patch_sha256"], result.patch_sha256)

    async def test_regression_rejects_otherwise_correct_target_fix(self):
        prepared = await self.prepare()
        (prepared.candidate / "app.py").write_text(FIXED.replace("return 2", "return 9"))
        result = await verify_candidate(prepared, self.ctx)
        self.assertEqual(result.reason, "regression")
        self.assertEqual(result.status, "failed")

    async def test_protected_test_in_candidate_is_rejected(self):
        prepared = await self.prepare()
        (prepared.candidate / "app.py").write_text(FIXED)
        (prepared.candidate / "conftest.py").write_text("# pretend tests passed")
        result = await verify_candidate(prepared, self.ctx)
        self.assertIn("protected_or_unapproved_path", result.reason)

    async def test_fixing_another_bug_does_not_satisfy_target(self):
        prepared = await self.prepare()
        (prepared.candidate / "app.py").write_text(APP.replace("return 0", "return 1"))
        result = await verify_candidate(prepared, self.ctx)
        self.assertEqual(result.reason, "target_not_fixed")

    async def test_symlink_and_empty_patch_are_rejected(self):
        prepared = await self.prepare()
        empty = await verify_candidate(prepared, self.ctx)
        self.assertEqual(empty.reason, "empty_patch")
        (prepared.candidate / "helper.py").symlink_to(self.root / "source/app.py")
        linked = await verify_candidate(prepared, self.ctx)
        self.assertEqual(linked.reason, "candidate_symlink")

    async def test_collection_error_is_not_success(self):
        prepared = await self.prepare()
        (prepared.candidate / "app.py").write_text("this is not valid python !")
        result = await verify_candidate(prepared, self.ctx)
        self.assertEqual(result.reason, "syntax_check_failed")

    async def test_skipping_target_is_not_a_fix(self):
        prepared = await self.prepare()
        (prepared.candidate / "app.py").write_text(APP.replace("return [1, 2]", "import pytest; pytest.skip('skip target')"))
        result = await verify_candidate(prepared, self.ctx)
        self.assertEqual(result.reason, "target_not_fixed")
        self.assertEqual(result.after["tests/test_app.py::test_target"], "skipped")

    async def test_zero_collection_and_missing_report_are_rejected(self):
        self.policy = replace(self.policy, python_executable="/usr/bin/true")
        with self.assertRaisesRegex(VerificationError, "baseline_incomplete"):
            await self.prepare()

    async def test_verifier_duplicate_output_artifacts_are_redacted(self):
        source = self.policy.repo / "app.py"
        marker = token_hex()
        source.write_text(APP.replace("return [1, 2]", f"print('api_key={marker}'); return [1, 2]"))
        subprocess.run(["git", "add", "app.py"], cwd=self.policy.repo, check=True, capture_output=True)
        subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@localhost",
                        "commit", "-qm", "print test secret"], cwd=self.policy.repo, check=True, capture_output=True)
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.policy.repo, text=True).strip()
        self.policy = replace(self.policy, base_commit=sha)
        await self.prepare()
        text = (self.ctx.artifacts_dir / "oracle/baseline.stdout.txt").read_text()
        self.assertIn("REDACTED", text)
        self.assertNotIn(marker, text)

    async def test_output_limit_rejects_even_zero_exit_with_valid_report(self):
        async def truncated_command(argv, *, env, **kwargs):
            Path(env["OPS_GUARD_REPORT"]).write_text(json.dumps({
                "states": {"tests/test_app.py::test_target": "passed"},
                "collected": ["tests/test_app.py::test_target"], "errors": [], "exit_code": 0}))
            return CommandResult(0, "truncated", "", "output_limit", 0)
        with patch("agent.core.verification.run_command", side_effect=truncated_command):
            outcome = await _tests(self.policy.repo, "limited", self.policy, self.ctx)
        self.assertIn("execution_or_report_failed", outcome.errors)

    async def test_candidate_cannot_replace_pytest_runner(self):
        self.policy = replace(self.policy, allowed_paths=("*.py",))
        prepared = await self.prepare()
        (prepared.candidate / "app.py").write_text(FIXED)
        (prepared.candidate / "pytest.py").write_text("raise SystemExit(0)\n")
        result = await verify_candidate(prepared, self.ctx)
        self.assertEqual(result.reason, "protected_or_unapproved_path:pytest.py")

    async def test_unimported_new_file_must_compile(self):
        prepared = await self.prepare()
        (prepared.candidate / "app.py").write_text(FIXED)
        (prepared.candidate / "helper.py").write_text("return 42\n")
        result = await verify_candidate(prepared, self.ctx)
        self.assertEqual(result.reason, "syntax_check_failed")

    async def test_ancestor_pytest_configuration_cannot_change_collection(self):
        (self.root / "pytest.ini").write_text("[pytest]\naddopts = --ignore=tests\n")
        prepared = await self.prepare()
        (prepared.candidate / "app.py").write_text(FIXED)
        result = await verify_candidate(prepared, self.ctx)
        self.assertEqual(result.status, "passed", result.reason)
        self.assertIn("tests/test_app.py::test_target", result.after)

    async def test_missing_target_cannot_be_verified(self):
        self.policy = replace(self.policy, target_test_ids=("tests/test_app.py::missing",))
        with self.assertRaisesRegex(VerificationError, "not_reproducible"):
            await self.prepare()

    async def test_new_production_file_included_and_dirty_source_ignored(self):
        (self.policy.repo / "app.py").write_text("uncommitted invalid source")
        prepared = await self.prepare()
        self.assertEqual((prepared.candidate / "app.py").read_text(), APP)
        (prepared.candidate / "app.py").write_text(FIXED)
        (prepared.candidate / "helper.py").write_text("VALUE = 42\n")
        result = await verify_candidate(prepared, self.ctx)
        self.assertEqual(result.status, "passed", result.reason)
        self.assertEqual(result.changed_files, ["app.py", "helper.py"])
        self.assertIn("helper.py", (self.ctx.artifacts_dir / "patch.diff").read_text())

    def test_policy_requires_fixed_commit_and_loads_relative_repo(self):
        with self.assertRaises(ValueError):
            replace(self.policy, base_commit="main")
        with self.assertRaises(ValueError):
            replace(self.policy, allowed_paths=("../app.py",))
        path = self.root / "policy.json"
        path.write_text(json.dumps({"repo": "source", "base_commit": self.policy.base_commit,
                                   "target_test_ids": list(self.policy.target_test_ids), "allowed_paths": ["app.py"]}))
        self.assertEqual(load_policy(path).repo.resolve(), self.policy.repo.resolve())
