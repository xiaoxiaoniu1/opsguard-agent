"""Compare local swegemma runs. The gold patch is read only for post-run file overlap."""
from __future__ import annotations

import argparse
import ast
from collections import Counter
import csv
from datetime import date
from itertools import combinations
import json
from pathlib import Path, PurePosixPath
import re
from statistics import mean, median

PAID = {"run_command", "read_file", "edit_file", "write_file", "get_code_subgraph",
        "get_code_neighbors", "search_similar_code"}
NUDGES = ("Your previous response reached the token limit before the tool call finished closing",
          "Your previous response reached the token limit while thinking before a tool call was completed.",
          "Please continue your work using the available tools, or call submit_patch when")
CLASSES = ("RESOLVED", "PATCH_APPLY_FAILED", "EMPTY_PATCH_NO_EDIT", "EMPTY_PATCH_REVERTED",
           "WRONG_LOCATION", "EDIT_TOOL_STRUGGLE", "BUDGET_EXHAUSTED_UNVERIFIED", "WRONG_FIX")
METRICS = ("patch_empty", "patch_files", "patch_lines", "touched_gold_file", "paid_calls", "elapsed_s",
           "first_source_edit_call", "edit_failures", "repeated_calls", "cmd_timeouts", "nudges",
           "submitted", "delegated", "analyzer_calls", "post_delegation_searches")


def protected(name):
    path = PurePosixPath(name)
    return (path.name in {"conftest.py", "pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini",
                          "setup.cfg", "sitecustomize.py", "usercustomize.py", "_swegemma_stubs.py"}
            or path.name.endswith(".pth") or (path.suffix == ".py" and (
                path.name.startswith("test_") or path.name.endswith("_test.py")
                or bool({"tests", "test", "testing"} & {p.lower() for p in path.parts[:-1]}))))


def patch_stats(patch, extra=()):
    files, count = set(), 0
    for part in re.split(r"(?m)(?=^diff --git )", patch):
        header, *hunks = re.split(r"(?m)^@@ [^\n]*@@[^\n]*\n?", part)
        paths = []
        for value in re.findall(r"(?m)^(?:--- |\+\+\+ |rename from |rename to )([^\t\n]+)", header):
            if value.startswith('"'):
                value = ast.literal_eval(value).encode("latin1").decode("utf-8", "replace")
            if value != "/dev/null":
                paths.append(re.sub("^[ab]/", "", value))
        if not paths and header.startswith("diff --git "):
            paths = header.splitlines()[0][len("diff --git a/"):].split(" b/", 1)
        if not paths or any(protected(n) or n in extra for n in paths):
            continue
        files.add(paths[-1])
        count += sum(line.startswith(("+", "-")) for hunk in hunks for line in hunk.splitlines())
    return files, count


def trace_calls(steps):
    """Pair ATIF calls with same-step or later system observations in emission order."""
    pending, calls = [], []
    for step in steps:
        for item in step.get("tool_calls", []):
            call = dict(item, author=item.get("extra", {}).get("author", step.get("extra", {}).get("author")))
            calls.append(call)
            pending.append(call)
        obs = step.get("observation") or {}
        for result in obs.get("results", [obs] if obs else []):
            ident = result.get("tool_call_id")
            name = result.get("extra", {}).get("tool_name")
            for call in pending:
                if ident and call.get("tool_call_id") != ident:
                    continue
                if name and call["function_name"] != name:
                    continue
                content = result.get("content")
                if isinstance(content, str):
                    try:
                        content = json.loads(content)
                    except ValueError:
                        content = None
                if isinstance(content, dict):
                    call["result"] = content
                pending.remove(call)
                break
    return calls


def end_reason(error, submitted, nudges):
    if submitted:
        return "submitted"
    for key, terms in (("tool_budget", ("tool call budget", "tool_budget")),
                       ("time_budget", ("session timeout", "time budget", "time_budget")),
                       ("turns", ("turns budget", "maximum allowed llm turns", "turn budget"))):
        if any(text in error.lower() for text in terms):
            return key
    if nudges is not None and nudges >= 3:
        return "nudge_limit"
    return "error" if error else None


