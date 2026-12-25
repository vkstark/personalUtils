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


class TestPattern:
    @pytest.fixture
    def project(self, tmp_path):
        for name in ('setup.py', 'notes.log', 'src/pkg/mod.py', 'src/pkg/data.pyc', 'docs/a.md'):
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('x')
        return tmp_path

    @staticmethod
    def _names(result):
        """Entry names, without the header, the drawing and the totals"""
        assert result.returncode == 0, result.stderr
        return [line.split()[-1] for line in result.stdout.split('\n\n')[0].splitlines()[1:]]

    def test_matches_are_found_in_subdirectories(self, project):
        result = _run(project, '-P', r'\.py$')
        assert self._names(result) == ['src', 'pkg', 'mod.py', 'setup.py']
        assert '2 directories, 2 files' in result.stdout

    def test_documented_glob_patterns(self, project):
        assert self._names(_run(project, '-P', '*.py')) == ['src', 'pkg', 'mod.py', 'setup.py']
        assert self._names(_run(project, '--ignore', '*.py', '--ignore', 'docs')) == [
            'src', 'pkg', 'data.pyc', 'notes.log']

    def test_invalid_pattern_is_named_in_the_error(self, project):
        result = _run(project, '-P', '(')
        assert result.returncode == 1
        assert "Error: Invalid pattern '('" in result.stderr
