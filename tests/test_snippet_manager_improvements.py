"""
Regression tests for SnippetManager: the store must never lose snippets.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
SCRIPT = ROOT / "tools" / "SnippetManager" / "snippet_manager.py"


def entry(snippet_id, **overrides):
    data = {"id": snippet_id, "title": snippet_id.title(), "code": "x = 1", "language": "python"}
    data.update(overrides)
    return data


@pytest.fixture
def store(tmp_path):
    return tmp_path / "snippets.json"


@pytest.fixture
def cli(store):
    """Run the CLI against the temporary store"""
    def run(*args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--no-color", "--storage", str(store), *args],
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
    return run


class TestUnreadableStore:
    """A store that can't be read in full must not be treated as empty."""

    INCOMPLETE_ENTRY = [entry("first"), {"id": "second", "title": "Second"}, entry("third")]
    REPEATED_ID = [entry("same", code="one"), entry("same", code="two")]

    @pytest.mark.parametrize("content", [
        json.dumps([entry("first"), entry("second")])[:-20],
        json.dumps(INCOMPLETE_ENTRY),
        json.dumps(REPEATED_ID),
    ], ids=["invalid-json", "incomplete-entry", "repeated-id"])
    def test_add_does_not_overwrite_store_it_could_not_read(self, cli, store, content):
        store.write_text(content)

        result = cli("add", "-t", "New", "-l", "python", "-c", "print()")

        assert store.read_text() == content
        assert result.returncode == 1
        assert "Added" not in result.stdout

    def test_list_reports_the_problem_instead_of_no_snippets(self, cli, store):
        store.write_text(json.dumps(self.INCOMPLETE_ENTRY))

        result = cli("list")

        assert result.returncode == 1
        assert result.stdout == ""
        assert "entry 2 is invalid" in result.stderr
