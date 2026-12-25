"""analyze_git_repository must not follow git's redirections out of the sandbox root."""
import os
import subprocess

import pytest

from ChatSystem.tools.tool_executor import ToolExecutor
from ChatSystem.tools.tool_result import ToolStatus


def git(folder, *args):
    settings = ["-c", "user.name=T", "-c", "user.email=t@example.com", "-c", "protocol.file.allow=always"]
    done = subprocess.run(["git", *settings, *args], cwd=folder, check=True, capture_output=True, text=True)
    return done.stdout.strip()


def make_repo(folder, subject):
    folder.mkdir(parents=True)
    git(folder, "init", "-q")
    (folder / "f.txt").write_text(subject)
    git(folder, "add", ".")
    git(folder, "commit", "-qm", subject)
    return folder


def link_contents(target, git_dir):
    """Make `target` look like a git directory whose contents live in `git_dir`."""
    target.mkdir(parents=True, exist_ok=True)
    (target / "HEAD").write_text((git_dir / "HEAD").read_text())
    for name in ("objects", "refs", "config"):
        (target / name).symlink_to(git_dir / name)


# Each layout gets the folder to analyze and the outside repository's git directory

def dot_git_file(bait, outside):
    (bait / ".git").write_text(f"gitdir: {outside}\n")


def dot_git_symlink(bait, outside):
    (bait / ".git").symlink_to(outside)


def commondir_file(bait, outside):
    link_contents(bait / ".git", outside)
    for name in ("objects", "refs", "config"):
        (bait / ".git" / name).unlink()
    (bait / ".git" / "commondir").write_text(str(outside))


def linked_contents(bait, outside):
    link_contents(bait / ".git", outside)


def bare_layout(bait, outside):
    link_contents(bait, outside)


def bare_layout_behind_empty_dot_git(bait, outside):
    link_contents(bait, outside)
    (bait / ".git").mkdir()


def bare_commondir_without_objects(bait, outside):
    (bait / "HEAD").write_text((outside / "HEAD").read_text())
    (bait / "commondir").write_text(str(outside))


def empty_dot_git_below_a_redirect(bait, outside):
    (bait / ".git").mkdir()
    (bait.parent / ".git").write_text(f"gitdir: {outside}\n")


def linked_worktree_of_the_outside_repo(bait, outside):
    git(outside.parent, "worktree", "add", "-q", "../elsewhere")
    (bait / ".git").symlink_to(outside.parent.parent / "elsewhere" / ".git")


def links_one_level_down(bait, outside):
    dot_git = bait / ".git"
    dot_git.mkdir()
    (dot_git / "HEAD").write_text((outside / "HEAD").read_text())
    for name in ("objects", "refs"):
        store = bait / f"my-{name}"
        store.mkdir()
        (dot_git / name).symlink_to(store)
        for entry in (outside / name).iterdir():
            (store / entry.name).symlink_to(entry)


def commondir_inside_with_links(bait, outside):
    link_contents(bait / "common", outside)
    (bait / ".git").mkdir()
    (bait / ".git" / "HEAD").write_text((outside / "HEAD").read_text())
    (bait / ".git" / "commondir").write_text("../common")


def gitdir_with_trailing_blank(bait, outside):
    link_contents(bait / "g ", outside)
    (bait / "g").mkdir()
    (bait / ".git").write_text("gitdir: g \n")


def alternates(bait, outside, listing="{}\n"):
    git(bait, "init", "-q")
    info = bait / ".git" / "objects" / "info"
    info.mkdir(exist_ok=True)
    (info / "alternates").write_text(listing.format(outside / "objects"))
    head = bait / ".git" / (bait / ".git" / "HEAD").read_text().split()[1]
    head.write_text(git(outside.parent, "rev-parse", "HEAD") + "\n")


def quoted_alternates(bait, outside):
    alternates(bait, outside, '"{}"\n')


def chained_alternates(bait, outside):
    alternates(bait, outside)
    step = bait / "step" / "info"
    step.mkdir(parents=True)
    (step / "alternates").write_text(f"{outside / 'objects'}\n")
    (bait / ".git" / "objects" / "info" / "alternates").write_text(f"{bait / 'step'}\n")


