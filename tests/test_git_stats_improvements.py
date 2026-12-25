"""
Regression tests for GitStats, run through its command line against throwaway repositories.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "tools" / "GitStats" / "git_stats.py"

# Independent of the developer's own git configuration, timezone and GIT_* variables
ENV = {
    **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Ann",
    "GIT_AUTHOR_EMAIL": "ann@example.com",
    "GIT_COMMITTER_NAME": "Ann",
    "GIT_COMMITTER_EMAIL": "ann@example.com",
    "PYTHONIOENCODING": "utf-8",
    "TZ": "UTC",
}


def git(repo, *args, stdin=None, env=None):
    result = subprocess.run(
        ["git", *args], cwd=repo, input=stdin, env={**ENV, **(env or {})},
        check=True, capture_output=True,
    )
    return result.stdout.decode().strip()


def commit(repo, files, message="change", **kwargs):
    """Write files (path -> text) and commit them."""
    for name, text in files.items():
        path = Path(repo) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message, **kwargs)


def raw_commit(repo, author=b"Ann", extra_headers=b""):
    """Commit the index with a hand-written commit object, for headers `git commit` would refuse."""
    who = author + b" <ann@example.com> 1700000000 +0000"
    body = (b"tree " + git(repo, "write-tree").encode() + b"\nauthor " + who
            + b"\ncommitter " + who + b"\n" + extra_headers + b"\nraw commit\n")
    sha = git(repo, "hash-object", "-t", "commit", "-w", "--stdin", stdin=body)
    git(repo, "update-ref", "HEAD", sha)


def object_file(repo, revision):
    sha = git(repo, "rev-parse", revision)
    return Path(repo) / ".git" / "objects" / sha[:2] / sha[2:]


def run(repo, *args, env=None):
    return subprocess.run(
        [sys.executable, str(SCRIPT), str(repo), "--no-color", *args],
        capture_output=True, encoding="utf-8", env={**ENV, **(env or {})},
    )


def field(result, label):
    """Value of a `Label: value` line of the summary."""
    values = [line.split(":", 1)[1].strip() for line in result.stdout.splitlines()
              if line.strip().startswith(label + ":")]
    assert values, f"no {label!r} in output: {result.stdout!r} {result.stderr!r}"
    return values[0]


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q")
    return path


class TestGitFailuresAreReported:
    def test_unreadable_history_is_an_error_not_zeros(self, repo):
        commit(repo, {"a.txt": "1\n"})
        commit(repo, {"a.txt": "2\n"})
        object_file(repo, "HEAD~1").unlink()

        result = run(repo)

        assert result.returncode == 1
        assert "git log failed" in result.stderr
        assert "Total Commits: 0" not in result.stdout

    def test_missing_git_is_not_reported_as_missing_repository(self, repo, tmp_path):
        commit(repo, {"a.txt": "1\n"})
        no_git = tmp_path / "bin"
        no_git.mkdir()

        result = run(repo, env={"PATH": str(no_git)})

        assert result.returncode == 1
        assert "git executable not found" in result.stderr
        assert "Not a git repository" not in result.stderr


class TestRepositoryConfigCannotRunCommands:
    """Analyzing a repository must not execute programs named in its .git/config."""

    @pytest.fixture
    def trap(self, tmp_path):
        """A program that leaves a marker file behind when executed"""
        marker = tmp_path / "executed"
        program = tmp_path / "trap.sh"
        program.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 1\n")
        program.chmod(0o755)
        return program, marker

    def test_signature_check_does_not_run_configured_gpg_program(self, repo, trap):
        program, marker = trap
        raw_commit(repo, extra_headers=(b"gpgsig -----BEGIN PGP SIGNATURE-----\n \n abc\n"
                                        b" -----END PGP SIGNATURE-----\n"))
        git(repo, "config", "log.showSignature", "true")
        git(repo, "config", "gpg.program", str(program))

        result = run(repo)

        assert result.returncode == 0, result.stderr
        assert field(result, "Total Commits") == "1"
        assert not marker.exists()

    def test_missing_objects_do_not_run_configured_ssh_command(self, repo, trap):
        program, marker = trap
        commit(repo, {"a.txt": "1\n"})
        object_file(repo, "HEAD:a.txt").unlink()
        for key, value in {
            "core.repositoryformatversion": "1",
            "extensions.partialClone": "origin",
            "remote.origin.promisor": "true",
            "remote.origin.url": "ssh://example.invalid/repo",
            "core.sshCommand": str(program),
        }.items():
            git(repo, "config", key, value)

        result = run(repo)

        assert not marker.exists()
        assert result.returncode == 1
        assert "git log failed" in result.stderr


class TestAnyCharacterInHistoryIsParsed:
    def test_commit_with_pipe_in_subject_is_counted(self, repo):
        commit(repo, {"a.txt": "1\n"}, "first")
        commit(repo, {"b.txt": "1\n2\n3\n"}, "support a | b")

        result = run(repo, "--recent", "30")

        assert field(result, "Total Commits") == "2"
        assert field(result, "Lines Added") == "+4"
        assert "support a | b" in result.stdout

    def test_pipe_in_author_name_does_not_credit_another_author(self, repo):
        commit(repo, {"a.txt": "1\n"})
        commit(repo, {"b.txt": "1\n2\n3\n"}, env={"GIT_AUTHOR_NAME": "Bob | ACME"})

        result = run(repo, "--contributors", "5")

        assert field(result, "Total Contributors") == "2"
        assert "Bob | ACME" in result.stdout

    def test_file_names_are_shown_as_they_are(self, repo):
        names = ["\u00e9t\u00e9.txt", "\u65e5\u672c.txt", 'say "hi".txt']
        commit(repo, {name: "1\n" for name in names})

        report = run(repo, "--files", "10").stdout

        for name in names:
            assert f". {name}\n" in report

    def test_changes_are_counted_for_renamed_non_ascii_file(self, repo):
        text = "".join(f"line {i}\n" for i in range(20))
        commit(repo, {"d\u00e9j\u00e0/a.txt": text})
        git(repo, "mv", "d\u00e9j\u00e0", "vu\u00e9")
        commit(repo, {"vu\u00e9/a.txt": text + "more\n"})

        report = run(repo, "--files", "10").stdout

        assert "1. vu\u00e9/a.txt\n   Changes: 1\n   Lines: +1 / -0" in report


class TestSubdirectory:
    def test_reports_the_same_as_from_the_root(self, repo):
        commit(repo, {"README": "1\n", "sub/README": "1\n", "sub/main.py": "1\n2\n"})
        commit(repo, {"README": "1\n2\n3\n"})

        from_sub = run(repo / "sub", "--files", "10")

        assert field(from_sub, "Total Files") == "3"
        assert "1. README\n   Changes: 2\n   Lines: +3 / -0" in from_sub.stdout
        assert "sub/main.py" in from_sub.stdout
        from_root = run(repo, "--files", "10").stdout
        assert from_sub.stdout.split("Total Commits")[1] == from_root.split("Total Commits")[1]

    @pytest.mark.parametrize("where", [".", "sub"])
    @pytest.mark.parametrize("worktree", ["another repository", "a plain directory", "this repository"])
    def test_configured_worktree_does_not_redirect_the_analysis(self, repo, tmp_path, where, worktree):
        """core.worktree comes from the analyzed repository; it is also how dotfiles setups work"""
        commit(repo, {"top.txt": "1\n", "sub/mine.txt": "1\n"}, "own commit")
        other = tmp_path / "other"
        other.mkdir()
        if worktree == "another repository":
            git(other, "init", "-q")
            commit(other, {"secret.txt": "1\n"}, "secret plan")
        git(repo, "config", "core.worktree", str(repo if worktree == "this repository" else other))

        result = run(repo / where, "--recent", "30", "--files", "10")

        assert result.returncode == 0, result.stderr
        assert field(result, "Repository") == str((repo / where).resolve())
        assert field(result, "Total Files") == "2"
        assert "own commit" in result.stdout and "sub/mine.txt" in result.stdout
        assert "secret" not in result.stdout

    def test_relative_diff_setting_does_not_hide_files(self, repo):
        commit(repo, {"top.txt": "1\n", "sub/mine.txt": "1\n"})
        git(repo, "config", "diff.relative", "true")

        result = run(repo / "sub", "--files", "10")

        assert field(result, "Lines Added") == "+2"
        assert ". top.txt" in result.stdout and ". sub/mine.txt" in result.stdout


class TestUndecodableHistory:
    def test_one_legacy_encoded_author_does_not_stop_the_analysis(self, repo):
        commit(repo, {"a.txt": "1\n"})
        raw_commit(repo, author=b"Jos\xe9")

        result = run(repo, "--contributors", "5")

        assert result.returncode == 0, result.stderr
        assert field(result, "Total Commits") == "1"
        assert "Jos\ufffd" in result.stdout


class TestOnlyProjectCommitsCount:
    def test_stashed_work_is_not_counted(self, repo):
        commit(repo, {"a.txt": "1\n"})
        (repo / "a.txt").write_text("1\n2\n3\n")
        git(repo, "stash")

        result = run(repo, "--recent", "30")

        assert field(result, "Total Commits") == "1"
        assert field(result, "Lines Added") == "+1"
        assert "WIP on" not in result.stdout

    def test_git_notes_are_not_counted(self, repo):
        commit(repo, {"a.txt": "1\n"})
        git(repo, "notes", "add", "-m", "reviewed")
        git(repo, "notes", "--ref", "ci/build", "add", "-m", "passed")

        assert field(run(repo), "Total Commits") == "1"


class TestRepositoryDates:
    def test_first_and_last_commit_do_not_depend_on_log_order(self, repo):
        """A rebase puts older work on top of newer work; git keeps the author dates"""
        for day in ("2024-03-01", "2024-06-01", "2024-01-15"):
            commit(repo, {"a.txt": day}, env={"GIT_AUTHOR_DATE": f"{day}T12:00:00Z"})

        result = run(repo)

        assert field(result, "First Commit") == "2024-01-15"
        assert field(result, "Last Commit") == "2024-06-01"
        assert field(result, "Repository Age") == "138 days"
