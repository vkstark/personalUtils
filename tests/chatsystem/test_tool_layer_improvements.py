#!/usr/bin/env python3
"""
Behaviour tests for the layer between the model and the utility subprocesses.

They run the real utilities on temp files where possible. Where a utility would
need the network or a deliberate failure, a stub script stands in for it (see
stub_tool), so the executor's own handling is still exercised for real.
"""

import http.server
import os
import shlex
import socket
import subprocess
import sys
import textwrap
import threading

import pytest

from ChatSystem.tools import tool_executor
from ChatSystem.tools.tool_executor import ToolExecutor
from ChatSystem.tools.tool_registry import ToolRegistry
from ChatSystem.tools.tool_result import ToolStatus
from tools.APITester.api_tester import APITester
from tools.TodoExtractor.todo_extractor import TodoExtractor


def stub_tool(utils_dir, script, source):
    """Install `source` as the utility `script` for ToolExecutor(utils_dir=...)."""
    path = utils_dir / "tools" / script
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source), encoding="utf-8")


@pytest.fixture(autouse=True)
def isolated_home(tmp_path_factory, monkeypatch):
    """Some utilities keep state in the home directory; never touch the real one."""
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


class TestValuesAreNotFlags:
    """A model-supplied value must never act as a command-line flag."""

    def test_extensions_cannot_delete_files(self, tmp_path):
        for name in ("a.txt", "b.txt"):
            (tmp_path / name).write_text("same bytes")
        result = ToolExecutor(sandbox_root=str(tmp_path)).execute("find_duplicate_files", {
            "path": str(tmp_path), "extensions": [".txt", "--delete", "--force"],
        })
        assert sorted(p.name for p in tmp_path.iterdir()) == ["a.txt", "b.txt"]
        assert result.error_type == "SecurityError"

    def test_keywords_cannot_write_outside_the_sandbox(self, tmp_path):
        root = tmp_path / "root"
        root.mkdir()
        (root / "a.py").write_text("# TODO: x\n")
        outside = tmp_path / "outside.json"
        result = ToolExecutor(sandbox_root=str(root)).execute("extract_todos", {
            "path": str(root), "keywords": ["TODO", "--export-json", str(outside)],
        })
        assert not outside.exists()
        assert result.error_type == "SecurityError"

    def test_method_cannot_dump_the_request_history(self, isolated_home):
        (isolated_home / ".api_tester_history.json").write_text(
            '[{"timestamp": "2026-01-01T00:00:00", "method": "GET",'
            ' "url": "https://x.example/?token=hunter2", "status": 200, "time": 0.1}]'
        )
        result = ToolExecutor(allowed_url_hosts=["x.example"]).execute(
            "test_api_endpoint", {"method": "--history", "url": "https://x.example/"}
        )
        assert "hunter2" not in (result.stdout or "")
        assert result.status == ToolStatus.ERROR

    def test_snippet_text_starting_with_a_dash_is_stored_and_found(self):
        executor = ToolExecutor()
        added = executor.execute("manage_code_snippets", {
            "action": "add", "title": "flags", "language": "bash", "code": "--dry-run",
        })
        assert added.status == ToolStatus.SUCCESS, added.stderr
        found = executor.execute("manage_code_snippets", {"action": "search", "query": "--dry"})
        assert found.status == ToolStatus.SUCCESS, found.stderr
        assert "Found 1 snippet" in found.stdout


