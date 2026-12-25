"""
Regression tests for TodoExtractor, run through its command line.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
SCRIPT = ROOT / "tools" / "TodoExtractor" / "todo_extractor.py"
sys.path.insert(0, str(ROOT))

from tools.TodoExtractor.todo_extractor import TodoExtractor  # noqa: E402


def run(*args):
    """Run the CLI and return the completed process"""
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--no-color", *map(str, args)],
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )


def scan(path, **options):
    """Scan path in-process and return the TodoItems found"""
    extractor = TodoExtractor(colors=False, **options)
    extractor.extract(str(path))
    return extractor.todos


class TestExitCodes:
    """Exit code 1 means "TODOs found"; a failed scan must not look like that, or like 0."""

    def test_missing_path(self, tmp_path):
        result = run(tmp_path / "no-such-dir")

        assert result.returncode == 2
        assert "does not exist" in result.stderr

    def test_failed_export(self, tmp_path):
        (tmp_path / "a.py").write_text("# TODO: one\n")

        result = run(tmp_path, "--export-json", tmp_path / "no-such-dir" / "todos.json")

        assert result.returncode == 2

    def test_chat_tool_reports_missing_path_as_error(self, tmp_path):
        from ChatSystem.tools.tool_executor import ToolExecutor
        from ChatSystem.tools.tool_result import ToolStatus

        result = ToolExecutor().execute("extract_todos", {"path": str(tmp_path / "no-such-dir")})

        assert result.status == ToolStatus.ERROR
        assert "does not exist" in result.error_message

    @pytest.mark.skipif(sys.platform == "win32", reason="needs symlinks")
    def test_unreadable_file_is_not_a_clean_scan(self, tmp_path):
        # A symlink loop can't be opened even by root, unlike a chmod 000 file
        (tmp_path / "loop.py").symlink_to("loop.py")
        (tmp_path / "ok.py").write_text("x = 1\n")

        result = run(tmp_path)

        assert result.returncode == 2
        assert "loop.py" in result.stderr
        assert "Files Scanned: 1" in result.stdout


class TestOnlyCommentsAreSearched:
    """Code that merely contains a word like "todo" or "note" is not a TODO comment."""

    @staticmethod
    def found(tmp_path, name, content):
        path = tmp_path / name
        path.write_text(content, encoding="utf-8")
        return [(t.tag, t.text) for t in scan(path)]

    @pytest.mark.parametrize("name, content", [
        ("a.py", 'todo = load()\nfor note in todo: print(note)\nbug.fix(1)\nurl = "/todo/list"\n'
                 's = "# TODO: not a comment"\n'),
        ("a.js", "const todo = {};\nfetch('http://host/todo/list');\nlog(`// TODO: ${todo.x}`);\n"),
        ("a.html", '<p>My todo list</p>\n<a href="http://host/todo/1">note taking</a>\n'),
        ("a.json", '{"note": "see below", "todo": 3}\n'),
        ("a.css", ".todo .note { color: red }\n"),
        ("a.sh", 'todo="$1"; echo "$# todo left"\n'),
    ])
    def test_code_and_strings_are_not_reported(self, tmp_path, name, content):
        assert self.found(tmp_path, name, content) == []

    @pytest.mark.parametrize("name, content, expected", [
        ("a.py", 'todo = "#"  # TODO: after string\n"""\nFIXME: in docstring\n"""\nbug = 1\n',
         [("TODO", "after string"), ("FIXME", "in docstring")]),
        ("a.js", "/* TODO: one */ note(); /* FIXME: two */\n/*\n * HACK: three\n */ let todo = 1;\n"
                 "x.replace(/\"/g, '') // TODO: four\n",
         [("TODO", "one"), ("FIXME", "two"), ("HACK", "three"), ("TODO", "four")]),
        ("a.html", "<p>don't note</p> <!-- TODO: five --> <p>can't note</p>\n",
         [("TODO", "five")]),
        ("a.rs", "fn todo<'a>(x: &'a str) {} // TODO: six\n", [("TODO", "six")]),
        ("a.sh", "echo don\\'t note  # TODO: seven\n", [("TODO", "seven")]),
        ("a.yaml", "note: it's here # TODO: eight\n", [("TODO", "eight")]),
        ("a.rb", "note = 1\n=begin\nTODO: nine\n=end\ntodo = 2\n", [("TODO", "nine")]),
        ("a.scss", "$todo: 1; // TODO: ten\n", [("TODO", "ten")]),
    ])
    def test_comments_are_still_found_next_to_code(self, tmp_path, name, content, expected):
        assert self.found(tmp_path, name, content) == expected


class TestExcludeDirs:
    """--exclude-dirs adds to the default exclusions, as its help text says."""

    def test_default_exclusions_stay_in_force(self, tmp_path):
        for directory in ("src", "vendor", "node_modules", "build"):
            (tmp_path / directory).mkdir()
            (tmp_path / directory / "a.js").write_text(f"// TODO: in {directory}\n")

        assert [t.text for t in scan(tmp_path, exclude_dirs=["vendor/"])] == ["in src"]


class TestClosedPipe:
    """`todo_extractor.py . --export-json f | head` must still write f."""

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX pipe semantics")
    def test_export_is_written_when_reader_stops_early(self, tmp_path):
        source = tmp_path / "a.py"
        source.write_text("".join(f"# TODO: item {n}\n" for n in range(5000)))
        export = tmp_path / "todos.json"

        process = subprocess.Popen(
            [sys.executable, str(SCRIPT), "--no-color", str(tmp_path), "--export-json", str(export)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
        process.stdout.readline()
        process.stdout.close()
        errors = process.stderr.read()
        process.stderr.close()

        assert process.wait(timeout=30) == 1  # TODOs found
        assert errors == ""
        assert len(json.loads(export.read_text())["todos"]) == 5000


class TestReportInsideProject:
    """Saving the report into the scanned project must not add to the next scan."""

    def test_repeated_markdown_export_is_stable(self, tmp_path):
        (tmp_path / "a.py").write_text("# TODO: one\n# FIXME: two\n")
        (tmp_path / "notes.md").write_text("# TODO Report\n\nTODO: written by hand\n")

        for _ in range(3):
            result = run(tmp_path, "--export-md", tmp_path / "TODO.md")
            assert "Total Items: 4" in result.stdout, result.stdout

        assert sorted(t.text for t in scan(tmp_path)) == ["Report", "one", "two", "written by hand"]


class TestAuthor:
    """Only parentheses right after the tag name an author."""

    @pytest.mark.parametrize("comment, author, text", [
        ("TODO: call flush(buffer) before exit", None, "call flush(buffer) before exit"),
        ("FIXME: breaks (sometimes) on Windows", None, "breaks (sometimes) on Windows"),
    ])
    def test_parentheses_in_text_are_kept(self, tmp_path, comment, author, text):
        self.check(tmp_path, comment, author, text)

    def test_documented_author_formats_still_work(self, tmp_path):
        self.check(tmp_path, "TODO(john): add retry (see docs)", "john", "add retry (see docs)")
        self.check(tmp_path, "TODO(john)[P2]: add retry", "john", "add retry")
        self.check(tmp_path, "TODO[P2](john): add retry", "john", "add retry")
        self.check(tmp_path, "TODO[P2]: add retry (see docs)", None, "add retry (see docs)")

    @staticmethod
    def check(tmp_path, comment, author, text):
        path = tmp_path / "a.py"
        path.write_text(f"# {comment}\n")
        (todo,) = scan(path)
        assert (todo.author, todo.text) == (author, text)


class TestExtensions:
    """An extension the user clearly meant must not silently scan nothing."""

    @pytest.mark.parametrize("extension", ["py", ".PY", "*.py"])
    def test_other_spellings_of_an_extension(self, tmp_path, extension):
        (tmp_path / "a.py").write_text("# TODO: one\n")
        (tmp_path / "b.js").write_text("// TODO: two\n")

        result = run(tmp_path, "--extensions", extension)

        assert result.returncode == 1
        assert "Files Scanned: 1" in result.stdout

    def test_upper_case_file_name_is_scanned_by_default(self, tmp_path):
        (tmp_path / "LEGACY.C").write_text("/* FIXME: port this */\n")

        assert [t.text for t in scan(tmp_path)] == ["port this"]


class TestTagSelection:
    """--tags selects tags; it must not change how urgent they are."""

    def test_selected_tags_keep_their_priority(self, tmp_path):
        (tmp_path / "a.py").write_text("# TODO: one\n# FIXME: two\n# IDEA: three\n")

        result = run(tmp_path, "--tags", "TODO", "FIXME", "IDEA", "--group-by", "priority",
                     "--no-line-numbers")

        report = result.stdout[result.stdout.index("Priority 3"):].split("\n")
        assert [line.strip() for line in report if line.strip()] == [
            "Priority 3 (1 items)", "[FIXME] [P3] two",
            "Priority 1 (2 items)", "[TODO] one", "[IDEA] three",
        ]
