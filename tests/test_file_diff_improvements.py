"""
Regression tests for FileDiff, run through its command line.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "tools" / "FileDiff" / "file_diff.py"
ALL_MODES = ["unified", "context", "side_by_side", "minimal", "html"]


@pytest.fixture
def diff(tmp_path):
    """Write the two contents to `old` and `new` and compare them inside tmp_path."""
    def run(old, new, *args):
        for name, content in (("old", old), ("new", new)):
            data = content if isinstance(content, bytes) else content.encode("utf-8")
            (tmp_path / name).write_bytes(data)
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "old", "new", "--no-color", *args],
            cwd=tmp_path, capture_output=True,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        # Decoded by hand: text mode would hide the line endings
        result.stdout = result.stdout.decode("utf-8")
        result.stderr = result.stderr.decode("utf-8")
        return result
    return run


class TestIgnoreOptionsApplyToDiffs:
    @pytest.mark.parametrize("mode", ALL_MODES)
    def test_ignored_differences_are_not_reported(self, diff, mode):
        result = diff("Hello World\nx\n", "hello   world\nx\n", "-w", "-i", "-m", mode)
        assert result.returncode == 0, result.stdout

    @pytest.mark.parametrize("mode,marked_as_changed", [
        ("unified", "+keep me"),
        ("context", "! keep me"),
        ("side_by_side", "\u2260    1 keep me"),
        ("minimal", "+ keep me"),
        ("html", 'class="diff_sub"'),
    ])
    def test_only_real_changes_are_reported(self, diff, mode, marked_as_changed):
        result = diff("KEEP  me\nold\n", "keep me\nold\nnew\n", "-w", "-i", "-m", mode)
        assert result.returncode == 1
        assert "new" in result.stdout
        assert marked_as_changed not in result.stdout.split("</style>")[-1].split("Legends")[0]
