"""
Behaviour tests for ImportOptimizer: realistic files that it used to get wrong.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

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