class TestSecretFilesStayPrivate:
    """Secret files must not reach the model through scans or unusual names."""

    @pytest.mark.parametrize("secret, options", [
        ("server.pem", {"extensions": [".pem"]}),
        ("server.pem", {"extensions": ["pem"], "recursive": False}),
        ("prod.env", {"extensions": [".ENV"]}),
        (".env.local", {"extensions": [".local"]}),
        # The default extensions reach these
        (".env.json", {}), (".env.yaml", {}), (".env.sh", {}), (".env.txt", {}), (".env-prod.txt", {}),
        (".env.json", {"extensions": []}),
    ])
    def test_todo_scan_cannot_read_secrets(self, tmp_path, secret, options):
        (tmp_path / secret).write_text("# OPENAI_API_KEY=sk-hunter2\n// OPENAI_API_KEY=sk-hunter2\n")
        result = ToolExecutor(sandbox_root=str(tmp_path)).execute("extract_todos", {
            "path": str(tmp_path), "keywords": ["OPENAI_API_KEY"], **options,
        })
        assert "hunter2" not in (result.stdout or "")
        assert result.error_type == "SecurityError"
        assert secret in result.error_message

    def test_todo_scan_cannot_read_a_secret_through_a_link(self, tmp_path):
        (tmp_path / ".env").write_text("OPENAI_API_KEY=sk-hunter2\n")
        try:
            (tmp_path / "config.txt").symlink_to(".env")
            (tmp_path / "notes.txt").symlink_to("config.txt")
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable")
        result = ToolExecutor(sandbox_root=str(tmp_path)).execute(
            "extract_todos", {"path": str(tmp_path), "keywords": ["OPENAI_API_KEY"]})
        assert "hunter2" not in (result.stdout or "")
        assert result.error_type == "SecurityError"
        assert "hunter2" not in (result.stdout or "")
        assert result.error_type == "SecurityError"

    @pytest.mark.parametrize("secret", ["SERVER.PEM", "prod.env", ".npmrc", ".git-credentials"])
    def test_secret_names_are_recognised(self, tmp_path, secret):
        (tmp_path / secret).write_text("token=hunter2\n")
        (tmp_path / "empty.txt").write_text("")
        result = ToolExecutor(sandbox_root=str(tmp_path)).execute("compare_files", {
            "file1": str(tmp_path / "empty.txt"), "file2": str(tmp_path / secret),
        })
        assert "hunter2" not in (result.stdout or "")
        assert result.error_type == "SecurityError"

    def test_scan_is_only_refused_for_a_file_it_would_read(self, tmp_path):
        (tmp_path / "node_modules").mkdir()
        (tmp_path / "node_modules" / ".env.json").write_text("{}")
        (tmp_path / ".env").write_text("OPENAI_API_KEY=sk-hunter2\n")
        (tmp_path / "app.py").write_text("# TODO: rotate\n")
        executor = ToolExecutor(sandbox_root=str(tmp_path))
        assert "rotate" in executor.execute("extract_todos", {"path": str(tmp_path)}).stdout
        # The same file outside node_modules is read, so then the scan is refused
        (tmp_path / ".env.json").write_text("{}")
        assert executor.execute("extract_todos", {"path": str(tmp_path)}).error_type == "SecurityError"

    def test_guard_knows_what_the_scan_reads(self):
        """If TodoExtractor's defaults change, the executor's copy must follow."""
        assert set(tool_executor._TODO_EXTENSIONS) == set(TodoExtractor.DEFAULT_EXTENSIONS)
        assert tool_executor._TODO_SKIPPED_DIRS == set(TodoExtractor.DEFAULT_EXCLUDE_DIRS)

    def test_unusable_path_is_an_error_result(self):
        for arguments in ({"path": "a\x00b"}, {"path": "a\x00b", "extensions": [".py"]}):
            assert ToolExecutor().execute("extract_todos", arguments).status == ToolStatus.ERROR


class TestSandboxRootIsWorkingDirectory:
    """Relative and omitted paths must mean the sandbox root, not the caller's cwd."""

    @pytest.fixture
    def executor(self, tmp_path, monkeypatch):
        root, elsewhere = tmp_path / "root", tmp_path / "elsewhere"
        root.mkdir()
        elsewhere.mkdir()
        (root / "inside.py").write_text("# TODO: inside work\n")
        (elsewhere / "private.py").write_text("x = 1\n")
        (elsewhere / ".env").write_text("OUTSIDE_VARIABLE=1\n")
        monkeypatch.chdir(elsewhere)
        return ToolExecutor(sandbox_root=str(root))

    def test_omitted_path_does_not_list_the_callers_directory(self, executor):
        result = executor.execute("visualize_directory_tree", {})
        assert "private.py" not in result.stdout
        assert "inside.py" in result.stdout

    def test_omitted_env_path_does_not_read_the_callers_env(self, executor):
        result = executor.execute("manage_env_files", {"action": "parse"})
        assert "OUTSIDE_VARIABLE" not in result.stdout

    def test_relative_path_is_looked_up_in_the_root(self, executor):
        result = executor.execute("extract_todos", {"path": "inside.py"})
        assert result.status == ToolStatus.SUCCESS, result.error_message
        assert "inside work" in result.stdout