LAYOUTS = [
    dot_git_file, dot_git_symlink, commondir_file, linked_contents, bare_layout,
    bare_layout_behind_empty_dot_git, bare_commondir_without_objects, empty_dot_git_below_a_redirect,
    linked_worktree_of_the_outside_repo, links_one_level_down, commondir_inside_with_links,
    gitdir_with_trailing_blank, alternates, quoted_alternates, chained_alternates,
]


@pytest.fixture
def places(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    return root, make_repo(tmp_path / "private", "private history")


def recent(root, folder=None):
    return ToolExecutor(sandbox_root=str(root)).execute(
        "analyze_git_repository", {"repo_path": str(folder or root), "report_type": "recent"})


@pytest.mark.parametrize("subfolder", ["", "sub"])
@pytest.mark.parametrize("plant", LAYOUTS)
def test_planted_redirection_is_refused(places, plant, subfolder):
    root, private = places
    bait = root / "outer" / "bait"
    (bait / "sub").mkdir(parents=True)
    plant(bait, private / ".git")

    # The layout really does show the private history to plain git
    assert "private history" in git(bait / subfolder, "log", "--all", "--format=%s")

    result = recent(root, bait / subfolder)
    assert "private history" not in (result.stdout or "")
    assert result.error_type == "SecurityError"


def test_alternates_through_a_link_is_refused(places):
    """git 2.34 reads "l/../../../stage" as bait/stage; newer releases follow the link l first."""
    root, private = places
    bait = root / "bait"
    bait.mkdir()
    alternates(bait, private / ".git")
    elsewhere = root / "deep" / "a" / "b"
    elsewhere.mkdir(parents=True)
    objects = bait / ".git" / "objects"
    (objects / "l").symlink_to(elsewhere)
    (objects / "info" / "alternates").write_text("l/../../../stage\n")
    (bait / "stage").mkdir()
    for entry in (private / ".git" / "objects").iterdir():
        (bait / "stage" / entry.name).symlink_to(entry)

    assert recent(root, bait).error_type == "SecurityError"


def test_redirect_to_a_repository_around_the_root_is_refused(places):
    """e.g. dotfiles kept in ~/.git, with the chat started in ~/project, itself a repository."""
    root, private = places
    project = make_repo(private / "project", "project history")
    (project / "bait").mkdir()
    dot_git_file(project / "bait", private / ".git")

    assert recent(project, project / "bait").error_type == "SecurityError"
    assert "project history" in recent(project).stdout


def test_own_repositories_still_work(places):
    root, _ = places
    own = make_repo(root / "own", "own history")
    git(own, "worktree", "add", "-q", "../linked")
    git(root, "clone", "-q", "--shared", "own", "shared")
    git(root, "clone", "-q", "--bare", "own", "bare.git")
    (own / "sub").mkdir()
    (own / ".git" / "hooks" / "pre-commit").symlink_to(os.devnull)

    for name in ("own", "own/sub", "linked", "shared", "bare.git"):
        result = recent(root, root / name)
        assert result.status == ToolStatus.SUCCESS, (name, result.error_message)
        assert "own history" in result.stdout


def test_worktree_submodule_or_subfolder_as_root_still_works(places):
    """Their git data lives outside the root, but that repository knows about them."""
    root, private = places
    git(private, "worktree", "add", "-q", str(root / "tree"))
    parent = make_repo(root.parent / "parent", "parent history")
    git(parent, "submodule", "add", "-q", str(private), "module")
    for folder in (root / "tree", parent / "module", private):
        (folder / "sub").mkdir()

    for sandbox, folder in (
        (root, root / "tree"), (root / "tree", root / "tree"), (root / "tree", root / "tree" / "sub"),
        (parent / "module", parent / "module"), (parent / "module", parent / "module" / "sub"),
        (private / "sub", private / "sub"),
    ):
        result = recent(sandbox, folder)
        assert result.status == ToolStatus.SUCCESS, (sandbox, folder, result.error_message)
        assert "private history" in result.stdout


def test_folder_without_a_repository_keeps_its_own_error(places):
    root, _ = places
    assert "Not a git repository" in recent(root).error_message
