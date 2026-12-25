"""CodeWhisper: the analyzer must report what is really in the code, in every output mode."""
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "tools" / "CodeWhisper" / "code_whisper.py"


def run(*args, cwd=None, timeout=60, **env):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, args)], cwd=cwd, timeout=timeout,
        capture_output=True, env={**os.environ, "PYTHONIOENCODING": "utf-8", **env},
    )


def report(*args, **kwargs):
    """Parsed JSON report, tolerating progress lines in front of it"""
    proc = run(*args, "--format", "json", **kwargs)
    out = proc.stdout.decode("utf-8")
    assert proc.returncode == 0, proc.stderr
    return json.loads(out[out.index("{"):]) if "{" in out else {"files": {}}


def analyze(tmp_path, source, *args):
    """Report for a single file holding source (str or bytes)"""
    path = tmp_path / "sample.py"
    path.write_bytes(source if isinstance(source, bytes) else source.encode("utf-8"))
    data = report(path, *args)
    return data["statistics"], data["files"][str(path)]


def scanned(data, root):
    return sorted(Path(p).relative_to(root).as_posix() for p in data["files"])


class TestScanScope:
    @pytest.mark.parametrize("parent", ["me.github.io", "my-venv-tools"])
    def test_project_path_containing_an_excluded_name_is_scanned(self, tmp_path, parent):
        root = tmp_path / parent
        for name in ("app.py", ".git/hook.py", ".venv/lib/dep.py", "pkg/__pycache__/x.py", "pkg/mod.py"):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text("x = 1\n")
        assert scanned(report(root), root) == ["app.py", "pkg/mod.py"]

    def test_similarly_named_files_are_not_excluded(self, tmp_path):
        (tmp_path / "venv").mkdir()
        (tmp_path / "venv" / "dep.py").write_text("x = 1\n")
        (tmp_path / "venv_utils.py").write_text("x = 1\n")
        assert scanned(report(tmp_path), tmp_path) == ["venv_utils.py"]

    def test_user_pattern_ignores_the_parent_path(self, tmp_path):
        root = tmp_path / "checks" / "proj"
        for name in ("app.py", "checks/a.py", "build/b.py", "gen/c.py"):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text("x = 1\n")
        data = report("proj", "--exclude", "checks", "--exclude", "proj/build", "--exclude", "*/gen/*",
                      cwd=root.parent)
        assert list(data["files"]) == [os.path.join("proj", "app.py")]
        data = report(root, "--exclude", "checks")
        assert scanned(data, root) == ["app.py", "build/b.py", "gen/c.py"]


class TestJsonOutput:
    def test_stdout_is_pure_json(self, tmp_path):
        (tmp_path / "a.py").write_text("def hello():\n    pass\n")
        for target in (tmp_path, tmp_path / "a.py"):
            proc = run(target, "--format", "json")
            assert proc.returncode == 0
            assert json.loads(proc.stdout)["statistics"]["total_functions"] == 1
        assert run(tmp_path, "--format", "markdown").stdout.startswith(b"# ")

    def test_chat_tool_gets_a_structured_payload(self, tmp_path):
        from ChatSystem.tools.tool_executor import ToolExecutor
        (tmp_path / "a.py").write_text("def hello():\n    pass\n")
        result = ToolExecutor().execute("analyze_python_code", {"path": str(tmp_path), "format": "json"})
        assert result.structured_payload["statistics"]["files_analyzed"] == 1

    def test_empty_directory_still_produces_a_report(self, tmp_path):
        (tmp_path / "empty").mkdir()
        proc = run(tmp_path / "empty", "--format", "json")
        assert proc.returncode == 0
        assert json.loads(proc.stdout)["files"] == {}
        out = tmp_path / "report.json"
        assert run(tmp_path / "empty", "--format", "json", "-o", out).returncode == 0
        assert json.loads(out.read_text())["statistics"]["files_analyzed"] == 0


class TestSourceEncoding:
    def test_utf8_bom_is_not_a_syntax_error(self, tmp_path):
        stats, info = analyze(tmp_path, b"\xef\xbb\xbfdef hello():\r\n    pass\r\n")
        assert info["syntax_errors"] is None
        assert [f["name"] for f in info["functions"]] == ["hello"]
        assert stats["syntax_errors"] == 0

    def test_declared_encoding_is_honoured(self, tmp_path):
        text = "\u041f\u0440\u0438\u0432\u0435\u0442"
        source = f'# -*- coding: cp1251 -*-\n"""{text}"""\n'
        assert analyze(tmp_path, source.encode("cp1251"))[1]["docstring"] == text
        # Unknown declarations and undeclared legacy bytes still get analyzed
        assert analyze(tmp_path, "# coding: nonsense\nx = 1\n")[1]["global_variables"] == ["x"]
        assert analyze(tmp_path, b'x = 1\n"caf\xe9"\n')[1]["encoding"] == "latin-1"


