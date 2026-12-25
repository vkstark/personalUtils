"""
The sandboxed executor must not read the history of a repository outside its root,
however a repository inside the root leads there. Runs the real GitStats and git.
"""
import os
import shutil
import subprocess

import pytest

from ChatSystem.tools.tool_executor import ToolExecutor
from ChatSystem.tools.tool_result import ToolStatus

SECRET_AUTHOR = "Outside Author"


@pytest.fixture(autouse=True)
def git_env(monkeypatch):
    """Independent of the developer's own git configuration and GIT_* variables"""
    for name in [k for k in os.environ if k.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def git(cwd, *args):
    result = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def make_repo(path, author="Inside Author"):
    path.mkdir(parents=True)
    git(path, "init", "-q")
    git(path, "config", "user.name", author)
    git(path, "config", "user.email", "a@example.com")
    (path / "file.txt").write_text("content\n")
    git(path, "add", "file.txt")
    git(path, "commit", "-q", "-m", "first")
    return path


@pytest.fixture
def root(tmp_path):
    path = tmp_path / "root"
    path.mkdir()
    return path


@pytest.fixture
def other(tmp_path):
    """A repository outside the root"""
    return make_repo(tmp_path / "other", SECRET_AUTHOR)


def contributors(repo, root):
    return ToolExecutor(sandbox_root=str(root)).execute(
        "analyze_git_repository", {"repo_path": str(repo), "report_type": "contributors"}
    )


def assert_refused(result):
    assert SECRET_AUTHOR not in (result.stdout or "")
    assert result.status == ToolStatus.ERROR
    assert result.error_type == "SecurityError"


def assert_reports(result, author):
    assert result.status == ToolStatus.SUCCESS, result.error_message
    assert author in result.stdout


class TestOtherRepositoriesAreRefused:
    def test_git_file(self, root, other):
        repo = root / "repo"
        (repo / "sub").mkdir(parents=True)
        (repo / ".git").write_text(f"gitdir: {other / '.git'}\n")
        assert_refused(contributors(repo, root))
        assert_refused(contributors(repo / "sub", root))

    def test_git_file_in_the_root_itself(self, root, other):
        (root / ".git").write_text("gitdir: ../other/.git\n")
        assert_refused(contributors(root, root))

    def test_git_file_claiming_a_worktree_registered_elsewhere(self, root, other, tmp_path):
        git(other, "worktree", "add", "-q", str(tmp_path / "linked"))
        (root / ".git").write_text(f"gitdir: {other / '.git' / 'worktrees' / 'linked'}\n")
        assert_refused(contributors(root, root))

    def test_symlinked_git_directory(self, root, other):
        (root / ".git").symlink_to(other / ".git")
        assert_refused(contributors(root, root))

    def test_commondir_file(self, root, other):
        # The git directory is inside the root, so its back-link proves nothing
        git_dir = root / "fake"
        git_dir.mkdir()
        (git_dir / "HEAD").write_text((other / ".git" / "HEAD").read_text())
        (git_dir / "commondir").write_text(f"{other / '.git'}\n")
        (git_dir / "gitdir").write_text(f"{root / '.git'}\n")
        (root / ".git").write_text(f"gitdir: {git_dir}\n")
        assert_refused(contributors(root, root))

    def test_symlinked_history(self, root, other):
        repo = make_repo(root / "repo")
        for name in ("objects", "refs"):
            shutil.rmtree(repo / ".git" / name)
            (repo / ".git" / name).symlink_to(other / ".git" / name)
        assert_refused(contributors(repo, root))

    def test_alternates_file(self, root, other):
        repo = make_repo(root / "repo")
        (repo / ".git" / "objects" / "info" / "alternates").write_text(f"{other / '.git' / 'objects'}\n")
        (repo / ".git" / "refs" / "heads" / "x").write_text(git(other, "rev-parse", "HEAD") + "\n")
        assert_refused(contributors(repo, root))


class TestNormalRepositoriesStillWork:
    def test_repository_at_and_below_the_root(self, root):
        nested = make_repo(root / "nested")
        assert_reports(contributors(nested, root), "Inside Author")
        assert_reports(contributors(nested, nested), "Inside Author")

    def test_root_inside_a_repository(self, tmp_path):
        repo = make_repo(tmp_path / "repo")
        (repo / "sub" / "deep").mkdir(parents=True)
        assert_reports(contributors(repo / "sub" / "deep", repo / "sub"), "Inside Author")

    def test_worktree_and_main_repository_both_inside(self, root):
        repo = make_repo(root / "repo")
        git(repo, "worktree", "add", "-q", str(root / "linked"))
        assert_reports(contributors(root / "linked", root), "Inside Author")

    def test_root_is_a_linked_worktree(self, tmp_path):
        repo = make_repo(tmp_path / "repo")
        linked = tmp_path / "linked"
        git(repo, "worktree", "add", "-q", str(linked))
        assert_reports(contributors(linked, linked), "Inside Author")

    def test_root_is_a_submodule(self, tmp_path):
        library = make_repo(tmp_path / "library")
        project = make_repo(tmp_path / "project")
        git(project, "-c", "protocol.file.allow=always", "submodule", "--quiet", "add", str(library), "lib")
        assert_reports(contributors(project / "lib", project / "lib"), "Inside Author")

    def test_shared_clone_within_the_root(self, root):
        repo = make_repo(root / "repo")
        git(root, "clone", "-q", "--shared", str(repo), "copy")
        assert_reports(contributors(root / "copy", root), "Inside Author")

    def test_hook_linked_to_a_shared_script(self, root, tmp_path):
        repo = make_repo(root / "repo")
        (repo / ".git" / "hooks").mkdir(exist_ok=True)
        (repo / ".git" / "hooks" / "pre-commit").symlink_to(tmp_path / "shared-hook")
        assert_reports(contributors(repo, root), "Inside Author")

    def test_no_sandbox_means_no_check(self, root, other):
        (root / ".git").write_text(f"gitdir: {other / '.git'}\n")
        result = ToolExecutor().execute(
            "analyze_git_repository", {"repo_path": str(root), "report_type": "contributors"}
        )
        assert_reports(result, SECRET_AUTHOR)

    def test_missing_repository_is_reported_by_the_tool(self, root):
        result = contributors(root, root)
        assert result.error_type == "SubprocessError"
        assert "Not a git repository" in result.error_message
