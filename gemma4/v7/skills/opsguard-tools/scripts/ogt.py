"""Small standard-library code tools. The graph is internal, tool replies are bounded."""
from __future__ import annotations

import ast
from bisect import bisect_right
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
import difflib
import io
from itertools import islice
import json
import os
from pathlib import Path, PurePosixPath
import re
import signal
import stat
import subprocess
import sys
import tempfile
import textwrap
import tokenize
from typing import Any

_LIMIT = 3999  # CLI appends a newline.
SCRATCH_FILE_RE = re.compile(r"(repro|debug|scratch)([-_0-9][\w.-]*)?\.(py|txt|log)")
_PROTECTED_PARTS = {"test", "tests", "testing", "eval", "__pycache__", "site-packages", "node_modules", "venv"}
_CONFIG = {"conftest.py", "pytest.ini", "pytest.toml", "pyproject.toml", "setup.py",
           "setup.cfg", "tox.ini", "sitecustomize.py", "usercustomize.py", "BUGS.md",
           "_swegemma_stubs.py", "grader.py", "expected.json", "pytest.py", "ops_guard_trusted_report.py"}


def is_protected_path(name: str) -> bool:
    """Identify metadata, tests and configuration excluded from production edits."""
    parts = PurePosixPath(name).parts
    if not parts or any(part.startswith(".") or part in _PROTECTED_PARTS for part in parts):
        return True
    filename = parts[-1]
    return (filename in _CONFIG or filename.startswith(("requirements", "test_"))
            or filename.endswith(("_test.py", ".pyc", ".pyo", ".pth")))


_CONTROL_KEYS = {"ok", "truncated", "error", "status", "count", "exit_code", "line", "baseline_known"}


def _json_size(value: Any) -> int:
    """Measure the wire format used by both the CLI and the MCP server."""
    return len(json.dumps(value, ensure_ascii=False))