class TestFailedScanIsNotSuccess:
    """Exit code 1 means 'found some' for extract_todos, but also 'crashed'."""

    def test_missing_path_is_an_error(self, tmp_path):
        result = ToolExecutor().execute("extract_todos", {"path": str(tmp_path / "srcc")})
        assert result.status == ToolStatus.ERROR
        assert "srcc" in result.error_message
        assert result.to_legacy_dict()["success"] is False

    def test_failure_after_partial_output_is_an_error(self, tmp_path):
        stub_tool(tmp_path, "TodoExtractor/todo_extractor.py", """
            import sys
            print("Scanning: src")
            print("Error: [Errno 13] Permission denied: 'src'", file=sys.stderr)
            sys.exit(1)
        """)
        result = ToolExecutor(utils_dir=str(tmp_path)).execute("extract_todos", {"path": "src"})
        assert result.status == ToolStatus.ERROR
        assert "Permission denied" in result.error_message

    def test_crash_is_an_error(self, tmp_path):
        stub_tool(tmp_path, "FileDiff/file_diff.py", "import a_module_that_is_missing")
        result = ToolExecutor(utils_dir=str(tmp_path)).execute("compare_files", {"file1": "a", "file2": "b"})
        assert result.status == ToolStatus.ERROR
        assert "a_module_that_is_missing" in result.error_message


class TestModelSeesWhatTheToolPrinted:
    """to_legacy_dict() is what reaches the model; it must not drop output."""

    def test_body_of_a_failed_request(self, tmp_path):
        # Same shape as APITester on an HTTP error: report on stdout, exit 1
        stub_tool(tmp_path, "APITester/api_tester.py", """
            import sys
            print('Status: 422 | Time: 0.1s')
            print('{"detail": "email is required"}')
            sys.exit(1)
        """)
        executor = ToolExecutor(utils_dir=str(tmp_path), allowed_url_hosts=["api.example"])
        seen = executor.execute("test_api_endpoint", {"url": "https://api.example/users"}).to_legacy_dict()
        assert seen["success"] is False
        assert "422" in seen["output"]
        assert "email is required" in seen["output"]

    def test_partial_output_of_a_timed_out_tool(self, tmp_path):
        stub_tool(tmp_path, "TodoExtractor/todo_extractor.py", """
            import time
            print("Scanning: src")
            time.sleep(60)
        """)
        result = ToolExecutor(utils_dir=str(tmp_path), timeout=2).execute("extract_todos", {"path": "src"})
        assert result.status == ToolStatus.TIMEOUT
        assert "Scanning: src" in result.to_legacy_dict()["output"]

    def test_warnings_of_a_successful_tool(self, tmp_path):
        # What TodoExtractor does when it can read only some of the files
        stub_tool(tmp_path, "TodoExtractor/todo_extractor.py", """
            import sys
            print("Warning: Could not read src/b.py: Permission denied", file=sys.stderr)
            print("Total Items: 1")
            sys.exit(1)
        """)
        seen = ToolExecutor(utils_dir=str(tmp_path)).execute("extract_todos", {"path": "src"}).to_legacy_dict()
        assert seen["success"] is True
        assert "Total Items: 1" in seen["result"]
        assert "Could not read src/b.py" in seen["warnings"]


class TestDisabledTools:
    """tools.enabled must decide what can run, not only what is advertised."""

    def test_engine_callable_refuses_a_disabled_tool(self, tmp_path):
        (tmp_path / "a.py").write_text("# TODO: x\n")
        run = ToolRegistry(enabled_tools=["CodeWhisper"]).get_tool_executor()
        result = run("extract_todos", {"path": str(tmp_path)})
        assert result.status == ToolStatus.ERROR
        assert "disabled" in result.error_message
        assert run("analyze_python_code", {"path": str(tmp_path)}).status == ToolStatus.SUCCESS

    def test_empty_list_disables_everything(self, tmp_path):
        registry = ToolRegistry(enabled_tools=[])
        assert registry.execute_tool("extract_todos", {"path": str(tmp_path)}).status == ToolStatus.ERROR

    def test_misspelt_name_is_reported(self):
        with pytest.warns(UserWarning, match="Codewhisper.*CodeWhisper"):
            ToolRegistry(enabled_tools=["Codewhisper", "FileDiff"])