def trace_metrics(trace, task):
    steps = trace.get("steps") if trace else None
    row = {k: None for k in ("first_source_edit_call", "edit_failures", "repeated_calls", "cmd_timeouts",
                            "nudges", "submitted", "checked_after_edit", "delegated", "analyzer_calls",
                            "post_delegation_searches", "sequence", "source_edited")}
    row["paid_calls"] = task.get("tool_calls")
    error = task.get("error") or ""
    if steps is not None:
        calls = trace_calls(steps)
        names = [c["function_name"] for c in calls]
        nudges = sum(s.get("extra", {}).get("event_type") == "continuation_nudge"
                     or str(s.get("message", "")).startswith(NUDGES) for s in steps)
        row.update(edit_failures=0, repeated_calls=0, cmd_timeouts=0, nudges=nudges,
                   submitted="submit_patch" in names, source_edited=False, delegated="code_analyzer" in names,
                   sequence=" → ".join(names), analyzer_calls=0)
        paid = 0
        prev = None
        for call in calls:
            name, args, author = call["function_name"], call["arguments"], call.get("author")
            response = call.get("result", {})
            paid += name in PAID
            row["repeated_calls"] += (name, args) == prev
            prev = name, args
            row["edit_failures"] += name == "edit_file" and response.get("error_type") == "FileEditError"
            row["cmd_timeouts"] += response.get("error_type") == "TimeoutExceeded"
            command = args.get("command", "") if name == "run_command" else ""
            if name == "code_analyzer":
                row["post_delegation_searches"] = 0
            if author == "code_analyzer":
                row["analyzer_calls"] += name in PAID
            elif row["post_delegation_searches"] is not None and not row["source_edited"]:
                if name == "read_file" or re.search(r"\b(locate|grep|rg|sed|cat|find)\b", command):
                    row["post_delegation_searches"] += 1
            edit = re.search(r"\bogt\.py\s+edit\s+['\"]?([^'\"\s]+)", command)
            if name in {"edit_file", "write_file"} or edit:
                path = edit[1] if edit else args.get("filepath")
                if path and not protected(path) and not path.startswith("/tmp/"):
                    if response.get("status") == "ok":
                        if row["first_source_edit_call"] is None:
                            row["first_source_edit_call"] = paid
                        row.update(source_edited=True, checked_after_edit=False)
                    elif not response and row["source_edited"] is False:
                        row["source_edited"] = None
            elif row["source_edited"] and re.search(
                    r"\b(pytest|py_compile|compileall|unittest|tox|assert)\b|ogt\.py\s+(check|trace)\b|python3?\s+\S*repro", command):
                row["checked_after_edit"] = True
        if row["paid_calls"] is None:
            row["paid_calls"] = paid
        if row["delegated"] and not any(c.get("author") == "code_analyzer" for c in calls):
            row["analyzer_calls"] = None  # nested ADK sessions can omit child events
    row["end_reason"] = end_reason(error, row["submitted"], row["nudges"])
    return row


def failure_class(row, log=""):
    if row["resolved"] is True:
        return CLASSES[0]
    if row["resolved"] is not False:
        return "unknown"
    if "Failed to apply agent patch" in log:
        return CLASSES[1]
    if row["patch_empty"] is None:
        return "unknown"
    if row["patch_empty"]:
        if row["source_edited"] is None:
            return "unknown"
        return CLASSES[3] if row["source_edited"] else CLASSES[2]
    if row["touched_gold_file"] is False:
        return CLASSES[4]
    if row["edit_failures"] is None:
        return "unknown"
    if row["edit_failures"] >= 2:
        return CLASSES[5]
    if row["end_reason"] in {"time_budget", "tool_budget", "turns"} and row["checked_after_edit"] is False:
        return CLASSES[6]
    return CLASSES[7]


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def json_lines(path):
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                yield json.loads(line)


def analyze(directory, reference=None):
    directory = Path(directory)
    summary = read_json(directory / "summary.json")
    rows = {}
    for task in json_lines(directory / "task_results.jsonl"):
        key = task["instance_id"]
        if key in rows:
            raise ValueError(f"Duplicate task {key} in {directory}")
        safe = key.replace("/", "__")
        patch = directory / "patches" / (safe + ".patch")
        log = directory / "test_outputs" / (safe + ".log")
        trace = read_json(directory / "traces" / ("trace_" + safe + ".json"))
        ref = (reference or {}).get(key, {})
        extra = ref.get("test_files") or []
        gold = ref.get("patch")
        files = lines = hit = None
        if patch.is_file() or task.get("agent_patch_size") == 0:
            files, lines = patch_stats(patch.read_text(errors="replace") if patch.is_file() else "", extra)
            if gold:
                hit = bool(files & patch_stats(gold, extra)[0])
        resolved = task.get("resolved")
        row = dict(instance_id=key, resolved=resolved if isinstance(resolved, bool) else None,
                   patch_empty=not files if files is not None else None, patch_lines=lines,
                   patch_files=len(files) if files is not None else None, touched_gold_file=hit,
                   elapsed_s=task.get("duration_seconds"), **trace_metrics(trace, task))
        message = (task.get("error") or "") + (log.read_text(errors="replace") if log.is_file() else "")
        row["failure_class"] = failure_class(row, message)
        rows[key] = row
    if summary and (summary.get("total_tasks", len(rows)) != len(rows)
                    or summary.get("resolved", sum(r["resolved"] is True for r in rows.values()))
                    != sum(r["resolved"] is True for r in rows.values())):
        raise ValueError(f"summary.json disagrees with task_results.jsonl in {directory}")
    return rows


