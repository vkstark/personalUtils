"""
Regression tests for SnippetManager: the store must never lose snippets.
"""
import json
import os
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from tools.SnippetManager.snippet_manager import SnippetManager  # noqa: E402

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
    def run(*args, **kwargs):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--no-color", "--storage", str(store), *args],
            capture_output=True, text=True, encoding="utf-8", timeout=30, **kwargs,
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


class TestInterruptedSave:
    """A save that fails half-way must leave the previous store in place."""

    def test_text_that_cannot_be_encoded_keeps_store(self, cli, store):
        cli("add", "-t", "Precious", "-l", "python", "-c", "print()")
        before = store.read_text()

        # A Latin-1 byte typed or pasted into a UTF-8 shell reaches Python as a surrogate
        result = cli("add", "-t", b"caf\xe9", "-l", "python", "-c", "x")

        assert result.returncode == 1
        assert store.read_text() == before

    @pytest.mark.skipif(sys.platform == "win32", reason="needs setrlimit")
    def test_running_out_of_space_keeps_store(self, cli, store):
        import resource

        cli("add", "-t", "Precious", "-l", "python", "-c", "print()")
        before = store.read_text()

        def limit_file_size():
            resource.setrlimit(resource.RLIMIT_FSIZE, (4096, 4096))

        result = cli("add", "-t", "Big", "-l", "python", "-c", "x" * 20000,
                     env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                     preexec_fn=limit_file_size)

        assert result.returncode == 1
        assert store.read_text() == before
        assert list(store.parent.glob(".snippets.json.*")) == []  # no temp file left

    def test_previous_version_is_kept_as_private_backup(self, cli, store):
        cli("add", "-t", "Precious", "-l", "python", "-c", "print()")
        before = store.read_text()

        cli("delete", "precious", "-y")

        backup = store.with_name("snippets.json.bak")
        assert backup.read_text() == before
        assert stat.S_IMODE(backup.stat().st_mode) == 0o600

    def test_symlinked_store_stays_a_symlink(self, cli, store, tmp_path):
        real = tmp_path / "dotfiles.json"
        real.write_text(json.dumps([entry("first")]))
        store.symlink_to(real)

        cli("add", "-t", "Second", "-l", "python", "-c", "x")

        assert store.is_symlink()
        assert [s["id"] for s in json.loads(real.read_text())] == ["first", "second"]
        assert (tmp_path / "dotfiles.json.bak").exists()


class TestParallelChanges:
    """Two processes changing the store must not undo each other's work."""

    def test_change_made_since_load_is_kept(self, store):
        # Both managers load the empty store before either of them saves
        first = SnippetManager(storage_path=str(store), colors=False)
        second = SnippetManager(storage_path=str(store), colors=False)

        first.add("Deploy", "make deploy", "bash")
        second_id = second.add("Deploy", "make ship", "bash")
        first.update("deploy", description="prod")
        second.delete(second_id)
        second.add("Lint", "make lint", "bash")

        saved = {s["id"]: s for s in json.loads(store.read_text())}
        assert sorted(saved) == ["deploy", "lint"]
        assert saved["deploy"]["code"] == "make deploy"
        assert saved["deploy"]["description"] == "prod"

    @pytest.mark.skipif(sys.platform == "win32", reason="no locking without fcntl")
    def test_parallel_cli_adds_all_survive(self, cli, store):
        with ThreadPoolExecutor(12) as pool:
            results = list(pool.map(
                lambda n: cli("add", "-t", "Same title", "-l", "text", "-c", str(n)), range(12)))

        assert [r.returncode for r in results] == [0] * 12
        saved = json.loads(store.read_text())
        assert sorted(int(s["code"]) for s in saved) == list(range(12))


class TestGeneratedId:
    """Every snippet needs an ID that can be typed after show, update and delete."""

    def test_title_without_latin_letters_gets_a_usable_id(self, cli):
        first = cli("add", "-t", "फ़ाइल पढ़ना", "-l", "python", "-c", "open(p).read()")
        second = cli("add", "-t", "クイックソート", "-l", "python", "-c", "sorted(x)")

        assert first.stdout.strip().endswith("Added snippet: snippet")
        assert second.stdout.strip().endswith("Added snippet: snippet-1")
        assert cli("show", "snippet-1", "--raw").stdout.strip() == "sorted(x)"
