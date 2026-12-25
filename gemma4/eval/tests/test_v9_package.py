"""Offline checks for the v9 submission and opt-in Gemma matrix."""
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import pytest

from eval import report_suite
from scripts.server import gemma_matrix as matrix
from scripts.server.common import ROOT, digest, file_hash


ASSETS = ROOT / "gemma4"
V9 = ASSETS / "v9"
MEMBERS = [
    "LICENSE.txt", "NOTICE.md", "agent.yaml", "configs/sampling.yaml", "eval_config.yaml",
    "prompts/system.md", "source_manifest.json", "授权条款.md",
]


def test_v9_contract():
    assert sorted(p.relative_to(V9).as_posix() for p in V9.rglob("*") if p.is_file()) == MEMBERS
    for name in ("LICENSE.txt", "授权条款.md"):
        assert (V9 / name).read_bytes() == (ASSETS / "C0" / name).read_bytes()
    assert (V9 / "configs/sampling.yaml").read_bytes() == (ASSETS / "v5/configs/sampling.yaml").read_bytes()
    assert matrix.budget(V9) == [
        "--timeout-seconds", "240", "--max-tool-calls", "28", "--max-time-minutes", "8", "--max-turns", "80",
    ]
    prompt = (V9 / "prompts/system.md").read_text()
    assert not set("{}") & set(prompt) and "call submit_patch again" not in prompt.lower()
    assert all(term in prompt for term in (
        "28 paid calls", "8 minutes", "Calls 6-12", "budget_warning", "Stop-on-Green",
        "timeout -k 2s 90s", "timeout -k 2s 30s", "150s", "git add -N", "git status --short",
    ))
    gate = prompt.split("# Step 5", 1)[1]
    assert gate.index("git diff --stat _swegemma_baseline") < gate.index("git diff _swegemma_baseline")
    assert "non-empty" in gate and "submit_patch once" in gate and "ends the session" in gate


def test_v9_archive():
    def build():
        buf = BytesIO()
        with ZipFile(buf, "w") as package:
            for name in MEMBERS:
                entry = ZipInfo(name, (2026, 12, 1, 0, 0, 0))
                entry.create_system = 3
                entry.external_attr = 0o100644 << 16
                package.writestr(entry, (V9 / name).read_bytes(), compress_type=ZIP_DEFLATED)
        return buf.getvalue()

    expected = build()
    assert expected == build()
    # runs/ is ignored in clean checkouts.
    folder = ROOT / "runs/v9_submission"
    validator = folder / "validate_package.py"
    if validator.is_file():
        subprocess.run([sys.executable, validator], check=True)
        assert (folder / "submission.zip").read_bytes() == expected
        checks = json.loads((folder / "package_checks.json").read_bytes())
        assert checks["archive_sha256"] == file_hash(folder / "submission.zip")


def test_selected_matrix_and_pairs(tmp_path, monkeypatch):
    out = tmp_path / "results"
    tasks = [dict(repo="example", instance_id=f"x{i}") for i in range(129)]
    (tmp_path / "tasks.jsonl").write_text("".join(json.dumps(row) + "\n" for row in tasks))
    argv = ["gemma_matrix", "--data-root", str(tmp_path), "--assets", str(ASSETS),
            "--output-dir", str(out), "--model", "fixture", "--arms", "C2,C6,C7", "--splits", "train_30"]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(os, "environ", os.environ.copy())
    seen = []

    def evaluate(cmd, check):
        batch = Path(cmd[cmd.index("--results-dir") + 1])
        arm = batch.parents[1].name
        staged = Path(cmd[cmd.index("--submission-dir") + 1])
        assert check and staged.is_relative_to(out) and 'model: "fixture"' in (staged / "agent.yaml").read_text()
        assert cmd[cmd.index("--timeout-seconds") + 1] == ("120" if arm == "C6" else "240")
        ids = cmd[cmd.index("--task-ids") + 1:]
        assert len(ids) == 30 and batch.parent.name == "train_30"
        seen.append((arm, staged))
        (batch / "task_results.jsonl").write_text("".join(
            json.dumps(dict(instance_id=key, resolved=arm == "C7")) + "\n" for key in ids
        ))

    matrix.main(evaluator=evaluate)
    arms = {"C2": "v5", "C6": "v8", "C7": "v9"}
    assert [arm for arm, _ in seen] == list(arms) and not any(path.exists() for _, path in seen)
    manifest = json.loads((out / "manifest.json").read_bytes())
    assert manifest["arms"] == arms and list(manifest["splits"]) == ["train_30"]
    assert manifest["submissions"] == digest({
        f"{version}/{name}": file_hash(ASSETS / version / name) for version in arms.values() for name in MEMBERS
    })
    assert not (out / "holdout_99.txt").exists()
    panel, = report_suite.matrix_panels(out, "gemma4")
    assert panel["planned"] == 30 and set(panel["arms"]) == set(arms)
    assert len(panel["pairs"]) == 3
    pair = next(p for p in panel["pairs"] if (p["left"], p["right"]) == ("C6", "C7"))
    assert pair["gains"] == manifest["splits"]["train_30"] and pair["paired_known"] == 30
    argv[argv.index("C2,C6,C7"):argv.index("--splits")] = list(arms)
    argv.append("--resume")
    matrix.main(evaluator=evaluate)
    assert len(seen) == 3


def test_matrix_selection_dry_run(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["gemma_matrix", "--dry-run", "--arms", "all"])
    matrix.main()
    assert str(matrix.ALL_ARMS) in capsys.readouterr().out
    for option, value in (("--arms", "C3"), ("--splits", "typo")):
        monkeypatch.setattr(sys, "argv", ["gemma_matrix", "--dry-run", option, value])
        with pytest.raises(SystemExit) as error:
            matrix.main()
        assert error.value.code == 2


def test_optional_pairs_do_not_change_five_arm_release_gate():
    required = report_suite.GEMMA_ARMS
    assert required == ("C0", "C1", "C2", "C4", "C5")
    panel = dict(planned=99, arms={arm: dict(known=99, passed=1) for arm in required},
                 pairs=[dict(left="C0", right="C5", paired_known=99),
                        dict(left="C5", right="C7", paired_known=2)])
    assert "C5 1/99" in report_suite._live_evidence(panel, 99, required)
    panel["pairs"][0]["paired_known"] = 98
    assert report_suite._live_evidence(panel, 99, required) == report_suite.PENDING