class TestArgumentsFollowTheSchema:
    """Models send loosely typed arguments; read them right or say what is wrong."""

    @pytest.fixture
    def tree(self, tmp_path):
        (tmp_path / "sub").mkdir()
        (tmp_path / "top.py").write_text("# TODO: top work\n")
        (tmp_path / "sub" / "deep.py").write_text("# TODO: deep work\n")
        return tmp_path

    def test_string_false_is_false(self, tree):
        result = ToolExecutor().execute("extract_todos", {"path": str(tree), "recursive": "false"})
        assert "top work" in result.stdout
        assert "deep work" not in result.stdout

    @pytest.mark.parametrize("extensions", [["py"], ["*.py"], ".py", ".js,.py", '[".py"]', ".py,", '".py"'])
    def test_extension_spellings_find_the_files(self, tree, extensions):
        result = ToolExecutor().execute("extract_todos", {"path": str(tree), "extensions": extensions})
        assert result.status == ToolStatus.SUCCESS, result.error_message
        assert "Total Items: 2" in result.stdout

    def test_numeric_string_and_null_are_accepted(self, tree):
        result = ToolExecutor().execute("visualize_directory_tree", {
            "path": str(tree), "max_depth": "1", "pattern": None, "sort_by": None,
        })
        assert result.status == ToolStatus.SUCCESS, result.error_message
        assert "top.py" in result.stdout and "deep.py" not in result.stdout

    @pytest.mark.parametrize("blank", ["", "  ", ",", "[]", [], [None]])
    def test_blank_optional_arguments_count_as_omitted(self, tree, blank):
        (tree / ".env").write_text("A=1\n")  # an extension of "" would match this
        result = ToolExecutor().execute("extract_todos", {
            "path": str(tree), "extensions": blank, "keywords": blank, "recursive": "",
        })
        assert result.status == ToolStatus.SUCCESS, result.error_message
        assert "Total Items: 2" in result.stdout

    @pytest.mark.parametrize("tags", ["", [""], "2024", 2024])
    def test_snippet_search_with_blank_or_numeric_tags(self, tags):
        executor = ToolExecutor()
        executor.execute("manage_code_snippets", {
            "action": "add", "title": "Quick sort", "language": "python", "code": "...", "tags": ["2024"],
        })
        found = executor.execute("manage_code_snippets", {"action": "search", "query": "quick", "tags": tags})
        assert "Quick sort" in (found.stdout or ""), found.error_message

    def test_unknown_argument_is_reported_not_ignored(self, tree):
        # "tags" is the CLI's name for what the schema calls "keywords"
        result = ToolExecutor().execute("extract_todos", {"path": str(tree), "tags": ["FIXME"]})
        assert result.status == ToolStatus.ERROR
        assert "tags" in result.error_message and "keywords" in result.error_message

    def test_invalid_choice_is_reported_not_replaced(self, tree):
        result = ToolExecutor().execute("analyze_git_repository", {"repo_path": str(tree), "report_type": "commits"})
        assert result.status == ToolStatus.ERROR
        assert "contributors" in result.error_message

    def test_missing_arguments_are_named(self):
        executor = ToolExecutor()
        for function, args, missing in [
            ("extract_todos", {}, "path"),
            ("compare_files", {"file1": "a", "file2": None}, "file2"),
            ("manage_code_snippets", {"action": "add", "title": "t"}, "language, code"),
        ]:
            result = executor.execute(function, args)
            assert result.error_message == f"Missing required argument(s) for {function}: {missing}"


