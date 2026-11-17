"""Local multi-defect Git fixture used by verifier and pipeline regression tests."""
from pathlib import Path
import subprocess
import sys

from agent.core.verification import VerificationPolicy

APP = '''def ranking():
    return [1, 2]

def old_bug():
    return 0

def stable():
    return 2
'''
FIXED = APP.replace('return [1, 2]', 'return [2, 1]')


def create_repo(root: Path) -> VerificationPolicy:
    repo = root / "source"
    repo.mkdir()
    (repo / "app.py").write_text(APP)
    (repo / "tests").mkdir()
    (repo / "tests/test_app.py").write_text('''from app import ranking, old_bug, stable

def test_target():
    assert ranking() == [2, 1]

def test_existing_failure():
    assert old_bug() == 1

def test_stable():
    assert stable() == 2
''')
    for args in (["init", "-q"], ["add", "."], ["-c", "user.name=Fixture", "-c", "user.email=fixture@localhost", "commit", "-qm", "baseline"]):
        subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=repo, check=True, capture_output=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    return VerificationPolicy(repo=repo, base_commit=sha,
                              target_test_ids=("tests/test_app.py::test_target",),
                              allowed_paths=("app.py", "helper.py"), python_executable=sys.executable)
