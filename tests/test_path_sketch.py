"""
Behaviour tests for PathSketch.
"""
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / 'tools' / 'PathSketch' / 'path_sketch.py'
sys.path.insert(0, str(SCRIPT.parent.parent.parent))

from tools.PathSketch.path_sketch import DirectoryTree


def _run(*argv, **kwargs):
    kwargs.setdefault('encoding', 'utf-8')
    return subprocess.run([sys.executable, str(SCRIPT), *map(str, argv), '--no-color'],
                          capture_output=True, timeout=60, **kwargs)


def _symlink(link, target):
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip('symlinks not available')


class TestSymlinks:
    def test_link_to_parent_is_shown_once(self, tmp_path):
        (tmp_path / 'src').mkdir()
        (tmp_path / 'src' / 'a.py').write_text('x')
        _symlink(tmp_path / 'src' / 'up', tmp_path)

        out = _run(tmp_path).stdout

        assert out.count('a.py') == 1
        assert f'up -> {tmp_path}' in out
        assert '2 directories, 1 files' in out

    def test_contents_outside_the_tree_are_not_listed(self, tmp_path):
        outside = tmp_path / 'outside'
        outside.mkdir()
        (outside / 'private.txt').write_text('x')
        project = tmp_path / 'project'
        project.mkdir()
        _symlink(project / 'ext', outside)

        assert 'private.txt' not in _run(project).stdout
        assert 'private.txt' in _run(project, '--follow-links').stdout

    def test_follow_links_ends_when_links_form_a_loop(self, tmp_path):
        (tmp_path / 'x').mkdir()
        (tmp_path / 'y').mkdir()
        (tmp_path / 'y' / 'deep.txt').write_text('x')
        _symlink(tmp_path / 'x' / 'to_y', tmp_path / 'y')
        _symlink(tmp_path / 'y' / 'to_x', tmp_path / 'x')

        out = DirectoryTree(colors=False, follow_links=True).generate_tree(tmp_path)

        # y itself, and y reached through x/to_y
        assert out.count('deep.txt') == 2
