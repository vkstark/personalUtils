#!/usr/bin/env python3
"""
ToolExecutor - Safely execute utility tools

Version 2.0: Returns structured ToolExecutionResult for all executions
"""

import os
import sys
import json
import shlex
import socket
import ipaddress
import subprocess
import time
from typing import Dict, Any, Optional, List, Union
from pathlib import Path
from urllib.parse import urlparse

from .git_guard import check_git_dir
from .tool_adapter import ToolAdapter
from .tool_result import ToolExecutionResult, ToolStatus

# Cap each captured subprocess stream so a single tool call can't exhaust memory,
# balloon the persisted 0600 history, or blow up OpenAI token spend.
_MAX_OUTPUT_CHARS = 512 * 1024

# Environment variable name-fragments to strip from the child process env
# (least privilege: none of the utilities need the parent's credentials).
_SENSITIVE_ENV_FRAGMENTS = ("API_KEY", "SECRET", "TOKEN", "PASSWORD", "PASSWD")

# Secret files no tool should surface to the model. manage_env_files is the one
# exception, for .env files only: it reads them deliberately and hides the values.
# Names are compared case-insensitively: SERVER.PEM holds the same key as server.pem.
_SECRET_FILE_NAMES = {
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "id_ecdsa_sk", "id_ed25519_sk",
    ".netrc", ".pgpass", ".npmrc", ".pypirc", ".git-credentials", ".envrc",
}
_SECRET_FILE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".ppk", ".env")

# What a TODO scan reads. The extensions are passed to TodoExtractor explicitly, so
# that _check_scan_extensions judges exactly the files the scan will open. Keep both
# equal to TodoExtractor's own defaults (a test compares them).
_TODO_EXTENSIONS = (
    ".py", ".js", ".ts", ".jsx", ".tsx", ".java", ".c", ".cpp", ".h", ".hpp",
    ".go", ".rs", ".rb", ".php", ".sh", ".bash", ".zsh",
    ".css", ".scss", ".sass", ".less", ".html", ".xml", ".md", ".txt",
    ".yaml", ".yml", ".json", ".toml",
)
_TODO_SKIPPED_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv",
    "dist", "build", ".next", ".nuxt", "target",
}


def _is_blocked_ip(ip_str: str) -> bool:
    """True if the IP is loopback/link-local/private/reserved (SSRF targets)."""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return (
        ip.is_loopback or ip.is_link_local or ip.is_private
        or ip.is_reserved or ip.is_multicast or ip.is_unspecified
        # Shared address space (100.64.0.0/10) is neither private nor global. It
        # holds Tailscale/CGNAT peers and Alibaba's metadata at 100.100.100.200.
        or not ip.is_global
    )


def _is_env_file(resolved: Path) -> bool:
    """True if the path names a file of environment variables (.env, .env.local, prod.env)."""
    name = resolved.name.lower()
    return name == ".envrc" or name.endswith(".env") or name.startswith((".env.", ".env-", ".env_"))


def _is_secret_file(resolved: Path) -> bool:
    """True if the path names a credentials/secrets file (.env, keys, etc.)."""
    if _is_env_file(resolved):
        return True
    name = resolved.name.lower()
    if name in _SECRET_FILE_NAMES:
        return True
    return name.endswith(_SECRET_FILE_SUFFIXES)


def _opens_secret_file(file: Path) -> bool:
    """True if reading `file` reads a secret, by its own name or through a link."""
    try:
        return _is_secret_file(file) or (file.is_symlink() and _is_secret_file(file.resolve()))
    except (OSError, RuntimeError):  # a link loop cannot be opened either
        return False


def _dotted_extension(ext: str) -> str:
    """'py' and '*.py' mean '.py'. An empty extension (no-suffix files) is kept."""
    bare = ext.lstrip("*.")
    return f".{bare}" if bare else ext


