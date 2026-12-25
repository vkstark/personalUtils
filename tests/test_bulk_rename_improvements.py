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


class TestUndoNeverOverwrites:
    def test_new_file_with_the_original_name_survives_undo(self, box):
        box.write("report.txt", "old report")
        box.run("replace", "-f", "report", "-r", "archive", "report.txt")
        box.write("report.txt", "NEW report")

        result = box.run("--undo")

        assert box.files() == {"report.txt": "NEW report", "archive.txt": "old report"}
        assert "already exists" in result.stdout
        assert result.returncode == 1

    def test_blocked_undo_can_be_repeated(self, box):
        box.write("report.txt", "old report")
        box.run("replace", "-f", "report", "-r", "archive", "report.txt")
        blocker = box.write("report.txt", "NEW report")
        box.run("--undo")

        blocker.unlink()
        result = box.run("--undo")

        assert box.files() == {"report.txt": "old report"}
        assert result.returncode == 0

    def test_undo_that_reverts_nothing_is_not_a_success(self, box):
        box.write("a.txt")
        box.run("replace", "-f", "a", "-r", "b", "a.txt")
        (box.work / "b.txt").unlink()

        assert box.run("--undo").returncode == 1


class TestUndoFromAnotherDirectory:
    def test_undo_reverts_the_renamed_file_and_not_a_namesake(self, box):
        box.write("project/draft.txt", "mine")
        box.run("replace", "-f", "draft", "-r", "final", "draft.txt", cwd=box.work / "project")
        box.write("other/final.txt", "unrelated")

        result = box.run("--undo", cwd=box.work / "other")

        assert box.files() == {"project/draft.txt": "mine", "other/final.txt": "unrelated"}
        assert result.returncode == 0


class TestNewNamesStayInTheDirectory:
    @pytest.mark.parametrize("args", [
        ("prefix", "--prefix", "../"),
        ("replace", "-f", "-", "-r", "/"),
        ("sequential", "-t", "../{name}_{n}"),
    ])
    def test_path_separator_is_refused(self, box, args):
        box.write("photos/2024-trip.jpg", "pixels")
        (box.work / "photos" / "2024").mkdir()

        result = box.run(*args, "photos/2024-trip.jpg")

        assert box.files() == {"photos/2024-trip.jpg": "pixels"}
        assert "path separator" in result.stdout
        assert result.returncode == 1


class TestVersionControlMetadata:
    def test_recursive_rename_leaves_git_metadata_alone(self, box):
        box.write("Main.PY")
        box.write(".git/HEAD", "ref: refs/heads/main")
        box.write("vendor/lib/.git/refs/heads/Feature", "abc")

        result = box.run("case", "-c", "lower", "-R", ".")

        assert set(box.files()) == {
            "main.py", ".git/HEAD", "vendor/lib/.git/refs/heads/Feature"}
        assert result.returncode == 0

    def test_git_directory_itself_is_not_renamed(self, box):
        box.write(".git/HEAD")
        (box.work / "src").mkdir()

        box.run("prefix", "--prefix", "old_", "--include-dirs", ".")

        assert sorted(p.name for p in box.work.iterdir()) == [".git", "old_src"]


class TestRegexAndRemoveModes:
    """The README examples for both modes"""

    def test_regex_mode_with_groups(self, box):
        box.write("log-2024-01-15.txt")

        result = box.run("regex", "-p", r"(\d{4})-(\d{2})-(\d{2})", "-r", r"\1\2\3", ".")

        assert set(box.files()) == {"log-20240115.txt"}, result.stderr
        assert result.returncode == 0

    def test_remove_mode(self, box):
        box.write("Copy of notes.txt")

        result = box.run("remove", "-f", "Copy of ", "Copy of notes.txt")

        assert set(box.files()) == {"notes.txt"}, result.stderr
        assert result.returncode == 0

    def test_remove_mode_can_select_files_with_a_glob(self, box):
        box.write("old_a.txt")
        box.write("old_b.log")

        box.run("remove", "-f", "old_", "-p", "*.txt", ".")

        assert set(box.files()) == {"a.txt", "old_b.log"}


class TestSeveralTargetsAreOneOperation:
    """A shell turns *.jpg into many arguments"""

    def test_sequential_numbers_across_all_arguments(self, box):
        for name in ("a.jpg", "b.jpg", "c.jpg"):
            box.write(name)

        result = box.run("sequential", "-t", "photo_{n}", "a.jpg", "b.jpg", "c.jpg")

        assert box.files() == {
            "photo_001.jpg": "a.jpg", "photo_002.jpg": "b.jpg", "photo_003.jpg": "c.jpg"}
        assert result.returncode == 0

    def test_one_undo_reverts_all_arguments(self, box):
        for name in ("a.txt", "b.txt", "c.txt"):
            box.write(name)
        box.run("prefix", "--prefix", "x_", "a.txt", "b.txt", "c.txt")

        box.run("--undo")

        assert set(box.files()) == {"a.txt", "b.txt", "c.txt"}

    def test_overlapping_targets_are_renamed_once(self, box):
        box.write("sub/a.txt")

        box.run("prefix", "--prefix", "x_", "sub", "./sub")

        assert set(box.files()) == {"sub/x_a.txt"}