def _shrink_fields(fields: dict[str, Any]) -> dict[str, Any]:
    """Shorten one payload branch, copying only the containers on that path."""
    optional = [key for key, value in fields.items()
                if key not in _CONTROL_KEYS or isinstance(value, (list, dict))]
    candidates = [key for key in optional if isinstance(fields[key], (str, list, dict)) and fields[key]]
    # Cut wide maps in batches instead of serializing once per tiny field.
    if 0 < len(candidates) <= 32:
        key = max(candidates, key=lambda k: _json_size(fields[k]))
        value = fields[key]
        if isinstance(value, dict):
            smaller = _shrink_fields(value)
        elif isinstance(value, list) and len(value) <= 32:
            smaller = value[:-1]
        else:
            smaller = value[:len(value) // 2]
        if smaller != value:
            return {**fields, key: smaller}

    # Keep a deterministic prefix when even keys or scalar fields exceed the limit.
    drop = set(optional[len(optional) // 2:])
    return {key: value for key, value in fields.items() if key not in drop}


def bound_payload(**result: Any) -> dict[str, Any]:
    """Bound a JSON reply without mutating inputs or shortening control fields.

    Control fields alone must fit the budget. If they cannot, preserve them
    intact instead of looping or returning a misleading partial error.
    """
    while _json_size(result) > _LIMIT:
        result["truncated"] = True
        smaller = _shrink_fields(result)
        if smaller == result:
            break
        result = smaller
    return result


def resolve_safe_path(root: Path, name: str) -> Path:
    """Resolve a repository-relative path without following any symlink."""
    path = Path(name)
    if root.is_symlink() or path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValueError("unsafe_path")
    current = root
    for piece in path.parts:
        current = current / piece
        if current.is_symlink():
            raise ValueError("symlink")
    return current


# Backwards-compatible names for existing clients and standalone scripts.
_protected = is_protected_path
_path = resolve_safe_path
_bounded = bound_payload
_SCRATCH = SCRATCH_FILE_RE


@dataclass
class Symbol:
    """A qualified Python definition and the names it calls."""

    name: str
    kind: str
    start: int
    end: int
    calls: set[str] = field(default_factory=set)


@dataclass
class RepoGraph:
    """Production symbols and import edges keyed by repository-relative path."""

    symbols: dict[str, list[Symbol]] = field(default_factory=dict)
    imports: dict[str, set[str]] = field(default_factory=dict)

    def importers(self, names: Iterable[str]) -> set[str]:
        """Return direct importers of the supplied Python files."""
        modules = {re.sub(r"\.__init__$", "", n[:-3].replace("/", ".")) for n in names if n.endswith(".py")}
        return {file for file, edges in self.imports.items()
                if any(mod == edge or mod.endswith("." + edge)
                       for mod in modules for edge in edges)}


def _imports(tree: ast.Module, name: str) -> set[str]:
    """Resolve top-level imports relative to the source file."""
    edges = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            edges.update(item.name for item in node.names)
        elif isinstance(node, ast.ImportFrom):
            prefix = name.split("/")[:-node.level] if node.level else []
            module = ".".join(prefix + ([node.module] if node.module else []))
            if module:
                edges.add(module)
            edges.update(".".join(filter(None, (module, item.name))) for item in node.names)
    return edges


class _Definitions(ast.NodeVisitor):
    """Track nested definitions while collecting calls for the innermost scope."""

    def __init__(self) -> None:
        self.stack: list[Symbol] = []
        self.symbols: list[Symbol] = []

    def visit_ClassDef(self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        """Index classes, functions and methods using their enclosing scope."""
        kind = "class" if isinstance(node, ast.ClassDef) else "function"
        if kind == "function" and self.stack and self.stack[-1].kind == "class":
            kind = "method"
        name = self.stack[-1].name + "." + node.name if self.stack else node.name
        symbol = Symbol(name, kind, node.lineno, node.end_lineno or node.lineno)
        self.symbols.append(symbol)
        self.stack.append(symbol)
        self.generic_visit(node)
        self.stack.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef

    def visit_Call(self, node: ast.Call) -> None:
        """Collect simple and attribute calls for the active function."""
        if self.stack and self.stack[-1].kind != "class":
            if isinstance(node.func, ast.Name):
                self.stack[-1].calls.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                self.stack[-1].calls.add(node.func.attr)
        self.generic_visit(node)


def build_repo_graph(root: Path) -> RepoGraph:
    """Index production Python files, retaining broken files for literal lookup."""
    graph = RepoGraph()
    if root.is_symlink():
        return graph
    for folder, dirs, files in os.walk(root):
        base = Path(folder)
        dirs[:] = sorted(d for d in dirs if not is_protected_path(d) and not (base / d).is_symlink())
        for file in sorted(files):
            path = base / file
            if not file.endswith(".py") or is_protected_path(file) or path.is_symlink() or not path.is_file():
                continue
            name = path.relative_to(root).as_posix()
            graph.symbols[name], graph.imports[name] = [], set()
            try:
                tree = ast.parse(path.read_bytes(), filename=name)
            except (OSError, SyntaxError, ValueError, RecursionError):
                continue  # Still searchable by literal even when the input is broken.
            visitor = _Definitions()
            try:
                visitor.visit(tree)
            except RecursionError:
                continue
            graph.symbols[name] = visitor.symbols
            graph.imports[name] = _imports(tree, name)
    return graph


def _file_hits(path: Path, name: str, symbols: list[Symbol],
               words: set[str]) -> tuple[int, list[Symbol], list[str]]:
    """Score text and symbol matches before applying graph-neighbor bonuses."""
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        source = ""
    text = (name + "\n" + source).casefold()
    score = 4 * sum(word in text for word in words)
    hits = []
    for symbol in symbols:
        label = symbol.name.casefold()
        short = label.rsplit(".", 1)[-1]
        weight = sum(10 if word in (label, short) else 5 for word in words if word in label)
        if weight:
            score += weight
            hits.append(symbol)
    excerpts = []
    if score:
        for number, line in enumerate(source.splitlines(), 1):
            if any(word in line.casefold() for word in words):
                excerpts.append(f"{number}: {line.strip()[:105]}")
                if len(excerpts) == 2:
                    break
    return score, hits, excerpts


def locate(root: Path, terms: list[str], top_k: int = 8) -> dict[str, Any]:
    """Rank production files by literal, definition, call and import matches."""
    words = {term.strip().casefold() for term in terms if term.strip()}
    if not words or top_k <= 0:
        return {"ok": False, "error": "empty_query", "files": []}
    graph = build_repo_graph(root)
    scores: dict[str, int] = {}
    hits: dict[str, list[Symbol]] = {}
    snippets: dict[str, list[str]] = {}
    definitions: set[str] = set()
    calls: set[str] = set()
    for name, symbols in graph.symbols.items():
        scores[name], hits[name], snippets[name] = _file_hits(root / name, name, symbols, words)
        for symbol in hits[name]:
            definitions.add(symbol.name.rsplit(".", 1)[-1])
            calls.update(symbol.calls)
    matched = {n for n, items in hits.items() if items}
    neighbors = graph.importers(matched)
    imports = {edge for n in matched for edge in graph.imports[n]}
    for name, symbols in graph.symbols.items():
        module = name[:-3].replace("/", ".")
        linked = [s for s in symbols if definitions & s.calls or s.name.split(".")[-1] in calls]
        if linked or name in neighbors or module in imports:
            scores[name] += 2
            if not hits[name]:
                hits[name] = linked
    files = []
    for name in sorted(scores, key=lambda n: (-scores[n], n))[:top_k]:
        if scores[name]:
            files.append({"path": name, "score": scores[name], "excerpts": snippets[name],
                          "symbols": [{"name": s.name, "start": s.start, "end": s.end}
                                      for s in (hits[name] or graph.symbols[name])[:3]]})
    return bound_payload(ok=True, files=files)


_Match = tuple[int, int, str]


def _align_indent(block: list[str], replacement: str) -> str:
    """Preserve the shared margin even when the first line is nested deeper."""
    prefixes = [line[:len(line) - len(line.lstrip())] for line in block if line.strip()]
    margin = os.path.commonprefix(prefixes)
    return textwrap.indent(textwrap.dedent(replacement), margin)


def _matches(source: str, old: str, new: str) -> tuple[str | None, list[_Match]]:
    """Return all matches at the first successful level, including overlaps."""
    if not old.strip():
        return None, []
    exact = [(m.start(), m.start() + len(old), new)
             for m in re.finditer("(?=" + re.escape(old) + ")", source)]
    if exact:
        return "exact", exact

    lines = source.splitlines(keepends=True)
    wanted = old.splitlines()
    trailing_newline = old.endswith("\n")
    size = len(wanted)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))

    target = "\n".join(line.rstrip() for line in wanted)
    dedented = textwrap.dedent(target)
    stripped: list[_Match] = []
    indented: list[_Match] = []
    for i in range(len(lines) - size + 1):
        block = lines[i:i + size]
        newline = block[-1].endswith("\n")
        if trailing_newline and not newline:
            continue
        start = offsets[i]
        end = offsets[i + size] - int(newline and not trailing_newline)
        actual = "\n".join(line.rstrip() for line in block)
        if actual == target:
            stripped.append((start, end, new))
        elif not stripped and textwrap.dedent(actual) == dedented:
            indented.append((start, end, _align_indent(block, new)))
    if stripped:
        return "rstrip", stripped
    if indented:
        return "indent", indented
    return None, []


def _syntax(data: bytes, name: str) -> dict[str, Any] | None:
    """Check both parsing and compilation, returning a compact diagnostic."""
    try:
        compile(ast.parse(data, filename=name), name, "exec", dont_inherit=True)
    except (SyntaxError, ValueError, RecursionError) as exc:
        return {"line": getattr(exc, "lineno", None), "reason": getattr(exc, "msg", str(exc))}
    return None


def _nearby_lines(source: str, old: str) -> list[str]:
    """Show a small numbered window around the closest matching line."""
    lines = source.splitlines()
    needle = max(old.splitlines(), key=len).strip()[:300]
    near = max(range(len(lines)), default=0, key=lambda i: difflib.SequenceMatcher(
        None, needle, lines[i].strip()[:300]).ratio())
    return [f"{i + 1}: {lines[i][:300]}" for i in range(max(0, near - 2), min(len(lines), near + 3))]


def _replace_file(root: Path, path: Path, output: bytes) -> None:
    """Stage outside the production tree and atomically replace the original."""
    # Competition worktrees may be mount points with a read-only parent.
    metadata = root / ".git"
    staging = metadata if not metadata.is_symlink() and metadata.is_dir() else root.resolve().parent
    fd, tmp = tempfile.mkstemp(dir=staging)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(output)
        os.chmod(tmp, stat.S_IMODE(path.stat().st_mode) & 0o777)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def smart_edit(root: Path, rel_path: str, old_text: str, new_text: str, *,
               allowed_predicate: Callable[[str], bool] | None = None) -> dict[str, Any]:
    """Stage the replacement outside the production snapshot, then replace one file."""
    try:
        path = resolve_safe_path(root, rel_path)
        name = path.relative_to(root).as_posix()
        if is_protected_path(name) or (allowed_predicate and not allowed_predicate(name)):
            return {"ok": False, "error": "protected_or_unapproved_path"}
        if not path.is_file():
            return {"ok": False, "error": "not_a_file"}
        if not old_text.strip():
            return {"ok": False, "error": "empty_search"}
        data = path.read_bytes()
        encoding = tokenize.detect_encoding(io.BytesIO(data).readline)[0] if name.endswith(".py") else "utf-8"
        original = data.decode(encoding)
        source, old, new = (s.replace("\r\n", "\n") for s in (original, old_text, new_text))
        mode, matches = _matches(source, old, new)
        if not matches:
            return bound_payload(ok=False, error="no_match", window=_nearby_lines(source, old))
        if len(matches) > 1:
            starts = [0] + [m.end() for m in re.finditer("\n", source)]
            return bound_payload(ok=False, error="ambiguous_match", count=len(matches),
                                 lines=[bisect_right(starts, i) for i, _, _ in matches])
        start, end, replacement = matches[0]
        updated = source[:start] + replacement + source[end:]
        if updated == source:
            return {"ok": False, "error": "no_change"}
        output = (updated.replace("\n", "\r\n") if "\r\n" in original else updated).encode(encoding)
        if name.endswith(".py") and not _syntax(data, name):
            problem = _syntax(output, name)
            if problem:
                return bound_payload(ok=False, error="syntax_error", **problem)
        _replace_file(root, path, output)
        diff = difflib.unified_diff(source.splitlines(), updated.splitlines(), name, name, lineterm="")
        return bound_payload(ok=True, match=mode, diff="\n".join(islice(diff, 40)))
    except (OSError, UnicodeError, ValueError, SyntaxError) as exc:
        return bound_payload(ok=False, error=str(exc) if type(exc) is ValueError else type(exc).__name__)


_DRIVER = r'''
import json, os, sys, traceback
root = os.path.realpath(os.getcwd()) + os.sep
source, filename = json.load(sys.stdin)
sys.path.insert(0, root)
sys.argv = [filename]
calls, frames, seen = [], [], set()

def record(frame, line):
    path = frame.f_code.co_filename
    if not path.startswith(root):
        return
    name = path[len(root):]
    if any(d in ("tests", "test", "site-packages", "venv") or d.startswith(".")
           for d in name.split("/")) or os.path.basename(name).startswith("test_") or name.endswith("_test.py"):
        return
    return (name, frame.f_code.co_name, line)

def profile(frame, event, arg):
    if event == "call" and len(calls) < 200 and not frame.f_code.co_name.startswith("<"):
        item = record(frame, frame.f_code.co_firstlineno)
        if item and item not in seen:
            calls.append(item)
            seen.add(item)

error = None
result_path = __file__ + ".json"
try:
    sys.setprofile(profile)
    exec(compile(source, filename, "exec"), {"__name__": "__main__", "__file__": filename})
except BaseException as exc:
    sys.setprofile(None)
    if not isinstance(exc, SystemExit) or exc.code not in (None, 0):
        error = type(exc).__name__ + ": " + str(exc)[:400]
        frames = [item for frame, line in traceback.walk_tb(exc.__traceback__) if (item := record(frame, line))]
finally:
    sys.setprofile(None)
    with open(result_path, "w", encoding="utf-8") as stream:
        json.dump(dict(ok=error is None, calls=calls, frames=frames[-16:], error=error), stream)
'''


def trace_execution(sandbox_root: Path, code_or_script: str, *, python_executable: str = sys.executable,
                    timeout_s: float = 15.0) -> dict[str, Any]:
    """Run trusted reproduction code in a clean subprocess, never as an MCP tool."""
    root = sandbox_root.resolve()
    source, filename = code_or_script, "<repro>"
    try:
        if "\n" not in source and source.endswith(".py"):
            script = root / source
            if not script.is_file() or script.is_symlink():
                return {"ok": False, "error": "script_not_found"}
            source, filename = script.read_text(encoding="utf-8"), str(script.resolve())
        temp = Path(tempfile.gettempdir()).resolve()
        if temp == root or root in temp.parents:
            temp = root.parent
        with tempfile.TemporaryDirectory(dir=temp) as folder:
            driver = Path(folder) / "trace_driver.py"
            driver.write_text(_DRIVER, encoding="utf-8")
            with subprocess.Popen([python_executable, "-I", "-B", str(driver)], cwd=root,
                                  env={"PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1"},
                                  stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, start_new_session=True) as proc:
                try:
                    proc.communicate(json.dumps([source, filename]).encode(), timeout=timeout_s)
                except subprocess.TimeoutExpired:
                    if os.name == "posix":
                        os.killpg(proc.pid, signal.SIGKILL)
                    else:
                        proc.kill()
                    return {"ok": False, "error": "timeout"}
            report = Path(str(driver) + ".json")
            if proc.returncode or not report.is_file():
                return {"ok": False, "error": "trace_failed"}
            return bound_payload(**json.loads(report.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": type(exc).__name__}


def _git(root: Path, *args: str) -> bytes:
    """Read Git output with hooks disabled and literal path arguments."""
    return subprocess.check_output(["git", "-c", "core.hooksPath=" + os.devnull, *args], cwd=root,
                                   env={"PATH": os.environ.get("PATH", os.defpath), "GIT_LITERAL_PATHSPECS": "1",
                                        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                                        "PYTHONDONTWRITEBYTECODE": "1"},
                                   stderr=subprocess.DEVNULL, timeout=15)


def _git_changes(root: Path) -> tuple[str, set[str], set[str]]:
    """Return the fixed baseline, all touched paths and untracked paths."""
    try:
        _git(root, "rev-parse", "--verify", "_swegemma_baseline^{commit}")
        ref = "_swegemma_baseline"
    except subprocess.CalledProcessError:
        ref = "HEAD"
    tracked = _git(root, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", ref, "--")
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z")
    new = set(os.fsdecode(untracked).split("\0")) - {""}
    return ref, (set(os.fsdecode(tracked).split("\0")) - {""}) | new, new


def _baseline(root: Path, initial: dict[str, bytes] | None) -> tuple[set[str], dict[str, bytes] | None]:
    """Collect both sides of a diff, including removed files and new paths."""
    if initial is None and (root / ".git").exists():
        ref, names, untracked = _git_changes(root)
        initial = {name: _git(root, "show", ref + ":" + name) for name in names - untracked
                   if _git(root, "ls-tree", "-z", ref, "--", name)}
    else:
        names = set(initial or {})
        names.update(path.relative_to(root).as_posix() for path in root.rglob("*")
                     if path.is_symlink() or not path.is_dir())
    return names, initial


def pre_submit_check(root: Path, initial_files: dict[str, bytes] | None = None) -> dict[str, Any]:
    """Check a production snapshot or a git worktree. Without either baseline, scan only."""
    try:
        names, initial_files = _baseline(root, initial_files)
        changed, issues = [], []
        added = removed = 0
        for name in sorted(names):
            try:
                path = resolve_safe_path(root, name)
            except ValueError:
                issues.append({"path": name, "error": "unsafe_path"})
                continue
            if is_protected_path(name) or (path.exists() and not path.is_file()):
                issues.append({"path": name, "error": "protected_path"})
                continue
            before = (initial_files or {}).get(name)
            if before is None and (SCRATCH_FILE_RE.fullmatch(name) or name.endswith((".tmp", ".bak", ".swp"))):
                issues.append({"path": name, "error": "scratch_file"})
                continue
            after = path.read_bytes() if path.is_file() else None
            if before == after:
                continue
            changed.append(name)
            if after is not None and name.endswith(".py"):
                problem = _syntax(after, name)
                if problem:
                    issues.append({"path": name, "error": "syntax_error", **problem})
            diff = difflib.SequenceMatcher(None, (before or b"").splitlines(True), (after or b"").splitlines(True))
            for op, i, j, a, b in diff.get_opcodes():
                if op != "equal":
                    added += b - a
                    removed += j - i
        if not changed and not issues:
            return {"ok": False, "error": "empty_patch", "changed_files": []}
        related = build_repo_graph(root).importers(changed) - set(changed)
        return bound_payload(ok=not issues, changed_files=changed, issues=issues,
                             related_modules=sorted(related)[:8], baseline_known=initial_files is not None,
                             stats={"files": len(changed), "added": added, "removed": removed})
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": type(exc).__name__}


# Standalone swegemma CLI. The MCP server does not expose these workspace operations.
import argparse
import py_compile


def _search(root: Path, terms: list[str]) -> dict[str, Any]:
    """Merge Git literal hits with the production symbol ranking."""
    found, excerpts = {}, {}
    for word in dict.fromkeys(terms):
        try:
            output = _git(root, "grep", "-n", "-I", "-F", "-z", "-e", word, "--")
        except subprocess.CalledProcessError as exc:
            if exc.returncode == 1:
                continue
            raise
        for line in output.decode("utf-8", "replace").splitlines():
            fields = line.split("\0", 2)
            if len(fields) != 3 or is_protected_path(fields[0]):
                continue
            name, number, source = fields
            found.setdefault(name, set()).add(word)
            sample = excerpts.setdefault(name, [])
            if len(sample) < 3:
                sample.append(number + ": " + source.strip()[:105])
    semantic = {f["path"]: f for f in locate(root, terms)["files"]}
    order = sorted(found.keys() | semantic.keys(),
                   key=lambda n: (-len(found.get(n, ())), -semantic.get(n, {}).get("score", 0), n))
    files = [dict(semantic.get(n, {"path": n}), terms=len(found.get(n, ())),
                  excerpts=excerpts.get(n, semantic.get(n, {}).get("excerpts", []))) for n in order[:8]]
    return bound_payload(ok=bool(files), files=files)


def _edit_block(root: Path, name: str, block: str) -> dict[str, Any]:
    """Parse a single SEARCH/REPLACE block and report recoverable edit errors."""
    match = re.fullmatch(r"<<<<<<< SEARCH\n(.*?)\n=======\n(.*?)^>>>>>>> REPLACE\n?", block, re.S | re.M)
    if not match:
        raise ValueError("Expected <<<<<<< SEARCH, ======= and >>>>>>> REPLACE on separate lines")
    old, new = match.groups()
    result = smart_edit(root, name, old, new[:-1] if new.endswith("\n") else new)
    if not result["ok"]:
        result["hint"] = "Do not repeat this failed edit. Read the current lines and change the search context."
    return bound_payload(**result)


def _test_neighbors(root: Path, names: list[str]) -> list[str]:
    """List tracked tests that import the changed modules."""
    graph = RepoGraph()
    for raw in _git(root, "ls-files", "-z", "--").split(b"\0"):
        name = os.fsdecode(raw)
        if not name.endswith(".py") or not (Path(name).name.startswith("test_") or name.endswith("_test.py")):
            continue
        try:
            graph.imports[name] = _imports(ast.parse(resolve_safe_path(root, name).read_bytes()), name)
        except (SyntaxError, OSError, ValueError):
            continue
    return sorted(graph.importers(names))[:6]


def _check(root: Path) -> dict[str, Any]:
    """Restore protected tracked files and check the remaining patch."""
    if not (root / ".git").exists():
        return {"ok": False, "error": "run_at_repository_root"}
    ref, names, untracked = _git_changes(root)
    restored, cleaned = [], []
    for name in sorted(names):
        path = resolve_safe_path(root, name)
        if name in untracked:
            if SCRATCH_FILE_RE.fullmatch(name) and path.is_file():
                path.unlink()
                cleaned.append(name)
        elif is_protected_path(name) and _git(root, "ls-tree", "-z", ref, "--", name):
            _git(root, "restore", "--source=" + ref, "--staged", "--worktree", "--", name)
            restored.append(name)
    result = pre_submit_check(root)
    changed = result.get("changed_files", [])
    with tempfile.TemporaryDirectory(dir="/tmp") as temp:
        for name in sorted(names):
            path = resolve_safe_path(root, name)
            if not is_protected_path(name) and name.endswith(".py") and path.is_file():
                try:
                    py_compile.compile(str(path), cfile=str(Path(temp) / "syntax.pyc"), doraise=True)
                except py_compile.PyCompileError:
                    result["ok"] = False
    diff = _git(root, "diff", "--no-ext-diff", "--no-textconv", ref, "--").decode("utf-8", "replace")
    return bound_payload(**result, baseline=ref, restored=restored, cleaned=cleaned,
                         related_tests=_test_neighbors(root, changed), diff=diff[:1800])


def main(argv: list[str] | None = None) -> int:
    """Run one command and write its bounded JSON response to stdout."""
    parser = argparse.ArgumentParser(prog="ogt")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("locate").add_argument("terms", nargs="+")
    sub.add_parser("edit").add_argument("path")
    trace = sub.add_parser("trace").add_mutually_exclusive_group(required=True)
    trace.add_argument("-c", dest="code")
    trace.add_argument("script", nargs="?")
    sub.add_parser("check")
    args = parser.parse_args(argv)
    root = Path.cwd()
    try:
        if args.action == "locate":
            result = _search(root, args.terms)
        elif args.action == "edit":
            result = _edit_block(root, args.path, sys.stdin.read())
        elif args.action == "trace":
            if args.script and not Path(args.script).is_file():
                result = {"ok": False, "error": "script_not_found"}
            else:
                result = trace_execution(root, args.script or (args.code + "\n"))
        else:
            result = _check(root)
    except ValueError as exc:
        parser.error(str(exc)[:300])
    except (OSError, subprocess.SubprocessError) as exc:
        result = {"ok": False, "error": type(exc).__name__}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