class TestManualCommands:
    """MANUAL_REQUIRED hands the user a command to paste; it must be safe and complete."""

    def _argv(self, result):
        """Split the offered command the way the user's shell would."""
        assert result.status == ToolStatus.MANUAL_REQUIRED
        command = result.structured_payload["command"]
        assert command in result.to_legacy_dict()["error"]  # the only text the model sees
        return shlex.split(command)

    def test_snippet_id_cannot_add_shell_commands(self):
        result = ToolExecutor().execute("manage_code_snippets", {"action": "delete", "id": "x; rm -rf $HOME"})
        assert self._argv(result)[-2:] == ["delete", "x; rm -rf $HOME"]

    @pytest.mark.parametrize("args, expected", [
        ({"pattern": "old", "replacement": "new"}, "new name.txt"),
        ({"pattern": "", "replacement": "-x_", "mode": "prefix"}, "-x_old name.txt"),
        ({"pattern": r"^(\w+) (\w+)", "replacement": r"\2 \1", "mode": "regex"}, "name old.txt"),
        ({"pattern": "o", "replacement": "", "mode": "regex"}, "ld name.txt"),
        ({"pattern": "", "replacement": "_v2", "mode": "suffix"}, "old name_v2.txt"),
        ({"pattern": "", "replacement": "photo_{n}", "mode": "sequential"}, "photo_001.txt"),
        ({"pattern": "", "replacement": "UPPERCASE", "mode": "case"}, "OLD NAME.TXT"),
    ])
    def test_bulk_rename_command_does_the_rename(self, tmp_path, args, expected):
        folder = tmp_path / "my files"
        folder.mkdir()
        (folder / "old name.txt").write_text("")
        # The command is run from the project, not from the directory the chat works in
        executor = ToolExecutor(sandbox_root=str(tmp_path))

        def paste(dry_run, stdin):
            argv = self._argv(executor.execute(
                "bulk_rename_files", {"path": "my files", "dry_run": dry_run, **args}))
            done = subprocess.run([sys.executable, *argv[1:]], cwd=executor.utils_dir,
                                  input=stdin, capture_output=True, encoding="utf-8")
            assert done.returncode == 0, done.stderr
            return [p.name for p in folder.iterdir()]

        assert paste(True, "") == ["old name.txt"]
        assert paste(False, "y\ny\n") == [expected]

    @pytest.mark.parametrize("args", [
        {"pattern": "", "replacement": "new"}, {"pattern": "", "replacement": "snake", "mode": "case"},
    ])
    def test_no_command_is_offered_that_the_cli_would_reject(self, args):
        result = ToolExecutor().execute("bulk_rename_files", {"path": ".", **args})
        assert result.status == ToolStatus.ERROR
        assert "needs a" in result.error_message


class TestSnippetFilters:
    """list and search must apply the filters the schema offers."""

    @pytest.fixture
    def executor(self):
        executor = ToolExecutor()
        for title, language, tag in (("Quick sort", "python", "algo"), ("Docker run", "bash", "ops")):
            added = executor.execute("manage_code_snippets", {
                "action": "add", "title": title, "language": language, "code": "...", "tags": [tag],
            })
            assert added.status == ToolStatus.SUCCESS
        return executor

    @pytest.mark.parametrize("query", [
        {"action": "list", "language": "python"},
        {"action": "list", "tags": ["algo"]},
        {"action": "list", "query": "quick"},
        {"action": "search", "title": "quick"},
    ])
    def test_only_matching_snippets_are_returned(self, executor, query):
        result = executor.execute("manage_code_snippets", query)
        assert "Quick sort" in result.stdout
        assert "Docker run" not in result.stdout