def report(runs, output, stamp=None):
    output.mkdir(exist_ok=True, parents=True)
    stem = stamp or date.today().isoformat()
    md, csv_path = output / f"{stem}_report.md", output / f"{stem}_per_task.csv"
    lines = ["# swegemma 逐题对照", "", "仅统计提供的本地运行。未知结果不计入通过率分母。数值均使用有记录的题。"]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = None
        for label, rows in runs.items():
            values = list(rows.values())
            known = sum(r["resolved"] is not None for r in values)
            solved = sum(r["resolved"] is True for r in values)
            rate = f"{solved/known:.2%}" if known else "NA"
            lines.extend(["", "## " + label, "", f"通过 {solved}/{known}（{rate}），未知 {len(rows)-known} 题。",
                          "", "|指标|有记录题数|中位数|均值|", "|---|---:|---:|---:|"])
            for metric in METRICS:
                sample = [float(r[metric]) for r in values if r[metric] is not None]
                stats = f"{median(sample):.3f}|{mean(sample):.3f}" if sample else "NA|NA"
                lines.append(f"|{metric}|{len(sample)}|{stats}|")
            counts = Counter(r["failure_class"] for r in values)
            lines.extend(["", "|分类|数量|", "|---|---:|", *(f"|{k}|{counts[k]}|" for k in (*CLASSES, "unknown"))])
            lines.extend(["", "### 代表性失败", ""])
            failures = [r for r in values if r["resolved"] is False]
            failures.sort(key=lambda r: (-counts[r["failure_class"]], -(r["paid_calls"] or 0), r["instance_id"]))
            picked = {}
            for row in failures:
                picked.setdefault(row["failure_class"], row)
            examples = list(picked.values()) + [r for r in failures if r not in picked.values()]
            for row in examples[:3]:
                lines.append(f"- {row['instance_id']} · {row['failure_class']} · {(row['sequence'] or 'NA')[:400]}")
            for row in values:
                if writer is None:
                    writer = csv.DictWriter(stream, fieldnames=["run", *row])
                    writer.writeheader()
                writer.writerow(dict(run=label, **row))
    for (a, left), (b, right) in combinations(runs.items(), 2):
        paired = sorted(k for k in left.keys() & right.keys()
                        if left[k]["resolved"] is not None and right[k]["resolved"] is not None)
        lines.extend(["", f"## {a} 与 {b} 的逐题翻转", "", f"双方结果均已知的共同题共 {len(paired)} 道。",
                      "", f"|题号|{a}|{b}|{b} 委派|", "|---|---|---|---|"])
        for key in paired:
            if left[key]["resolved"] != right[key]["resolved"]:
                flag = right[key]["delegated"]
                lines.append(f"|{key}|{left[key]['failure_class']}|{right[key]['failure_class']}|{flag if flag is not None else 'NA'}|")
        delegated = [k for k in paired if right[k]["delegated"]]
        if delegated:
            lines.extend(["", f"### {b} 委派题", "", f"|题号|{a}|{b}|", "|---|---|---|"])
            lines.extend(f"|{k}|{left[k]['failure_class']}|{right[k]['failure_class']}|" for k in delegated)
    md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return md, csv_path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", nargs="+", type=Path)
    parser.add_argument("--tasks", type=Path, help="Optional tasks.jsonl, only for grading file overlap")
    parser.add_argument("--output", type=Path, default=Path(__file__).parent / "reports")
    args = parser.parse_args()
    ref = {r["instance_id"]: r for r in json_lines(args.tasks)} if args.tasks else {}
    runs = {}
    for path in args.runs:
        key = "/".join(path.resolve().parts[-2:])
        if key in runs:
            parser.error(f"Duplicate run label {key}")
        runs[key] = analyze(path, ref)
    print(*report(runs, args.output), sep="\n")


if __name__ == "__main__":
    main()
