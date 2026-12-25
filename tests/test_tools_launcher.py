"""`python -m tools` runs any utility by a forgiving name."""
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def launch(*args):
    return subprocess.run(
        [sys.executable, "-m", "tools", *args], cwd=REPO, capture_output=True, text=True
    )


def test_lists_every_utility():
    import tools

    result = launch()
    assert result.returncode == 0
    for name in tools.__all__:
        assert name in result.stdout


def test_runs_utility_by_dashed_name_and_prefix(tmp_path):
    (tmp_path / "marker.txt").write_text("x")
    for name in ("path-sketch", "PathSketch", "path"):
        result = launch(name, str(tmp_path), "--no-color")
        assert result.returncode == 0, result.stderr
        assert "marker.txt" in result.stdout


def test_passes_through_the_utility_exit_code(tmp_path):
    a, b = tmp_path / "a.txt", tmp_path / "b.txt"
    a.write_text("one\n")
    b.write_text("two\n")
    assert launch("filediff", str(a), str(a)).returncode == 0
    assert launch("filediff", str(a), str(b)).returncode == 1


def test_unknown_name_suggests_the_closest_match():
    result = launch("codewhispr")
    assert result.returncode == 2
    assert "CodeWhisper" in result.stderr
    assert result.stdout == ""
