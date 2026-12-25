"""
Regression tests for EnvManager: every case here gave a wrong result before.
"""
import os
import subprocess
import sys
from pathlib import Path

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