class TestParameters:
    def test_every_parameter_kind_is_reported(self, tmp_path):
        source = "def f(a, b: int = 1, /, c=2, *args, key, flag: bool = False, **kw):\n    pass\n"
        params = analyze(tmp_path, source)[1]["functions"][0]["parameters"]
        assert [(p["name"], p["type_annotation"], p["default_value"]) for p in params] == [
            ("a", None, None), ("b", "int", "1"), ("c", None, "2"), ("*args", None, None),
            ("key", None, None), ("flag", "bool", "False"), ("**kw", None, None),
        ]

    @pytest.mark.parametrize("fmt", ["terminal", "markdown"])
    def test_signature_is_shown_as_written(self, tmp_path, fmt):
        path = tmp_path / "sample.py"
        path.write_text(
            "def f(a, /, b, *, key):\n    pass\n"
            "class C:\n    def m(self, *rest, key):\n        pass\n    def n(self, /):\n        pass\n"
        )
        out = run(path, "--format", fmt).stdout.decode("utf-8")
        assert "f(a, /, b, *, key)" in out
        assert "m(self, *rest, key)" in out
        assert "n(self, /)" in out


class TestPerformance:
    def test_many_print_calls_finish_quickly(self, tmp_path):
        # Quadratic behaviour needs over a minute for this; linear needs about a second
        source = (
            "def f():\n" + "    print(1)\n" * 20000
            + "    x = '\u00e9'; print('\u00e9\u00e9',\n        2)\n"
        )
        prints = analyze(tmp_path, source)[1]["functions"][0]["prints"]
        assert len(prints) == 20001
        assert prints[-1] == "print('\u00e9\u00e9',\n        2)"


class TestConsole:
    @pytest.mark.parametrize("encoding", ["cp1252", "ascii"])
    def test_report_survives_a_console_without_emoji(self, tmp_path, encoding):
        (tmp_path / "a.py").write_text("def hello():\n    pass\n")
        proc = run(tmp_path, PYTHONIOENCODING=encoding)
        assert proc.returncode == 0, proc.stderr
        assert b"hello()" in proc.stdout
        assert proc.stderr == b""

    @pytest.mark.skipif(os.name == "nt", reason="POSIX pipe semantics")
    def test_closed_pipe_is_not_an_error(self, tmp_path):
        (tmp_path / "a.py").write_text("".join(f"def f{i}(): pass\n" for i in range(5000)))
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPT), str(tmp_path), "--no-color"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        proc.stdout.close()
        assert proc.stderr.read() == b""
        proc.stderr.close()
        assert proc.wait(timeout=60) == 0


class TestStatsOnly:
    @pytest.fixture
    def project(self, tmp_path):
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "a.py").write_text("def hello():\n    pass\n")
        return tmp_path / "src"

    def test_json_stats_are_written_to_the_output_file(self, project, tmp_path):
        out = tmp_path / "stats.json"
        assert run(project, "--stats-only", "--format", "json", "-o", out).returncode == 0
        data = json.loads(out.read_text())
        assert data["statistics"]["total_functions"] == 1
        assert "files" not in data

    def test_format_is_honoured_on_stdout(self, project):
        data = json.loads(run(project, "--stats-only", "--format", "json").stdout)
        assert data["statistics"]["files_analyzed"] == 1
        markdown = run(project, "--stats-only", "--format", "markdown").stdout.decode("utf-8")
        assert "- **Total Functions:** 1" in markdown
        assert "hello" not in markdown

    def test_terminal_stats_can_be_saved(self, project, tmp_path):
        out = tmp_path / "stats.txt"
        assert run(project, "--stats-only", "-o", out).returncode == 0
        assert "Functions: 1" in out.read_text(encoding="utf-8")


class TestExcludeOption:
    @pytest.fixture
    def project(self, tmp_path):
        for name in ("app.py", "test_app.py", "migrations/m1.py", ".venv/lib/dep.py", ".git/hook.py"):
            (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / name).write_text("def hello():\n    pass\n")
        return tmp_path

    def test_exclude_adds_to_the_default_excludes(self, project):
        data = report(project, "--exclude", "test_*", "--exclude", "migrations")
        assert scanned(data, project) == ["app.py"]

    def test_documented_examples_run(self, project):
        help_text = run("--help").stdout.decode("utf-8")
        readme = (SCRIPT.parent / "README.md").read_text(encoding="utf-8")
        examples = [
            line.split("#")[0].strip().split(" ", 1)[1:]
            for line in help_text.split("Examples:")[1].splitlines() if line.strip()
        ]
        assert len(examples) >= 6
        documented = re.findall(r"`python (\S+\.py)(?: ([^`]*))?`", readme)
        assert len(documented) >= 6
        for script, arguments in documented:
            assert (SCRIPT.parent / script).is_file(), script
            examples.append([arguments])
        for example in examples:
            args = shlex.split("".join(example))
            args = ["." if a.endswith("path/to/project") else a for a in args]
            proc = run(*args, cwd=project)
            assert proc.returncode == 0, (args, proc.stderr)