class TestChildStreams:
    """The pipes to a tool must not depend on the parent's terminal or locale."""

    @pytest.mark.skipif(sys.platform in ("win32", "darwin"), reason="filenames are Unicode there")
    def test_non_utf8_filename_does_not_fail_the_listing(self, tmp_path):
        (tmp_path / "readme.txt").write_text("")
        with open(os.path.join(os.fsencode(tmp_path), b"caf\xe9.txt"), "w"):
            pass
        result = ToolExecutor().execute("visualize_directory_tree", {"path": str(tmp_path)})
        assert result.status == ToolStatus.SUCCESS, result.error_message
        assert "readme.txt" in result.stdout and "caf\ufffd.txt" in result.stdout

    def test_tools_work_when_the_default_encoding_is_a_legacy_code_page(self, tmp_path, monkeypatch):
        (tmp_path / "a.py").write_text("print('hi')\n")
        # What a tool gets by default on Windows, where pipes use the ANSI code page
        monkeypatch.setenv("PYTHONIOENCODING", "cp1252")
        for function in ("visualize_directory_tree", "optimize_python_imports"):
            result = ToolExecutor().execute(function, {"path": str(tmp_path)})
            assert result.status == ToolStatus.SUCCESS, (function, result.error_message)
        assert "\u2713" in result.stdout

    def test_tool_does_not_read_the_chat_input(self, tmp_path):
        stub_tool(tmp_path, "TodoExtractor/todo_extractor.py", "import sys; print('got', repr(sys.stdin.read()))")
        chat = (
            "import sys; from ChatSystem.tools.tool_executor import ToolExecutor\n"
            f"print(ToolExecutor(utils_dir={str(tmp_path)!r}).execute('extract_todos', {{'path': '.'}}).stdout)\n"
            "print('next message:', sys.stdin.readline())"
        )
        done = subprocess.run([sys.executable, "-c", chat], input="what I typed next\n",
                              cwd=ToolExecutor().utils_dir, capture_output=True, encoding="utf-8")
        assert "next message: what I typed next" in done.stdout, done.stdout + done.stderr


