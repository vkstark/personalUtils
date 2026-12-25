#!/usr/bin/env python3
"""
Keep git inside the sandbox root.

Checking that a repository path is inside the root is not enough: a few files in
it can send git to a repository somewhere else. A `.git` file holding
`gitdir: /other/.git` is the simplest; a `commondir` file, an alternates file or a
symlink inside `.git` do the same.
"""

import os
import subprocess
from pathlib import Path
from typing import Dict, List, Optional

# What `git log --all` and `git ls-files` read. Others, such as hooks and
# info/exclude, are often symlinked to shared files and never reach the output.
_HISTORY_ENTRIES = ("HEAD", "packed-refs", "refs", "reftable", "objects", "worktrees", "index")


def _git(cwd: Path, env: Dict[str, str], timeout: float, *args: str) -> Optional[List[str]]:
    """Output lines of a git command, or None if it fails."""
    try:
        result = subprocess.run(
            ["git", *args], cwd=cwd, env=env, timeout=timeout, capture_output=True, check=False
        )
    except OSError:  # no git, or cwd is not a directory
        return None
    return os.fsdecode(result.stdout).splitlines() if result.returncode == 0 else None


def _git_dirs(cwd: Path, env: Dict[str, str], timeout: float) -> Optional[List[Path]]:
    """The git directory and common directory git uses in cwd, or None if there is no repository."""
    lines = _git(cwd, env, timeout, "rev-parse", "--absolute-git-dir", "--git-common-dir")
    # --git-common-dir may be relative to cwd
    return None if lines is None else [(cwd / line).resolve() for line in lines]


def _is_registered_checkout(repo: Path, git_dir: Path, root: Path,
                            env: Dict[str, str], timeout: float) -> bool:
    """
    True if git_dir itself names the checkout inside root that contains repo.

    Linked worktrees and submodules keep their git directory elsewhere, and it
    points back at them. A `.git` file written by someone else gets no such link.
    Only meaningful for a git_dir outside root, where the tools cannot write.
    """
    checkouts = []
    try:
        # Linked worktree: <git_dir>/gitdir holds the path of the checkout's .git file
        dot_git = os.fsdecode((git_dir / "gitdir").read_bytes()).strip()
        checkouts.append((git_dir / dot_git).parent)
    except OSError:
        pass
    # Submodule: core.worktree, relative to git_dir
    worktree = _git(root, env, timeout,
                    "config", "--file", str(git_dir / "config"), "--get", "core.worktree")
    if worktree:
        checkouts.append(git_dir / worktree[0])
    return any(
        checkout.is_relative_to(root) and repo.is_relative_to(checkout)
        for checkout in (path.resolve() for path in checkouts)
    )


def _symlink_out_of(root: Path, git_dir: Path) -> Optional[Path]:
    """The first symlink among git_dir's history files that leaves root, if any."""
    for entry in _HISTORY_ENTRIES:
        top = git_dir / entry
        paths = [top]
        for folder, dirs, files in os.walk(top):
            paths.extend(Path(folder, name) for name in dirs + files)
        for path in paths:
            if path.is_symlink() and not path.resolve().is_relative_to(root):
                return path
    return None


def check_repository(repo: Path, root: Path, env: Dict[str, str], timeout: float) -> Optional[str]:
    """
    Return an error message if git, run in repo, would read history from outside root.

    Args:
        repo (Path): The resolved directory git will run in.
        root (Path): The resolved sandbox root.
        env (Dict[str, str]): The environment git will run with.
        timeout (float): Seconds to allow each git command.

    Returns:
        Optional[str]: The error, or None if the repository is safe to read. Also
        None if there is no readable repository, which is the tool's to report.
    """
    try:
        git_dirs = _git_dirs(repo, env, timeout)
        if git_dirs is None:
            return None

        outside = [path for path in git_dirs if not path.is_relative_to(root)]
        if outside:
            # Allowed when nothing inside root chose the location: root is a
            # subdirectory of that repository, or a checkout the repository registered.
            if git_dirs == _git_dirs(root.parent, env, timeout):
                return None
            if git_dirs[0] in outside and _is_registered_checkout(repo, git_dirs[0], root, env, timeout):
                return None
            return f"Repository '{repo}' uses git data outside the allowed root ({root})"

        for git_dir in git_dirs:
            link = _symlink_out_of(root, git_dir)
            if link:
                return f"Repository '{repo}' links to git data outside the allowed root ({root}): {link}"

        for line in _git(repo, env, timeout, "count-objects", "-v") or []:
            key, _, value = line.partition(": ")
            # git quotes unusual paths; those are not absolute, and are refused
            if key == "alternate" and not (
                os.path.isabs(value) and Path(value).resolve().is_relative_to(root)
            ):
                return f"Repository '{repo}' borrows objects from outside the allowed root ({root})"
    except subprocess.TimeoutExpired:
        return f"Could not check repository '{repo}': git timed out"
    except (OSError, RuntimeError, ValueError) as e:  # symlink loops, NUL bytes, ...
        return f"Could not check repository '{repo}': {e}"
    return None
