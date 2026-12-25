"""
Regression tests for DuplicateFinder: the CLI is run as a real subprocess, the way
users and the chat system's tool executor run it.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from tools.DuplicateFinder.duplicate_finder import DuplicateFinder

SCRIPT = Path(__file__).parent.parent / "tools" / "DuplicateFinder" / "duplicate_finder.py"


def run(cwd, *args, stdin=""):
    """Run the CLI in cwd and return the completed process"""
    env = dict(os.environ, PYTHONIOENCODING="utf-8", HOME=str(cwd))
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--no-color", *args],
        cwd=str(cwd), env=env, input=stdin, capture_output=True, text=True,
        encoding="utf-8", timeout=30,
    )


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


class TestSameFileReachedTwice:
    """One file on disk must never count as a duplicate of itself"""

    def test_overlapping_paths_do_not_delete_the_only_copy(self, tmp_path):
        only = write(tmp_path / "photos" / "only.jpg", "irreplaceable")

        result = run(tmp_path, ".", "photos", "-r", "--delete", "--force")

        assert only.exists(), result.stdout
        assert "No duplicates found" in result.stdout

    def test_overlapping_paths_still_find_real_duplicates(self, tmp_path):
        write(tmp_path / "photos" / "a.jpg", "same")
        write(tmp_path / "b.jpg", "same")

        run(tmp_path, ".", "photos", "-r", "--delete", "--force")

        left = [p for p in tmp_path.rglob("*.jpg")]
        assert len(left) == 1

    def test_hard_links_are_not_wasted_space(self, tmp_path):
        original = write(tmp_path / "original.bin", "x" * 1000)
        try:
            os.link(original, tmp_path / "linked.bin")
        except OSError:
            pytest.skip("filesystem has no hard links")

        finder = DuplicateFinder(colors=False)
        assert finder.find_by_hash([str(tmp_path)]) == {}
        assert finder.stats["duplicate_size"] == 0


class TestSymlinks:
    """A link to a file is not a copy of it"""

    @pytest.fixture
    def linked(self, tmp_path):
        """scan/ holds a real copy and a link to an identical file outside scan/"""
        outside = write(tmp_path / "usb" / "photo.jpg", "pixels")
        real = write(tmp_path / "scan" / "real.jpg", "pixels")
        try:
            os.symlink(outside, tmp_path / "scan" / "link.jpg")
        except (OSError, NotImplementedError):
            pytest.skip("cannot create symlinks here")
        return tmp_path, real

    @pytest.mark.parametrize("keep", ["first", "last"])
    @pytest.mark.parametrize("recursive", [[], ["-r"]])
    def test_link_is_never_kept_instead_of_the_real_file(self, linked, keep, recursive):
        root, real = linked

        result = run(root, "scan", *recursive, "--delete", "--force", "--keep", keep)

        assert real.exists(), result.stdout
        assert "No duplicates found" in result.stdout

    def test_link_named_on_the_command_line_is_skipped(self, linked):
        root, real = linked

        result = run(root, "scan/link.jpg", "scan/real.jpg", "--delete", "--force")

        assert real.exists(), result.stdout
        assert "Skipping symbolic link" in result.stderr