class TestSsrfGuard:
    """test_api_endpoint must refuse internal targets and never raise on a bad URL."""

    @pytest.mark.parametrize("url", ["http://100.100.100.200/latest/meta-data/", "http://100.64.0.7:8080/"])
    def test_shared_address_space_is_internal(self, monkeypatch, url):
        def no_subprocess(*args, **kwargs):
            raise AssertionError("the request was sent")
        monkeypatch.setattr(tool_executor.subprocess, "run", no_subprocess)
        result = ToolExecutor().execute("test_api_endpoint", {"url": url})
        assert result.error_type == "SecurityError"
        assert "internal" in result.error_message

    @pytest.mark.parametrize("internal", ["100.100.100.200", "100.64.0.7", "[::ffff:100.64.0.7]"])
    def test_redirect_into_shared_address_space_is_refused(self, monkeypatch, internal):
        """The executor sees only the first URL; APITester must check where it leads."""
        class Site(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", f"http://{internal}/latest/meta-data/")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"cloud credentials")

            def log_message(self, *args):
                pass

        connect = socket.create_connection
        with http.server.HTTPServer(("127.0.0.1", 0), Site) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()

            def connect_to_site(address, *args, **kwargs):
                """Stand in for the internet: look the host up, then reach the local site."""
                socket.getaddrinfo(address[0], address[1])
                with monkeypatch.context() as unguarded:
                    unguarded.setattr(socket, "getaddrinfo", lookup)
                    return connect(server.server_address)

            lookup = socket.getaddrinfo
            monkeypatch.setattr(socket, "create_connection", connect_to_site)
            monkeypatch.setenv("no_proxy", "*")
            tester = APITester(colors=False)
            direct = tester.request("http://8.8.4.4/latest/meta-data/")
            redirected = tester.request("http://8.8.4.4/redirect")
            server.shutdown()
        assert direct.get("body") == "cloud credentials", direct  # the stand-in works
        assert "cloud credentials" not in str(redirected)
        assert "Refusing to connect" in redirected["error"]

    @pytest.mark.parametrize("url", ["http://[::1/", "http://api..example.com/", f"http://{'a' * 64}.com/"])
    def test_malformed_url_is_a_tool_error_not_an_exception(self, url):
        result = ToolExecutor().execute("test_api_endpoint", {"url": url})
        assert result.status == ToolStatus.ERROR
        assert "Invalid URL" in result.error_message


class TestCompareEnvFiles:
    """manage_env_files compare runs in the chat and keeps values private."""

    def test_missing_and_differing_variables_are_named_without_values(self, tmp_path):
        (tmp_path / ".env").write_text("SHARED=1\nDB_PASSWORD=hunter2\nPORT=80\n")
        (tmp_path / ".env.example").write_text("SHARED=1\nDB_PASSWORD=changeme\nPORT=80\nSENTRY_DSN=\n")
        result = ToolExecutor(sandbox_root=str(tmp_path)).execute(
            "manage_env_files", {"action": "compare", "file_path": ".env", "compare_with": ".env.example"})
        assert result.status == ToolStatus.SUCCESS, result.error_message or result.stdout
        assert "SENTRY_DSN" in result.stdout and "DB_PASSWORD" in result.stdout
        assert "hunter2" not in result.stdout and "changeme" not in result.stdout
        assert result.has_side_effects is False

    def test_second_file_is_required_and_sandboxed(self, tmp_path):
        root = tmp_path / "root"
        root.mkdir()
        (root / ".env").write_text("A=1\n")
        (tmp_path / "other.env").write_text("B=1\n")
        executor = ToolExecutor(sandbox_root=str(root))
        missing = executor.execute("manage_env_files", {"action": "compare"})
        assert "compare_with" in (missing.error_message or "")
        outside = executor.execute("manage_env_files", {"action": "compare", "compare_with": "../other.env"})
        assert outside.error_type == "SecurityError"

    def test_key_file_is_not_read_as_variables(self, tmp_path):
        (tmp_path / ".env").write_text("A=1\n")
        (tmp_path / "server.pem").write_text("-----BEGIN PRIVATE KEY-----\nabcSECRETdef==\n")
        result = ToolExecutor(sandbox_root=str(tmp_path)).execute(
            "manage_env_files", {"action": "compare", "compare_with": "server.pem"})
        assert "SECRET" not in (result.stdout or "")
        assert result.error_type == "SecurityError"

    def test_validate_command_works_from_the_project_directory(self, tmp_path):
        (tmp_path / "my.env").write_text("A=1\n")
        executor = ToolExecutor(sandbox_root=str(tmp_path))
        result = executor.execute("manage_env_files", {"action": "validate", "file_path": "my.env"})
        argv = shlex.split(result.stdout.split("manually: ")[1])
        done = subprocess.run([sys.executable, *argv[1:]], cwd=executor.utils_dir, capture_output=True, encoding="utf-8")
        assert done.returncode == 0, done.stderr


class TestPromisedOptions:
    """What a tool description promises must be reachable through its arguments."""

    def test_response_headers_are_returned(self, tmp_path):
        # Like the real APITester, print headers only on request
        stub_tool(tmp_path, "APITester/api_tester.py", """
            import sys
            print("Status: 200 | Time: 0.1s")
            if "--show-headers" in sys.argv:
                print("Cache-Control: no-store")
        """)
        executor = ToolExecutor(utils_dir=str(tmp_path), allowed_url_hosts=["api.example"])
        result = executor.execute("test_api_endpoint", {"url": "https://api.example/", "method": "HEAD"})
        assert result.status == ToolStatus.SUCCESS, result.error_message
        assert "Cache-Control: no-store" in result.stdout

    def test_duplicates_can_be_filtered_by_size(self, tmp_path):
        for name, content in (("s1", "tiny"), ("s2", "tiny"), ("big1", "x" * 5000), ("big2", "x" * 5000)):
            (tmp_path / name).write_text(content)
        executor = ToolExecutor()
        large = executor.execute("find_duplicate_files", {"path": str(tmp_path), "min_size": 1000})
        assert large.status == ToolStatus.SUCCESS, large.error_message
        assert "big1" in large.stdout and "s1" not in large.stdout
        small = executor.execute("find_duplicate_files", {"path": str(tmp_path), "max_size": 1000})
        assert "s1" in small.stdout and "big1" not in small.stdout
        unlimited = executor.execute(
            "find_duplicate_files", {"path": str(tmp_path), "min_size": 0, "max_size": 0})
        assert "s1" in unlimited.stdout and "big1" in unlimited.stdout

    def test_tree_can_show_permissions(self, tmp_path):
        script = tmp_path / "run.sh"
        script.write_text("")
        script.chmod(0o644)
        result = ToolExecutor().execute(
            "visualize_directory_tree", {"path": str(tmp_path), "show_permissions": True})
        assert result.status == ToolStatus.SUCCESS, result.error_message
        assert "rw-r--r--" in result.stdout
