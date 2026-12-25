"""
Regression tests for BulkRename: the CLI is run as a real subprocess with HOME
pointing at a tmp dir, so the user's own rename history is never touched.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "tools" / "BulkRename" / "bulk_rename.py"


class Sandbox:
    """A work dir plus a private HOME for the history file"""

    def __init__(self, root):
        self.home = root / "home"
        self.work = root / "work"
        self.home.mkdir()
        self.work.mkdir()
        self.history = self.home / ".bulk_rename_history.json"

    def run(self, *args, cwd=None, stdin=""):
        env = dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home),
                   PYTHONIOENCODING="utf-8")
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--no-color", *args],
            cwd=str(cwd or self.work), env=env, input=stdin, capture_output=True,
            text=True, encoding="utf-8", timeout=30,
        )

    def write(self, name, content=None):
        path = self.work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name if content is None else content)
        return path

    def files(self):
        """{relative path: content} of every file in the work dir"""
        return {p.relative_to(self.work).as_posix(): p.read_text()
                for p in self.work.rglob("*") if p.is_file()}


@pytest.fixture
def box(tmp_path):
    return Sandbox(tmp_path)


class TestCommandLineOrder:
    """Options may stand anywhere, on every supported Python version"""

    @pytest.mark.parametrize("args", [
        ("prefix", "--prefix", "x_", "a.txt", "b.txt"),  # as documented; failed before 3.13
        ("prefix", "a.txt", "--prefix", "x_", "b.txt"),  # failed on every version
        ("--prefix", "x_", "prefix", "a.txt", "--verbose", "b.txt"),
    ])
    def test_options_between_mode_and_files(self, box, args):
        box.write("a.txt")
        box.write("b.txt")

        result = box.run(*args)

        assert set(box.files()) == {"x_a.txt", "x_b.txt"}, result.stderr
        assert result.returncode == 0
