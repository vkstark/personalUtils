"""
Behaviour tests for ImportOptimizer: realistic files that it used to get wrong.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / 'tools' / 'ImportOptimizer' / 'import_optimizer.py'
sys.path.insert(0, str(SCRIPT.parent.parent.parent))

from tools.ImportOptimizer import import_optimizer
from tools.ImportOptimizer.import_optimizer import ImportAnalyzer


@pytest.fixture
def analyzer():
    return ImportAnalyzer(colors=False)


@pytest.fixture
def unused(analyzer, tmp_path):
    """Return the unused names reported for a piece of source"""
    def run(source):
        path = tmp_path / 'module.py'
        path.write_text(source, encoding='utf-8')
        return [imp['name'] for imp in analyzer.analyze_file(str(path))['unused']]
    return run


class TestUsedImportsNotReported:
    def test_dotted_import_used_through_package(self, unused):
        assert unused(
            'import os.path\nimport xml.etree.ElementTree\nimport http.client\n'
            'print(os.path.join("a"), xml.etree.ElementTree.parse)\n'
        ) == ['http.client']

    def test_future_import(self, unused):
        assert unused('from __future__ import annotations\nimport json\n') == ['json']

    def test_names_in_dunder_all(self, unused):
        assert unused(
            'from a import one, two, three, four\n'
            '__all__ = ["one"]\n__all__ += ["two"]\n__all__.append("three")\n'
        ) == ['four']

    def test_quoted_type_hints(self, unused):
        assert unused(
            'from typing import TYPE_CHECKING, List, Optional, cast\n'
            'if TYPE_CHECKING:\n'
            '    from m import Arg, Ret, Var, Nested, Alias, Cast, Never\n'
            'Items = List["Alias"]\n'
            'x: "Var" = None\n'
            'def f(a: "Arg", b: Optional["dict[str, Nested]"]) -> "Ret":\n'
            '    return cast("Cast", a)\n'
        ) == ['Never']

    def test_ordinary_strings_are_not_uses(self, unused):
        assert unused(
            'import json\nimport csv\nfrom typing import Literal\n'
            'def f(kind: Literal["json"], conf):\n    return conf["csv"]\n'
        ) == ['json', 'csv']

    def test_noqa_and_explicit_reexport(self, unused):
        assert unused(
            'import readline  # noqa: F401\n'
            'from m import (  # noqa\n    a,\n    b,\n)\n'
            'from n import User as User\n'
            'import json  # noqa: E501\n'
        ) == ['json']


class TestOrganizeOutput:
    """`organize` prints a block meant to replace the file's imports"""

    @pytest.fixture
    def organize(self, tmp_path):
        def run(source):
            (tmp_path / 'module.py').write_text(source, encoding='utf-8')
            result = subprocess.run(
                [sys.executable, str(SCRIPT), '--no-color', 'organize', 'module.py'],
                cwd=tmp_path, capture_output=True, encoding='utf-8', timeout=60,
                env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})
            assert result.returncode == 0, result.stderr
            return result.stdout
        return run

    @staticmethod
    def _sections(output):
        """Map section title -> its lines"""
        sections, current = {}, []
        for line in output.splitlines():
            if line.startswith('# '):
                current = sections.setdefault(line[2:].split(' (')[0], [])
            elif line:
                current.append(line)
        return sections

    def test_aliases_relative_dots_and_merging(self, organize):
        sections = self._sections(organize(
            'import numpy as np\nimport numpy as np\n'
            'from typing import List\nfrom typing import Dict as D\n'
            'from .utils import helper\nfrom . import sibling\nfrom ..up import thing\n'
        ))
        assert sections == {
            'Standard library': ['from typing import Dict as D, List'],
            'Third-party': ['import numpy as np'],
            'Local': ['from . import sibling', 'from ..up import thing',
                      'from .utils import helper'],
        }

    def test_imports_that_cannot_move_are_listed_apart(self, organize):
        output = organize(
            '"""Doc"""\nimport os\nimport csv\n'
            'try:\n    import ujson\nexcept ImportError:\n    ujson = None\n'
            'import sys\n'
            'def f():\n    import lazy\n'
        )
        assert self._sections(output)['Standard library'] == ['import csv', 'import os']
        assert 'Third-party' not in output
        assert '#   line 5: import ujson' in output
        assert '#   line 8: import sys' in output
        assert '#   line 10: import lazy' in output

    @pytest.mark.parametrize('setup', [
        'if "lib" not in sys.path:\n    sys.path.insert(0, "lib")',
        'sys.path.insert(0, "lib")',
        'sys.path += ["lib"]',
        'sys.path[:0] = ["lib"]',
        'added = sys.path.append("lib")',
        'try:\n    sys.path.append("lib")\nfinally:\n    pass',
        'def setup():\n    sys.path.append("lib")\nsetup()',
        'class Setup:\n    sys.path.append("lib")',
        'assert not sys.path.append("lib")',
    ])
    def test_organized_file_still_finds_its_modules(self, organize, tmp_path, setup):
        """Replace the leading imports with the output and run the result"""
        (tmp_path / 'lib').mkdir()
        (tmp_path / 'lib' / 'vendored.py').write_text('X = 1\n')
        rest = f'{setup}\nimport vendored\nprint(vendored.X)\n'
        block = organize('import sys\nimport os\n' + rest).replace('Organized Imports:', '')

        (tmp_path / 'organized.py').write_text(block + rest)
        result = subprocess.run([sys.executable, 'organized.py'], cwd=tmp_path,
                                capture_output=True, encoding='utf-8', timeout=60)

        assert result.stdout == '1\n', result.stderr
        assert 'import vendored' in block

    @pytest.mark.parametrize('ordered', [
        'from json import loads\nfrom ast import literal_eval as loads\n',
        'from posixpath import *\nfrom ntpath import *\n',
        'import json as x\nimport ast as x\n',
    ])
    def test_imports_whose_order_matters_are_not_sorted(self, organize, ordered):
        output = organize('import sys\n' + ordered)
        assert '# Leave in place' in output
        namespaces = [{}, {}]
        exec('import sys\n' + ordered, namespaces[0])
        # The organized block, then the lines it says to leave, in order
        block = output.replace('Organized Imports:', '')
        kept = [line.split(': ', 1)[1] for line in block.splitlines()
                if line.startswith('#   line')]
        exec(block + '\n'.join(kept), namespaces[1])
        for name in ('loads', 'join', 'x'):
            assert namespaces[0].get(name) is namespaces[1].get(name)

    def test_groups(self, organize, tmp_path):
        (tmp_path / 'pyproject.toml').write_text('')
        (tmp_path / 'mypackage').mkdir()
        (tmp_path / 'mypackage' / '__init__.py').write_text('')
        output = organize(
            'import requests\nimport asyncio\nfrom mypackage import core\n'
            'from dataclasses import dataclass\nfrom __future__ import annotations\n'
        )
        sections = self._sections(output)
        assert sections['Standard library'] == [
            'import asyncio', 'from dataclasses import dataclass']
        assert sections['Third-party'] == ['import requests']
        assert sections['Local'] == ['from mypackage import core']
        # A __future__ import anywhere but first is a SyntaxError
        compile(output.replace('Organized Imports:', ''), 'organized', 'exec')

    def test_long_import_is_wrapped(self, organize):
        names = [f'some_long_name_{i}' for i in range(8)]
        output = organize('from pkg import ' + ', '.join(names) + '\n')
        assert max(len(line) for line in output.splitlines()) <= 79
        compile(output.replace('Organized Imports:', ''), 'organized', 'exec')

    def test_stdlib_names_without_interpreter_list(self, monkeypatch):
        """Python 3.9 has no sys.stdlib_module_names"""
        monkeypatch.delattr(sys, 'stdlib_module_names', raising=False)
        names = import_optimizer._stdlib_modules()
        assert {'sys', 'asyncio', 'dataclasses', 'json'} <= names
        assert 'pytest' not in names