def _child_env() -> Dict[str, str]:
    """A copy of the environment with the parent's secrets removed."""
    env = {
        k: v for k, v in os.environ.items()
        if not any(frag in k.upper() for frag in _SENSITIVE_ENV_FRAGMENTS)
    }
    # The tools print non-ASCII ("✓", box drawing, any filename). Pin their pipes
    # to UTF-8 so they don't crash under a legacy locale or code page, and let
    # undecodable filename bytes through for the parent to replace.
    env["PYTHONIOENCODING"] = "utf-8:surrogateescape"
    # Flush as it goes, so a timeout still has the output produced so far.
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _cap_output(text: Union[str, bytes, None]) -> str:
    """Bound captured child output; TimeoutExpired carries it as bytes."""
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    text = text or ""
    if len(text) > _MAX_OUTPUT_CHARS:
        return text[:_MAX_OUTPUT_CHARS] + f"\n... [truncated {len(text) - _MAX_OUTPUT_CHARS} chars]"
    return text


def _failed_despite_exit_code(stdout: str, stderr: str) -> bool:
    """
    True if a tool for which exit code 1 can also mean success really failed.

    Those tools always print a report when they work. On failure they print
    nothing to stdout, or end with their top-level "Error: ..." line on stderr.
    """
    lines = stderr.strip().splitlines()
    return not stdout.strip() or (bool(lines) and lines[-1].startswith("Error:"))


def _coerce_argument(name: str, value: Any, schema: Dict[str, Any]) -> Any:
    """
    Convert a model-supplied value to its schema type.

    Models routinely send "false", "3" or a bare string where the schema asks
    for a boolean, integer or array. Raises ValueError if the value has no
    unambiguous reading.
    """
    expected = schema["type"]

    if expected == "boolean":
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if text in ("true", "1", "yes"):
            return True
        if text in ("false", "0", "no"):
            return False

    elif expected == "integer":
        if not isinstance(value, bool):
            try:
                number = float(value)
                if number.is_integer():
                    return int(number)
            except (TypeError, ValueError, OverflowError):
                pass

    elif expected in ("array", "object"):
        parsed = value
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except ValueError:
                pass
        if expected == "object" and isinstance(parsed, dict):
            return parsed
        if expected == "array":
            if not isinstance(parsed, (list, dict)) and not isinstance(value, bool):
                # A bare "a" or "a,b" (or 2024, or "true", which happen to be JSON)
                text = parsed if isinstance(parsed, str) else str(value)
                parsed = [part.strip() for part in text.split(",") if part.strip()]
            if isinstance(parsed, list) and not any(isinstance(item, (dict, list)) for item in parsed):
                items = [str(item) for item in parsed if item is not None]
                # Only an extension can meaningfully be empty (files without one). An
                # empty keyword would match every line, and an empty tag no snippet.
                return items if name == "extensions" else [item for item in items if item.strip()]

    elif expected == "string":
        if name == "data" and isinstance(value, (dict, list)):
            return json.dumps(value)  # a JSON request body sent as an object
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            text = str(value)
            choices = schema.get("enum")
            if choices is None:
                return text
            wanted = text.strip().lower().replace("_", "-")
            for choice in choices:
                if choice.lower() == wanted:
                    return choice
            raise ValueError(f"Invalid value {text!r} for '{name}': expected one of {', '.join(choices)}")

    raise ValueError(f"Invalid value {value!r} for '{name}': expected {expected}")


