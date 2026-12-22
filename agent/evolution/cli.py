"""Offline Skill evolution. Only evolve invokes the configured SDK on frozen observations.

mine/evolve take run directories containing report.json and events.jsonl.
Supply split, task_id and failure_class in the report or in --grades JSONL keyed
by run_id. Use --cases with {"dev": {...}, "val": {...}}, each mapping task IDs
to eval/contrastive_expected.json-style cases. Alert and snapshot may be inline
objects or JSON paths relative to the repository root.
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import asdict
import json
from pathlib import Path

from agent import config
from agent.evolution.gate import DualGateVerifier
from agent.evolution.miner import MiningResult, mine
from agent.evolution.proposer import propose
from agent.evolution.registry import SkillRegistry
from agent.evolution.schemas import Budget


def _parser() -> argparse.ArgumentParser:
    """Keep shared input and registry flags consistent across subcommands."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    subs = parser.add_subparsers(dest="command", required=True)
    for name in ("mine", "evolve", "status", "rollback"):
        command = subs.add_parser(name, description=__doc__ if name in ("mine", "evolve") else None)
        if name != "mine":
            command.add_argument("--registry", type=Path, default=config.RUNS_DIR / "evolution_registry")
        if name in ("mine", "evolve"):
            command.add_argument("runs", type=Path, nargs="+")
            command.add_argument("--grades", type=Path)
        if name == "evolve":
            command.add_argument("--cases", type=Path, required=True)
            command.add_argument("--target-skill", default="cheatsheet")
            command.add_argument("--failure-class")
            command.add_argument("--max-tool-calls", type=int, default=60)
            command.add_argument("--max-turns", type=int, default=config.TASK_MAX_TURNS)
            command.add_argument("--timeout-s", type=float, default=config.TASK_TIMEOUT_S)
        if name == "rollback":
            command.add_argument("version_id")
    return parser


def _mine(args: argparse.Namespace) -> MiningResult:
    """Read optional sidecar grades identically for inspection and evolution."""
    rows = args.grades.read_text(encoding="utf-8").splitlines() if args.grades else ()
    return mine(args.runs, grades=(json.loads(line) for line in rows if line.strip()))


def main(argv: Sequence[str] | None = None) -> None:
    """Run one offline operation and emit its result as a single JSON document."""
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "mine":
        print(json.dumps([asdict(p) for p in _mine(args).patterns], ensure_ascii=False, indent=2))
        return

    registry = SkillRegistry(args.registry)
    result: Mapping[str, object]
    if args.command == "evolve":
        mined = _mine(args)
        parent = registry.initialize()
        budget = Budget(
            max_tool_calls=args.max_tool_calls, max_turns=args.max_turns, timeout_s=args.timeout_s,
        )
        verifier = DualGateVerifier(registry, mined.runs, args.cases, budget=budget)
        candidates = [
            propose(pattern, parent, target_skill=args.target_skill)
            for pattern in mined.patterns
            if len(pattern.evidence) >= 2 and args.failure_class in (None, pattern.failure_class)
        ]
        if not candidates:
            parser.error("no matching failure with two distinct dev runs")
        reports = verifier.evolve(candidates)
        result = {**registry.current().metadata(), "gates": [r.model_dump() for r in reports]}
    elif args.command == "rollback":
        result = registry.rollback(args.version_id).metadata()
    else:
        result = registry.current().metadata() if registry.pointer.exists() else {"initialized": False}
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