class TestFilesThatCannotBeAnalyzed:
    """Input that was never analyzed must not look like a clean result"""

    @pytest.fixture
    def cli(self, tmp_path):
        def run(*argv):
            return subprocess.run(
                [sys.executable, str(SCRIPT), '--no-color', *argv],
                cwd=tmp_path, capture_output=True, encoding='utf-8', timeout=60,
                env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})
        return run

    @pytest.mark.parametrize('command', ['unused', 'organize'])
    def test_missing_path_fails(self, cli, command):
        result = cli(command, 'no_such_file.py')
        assert result.returncode == 1
        assert 'No such file' in result.stderr
        assert result.stdout == ''

    def test_organize_reports_syntax_error(self, cli, tmp_path):
        (tmp_path / 'bad.py').write_text('import os\ndef broken x\n')
        result = cli('organize', 'bad.py')
        assert result.returncode == 1
        assert 'Syntax error' in result.stderr

    def test_directory_scan_names_skipped_files(self, cli, tmp_path):
        (tmp_path / 'bad.py').write_text('import os\ndef broken x\n')
        assert cli('unused', '.').returncode == 1  # nothing was checked

        (tmp_path / 'good.py').write_text('import json\n')
        result = cli('unused', '.')
        assert result.returncode == 0
        assert 'json' in result.stdout
        assert '1 file(s) could not be analyzed, 1 checked' in result.stdout
        assert 'bad.py' in result.stderr

    def test_directory_without_python_files_is_not_clean(self, cli, tmp_path):
        (tmp_path / 'src').mkdir()
        (tmp_path / 'src' / 'a.py').write_text('import json\n')
        result = cli('unused', '.')
        assert 'No unused imports' not in result.stdout
        assert 'use -r' in result.stdout

    @pytest.mark.parametrize('source', [
        b'\xef\xbb\xbfimport os\nimport json\nos.getcwd()\n',
        b'# -*- coding: latin-1 -*-\nimport os\nimport json\nos.getcwd()\ns = "\xe9"\n',
    ], ids=['utf8-bom', 'latin-1'])
    def test_declared_encodings_are_read(self, tmp_path, analyzer, source):
        path = tmp_path / 'encoded.py'
        path.write_bytes(source)
        analysis = analyzer.analyze_file(str(path))
        assert [imp['name'] for imp in analysis.get('unused', [])] == ['json']
