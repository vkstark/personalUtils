"""
Regression tests for TodoExtractor, run through its command line.
"""
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
SCRIPT = ROOT / "tools" / "TodoExtractor" / "todo_extractor.py"
sys.path.insert(0, str(ROOT))

from tools.TodoExtractor.todo_extractor import TodoExtractor  # noqa: E402


def run(*args):
    """Run the CLI and return the completed process"""
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--no-color", *map(str, args)],
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )


def scan(path, **options):
    """Scan path in-process and return the TodoItems found"""
    extractor = TodoExtractor(colors=False, **options)
    extractor.extract(str(path))
    return extractor.todos


class TestExitCodes:
    """Exit code 1 means "TODOs found"; a failed scan must not look like that, or like 0."""

    def test_missing_path(self, tmp_path):
        result = run(tmp_path / "no-such-dir")

        assert result.returncode == 2
        assert "does not exist" in result.stderr

    def test_failed_export(self, tmp_path):
        (tmp_path / "a.py").write_text("# TODO: one\n")

        result = run(tmp_path, "--export-json", tmp_path / "no-such-dir" / "todos.json")

        assert result.returncode == 2

    def test_chat_tool_reports_missing_path_as_error(self, tmp_path):
        from ChatSystem.tools.tool_executor import ToolExecutor
        from ChatSystem.tools.tool_result import ToolStatus

        result = ToolExecutor().execute("extract_todos", {"path": str(tmp_path / "no-such-dir")})

        assert result.status == ToolStatus.ERROR
        assert "does not exist" in result.error_message

    @pytest.mark.skipif(sys.platform == "win32", reason="needs symlinks")
    def test_unreadable_file_is_not_a_clean_scan(self, tmp_path):
        # A symlink loop can't be opened even by root, unlike a chmod 000 file
        (tmp_path / "loop.py").symlink_to("loop.py")
        (tmp_path / "ok.py").write_text("x = 1\n")

        result = run(tmp_path)

        assert result.returncode == 2
        assert "loop.py" in result.stderr
        assert "Files Scanned: 1" in result.stdout
