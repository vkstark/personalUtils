"""
Regression tests for BulkRename: the CLI is run as a real subprocess with HOME
pointing at a tmp dir, so the user's own rename history is never touched.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from tools.BulkRename.bulk_rename import BulkRename, RenameMode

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


class TestConflictPlanning:
    def test_renumbering_onto_names_in_the_same_batch(self, box):
        for i in (1, 2, 3):
            box.write(f"f_00{i}", str(i))

        result = box.run("sequential", "-t", "f_{n}", "--start", "2", ".")

        assert box.files() == {"f_002": "1", "f_003": "2", "f_004": "3"}
        assert result.returncode == 0
        box.run("--undo")
        assert box.files() == {"f_001": "1", "f_002": "2", "f_003": "3"}

    @pytest.fixture
    def swapped(self, box):
        """Three files that rotate names: 1 -> 2 -> 3 -> 1"""
        for name in ("1", "2", "3"):
            box.write(name)
        renamer = BulkRename(colors=False)
        renamer.history_file = box.history
        rotation = {"1": "2", "2": "3", "3": "1"}
        renamer._generate_new_name = lambda path, mode, **kwargs: rotation[path.name]
        assert renamer.rename(str(box.work), RenameMode.REPLACE) == 3
        return box

    def test_cycle_goes_through_a_temporary_name(self, swapped):
        assert swapped.files() == {"2": "1", "3": "2", "1": "3"}

    def test_cycle_can_be_undone(self, swapped):
        result = swapped.run("--undo")

        assert swapped.files() == {"1": "1", "2": "2", "3": "3"}
        assert "Reverting 3 file(s)" in result.stdout
        assert ".tmp" not in result.stdout

    def test_dry_run_reports_two_files_getting_the_same_name(self, box):
        box.write("a b", "first")
        box.write("ab ", "second")

        preview = box.run("replace", "-f", " ", "--dry-run", ".")
        assert "✗ ab  - Target already exists: ab" in preview.stdout
        assert "Renamed: 1" in preview.stdout

        box.run("replace", "-f", " ", ".")
        assert box.files() == {"ab": "first", "ab ": "second"}

    def test_dangling_symlink_is_not_overwritten(self, box):
        box.write("a", "data")
        try:
            os.symlink("/nonexistent/target", box.work / "b")
        except (OSError, NotImplementedError):
            pytest.skip("cannot create symlinks here")

        result = box.run("replace", "-f", "a", "-r", "b", "a")

        assert os.readlink(box.work / "b") == "/nonexistent/target"
        assert (box.work / "a").read_text() == "data"
        assert "Target already exists" in result.stdout

    def test_nested_directories_are_renamed_inside_out(self, box):
        box.write("ABC/DEF/G.TXT", "g")

        result = box.run("case", "-c", "lower", "-R", "--include-dirs", ".")

        assert box.files() == {"abc/def/g.txt": "g"}
        assert result.returncode == 0
        box.run("--undo")
        assert box.files() == {"ABC/DEF/G.TXT": "g"}

    def test_unrelated_file_still_blocks_the_whole_chain(self, box):
        box.write("x1", "one")
        box.write("x12", "two")
        box.write("x122", "three")
        # Every "1" becomes "12": x1 -> x12 -> x122 -> x1222, but x1222 is a stranger
        box.write("x1222", "stranger")

        box.run("replace", "-f", "1", "-r", "12", "x1", "x12", "x122")

        assert box.files() == {"x1": "one", "x12": "two", "x122": "three", "x1222": "stranger"}


class TestUndoDryRun:
    def test_preview_changes_nothing_and_keeps_the_history(self, box):
        box.write("a.txt", "data")
        box.run("replace", "-f", "a", "-r", "b", "a.txt")

        preview = box.run("--undo", "--dry-run")

        assert box.files() == {"b.txt": "data"}
        assert "Would revert: b.txt → a.txt" in preview.stdout
        assert box.run("--undo").returncode == 0
        assert box.files() == {"a.txt": "data"}

    def test_preview_of_chains_and_nested_directories_matches_the_undo(self, box):
        for i in (1, 2, 3):
            box.write(f"DIR/SUB/F_{i}")
        box.run("case", "-c", "lower", "-R", "--include-dirs", ".")
        box.run("sequential", "-t", "f_{n}", "--digits", "1", "--start", "2", "dir/sub")

        preview = box.run("--undo", "--dry-run")
        assert preview.returncode == 0, preview.stdout
        assert box.run("--undo").stdout.count("Reverted") == preview.stdout.count("Would revert") == 3

        preview = box.run("--undo", "--dry-run")
        assert preview.returncode == 0, preview.stdout
        assert box.run("--undo").stdout.count("Reverted") == preview.stdout.count("Would revert") == 5
