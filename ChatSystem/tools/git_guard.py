#!/usr/bin/env python3
"""
Keep analyze_git_repository inside the sandbox root.

git follows redirections: a `.git` file ("gitdir: /other/.git"), a commondir
file, object alternates and symlinks. A folder inside the sandbox, such as an
unpacked archive, can use any of them to present the history of a repository
elsewhere on the machine. Rather than imitate git's lookup rules, this asks git
which directories it would open and then checks everything reachable from them.
"""

import os
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Set

_TIMEOUT_SECONDS = 15


def _git_path(folder: Path, env: Dict[str, str], *args: str) -> Optional[Path]:
    """Run a path-printing git command in `folder`; None if git reports a failure."""
    done = subprocess.run(
        ["git", *args], cwd=folder, env=env, capture_output=True,
        stdin=subprocess.DEVNULL, timeout=_TIMEOUT_SECONDS,
    )
    if done.returncode != 0:
        return None
    # Strip git's own newline only: a path may end in blanks
    return Path(folder, os.fsdecode(done.stdout[:-1]))


def _git_dir(folder: Path, env: Dict[str, str]) -> Optional[Path]:
    """The git directory git would use when started in `folder`, if any."""
    found = _git_path(folder, env, "rev-parse", "--absolute-git-dir")
    return found.resolve() if found else None


def _registered_folder(git_dir: Path, env: Dict[str, str]) -> Optional[Path]:
    """The folder that `git_dir`, a linked worktree's or submodule's data, says it belongs to."""
    backlink = git_dir / "gitdir"
    if backlink.is_file():
        dot_git = Path(git_dir, os.fsdecode(backlink.read_bytes().rstrip(b"\n")))
        return dot_git.parent.resolve() if dot_git.name == ".git" else None
    if (git_dir / "config").is_file():
        worktree = _git_path(git_dir, env, "config", "--file", "config", "--get", "core.worktree")
        return worktree.resolve() if worktree else None
    return None


def _alternates(objects: Path) -> List[Path]:
    """
    Object directories that `objects` borrows from.

    git releases disagree on "link/..": newer ones follow the link first, older ones
    (2.34, Ubuntu 22.04) drop both parts as text. Return both readings.
    """
    listing = objects / "info" / "alternates"
    if not listing.is_file():
        return []
    lines = [line for line in listing.read_bytes().split(b"\n") if line and not line.startswith(b"#")]
    if any(line.startswith(b'"') for line in lines):
        raise ValueError(f"quoted path in {listing}")
    paths = [os.path.join(objects, os.fsdecode(line)) for line in lines]
    return [Path(reading) for path in paths for reading in (path, os.path.normpath(path))]


def _leaves(root: Path, start: List[Path]) -> bool:
    """True if reading the directories in `start` can lead outside `root`."""
    pending = list(start)
    seen: Set[Path] = set()
    while pending:
        folder = pending.pop().resolve()
        if folder in seen:
            continue
        seen.add(folder)
        if not folder.is_relative_to(root):
            return True
        if not folder.is_dir():
            continue
        # Any directory may turn out to be used as an object store
        pending.extend(_alternates(folder))
        with os.scandir(folder) as entries:
            for entry in entries:
                # Hooks are often linked elsewhere, and are never run or read for statistics
                if entry.name == "hooks" and folder in start:
                    continue
                if entry.is_symlink() or entry.is_dir(follow_symlinks=False):
                    pending.append(Path(entry.path))
    return False


def check_git_dir(folder: Path, root: Path, env: Dict[str, str]) -> Optional[str]:
    """
    Return an error message if git, started in `folder`, would read outside `root`.

    Args:
        folder (Path): The resolved folder to analyze, inside `root`.
        root (Path): The resolved sandbox root.
        env (Dict[str, str]): The environment the tool itself will run with.
    """
    if not folder.is_dir():
        return None  # the tool reports this itself
    try:
        git_dir = _git_dir(folder, env)
        if git_dir is None:
            return None  # not a repository, or no access: the tool fails the same way
        common_dir = _git_path(folder, env, "rev-parse", "--git-common-dir")
        if common_dir is None:
            raise ValueError("git cannot locate its common directory")

        if git_dir.is_relative_to(root):
            allowed = not _leaves(root, [git_dir, common_dir.resolve()])
        else:
            # The root may be a subfolder of the user's own repository. Nothing inside
            # the root can influence what git finds from its parent.
            allowed = _git_dir(root, env) == git_dir == _git_dir(root.parent, env)
            if not allowed:
                # A linked worktree or submodule keeps its data in the main repository,
                # which names the folder in turn. A planted `.git` can't arrange that.
                owner = _registered_folder(git_dir, env)
                allowed = (
                    owner is not None and owner.is_relative_to(root)
                    and (folder == owner or folder.is_relative_to(owner))
                    and (owner / ".git").is_file() and not (owner / ".git").is_symlink()
                )
    except FileNotFoundError:
        return None  # git is not installed: the tool says so
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
        return f"Cannot check where the git data of '{folder}' is stored: {e}"
    if allowed:
        return None
    return f"Refusing to read '{folder}': its git data is stored outside the allowed root ({root})"