class TestNestedFunctions:
    def test_outer_function_excludes_nested_body(self, tmp_path):
        info = analyze(tmp_path, (
            "def outer(x):\n"
            "    if x:\n"
            "        load(x)\n"
            "    @register(x)\n"
            "    def inner(y):\n"
            "        try:\n"
            "            if y and x:\n"
            "                print('in')\n"
            "        except ValueError:\n"
            "            logger.error('no')\n"
            "    return inner\n"
        ))[1]
        outer, inner = info["functions"]
        assert (outer["complexity"], inner["complexity"]) == (2, 4)
        assert info["complexity_score"] == 6
        assert sorted(outer["calls_made"]) == ["load", "register"]
        assert outer["prints"] == outer["logs"] == outer["errors_handled"] == []
        assert inner["prints"] == ["print('in')"]

    def test_decorators_and_defaults_are_not_calls_of_the_function(self, tmp_path):
        source = '@app.route("/")\ndef index(now=clock()):\n    return render(now)\n'
        func = analyze(tmp_path, source)[1]["functions"][0]
        assert func["calls_made"] == ["render"]
        assert func["decorators"] == ["app.route('/')"]


class TestComplexity:
    @pytest.mark.skipif(sys.version_info < (3, 10), reason="match needs Python 3.10")
    def test_match_cases_count_as_branches(self, tmp_path):
        func = analyze(tmp_path, (
            "def f(v):\n"
            "    match v:\n"
            "        case 1:\n            return 1\n"
            "        case [a, b] if a:\n            return 2\n"
            "        case str() as s:\n            return s\n"
            "        case _:\n            return 3\n"
        ))[1]["functions"][0]
        assert func["complexity"] == 4

    def test_ternaries_and_comprehensions_count(self, tmp_path):
        functions = analyze(tmp_path, (
            "def ternary(x):\n    return 1 if x else 2\n"
            "def comp(xs):\n    return [x for x in xs if x if x > 1]\n"
            "def nested(xs):\n    return {y: 0 for x in xs for y in x}\n"
            "def plain(xs):\n    return list(xs)\n"
        ))[1]["functions"]
        assert [f["complexity"] for f in functions] == [2, 4, 3, 1]


class TestAverageComplexity:
    SIMPLE_CLASS = "class C:\n" + "".join(f"    def m{i}(self):\n        pass\n" for i in range(10))

    def test_methods_count_individually(self, tmp_path):
        assert analyze(tmp_path, self.SIMPLE_CLASS)[0]["avg_complexity"] == 1.0

    def test_directory_average_is_weighted_by_function(self, tmp_path):
        (tmp_path / "a.py").write_text(self.SIMPLE_CLASS)
        (tmp_path / "b.py").write_text("def f(a):\n    if a:\n        pass\n" * 2)
        assert report(tmp_path)["statistics"]["avg_complexity"] == pytest.approx(14 / 12)


class TestGlobals:
    def test_locals_and_class_attributes_are_not_globals(self, tmp_path):
        info = analyze(tmp_path, (
            "LIMIT = 1\n"
            "try:\n    import fast\n    backend = fast\nexcept ImportError:\n    fallback = None\n"
            "def f():\n    local = 1\n    LOCAL_CONST = 2\n"
            "class C:\n    attribute = 1\n    COLOR = 2\n"
            "    def m(self):\n        value = 1\n"
        ))[1]
        assert info["constants"] == ["LIMIT"]
        assert sorted(info["global_variables"]) == ["backend", "fallback"]

    def test_annotated_and_unpacked_globals_are_listed(self, tmp_path):
        info = analyze(tmp_path, (
            "total: int = 3\nLIMIT: int = 5\ndeclared_only: int\n"
            "A, (b, *rest) = 1, (2, 3)\nobj.attr = table[key] = 1\n"
        ))[1]
        assert info["constants"] == ["LIMIT", "A"]
        assert sorted(info["global_variables"]) == ["b", "rest", "total"]


class TestRelativeImports:
    def test_relative_imports_keep_their_level(self, tmp_path):
        source = "from . import helpers\nfrom ..models import User\nfrom os import path\n"
        info = analyze(tmp_path, source)[1]
        assert [i["module"] for i in info["imports"]] == [".", "..models", "os"]
        out = run(tmp_path / "sample.py", "--format", "markdown").stdout.decode("utf-8")
        assert "`from . import helpers`" in out
        assert "`from ..models import User`" in out