class ToolExecutor:
    """
    Safely executes utility tools by running them as separate subprocesses.

    This class provides a secure way to execute the various command-line
    utility tools available in the project. It maps the function names from the
    OpenAI API to the corresponding Python scripts and translates the arguments
    into command-line flags.

    Attributes:
        utils_dir (Path): The base directory where the utility tools are located.
        function_to_util (Dict[str, str]): A mapping from the OpenAI function
            name to the relative path of the utility script.
    """

    def __init__(
        self,
        utils_dir: Optional[str] = None,
        timeout: int = 60,
        sandbox_root: Optional[str] = None,
        allowed_url_hosts: Optional[List[str]] = None,
    ):
        """
        Initializes the ToolExecutor.

        Args:
            utils_dir (Optional[str], optional): The directory containing the
                utility tools. If not provided, it is inferred from the location
                of this file. Defaults to None.
            timeout (int, optional): Per-tool subprocess timeout in seconds.
                Defaults to 60.
            sandbox_root (Optional[str], optional): If set, tools run with this
                directory as their working directory, and every path-typed tool
                argument must resolve within it; out-of-root paths are
                rejected (defends against arbitrary file read / exfiltration). If
                None, no path sandboxing is applied. Defaults to None.
            allowed_url_hosts (Optional[List[str]], optional): Hostnames that are
                always permitted for the API-tester tool even if they resolve to a
                private address. Non-http(s) schemes and private/loopback/link-local
                destinations are otherwise blocked (SSRF defense). Defaults to None.
        """
        # Get utilities directory
        if utils_dir:
            # Absolute, because the child may run in a different directory
            self.utils_dir = Path(utils_dir).resolve()
        else:
            # Assume we're in ChatSystem, go up one level
            self.utils_dir = Path(__file__).parent.parent.parent

        self.timeout = timeout
        self.sandbox_root = Path(sandbox_root).resolve() if sandbox_root else None
        # urlparse lower-cases hostnames, so the allow-list must be too
        self.allowed_url_hosts = {host.lower() for host in allowed_url_hosts or []}

        # Map function names to utility modules
        self.function_to_util = {
            "analyze_python_code": "tools/CodeWhisper/code_whisper.py",
            "test_api_endpoint": "tools/APITester/api_tester.py",
            "find_duplicate_files": "tools/DuplicateFinder/duplicate_finder.py",
            "manage_code_snippets": "tools/SnippetManager/snippet_manager.py",
            "bulk_rename_files": "tools/BulkRename/bulk_rename.py",
            "manage_env_files": "tools/EnvManager/env_manager.py",
            "compare_files": "tools/FileDiff/file_diff.py",
            "analyze_git_repository": "tools/GitStats/git_stats.py",
            "optimize_python_imports": "tools/ImportOptimizer/import_optimizer.py",
            "visualize_directory_tree": "tools/PathSketch/path_sketch.py",
            "extract_todos": "tools/TodoExtractor/todo_extractor.py",
            "convert_data_format": "tools/DataConvert/data_convert.py",
        }

    # Argument keys that are filesystem paths (validated against the sandbox root)
    _PATH_ARG_KEYS = ("path", "file1", "file2", "file_path", "compare_with", "input_file", "output_file", "repo_path")

    # Exit codes that mean success, per function. extract_todos exits 1 when
    # TODOs are found and compare_files exits 1 when files differ (deliberate
    # CI conventions) - neither is a failure from the model's perspective.
    # The same code is also used for real errors: see _failed_despite_exit_code.
    _SUCCESS_EXIT_CODES = {
        "extract_todos": {0, 1},
        "compare_files": {0, 1},
    }

    # Arguments an action needs beyond the schema's own "required" list
    _ACTION_REQUIRED_ARGS = {
        ("manage_code_snippets", "add"): ("title", "language", "code"),
        ("manage_code_snippets", "show"): ("id",),
        ("manage_code_snippets", "delete"): ("id",),
        ("manage_env_files", "compare"): ("compare_with",),
    }

    def _normalize_arguments(self, function_name: str, arguments: Any) -> Dict[str, Any]:
        """
        Check model-supplied arguments against the tool's schema and coerce them.

        Nulls and blanks count as omitted (models emit them for optional fields). Raises
        ValueError with a message the model can act on.
        """
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise ValueError(f"Arguments must be a JSON object, got {type(arguments).__name__}")

        tool = ToolAdapter.get_tool_by_name(function_name)
        if tool is None:
            return arguments
        schema = tool["function"]["parameters"]
        properties = schema["properties"]

        def omitted(key: str, value: Any) -> bool:
            if isinstance(value, str) and not value.strip():
                # Blank means "not given", except for free text (a replacement may be "")
                spec = properties.get(key, {})
                return spec.get("type") != "string" or "enum" in spec or "default" in spec
            return value is None

        args = {key: value for key, value in arguments.items() if not omitted(key, value)}

        unknown = [str(key) for key in args if key not in properties]
        if unknown:
            raise ValueError(
                f"Unknown argument(s) for {function_name}: {', '.join(unknown)}. "
                f"Valid arguments: {', '.join(properties)}"
            )
        args = {key: _coerce_argument(key, value, properties[key]) for key, value in args.items()}
        if "extensions" in args:
            args["extensions"] = [
                ext if ext.startswith("-") else _dotted_extension(ext.strip()) for ext in args["extensions"]
            ]

        required = [key for key in schema["required"] if "default" not in properties[key]]
        required += self._ACTION_REQUIRED_ARGS.get((function_name, args.get("action", "")), ())
        missing = [key for key in required if key not in args]
        if missing:
            raise ValueError(f"Missing required argument(s) for {function_name}: {', '.join(missing)}")
        return args

    def _resolve_path(self, value: str) -> Path:
        """Resolve a path argument the way the child will (it runs in the sandbox root)."""
        return Path(self.sandbox_root or "", value).resolve()

    def _check_path(self, value: str) -> Optional[str]:
        """Return an error message if `value` is outside the sandbox root, else None."""
        if self.sandbox_root is None or not value:
            return None
        try:
            resolved = self._resolve_path(value)
        except (OSError, ValueError):
            return f"Invalid path: {value}"
        if resolved == self.sandbox_root or resolved.is_relative_to(self.sandbox_root):
            return None
        return f"Path '{value}' is outside the allowed root ({self.sandbox_root})"

    def _check_url(self, url: Optional[str]) -> Optional[str]:
        """Return an error message if `url` is an unsafe SSRF target, else None."""
        try:
            parsed = urlparse(url or "")
        except ValueError as e:  # e.g. unbalanced IPv6 brackets
            return f"Invalid URL {url!r}: {e}"
        if parsed.scheme not in ("http", "https"):
            return f"Only http/https URLs are allowed (got scheme '{parsed.scheme or 'none'}')"
        host = parsed.hostname or ""
        if not host:
            return f"Invalid URL {url!r}: no host"
        if host in self.allowed_url_hosts:
            return None
        # Block literal private IPs and hostnames that resolve to them
        if _is_blocked_ip(host):
            return f"Refusing to call internal/private address: {host}"
        try:
            resolved_ips = {str(info[4][0]) for info in socket.getaddrinfo(host, None)}
        except (socket.gaierror, OSError):
            return None  # let the subprocess surface DNS failures
        except UnicodeError:  # empty or over-long hostname label
            return f"Invalid URL {url!r}: malformed hostname"
        for ip in resolved_ips:
            if _is_blocked_ip(ip):
                return f"Refusing to call host '{host}' which resolves to a private/internal address ({ip})"
        return None

    def _validate_arguments(self, function_name: str, args: Dict[str, Any]) -> Optional[str]:
        """Run security checks on path and URL arguments. Returns an error or None."""
        for key in self._PATH_ARG_KEYS:
            value = args.get(key)
            if isinstance(value, str):
                # A path that begins with '-' would be parsed as a flag by the
                # child tool's argparse (argument injection); it is never a path
                # a caller legitimately means.
                if value.startswith("-"):
                    return f"Path argument '{key}' may not start with '-': {value!r}"
                err = self._check_path(value)
                if err:
                    return err
                # Don't let tools exfiltrate secret files. manage_env_files may read
                # .env files (it hides values), but not keys: it would take a line
                # of base64 ending in "=" for a variable name and print it.
                try:
                    resolved = self._resolve_path(value)
                except (OSError, ValueError):
                    resolved = None
                if resolved is not None and _is_secret_file(resolved):
                    if function_name != "manage_env_files" or not _is_env_file(resolved):
                        return f"Refusing to expose secret file '{value}' via {function_name}"
        for key, value in args.items():
            # These lists become argparse nargs='+' values, where an item such as
            # '--delete' or '--export-json' is parsed as a flag of its own.
            if isinstance(value, list) and any(item.startswith("-") for item in value):
                return f"Items of '{key}' may not start with '-': {value!r}"
        if function_name == "extract_todos":
            return self._check_scan_extensions(args)
        if function_name == "analyze_git_repository" and self.sandbox_root is not None:
            return check_git_dir(self._resolve_path(args.get("repo_path") or "."), self.sandbox_root, _child_env())
        if function_name == "test_api_endpoint":
            return self._check_url(args.get("url"))
        return None

    def _check_scan_extensions(self, args: Dict[str, Any]) -> Optional[str]:
        """
        Refuse a TODO scan that would open a secret file.

        Keywords are free-form, so {"keywords": ["API_KEY"]} prints the matching
        lines of any file the scan reads, such as .env.yaml or a link to .env.
        """
        extensions = {ext.lower() for ext in args.get("extensions") or _TODO_EXTENSIONS}
        try:
            for root, dirs, files in os.walk(self._resolve_path(args["path"])):
                dirs[:] = [d for d in dirs if d not in _TODO_SKIPPED_DIRS and not d.startswith(".")]
                for name in files:
                    file = Path(root, name)
                    if os.path.splitext(name)[1].lower() in extensions and _opens_secret_file(file):
                        return (
                            f"Refusing to scan: it would expose the secret file '{file}'. Narrow the "
                            "path, or pass only extensions that do not match that file."
                        )
                if not args.get("recursive", True):
                    break
        except (OSError, RuntimeError, ValueError) as e:  # null byte, link loop, ...
            return f"Cannot check '{args['path']}' for secret files: {e}"
        return None

    def execute(self, function_name: str, arguments: Dict[str, Any]) -> ToolExecutionResult:
        """
        Executes a specified tool with the given arguments.

        This method finds the corresponding script for the `function_name`,
        constructs the command-line arguments, and runs the script in a
        separate process.

        Args:
            function_name (str): The name of the function to execute.
            arguments (Dict[str, Any]): A dictionary of arguments for the function.

        Returns:
            ToolExecutionResult: The structured result of the execution. Use
            `to_legacy_dict()` for the legacy success/result/error dict shape.
        """

        start_time = time.time()

        # Check if function exists
        if function_name not in self.function_to_util:
            return ToolExecutionResult(
                status=ToolStatus.ERROR,
                tool_name=function_name,
                duration=time.time() - start_time,
                error_message=f"Unknown function: {function_name}",
                error_type="UnknownFunctionError"
            )

        try:
            arguments = self._normalize_arguments(function_name, arguments)
        except ValueError as e:
            return ToolExecutionResult(
                status=ToolStatus.ERROR,
                tool_name=function_name,
                duration=time.time() - start_time,
                error_message=str(e),
                error_type="InvalidArgumentsError",
            )

        # Security checks (path sandbox + SSRF) before doing any work
        security_error = self._validate_arguments(function_name, arguments)
        if security_error:
            return ToolExecutionResult(
                status=ToolStatus.ERROR,
                tool_name=function_name,
                duration=time.time() - start_time,
                error_message=security_error,
                error_type="SecurityError",
            )

        try:
            # Get utility script path
            util_script = self.utils_dir / self.function_to_util[function_name]

            if not util_script.exists():
                return ToolExecutionResult(
                    status=ToolStatus.ERROR,
                    tool_name=function_name,
                    duration=time.time() - start_time,
                    error_message=f"Utility script not found: {util_script}",
                    error_type="FileNotFoundError"
                )

            # Build command and execute
            result = self._execute_utility(function_name, util_script, arguments, start_time)
            return result

        except Exception as e:
            return ToolExecutionResult(
                status=ToolStatus.ERROR,
                tool_name=function_name,
                duration=time.time() - start_time,
                error_message=str(e),
                error_type=type(e).__name__
            )

    def _manual_command(self, function_name: str, argv: List[str]) -> str:
        """The command line a user can paste into a shell to run a tool by hand."""
        return " ".join(["python", self.function_to_util[function_name], *map(shlex.quote, argv)])

    def _bulk_rename_argv(self, args: Dict[str, Any]) -> List[str]:
        """
        Translate bulk_rename_files arguments into BulkRename CLI arguments.

        Raises ValueError for a request the CLI would reject.
        """
        mode = args.get("mode", "replace")
        pattern, replacement = args["pattern"], args["replacement"]
        # The modes other than replace and regex take one value; accept it in either field
        value = pattern if mode in ("replace", "regex") else replacement or pattern
        if not value:
            raise ValueError(f"Mode '{mode}' needs a non-empty pattern or value")
        if mode == "case":
            cases = ("lower", "upper", "title", "capitalize")
            value = value.strip().lower().removesuffix("case")
            if value not in cases:
                raise ValueError(f"Mode 'case' needs a replacement that is one of {', '.join(cases)}")
        if mode in ("replace", "regex"):
            find_flag = "--find" if mode == "replace" else "--pattern"
            options = [f"{find_flag}={pattern}", f"--replace={replacement}"]
        else:
            flag = {"sequential": "--template", "case": "--case", "prefix": "--prefix", "suffix": "--suffix"}[mode]
            options = [f"{flag}={value}"]
        options.append("--dry-run" if args.get("dry_run", True) else "--interactive")
        # Path before the options: argparse on Python 3.9 rejects positionals split by flags
        # Absolute, because the user runs the command from this project's directory,
        # which need not be the one a relative path refers to.
        return [mode, str(self._resolve_path(args["path"])), *options]

    def _execute_utility(
        self, function_name: str, script_path: Path, args: Dict[str, Any], start_time: float
    ) -> ToolExecutionResult:
        """
        Constructs and executes the command-line instruction for a specific utility.

        This private method is responsible for translating the structured
        arguments from the AI into a list of command-line flags and arguments
        that can be passed to `subprocess.run`.

        Args:
            function_name (str): The name of the function being executed.
            script_path (Path): The path to the Python script for the utility.
            args (Dict[str, Any]): The arguments for the utility.
            start_time (float): The timestamp when execution started, used to calculate duration.

        Returns:
            ToolExecutionResult: A structured result object containing execution status,
            output, error information, and metadata.
        """

        # Build command line arguments based on function
        # Note: list-based arguments with shell=False are secure against shell
        # injection, but argparse still reads a value starting with '-' as a flag.
        # So free text goes in as --flag=value or after a '--' separator.
        cmd = [sys.executable, str(script_path)]

        if function_name == "analyze_python_code":
            cmd.append(args.get("path", "."))
            if args.get("detailed"):
                cmd.append("--detailed")
            if args.get("format"):
                cmd.extend(["--format", args["format"]])
            cmd.append("--no-color")

        elif function_name == "test_api_endpoint":
            cmd.append(args.get("method", "GET"))
            cmd.append(args["url"])
            if args.get("headers"):
                for key, value in args["headers"].items():
                    cmd.append(f"--header={key}: {value}")
            if args.get("data"):
                cmd.append(f"--data={args['data']}")
            # The tool description promises "status, headers, and body"
            cmd.extend(["--show-headers", "--no-color"])

        elif function_name == "find_duplicate_files":
            cmd.append(args["path"])
            # Schema declares recursive default true; models omit defaulted
            # fields, so the absent key must still mean a recursive scan
            if args.get("recursive", True):
                cmd.append("--recursive")
            if not args.get("by_hash", True):
                cmd.append("--by-name")
            # Models fill an unused number with 0, so that must mean "no limit"
            if args.get("min_size"):
                cmd.append(f"--min-size={args['min_size']}")
            if args.get("max_size"):
                cmd.append(f"--max-size={args['max_size']}")
            if args.get("extensions"):
                cmd.extend(["--extensions"] + args["extensions"])
            cmd.append("--no-color")

        elif function_name == "manage_code_snippets":
            action = args["action"]

            if action == "delete":
                # Deleting a snippet is destructive and the CLI's confirmation
                # prompt cannot be answered from a subprocess (and a
                # model-suppliable flag would prove nothing about user consent).
                # Same convention as BulkRename: hand back the exact command.
                snippet_id = args["id"]
                separator = ["--"] if snippet_id.startswith("-") else []
                manual_command = self._manual_command(function_name, ["delete", *separator, snippet_id])
                message = f"SnippetManager delete requires interactive confirmation. Run manually: {manual_command}"
                return ToolExecutionResult(
                    status=ToolStatus.MANUAL_REQUIRED,
                    tool_name=function_name,
                    duration=time.time() - start_time,
                    stdout=message,
                    structured_payload={
                        "message": message,
                        "snippet_id": snippet_id,
                        "command": manual_command
                    },
                    has_side_effects=True
                )

            # The CLI's search query already matches titles; there is no title filter
            query = args.get("query") or args.get("title")
            if action == "list" and query:
                action = "search"  # the same, with a text filter

            # SnippetManager: the top-level `--no-color` flag must precede the
            # subcommand (same rule as EnvManager below)
            cmd.append("--no-color")
            cmd.append(action)

            if action == "add":
                cmd.append(f"--title={args['title']}")
                cmd.append(f"--language={args['language']}")
                cmd.append(f"--code={args['code']}")
                if args.get("tags"):
                    cmd.extend(["--tags"] + args["tags"])

            elif action == "show":
                # The CLI positional is an exact snippet ID (returned by
                # list/search), not a title
                cmd.extend(["--", args.get("id", "")])

            elif action in ("search", "list"):
                if args.get("language"):
                    cmd.append(f"--language={args['language']}")
                if args.get("tags"):
                    cmd.extend(["--tags"] + args["tags"])
                if query and action == "search":
                    cmd.extend(["--", query])

        elif function_name == "bulk_rename_files":
            # This is complex - requires manual confirmation
            manual_command = self._manual_command(function_name, self._bulk_rename_argv(args))
            message = (
                "BulkRename requires interactive confirmation. Please use the CLI directly. "
                f"Run manually: {manual_command}"
            )
            return ToolExecutionResult(
                status=ToolStatus.MANUAL_REQUIRED,
                tool_name=function_name,
                duration=time.time() - start_time,
                stdout=message,
                structured_payload={
                    "message": message,
                    "path": args.get("path"),
                    "pattern": args.get("pattern"),
                    "replacement": args.get("replacement"),
                    "mode": args.get("mode"),
                    "dry_run": args.get("dry_run", True),
                    "command": manual_command
                },
                has_side_effects=True
            )

        elif function_name == "manage_env_files":
            action = args["action"]

            if action == "parse":
                # EnvManager: the top-level `--no-color` flag must precede the
                # subcommand; `list` prints the parsed variables. `--hide-values`
                # keeps secret values out of the output (and conversation history).
                cmd.extend(["--no-color", "list", args.get("file_path", ".env"), "--hide-values"])
            elif action == "compare":
                # Read-only, and prints variable names without their values
                cmd.extend(["--no-color", "compare", args.get("file_path", ".env"), args["compare_with"]])
            else:
                file_path = args.get("file_path", ".env")
                message = f"EnvManager action '{action}' - execute manually: "
                if action == "validate":
                    message += self._manual_command(function_name, ["validate", str(self._resolve_path(file_path))])
                else:  # the CLI has no "set" command
                    message += f"edit {file_path} in a text editor"
                return ToolExecutionResult(
                    status=ToolStatus.MANUAL_REQUIRED,
                    tool_name=function_name,
                    duration=time.time() - start_time,
                    stdout=message,
                    structured_payload={
                        "message": message,
                        "file_path": args.get("file_path")
                    },
                    has_side_effects=True
                )

        elif function_name == "compare_files":
            cmd.append(args["file1"])
            cmd.append(args["file2"])
            if args.get("format"):
                # FileDiff uses --mode, not --format, and its choices use
                # underscores (side_by_side) where the schema enum is hyphenated
                cmd.extend(["--mode", args["format"].replace("-", "_")])
            cmd.append("--no-color")

        elif function_name == "analyze_git_repository":
            cmd.append(args.get("repo_path", "."))

            # Map report_type to appropriate git_stats.py arguments
            report_type = args.get("report_type", "summary")
            top_n = args.get("top_n", 10)
            recent_days = args.get("recent_days", 30)

            if report_type == "full":
                cmd.append("--full")
            elif report_type == "contributors":
                cmd.extend(["--contributors", str(top_n)])
            elif report_type == "files":
                cmd.extend(["--files", str(top_n)])
            elif report_type == "activity":
                cmd.append("--activity")
            elif report_type == "recent":
                cmd.extend(["--recent", str(recent_days)])
            # "summary" is default - no extra args needed

            if args.get("no_color", True):
                cmd.append("--no-color")

        elif function_name == "optimize_python_imports":
            # ImportOptimizer: the top-level `--no-color` flag must precede the
            # subcommand (same rule as EnvManager above)
            if args.get("no_color", True):
                cmd.append("--no-color")

            # ImportOptimizer uses subcommands: unused or organize
            command = args.get("command", "unused")
            cmd.append(command)
            cmd.append(args["path"])

            if command == "unused" and args.get("recursive"):
                cmd.append("--recursive")

        elif function_name == "visualize_directory_tree":
            # PathSketch is a directory tree visualization tool
            cmd.append(args.get("path", "."))

            if args.get("show_all"):
                cmd.append("--all")
            if args.get("show_size"):
                cmd.append("--size")
            if args.get("show_permissions"):
                cmd.append("--permissions")
            if args.get("max_depth") and args["max_depth"] > 0:
                cmd.extend(["--max-depth", str(args["max_depth"])])
            if args.get("pattern"):
                cmd.append(f"--pattern={args['pattern']}")
            if args.get("sort_by"):
                cmd.extend(["--sort", args["sort_by"]])
            if args.get("no_color", True):
                cmd.append("--no-color")

        elif function_name == "extract_todos":
            cmd.append(args["path"])
            # TodoExtractor uses --no-recursive flag (inverted logic)
            if not args.get("recursive", True):
                cmd.append("--no-recursive")
            cmd.extend(["--extensions"] + (args.get("extensions") or list(_TODO_EXTENSIONS)))
            if args.get("keywords"):
                cmd.extend(["--tags"] + args["keywords"])  # TodoExtractor uses --tags, not --keywords
            cmd.append("--no-color")

        elif function_name == "convert_data_format":
            cmd.append(args["input_file"])
            cmd.append(args["output_file"])
            cmd.extend(["--input-format", args["from_format"]])  # DataConvert uses --input-format
            cmd.extend(["--output-format", args["to_format"]])  # DataConvert uses --output-format
            cmd.append("--no-color")  # keep ANSI escapes out of output returned to the model

        else:
            return ToolExecutionResult(
                status=ToolStatus.ERROR,
                tool_name=function_name,
                duration=time.time() - start_time,
                error_message=f"Function {function_name} not fully implemented",
                error_type="NotImplementedError"
            )

        # Execute command
        # Security note: Using list-based arguments without shell=True is secure
        # against command injection. Arguments are passed directly to the executable
        # without shell interpretation, even if they contain special characters.
        try:
            result = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,  # never wait on, or eat, the chat's own input
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout,
                check=False,
                shell=False,  # Explicitly disable shell for security
                cwd=self.sandbox_root,  # relative and defaulted paths stay inside it
                env=_child_env(),  # least privilege: strip parent secrets
            )

            # Calculate final duration
            duration = time.time() - start_time

            # Bound captured output before parsing/persisting it.
            stdout = _cap_output(result.stdout)
            stderr = _cap_output(result.stderr)

            # Try to parse structured payload from stdout
            structured_payload = None
            try:
                structured_payload = json.loads(stdout)
            except (json.JSONDecodeError, ValueError):
                # Not JSON (or truncated) - stdout stays plain text
                pass

            # Determine status based on exit code (some tools use non-zero
            # exit codes as successful CI conventions - see _SUCCESS_EXIT_CODES)
            if result.returncode == 0 or (
                result.returncode in self._SUCCESS_EXIT_CODES.get(function_name, {0})
                and not _failed_despite_exit_code(stdout, stderr)
            ):
                status = ToolStatus.SUCCESS
                error_msg = None
                error_type = None
            else:
                status = ToolStatus.ERROR
                error_msg = stderr.strip() or f"Command failed with exit code {result.returncode}"
                error_type = "SubprocessError"

            # Determine if tool has side effects.
            # Note: bulk_rename_files and validate/set manage_env_files actions return
            # MANUAL_REQUIRED earlier and never reach this subprocess path; the only
            # reachable EnvManager actions here (parse and compare) are read-only.
            has_side_effects = function_name in [
                "manage_code_snippets",  # add operations (delete returns MANUAL_REQUIRED earlier)
                "convert_data_format",  # writes output file
            ]

            return ToolExecutionResult(
                status=status,
                stdout=stdout,
                stderr=stderr,
                structured_payload=structured_payload,
                duration=duration,
                tool_name=function_name,
                exit_code=result.returncode,
                command=" ".join(cmd),
                error_message=error_msg,
                error_type=error_type,
                has_side_effects=has_side_effects
            )

        except subprocess.TimeoutExpired as e:
            return ToolExecutionResult(
                status=ToolStatus.TIMEOUT,
                stdout=_cap_output(e.stdout),
                stderr=_cap_output(e.stderr),
                tool_name=function_name,
                duration=time.time() - start_time,
                command=" ".join(cmd),
                error_message=f"Command timed out after {self.timeout} seconds",
                error_type="TimeoutError"
            )

        except Exception as e:
            return ToolExecutionResult(
                status=ToolStatus.ERROR,
                tool_name=function_name,
                duration=time.time() - start_time,
                command=" ".join(cmd),
                error_message=f"Error executing command: {str(e)}",
                error_type=type(e).__name__
            )
