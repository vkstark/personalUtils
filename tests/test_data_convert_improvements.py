"""
Regression tests for DataConvert: every case here gave a wrong result before.
"""
import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).parent.parent / "tools" / "DataConvert" / "data_convert.py"


def run(cwd, *args):
    """Run the CLI in cwd"""
    return subprocess.run([sys.executable, str(SCRIPT), "--no-color", *args], cwd=cwd,
                          capture_output=True, text=True, encoding="utf-8",
                          env={**os.environ, "PYTHONIOENCODING": "utf-8"})


def convert(cwd, content, source, target, *options):
    """Write content to source, convert it to target and return the target's text"""
    (cwd / source).write_text(content, encoding="utf-8")
    result = run(cwd, source, target, "--overwrite", *options)
    assert result.returncode == 0, result.stderr
    return (cwd / target).read_text(encoding="utf-8")


class TestCsvColumns:
    def test_rows_with_differing_keys(self, temp_dir):
        text = convert(temp_dir, '[{"id": 1}, {"id": 2, "email": "x@y.z"}, {"name": "n"}]',
                       "in.json", "out.csv")

        assert text.splitlines() == ["id,email,name", "1,,", "2,x@y.z,", ",,n"]

    def test_non_record_row_is_reported(self, temp_dir):
        (temp_dir / "in.json").write_text('[{"id": 1}, 2]')

        result = run(temp_dir, "in.json", "out.csv")

        assert result.returncode == 1
        assert "list of dictionaries" in result.stderr
