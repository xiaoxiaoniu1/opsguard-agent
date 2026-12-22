"""Synthetic fixtures shaped by swegemma 0.2.11 and adk-eval-core 0.1.0."""
import csv
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import analyze_results as ar


def diff(name):
    return f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n@@ -1 +1 @@\n-old\n+new\n"


def call(name, result=None, author="opsguard_fixer", **args):
    item = {"function_name": name, "arguments": args, "extra": {"author": author}}
    return {"source": "agent", "tool_calls": [item],
            "observation": {"content": json.dumps(result or {"status": "ok"}), "extra": {"tool_name": name}}}


EDIT = call("edit_file", filepath="x.py")
FAIL = call("edit_file", {"status": "error", "error_type": "FileEditError"}, filepath="x.py")
TEST = call("run_command", command="python3 -m pytest tests/test_x.py")
SUBMIT = call("submit_patch")


def fixture(root, key, steps, patch, resolved=False, error=None):
    for d in ["traces", "patches", "test_outputs"]:
        (root / d).mkdir(parents=True, exist_ok=True)
    if steps is not None:
        trace = {"schema_version": "ATIF-v1.7", "steps": steps}
        (root / f"traces/trace_{key}.json").write_text(json.dumps(trace))
    if patch:
        (root / f"patches/{key}.patch").write_text(patch)
    with (root / "task_results.jsonl").open("a") as stream:
        stream.write(json.dumps({"instance_id": key, "resolved": resolved, "agent_patch_size": len(patch),
                                 "duration_seconds": 12.3, "error": error}) + "\n")


@pytest.mark.parametrize("index,steps,patch", [
    (0, [EDIT, SUBMIT], diff("x.py")), (1, [], ""), (2, [call("edit_file", filepath="tests/a.py")], diff("tests/a.py")),
    (3, [EDIT], ""), (4, [FAIL, FAIL], diff("other.py")), (5, [FAIL, FAIL, EDIT], diff("x.py")),
    (6, [TEST, EDIT], diff("x.py")), (7, [EDIT, TEST], diff("x.py"))])
def test_classes(tmp_path, index, steps, patch):
    fixture(tmp_path, "task", steps, patch, index == 0, "Agent exceeded tool call budget (28 calls)")
    if index <= 1:
        (tmp_path / "test_outputs/task.log").write_text("Failed to apply agent patch")
    (tmp_path / "summary.json").write_text(json.dumps({"total_tasks": 1, "resolved": int(index == 0)}))
    row = ar.analyze(tmp_path, {"task": {"patch": diff("x.py")}})["task"]
    assert row["failure_class"] == ar.CLASSES[index]
    assert row["elapsed_s"] == 12.3


def test_counts_and_nested_calls():
    steps = [call("get_status"), call("code_analyzer", request="where?"),
             call("run_command", author="code_analyzer", command="grep token"),
             call("read_file", filepath="x.py"), FAIL, FAIL, EDIT,
             call("run_command", {"error_type": "TimeoutExceeded"}, command="pytest"), SUBMIT]
    steps += [{"source": "system", "message": text + " more."} for text in ar.NUDGES]
    row = ar.trace_metrics({"steps": steps}, {})
    assert row["paid_calls"] == 6 and row["first_source_edit_call"] == 5
    assert row["repeated_calls"] == 2 and row["edit_failures"] == 2
    assert row["cmd_timeouts"] == 1 and row["submitted"] and row["end_reason"] == "submitted"
    assert row["nudges"] == 3 and row["analyzer_calls"] == 1 and row["post_delegation_searches"] == 1
    assert row["checked_after_edit"] is True


def test_multi_call_and_detached_result():
    batch = {"tool_calls": [FAIL["tool_calls"][0], TEST["tool_calls"][0]], "observation": TEST["observation"]}
    obs = {"source": "system", "observation": FAIL["observation"]}
    trace = {"steps": [batch, obs, call("run_command", command="python3 /tmp/ogt.py edit x.py"),
                       call("run_command", command="python3 /tmp/ogt.py check")]}
    row = ar.trace_metrics(trace, {"tool_calls": 4})
    assert row["edit_failures"] == 1 and row["first_source_edit_call"] == 3 and row["checked_after_edit"]


def test_missing_data_and_two_way_flip(tmp_path):
    for label, yes in [("C4", True), ("C5", False)]:
        root = tmp_path / label
        fixture(root, "t1", [EDIT, TEST], diff("x.py"), yes)
        fixture(root, "t2", [EDIT, TEST], diff("x.py"), not yes)
        fixture(root, "t3", None, "", None)
        fixture(root, "t4", None, "")
    runs = {p.name: ar.analyze(p) for p in sorted(tmp_path.iterdir())}
    assert runs["C4"]["t3"]["resolved"] is None and runs["C4"]["t3"]["paid_calls"] is None
    assert runs["C4"]["t4"]["failure_class"] == "unknown"
    md, table = ar.report(runs, tmp_path / "out")
    assert "|t1|RESOLVED|WRONG_FIX|" in md.read_text()
    assert "|t2|WRONG_FIX|RESOLVED|" in md.read_text()
    with table.open(encoding="utf-8-sig") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 8 and rows[0]["touched_gold_file"] == ""
    assert rows[0]["patch_files"] == "1" and rows[0]["patch_lines"] == "2"
    (tmp_path / "C4/summary.json").write_text('{"total_tasks": 10}')
    with pytest.raises(ValueError, match="disagrees"):
        ar.analyze(tmp_path / "C4")


def test_protected_patch_and_end_reasons():
    assert ar.patch_stats(diff("x.py") + diff("testing/x.py") + diff("setup.cfg")) == ({"x.py"}, 2)
    assert ar.end_reason("Agent exceeded session timeout", False, 0) == "time_budget"
    assert ar.end_reason("Agent exceeded turns budget", False, 0) == "turns"
    assert ar.end_reason("", False, 3) == "nudge_limit"
    assert ar.end_reason("bad response", False, 0) == "error"


def test_official_atif_dataclass_serialization():
    trace = ar.read_json(Path(__file__).parent / "fixtures/trace_scripted.json")
    row = ar.trace_metrics(trace, {})
    assert row["paid_calls"] == 2 and row["first_source_edit_call"] == 2 and row["submitted"]


def test_unknown_edit_does_not_count_as_no_edit():
    step = {"source": "agent", "tool_calls": EDIT["tool_calls"]}
    row = ar.trace_metrics({"steps": [step]}, {})
    assert row["source_edited"] is None
    assert ar.failure_class(dict(row, resolved=False, patch_empty=True)) == "unknown"
