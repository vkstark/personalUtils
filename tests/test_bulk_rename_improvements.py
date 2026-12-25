"""
Regression tests for BulkRename: the CLI is run as a real subprocess with HOME
pointing at a tmp dir, so the user's own rename history is never touched.
"""
import json
import os
import signal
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


# Runs the CLI and sends it real signals from inside a filesystem call, right after
# (rename) or right before (replace, which writes the history) that call happens
INTERRUPTED_CLI = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv.pop(1))
call, after, signals = sys.argv.pop(1), int(sys.argv.pop(1)), sys.argv.pop(1).split(",")
from tools.BulkRename.bulk_rename import main
real_rename, real_replace, calls = Path.rename, os.replace, []

def interrupt():
    calls.append(1)
    if len(calls) == after:
        for number in signals:
            os.kill(os.getpid(), int(number))

def rename(self, target):
    real_rename(self, target)
    interrupt()

def replace(source, target):
    interrupt()
    real_replace(source, target)

if call == "rename":
    Path.rename = rename
else:
    os.replace = replace
main()
"""


@pytest.mark.skipif(os.name == "nt", reason="sends POSIX signals")
class TestRealSignals:
    @staticmethod
    def interrupt(box, call, after, signals, *args):
        env = dict(os.environ, HOME=str(box.home), PYTHONIOENCODING="utf-8")
        return subprocess.run(
            [sys.executable, "-c", INTERRUPTED_CLI, str(SCRIPT.parents[2]), call, str(after),
             ",".join(str(int(s)) for s in signals), *args],
            cwd=str(box.work), env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)

    # 1-2 and 2-1 swap names through a temporary file, "a-b" is a plain rename
    NAMES = ("1-2", "2-1", "3-4", "4-3", "a-b", "c-d")
    SWAP = ("regex", "-p", r"(\w)-(\w)", "-r", r"\2-\1", ".")

    @pytest.mark.parametrize("signals, exit_code", [
        ([signal.SIGINT], 130),
        ([signal.SIGINT, signal.SIGINT], 130),
        ([signal.SIGTERM], -signal.SIGTERM),
        ([signal.SIGHUP], -signal.SIGHUP),
        ([signal.SIGKILL], -signal.SIGKILL),
    ] if os.name != "nt" else [])
    def test_signal_after_any_rename_loses_nothing(self, box, signals, exit_code):
        original = {name: box.write(name).read_text() for name in self.NAMES}

        for after in range(1, 8):
            result = self.interrupt(box, "rename", after, signals, *self.SWAP)
            assert result.returncode == exit_code
            assert box.files() != original
            if signal.SIGKILL not in signals:
                assert not any(name.endswith(".tmp") for name in box.files())

            undo = box.run("--undo")

            assert box.files() == original, f"signal after rename {after}: {undo.stdout}"
            assert undo.returncode == 0

    def test_signal_while_the_history_is_written(self, box):
        original = {name: box.write(name).read_text() for name in self.NAMES}

        for write in (1, 2):  # before the first rename and after the last one
            result = self.interrupt(box, "replace", write, [signal.SIGINT], *self.SWAP)
            assert result.returncode == 130

            box.run("--undo")
            assert box.files() == original

    @pytest.mark.parametrize("number, exit_code", [
        (signal.SIGINT, 130), (signal.SIGKILL, -signal.SIGKILL),
    ] if os.name != "nt" else [])
    def test_interrupted_undo_can_be_continued(self, box, number, exit_code):
        original = {name: box.write(name).read_text() for name in self.NAMES}

        for after in range(1, 8):
            box.run(*self.SWAP)
            result = self.interrupt(box, "rename", after, [number], "--undo")
            assert result.returncode == exit_code
            assert "Traceback" not in result.stderr

            box.run("--undo")

            assert box.files() == original, f"signal after revert {after}"


class TestClosedOutput:
    """A closed terminal or `| head` makes every further print fail"""

    PAIRS = [name for i in range(20) for name in (f"{i}-{i + 50}", f"{i + 50}-{i}")]
    SWAP = ("regex", "-p", r"(\w+)-(\w+)", "-r", r"\2-\1", ".")

    @staticmethod
    def run_and_close_after(box, lines, *args):
        """Run the CLI unbuffered and close its stdout and stderr after some lines"""
        env = dict(os.environ, HOME=str(box.home), USERPROFILE=str(box.home), PYTHONIOENCODING="utf-8")
        process = subprocess.Popen(
            [sys.executable, "-u", str(SCRIPT), "--no-color", *args], cwd=str(box.work), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        for _ in range(lines):
            process.stdout.readline()
        process.stdout.close()
        return process.wait(timeout=30)

    @pytest.mark.parametrize("lines", [1, 3, 4, 9, 30])
    def test_undo_of_swaps_is_finished_and_not_repeated(self, box, lines):
        original = {name: box.write(name).read_text() for name in self.PAIRS}
        box.run(*self.SWAP)

        self.run_and_close_after(box, lines, "--undo")

        assert box.files() == original
        assert json.loads(box.history.read_text()) == []
        box.run("--undo")
        assert box.files() == original

    @pytest.mark.parametrize("lines", [26, 28, 33, 50])  # the preview ends at line 25
    def test_verbose_swaps_leave_no_temporary_name(self, box, lines):
        original = {name: box.write(name).read_text() for name in self.PAIRS}

        self.run_and_close_after(box, lines, "-v", *self.SWAP)

        assert not [name for name in box.files() if name.endswith(".tmp")]
        assert box.files() == {name: "-".join(name.split("-")[::-1]) for name in original}
        box.run("--undo")
        assert box.files() == original


class TestErrorsDuringASwap:
    """Three files rotate names, 1 -> 2 -> 3 -> 1, and something fails on the way"""

    @pytest.fixture
    def renamer(self, box):
        for name in ("1", "2", "3"):
            box.write(name)
        renamer = BulkRename(colors=False)
        renamer.history_file = box.history
        rotation = {"1": "2", "2": "3", "3": "1"}
        renamer._generate_new_name = lambda path, mode, **kwargs: rotation[path.name]
        return renamer

    @staticmethod
    def lock(monkeypatch, content):
        """Make renaming the file with this content fail"""
        real_rename = Path.rename

        def rename(self, target):
            if self.is_file() and self.read_text() == content:
                raise PermissionError(13, "Permission denied", str(self))
            return real_rename(self, target)

        monkeypatch.setattr(Path, "rename", rename)

    @pytest.mark.parametrize("locked", ["1", "2", "3"])
    def test_rename_puts_the_other_files_back(self, box, renamer, monkeypatch, capsys, locked):
        self.lock(monkeypatch, locked)

        assert renamer.rename(str(box.work), RenameMode.REPLACE) == 0

        assert box.files() == {"1": "1", "2": "2", "3": "3"}
        assert "Permission denied" in capsys.readouterr().out

    @pytest.mark.parametrize("locked", ["1", "2", "3"])
    def test_undo_can_be_repeated(self, box, renamer, monkeypatch, locked):
        renamer.rename(str(box.work), RenameMode.REPLACE)
        self.lock(monkeypatch, locked)

        assert renamer.undo_last() is False
        assert box.files() == {"2": "1", "3": "2", "1": "3"}

        monkeypatch.undo()
        assert renamer.undo_last() is True
        assert box.files() == {"1": "1", "2": "2", "3": "3"}

    @pytest.mark.parametrize("failing_write", [1, 2])  # before and after reverting
    def test_undo_that_cannot_update_the_history_is_safe_to_repeat(
            self, box, renamer, monkeypatch, capsys, failing_write):
        renamer.rename(str(box.work), RenameMode.REPLACE)
        real_replace, writes = os.replace, []

        def disk_full(source, target):
            writes.append(1)
            if len(writes) >= failing_write:
                raise OSError(28, "No space left on device")
            real_replace(source, target)

        monkeypatch.setattr(os, "replace", disk_full)
        assert renamer.undo_last() is False
        assert "could not update the history" in capsys.readouterr().err
        if failing_write == 1:
            assert box.files() == {"2": "1", "3": "2", "1": "3"}  # nothing was touched
        monkeypatch.undo()

        renamer.undo_last()
        assert box.files() == {"1": "1", "2": "2", "3": "3"}
        assert json.loads(box.history.read_text()) == []
        assert [p.name for p in box.home.iterdir()] == [box.history.name]


class TestHistoryIsNotLost:
    def test_exception_right_after_a_rename_keeps_its_entry(self, box, monkeypatch):
        """The rename has happened when Python raises, so it must be recorded"""
        for name in ("a", "b", "c"):
            box.write(name)
        renamer = BulkRename(colors=False)
        renamer.history_file = box.history
        real_rename = Path.rename

        def rename_then_raise(self, target):
            real_rename(self, target)
            if self.name == "b":
                raise KeyboardInterrupt

        monkeypatch.setattr(Path, "rename", rename_then_raise)
        with pytest.raises(KeyboardInterrupt):
            renamer.rename(str(box.work), RenameMode.PREFIX, prefix="x_")
        monkeypatch.undo()
        assert set(box.files()) == {"x_a", "x_b", "c"}

        assert box.run("--undo").returncode == 0
        assert set(box.files()) == {"a", "b", "c"}

    @pytest.fixture
    def fake_inodes(self, monkeypatch):
        """{file name: inode}, to control which file gets an inode freed by another"""
        inodes = {}
        real_lstat = os.lstat

        def lstat(path, *args, **kwargs):
            info = real_lstat(path, *args, **kwargs)
            inode = inodes.get(os.path.basename(os.fspath(path)), info.st_ino)
            return os.stat_result((info[0], inode, *info[2:10]))

        monkeypatch.setattr(os, "lstat", lstat)
        return inodes

    def test_files_saved_by_replacing_them_are_all_reverted(self, box, fake_inodes):
        """sed -i and many editors replace the file, and ext4 reuses freed inodes"""
        for name in ("f1", "f2", "f3"):
            box.write(name)
        fake_inodes.update(f1=1, f2=2, f3=3)
        renamer = BulkRename(colors=False)
        renamer.history_file = box.history
        renamer.rename(str(box.work), RenameMode.PREFIX, prefix="new_")

        fake_inodes.update(new_f1=9, new_f2=1, new_f3=2)

        assert renamer.undo_last() is True
        assert set(box.files()) == {"f1", "f2", "f3"}

    def test_new_file_with_the_old_inode_blocks_the_undo(self, box, fake_inodes):
        box.write("report", "old")
        fake_inodes.update(report=1)
        renamer = BulkRename(colors=False)
        renamer.history_file = box.history
        renamer.rename(str(box.work), RenameMode.REPLACE, find="report", replace="archive")

        fake_inodes.update(archive=9)
        box.write("report", "new")

        assert renamer.undo_last() is False
        assert box.files() == {"archive": "old", "report": "new"}
        (entry,) = json.loads(box.history.read_text())
        assert len(entry["operations"]) == 1

    def test_undo_blocked_by_a_new_directory_does_not_touch_its_files(self, box):
        box.write("DIR/A.txt", "mine")
        box.run("case", "-c", "lower", "-R", "--include-dirs", ".")
        box.write("DIR/a.txt", "unrelated")  # a new DIR, so dir can't be reverted

        result = box.run("--undo")

        assert box.files() == {"dir/a.txt": "mine", "DIR/a.txt": "unrelated"}
        assert result.returncode == 1

        (box.work / "DIR" / "a.txt").unlink()
        (box.work / "DIR").rmdir()
        assert box.run("--undo").returncode == 0
        assert box.files() == {"DIR/A.txt": "mine"}

    @pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
    def test_history_keeps_its_permissions(self, box):
        box.write("a")
        box.history.write_text("[]")
        box.history.chmod(0o600)

        box.run("prefix", "--prefix", "x_", ".")

        assert box.history.stat().st_mode & 0o777 == 0o600

    def test_interrupted_run_can_be_undone(self, box, monkeypatch):
        for name in ("a", "b", "c"):
            box.write(name)
        renamer = BulkRename(colors=False)
        renamer.history_file = box.history
        real_rename = Path.rename

        def ctrl_c_on_third(self, target):
            if self.name == "c":
                raise KeyboardInterrupt
            return real_rename(self, target)

        monkeypatch.setattr(Path, "rename", ctrl_c_on_third)
        with pytest.raises(KeyboardInterrupt):
            renamer.rename(str(box.work), RenameMode.PREFIX, prefix="x_")
        monkeypatch.undo()
        assert set(box.files()) == {"x_a", "x_b", "c"}

        box.run("--undo")

        assert set(box.files()) == {"a", "b", "c"}

    def test_damaged_history_does_not_disable_undo(self, box):
        box.write("a.txt")
        box.history.write_text('[{"timestamp": "2024-01-0')

        result = box.run("replace", "-f", "a", "-r", "b", "a.txt")

        assert "damaged" in result.stderr
        assert box.run("--undo").returncode == 0
        assert set(box.files()) == {"a.txt"}
        assert (box.home / ".bulk_rename_history.json.damaged").exists()

    def test_warns_when_the_history_cannot_be_saved(self, box):
        box.write("a.txt")
        box.history.mkdir()

        result = box.run("replace", "-f", "a", "-r", "b", "a.txt")

        assert "Could not save history" in result.stderr
