"""
Regression tests for EnvManager: every case here gave a wrong result before.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tools.EnvManager.env_manager import EnvManager

SCRIPT = Path(__file__).parent.parent / "tools" / "EnvManager" / "env_manager.py"


def run(cwd, *args):
    """Run the CLI in cwd"""
    return subprocess.run([sys.executable, str(SCRIPT), "--no-color", *args], cwd=cwd,
                          capture_output=True, text=True, encoding="utf-8",
                          env={**os.environ, "PYTHONIOENCODING": "utf-8"})


def parse(path):
    return EnvManager(colors=False).parse_env_file(str(path))


class TestSourceIsNotDestroyed:
    def test_restoring_the_backup(self, temp_dir):
        env, backup = temp_dir / ".env", temp_dir / ".env.backup"
        env.write_text("LIVE=1\n")
        backup.write_text("OLD=1\n")

        result = run(temp_dir, "switch", ".env.backup")

        assert result.returncode == 0, result.stderr
        assert env.read_text() == "OLD=1\n"
        assert backup.read_text() == "LIVE=1\n"  # so the restore can be undone too

    def test_switch_to_itself_keeps_backup(self, temp_dir):
        env, backup = temp_dir / ".env", temp_dir / ".env.backup"
        env.write_text("LIVE=1\n")
        backup.write_text("OLD=1\n")

        assert run(temp_dir, "switch", ".env").returncode == 1
        assert backup.read_text() == "OLD=1\n"

    def test_template_refuses_to_overwrite_input(self, temp_dir):
        env = temp_dir / ".env"
        env.write_text("API_KEY=secret\n")

        assert run(temp_dir, "template", ".env", ".env").returncode == 1
        assert env.read_text() == "API_KEY=secret\n"


class TestEveryVariableIsRead:
    def test_export_prefix(self, temp_dir):
        env = temp_dir / ".env"
        env.write_text("export API_KEY=abc\nexport\tTABBED=1\nPORT=1\nexport=plain\n")

        assert parse(env) == {"API_KEY": "abc", "TABBED": "1", "PORT": "1", "export": "plain"}
        assert run(temp_dir, "validate", ".env", "--required", "API_KEY").returncode == 0

    def test_utf8_bom(self, temp_dir):
        env = temp_dir / ".env"
        env.write_bytes(b"\xef\xbb\xbfFIRST=1\r\nSECOND=2\r\n")

        assert parse(env) == {"FIRST": "1", "SECOND": "2"}

    def test_merge_keeps_exported_variables(self, temp_dir):
        (temp_dir / "base").write_text("export API_KEY=abc\nPORT=1\n")

        assert run(temp_dir, "merge", "base", "-o", "out").returncode == 0
        assert "API_KEY=abc" in (temp_dir / "out").read_text()


class TestQuotedValues:
    def test_merge_keeps_source_quoting(self, temp_dir):
        lines = ["CONF='{\"a\": 1}'", "GREETING=\"say \\\"hi\\\"\"", "PASSWORD='pa$$word#1'",
                 "export SHARED=1", "URL=http://${HOST}/x"]
        (temp_dir / "base").write_text("\n".join(lines) + "\n")

        assert run(temp_dir, "merge", "base", "-o", "out").returncode == 0
        assert sorted((temp_dir / "out").read_text().splitlines()) == sorted(lines)

    def test_multiline_value(self, temp_dir):
        pem = "-----BEGIN KEY-----\nMIIabc=\n-----END KEY-----"
        (temp_dir / "base").write_text(f'KEY="{pem}"\nPORT=1\n')

        assert parse(temp_dir / "base") == {"KEY": pem, "PORT": "1"}
        assert run(temp_dir, "merge", "base", "-o", "out").returncode == 0
        assert parse(temp_dir / "out") == {"KEY": pem, "PORT": "1"}

    def test_escaped_quotes_are_decoded(self, temp_dir):
        env = temp_dir / ".env"
        env.write_text(r'''A="say \"hi\""
B="C:\\dir"
C='raw \"'
D="line\nbreak"
E="unclosed
F="inner "quotes" kept"
''')

        assert parse(env) == {"A": 'say "hi"', "B": r"C:\dir", "C": r'raw \"',
                              "D": r"line\nbreak", "E": '"unclosed', "F": 'inner "quotes" kept'}

    def test_written_values_read_back(self, temp_dir):
        values = {"A": 'say "hi"', "B": "it's", "C": "both ' and \" \\", "D": "two\nlines",
                  "E": "#fff", "F": " padded ", "G": "", "H": "trailing\\", "I": "$HOME `x`"}

        EnvManager(colors=False).write_env_file(str(temp_dir / "out"), values)

        assert parse(temp_dir / "out") == values


class TestValidateChecksEverything:
    @pytest.fixture(autouse=True)
    def env(self, temp_dir):
        (temp_dir / ".env").write_text("PORT=abc\nNAME=x\n")

    def test_repeated_pattern_flags(self, temp_dir):
        result = run(temp_dir, "validate", ".env",
                     "--pattern", "PORT:^[0-9]+$", "--pattern", "NAME:x")

        assert result.returncode == 1
        assert "Invalid format for PORT" in result.stdout

    @pytest.mark.parametrize("flags", [
        ["--pattern", "PORT:^[0-9]+$", "--pattern", "PORT:^.{1,5}$"],
        ["--pattern", "PORT:^.{1,5}$", "--pattern", "PORT:^[0-9]+$"],
        ["--pattern", "PORT:^[0-9]+$", "NAME:x", "PORT:^.{1,5}$"],
    ])
    def test_several_patterns_for_one_variable(self, temp_dir, flags):
        result = run(temp_dir, "validate", ".env", *flags)

        assert result.returncode == 1
        assert "PORT: does not match pattern ^[0-9]+$" in result.stdout
        assert "^.{1,5}$" not in result.stdout  # PORT=abc does satisfy this one

    def test_repeated_required_flags(self, temp_dir):
        result = run(temp_dir, "validate", ".env",
                     "--required", "MISSING", "--required", "NAME")

        assert result.returncode == 1
        assert "Missing required variable: MISSING" in result.stdout

    @pytest.mark.parametrize("pattern", ["PORT=^[0-9]+$", ":^x", "PORT :^x", "ABSENT:["])
    def test_malformed_pattern_is_an_error(self, temp_dir, pattern):
        result = run(temp_dir, "validate", ".env", "--pattern", pattern)

        assert result.returncode == 1
        assert "Invalid" in result.stderr


class TestInlineComments:
    def test_comment_is_not_part_of_the_value(self, temp_dir):
        env = temp_dir / ".env"
        env.write_text("PORT=5432 # default\nNAME=\"a # b\" # note\nSINGLE='x'\t# note\n"
                       "EMPTY= # fill me in\nCOLOR=#fff\nWORD=a#b\nSPACED=two words # note\n")

        assert parse(env) == {"PORT": "5432", "NAME": "a # b", "SINGLE": "x", "EMPTY": "",
                              "COLOR": "#fff", "WORD": "a#b", "SPACED": "two words"}

    def test_validate_sees_real_values(self, temp_dir):
        (temp_dir / ".env").write_text("PORT=5432 # default\nAPI_KEY= # fill me in\n")

        assert run(temp_dir, "validate", ".env", "--pattern", "PORT:^[0-9]+$").returncode == 0
        result = run(temp_dir, "validate", ".env", "--required", "API_KEY")
        assert result.returncode == 1
        assert "Empty value for required variable: API_KEY" in result.stdout

    def test_merge_keeps_inline_comments(self, temp_dir):
        (temp_dir / "a").write_text("EMPTY= # fill me in\nPORT=1 # default\n")
        (temp_dir / "b").write_text("PORT=2 # dev\n")

        assert run(temp_dir, "merge", "a", "b", "-o", "out").returncode == 0
        assert (temp_dir / "out").read_text() == "EMPTY= # fill me in\nPORT=2 # dev\n"
        assert parse(temp_dir / "out") == {"EMPTY": "", "PORT": "2"}
