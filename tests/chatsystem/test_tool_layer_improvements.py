#!/usr/bin/env python3
"""
Behaviour tests for the layer between the model and the utility subprocesses.

They run the real utilities on temp files where possible. Where a utility would
need the network or a deliberate failure, a stub script stands in for it (see
stub_tool), so the executor's own handling is still exercised for real.
"""

import pytest

from ChatSystem.tools.tool_executor import ToolExecutor
from ChatSystem.tools.tool_result import ToolStatus


@pytest.fixture(autouse=True)
def isolated_home(tmp_path_factory, monkeypatch):
    """Some utilities keep state in the home directory; never touch the real one."""
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


class TestValuesAreNotFlags:
    """A model-supplied value must never act as a command-line flag."""

    def test_extensions_cannot_delete_files(self, tmp_path):
        for name in ("a.txt", "b.txt"):
            (tmp_path / name).write_text("same bytes")
        result = ToolExecutor(sandbox_root=str(tmp_path)).execute("find_duplicate_files", {
            "path": str(tmp_path), "extensions": [".txt", "--delete", "--force"],
        })
        assert sorted(p.name for p in tmp_path.iterdir()) == ["a.txt", "b.txt"]
        assert result.error_type == "SecurityError"

    def test_keywords_cannot_write_outside_the_sandbox(self, tmp_path):
        root = tmp_path / "root"
        root.mkdir()
        (root / "a.py").write_text("# TODO: x\n")
        outside = tmp_path / "outside.json"
        result = ToolExecutor(sandbox_root=str(root)).execute("extract_todos", {
            "path": str(root), "keywords": ["TODO", "--export-json", str(outside)],
        })
        assert not outside.exists()
        assert result.error_type == "SecurityError"

    def test_method_cannot_dump_the_request_history(self, isolated_home):
        (isolated_home / ".api_tester_history.json").write_text(
            '[{"timestamp": "2026-01-01T00:00:00", "method": "GET",'
            ' "url": "https://x.example/?token=hunter2", "status": 200, "time": 0.1}]'
        )
        result = ToolExecutor(allowed_url_hosts=["x.example"]).execute(
            "test_api_endpoint", {"method": "--history", "url": "https://x.example/"}
        )
        assert "hunter2" not in (result.stdout or "")
        assert result.status == ToolStatus.ERROR

    def test_snippet_text_starting_with_a_dash_is_stored_and_found(self):
        executor = ToolExecutor()
        added = executor.execute("manage_code_snippets", {
            "action": "add", "title": "flags", "language": "bash", "code": "--dry-run",
        })
        assert added.status == ToolStatus.SUCCESS, added.stderr
        found = executor.execute("manage_code_snippets", {"action": "search", "query": "--dry"})
        assert found.status == ToolStatus.SUCCESS, found.stderr
        assert "Found 1 snippet" in found.stdout
