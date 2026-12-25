"""Freeze the public Gemma split, run the official CLI and compare complete pairs."""
from __future__ import annotations

import argparse
from collections import defaultdict
from collections.abc import Callable, Collection
from importlib.metadata import version
import json
import os
from pathlib import Path
import random
import re
import runpy
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.server.common import GEMMA, api_key, digest, file_hash, freeze, resolve_endpoint, write

ARMS = {"C0": "C0", "C1": "C1", "C2": "v5", "C4": "v6", "C5": "v7"}
EXTRA_ARMS = {"C6": "v8", "C7": "v9"}
ALL_ARMS = {**ARMS, **EXTRA_ARMS}
SIZES = {"train_30": 30, "holdout_99": 99}


def _selection(parser: argparse.ArgumentParser, option: str, values: Collection[str], choices: Collection[str]) -> list[str]:
    if isinstance(values, str):
        values = [values]
    names = " ".join(values).replace(",", " ").split()
    if names == ["all"]:
        return list(choices)
    if not names or any(name not in choices for name in names):
        parser.error(f"{option}: choose from {', '.join(choices)} or all")
    return list(dict.fromkeys(names))


def split_ids(tasks: list[dict[str, Any]], subsets: Path) -> dict[str, list[str]]:
    """Use the supplied split when available, otherwise stratify deterministically."""
    by_repo: dict[str, list[str]] = defaultdict(list)
    for row in tasks:
        by_repo[row["repo"]].append(row["instance_id"])
    ids = {r["instance_id"] for r in tasks}
    if len(ids) != 129 or len(tasks) != 129:
        raise ValueError("expected exactly 129 unique public tasks")
    paths = {name: subsets / f"{name}.txt" for name in SIZES}
    if any(p.exists() for p in paths.values()):
        splits = {name: p.read_text().split() for name, p in paths.items() if p.exists()}
        for name in SIZES.keys() - splits.keys():
            splits[name] = sorted(ids - set(next(iter(splits.values()))))
    else:
        # Proportional quotas with largest remainders, independent of task order.
        rng = random.Random(20261201)
        quota = {k: 30 * len(v) // 129 for k, v in by_repo.items()}
        order = sorted(by_repo, key=lambda k: (-(30 * len(by_repo[k]) % 129), k))
        for k in order[:30 - sum(quota.values())]:
            quota[k] += 1
        train = sorted(i for k in order for i in rng.sample(sorted(by_repo[k]), quota[k]))
        splits = {"train_30": train, "holdout_99": sorted(ids - set(train))}
    if any(len(splits[k]) != n for k, n in SIZES.items()) or set.union(*map(set, splits.values())) != ids:
        raise ValueError("Gemma splits must be disjoint and cover all 129 tasks")
    return splits


def budget(path: Path) -> list[str]:
    """Forward each submission's explicit budget to the official evaluator."""
    config = (path / "eval_config.yaml").read_text()
    flags = []
    for key in ("timeout_seconds", "max_tool_calls", "max_time_minutes", "max_turns"):
        match = re.search(rf"(?m)^\s*{key}:\s*(\d+)\s*$", config)
        if not match:
            raise ValueError(f"missing {key} in {path}")
        flags.extend(["--" + key.replace("_", "-"), match[1]])
    return flags


def run_cell(
    directory: Path,
    ids: list[str],
    command: list[str] | None,
    identity: dict[str, str],
    analyze: Callable[..., dict[str, dict[str, Any]]],
    reference: dict[str, dict[str, Any]],
    evaluate: Callable[..., object],
) -> None:
    """Resume one arm and split, then rebuild the analysis in frozen ID order."""
    directory.mkdir(parents=True, exist_ok=True)
    results = directory / "task_results.jsonl"
    done: dict[str, dict[str, Any]] = {}
    # swegemma replaces its JSONL at completion. Keep each invocation separate
    # so resuming a subset cannot erase earlier results.
    for batch in sorted(directory.glob("batch-*/task_results.jsonl")):
        if json.loads((batch.parent / "identity.json").read_bytes()) != identity:
            raise ValueError("Gemma batch manifest mismatch")
        for line in batch.read_bytes().splitlines(keepends=True):
            if not line.endswith(b"\n"):
                continue
            row = json.loads(line)
            key = row["instance_id"]
            if key not in ids or any(k in row and row[k] != v for k, v in identity.items()):
                raise ValueError("unexpected Gemma task or manifest mismatch")
            safe = key.replace("/", "__")
            patch = f"patches/{safe}.patch"
            # The wheel appends the JSONL before writing the patch. A torn
            # final task must be retried, even when its JSON was complete.
            if size := row.get("agent_patch_size"):
                source = batch.parent / patch
                if not source.is_file() or len(source.read_bytes().decode(errors="replace")) != size:
                    continue
            if key in done:
                raise ValueError("unexpected or duplicate Gemma task")
            for rel in (patch, f"test_outputs/{safe}.log", f"traces/trace_{safe}.json"):
                source, dest = batch.parent / rel, directory / rel
                if source.is_file() and not dest.exists():
                    dest.parent.mkdir(exist_ok=True)
                    os.link(source, dest)
            done[key] = dict(row, **identity)
    missing = [key for key in ids if key not in done]
    if missing:
        if not command:
            raise ValueError("incomplete swegemma output")
        # Batch numbering can have gaps. Never reuse an earlier evaluation.
        number = 0
        while (batch := directory / f"batch-{number}").exists():
            number += 1
        batch.mkdir()
        write(batch / "identity.json", identity)
        evaluate([*command, "--results-dir", str(batch), "--task-ids", *missing], check=True)
        return run_cell(directory, ids, None, identity, analyze, reference, evaluate)
    temp = results.with_suffix(".tmp")
    temp.write_text("".join(json.dumps(done[k]) + "\n" for k in ids))
    temp.replace(results)
    write(directory / "summary.json", {"total_tasks": len(ids), "resolved": sum(r["resolved"] is True for r in done.values())})
    # Keep the Stage 2 per-task classifications portable without transferring gold patches.
    details = analyze(directory, reference)
    with temp.open("w") as stream:
        for key in ids:
            classification = details[key].copy()
            classification.pop("sequence", None)
            stream.write(json.dumps({**done[key], **classification}) + "\n")
    temp.replace(results)


def main(*, evaluator: Callable[..., object] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", type=Path, default=Path("gemma4"))
    parser.add_argument("--data-root", type=Path, default=Path("data/gemma4"))
    parser.add_argument("--output-dir", type=Path, default=Path("runs/gemma4"))
    parser.add_argument("--arms", nargs="+", help="Comma- or space-separated arms, or all (adds C6/v8 and C7/v9)")
    parser.add_argument("--splits", nargs="+", help="Select train_30 and/or holdout_99 (default: all)")
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--model", default=GEMMA)
    parser.add_argument("--api-base", default=os.getenv("OPSGUARD_API_BASE") or None)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.concurrency < 1:
        parser.error("positive concurrency required")
    arms = _selection(parser, "--arms", getattr(args, "arms", None) or ARMS, ALL_ARMS)
    selected_arms = {arm: ALL_ARMS[arm] for arm in arms}
    selected_splits = _selection(parser, "--splits", getattr(args, "splits", None) or SIZES, SIZES)
    out, assets = args.output_dir, args.assets
    model = getattr(args, "model", GEMMA)
    api_base = getattr(args, "api_base", None)
    url = resolve_endpoint(os.getenv("OPSGUARD_PORT", "18101"), api_base)
    tasks = args.data_root / "tasks.jsonl"
    cmd = ["swegemma", "eval", "--sandbox", "subprocess", "--tasks", str(tasks), "--snapshots-dir",
           str(args.data_root / "snapshots"), "--concurrency", str(args.concurrency)]
    analyzer = assets / "eval/analyze_results.py"
    if args.dry_run:
        print("dry-run", model, url, *cmd, {s: SIZES[s] for s in selected_splits}, selected_arms, analyzer)
        return
    os.environ.update(MODEL_PROXY_URL=url, PYTHONDONTWRITEBYTECODE="1")
    if key := api_key():
        os.environ["MODEL_PROXY_API_KEY"] = key
    if evaluator is None and version("swegemma") != "0.2.11":
        raise ValueError("install the synced swegemma 0.2.11 wheel")
    rows = [json.loads(line) for line in tasks.read_text().splitlines() if line.strip()]
    partitions = split_ids(rows, assets / "eval/subsets")
    splits = {name: partitions[name] for name in selected_splits}
    reference = {r["instance_id"]: r for r in rows}
    analyze = runpy.run_path(str(analyzer))["analyze"]
    sources = set(selected_arms.values())
    if "C1" in sources:
        sources.remove("C1")
        sources.update(("C0", "v5"))
    hashes = {p.relative_to(assets).as_posix(): file_hash(p) for v in sorted(sources)
              for p in sorted((assets / v).rglob("*")) if p.is_file()}
    manifest = freeze(out, dict(benchmark="gemma4", mode="scripted" if evaluator else "live_llm",
                                model=model, endpoint=url, external_api=bool(api_base), arms=selected_arms, splits=splits,
                                grade_version="swegemma-0.2.11", tasks_sha256=file_hash(tasks),
                                submissions=digest(hashes), analyzer=file_hash(analyzer), driver=file_hash(__file__)),
                      args.resume)
    for split, ids in splits.items():
        (out / f"{split}.txt").write_text("\n".join(ids) + "\n")
    with TemporaryDirectory(dir=out) as temp:
        submissions = {arm: assets / name for arm, name in selected_arms.items()}
        if "C1" in submissions:
            submissions["C1"] = shutil.copytree(assets / "C0", Path(temp) / "C1")
            for name in ("eval_config.yaml", "configs/sampling.yaml"):
                shutil.copy2(assets / "v5" / name, submissions["C1"] / name)
        if model != GEMMA:
            # swegemma reads model IDs from the submission, including v7's sub-agent.
            for arm, submission in submissions.items():
                if arm != "C1":
                    submission = submissions[arm] = shutil.copytree(submission, Path(temp) / arm)
                for path in [submission / "agent.yaml", *submission.glob("sub_agents/*.yaml")]:
                    path.write_text(re.sub(r"(?m)^model: .+$", lambda _: "model: " + json.dumps(model),
                                           path.read_text()))
        for split, ids in splits.items():
            paths = []
            for arm, submission in submissions.items():
                paths.append(out / arm / split)
                identity = {k: manifest[k] for k in ("manifest_id", "mode", "grade_version")}
                run_cell(paths[-1], ids, [*cmd, "--submission-dir", str(submission), *budget(submission)],
                         dict(identity, variant=arm, split=split), analyze, reference, evaluator or subprocess.run)
            subprocess.run([sys.executable, str(analyzer), *map(str, paths), "--tasks", str(tasks),
                            "--output", str(out / "analysis" / split)], check=True)


if __name__ == "__main__":
    main()
