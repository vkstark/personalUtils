"""
Regression tests for FileDiff, run through its command line.
"""
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "tools" / "FileDiff" / "file_diff.py"
ALL_MODES = ["unified", "context", "side_by_side", "minimal", "html"]


@pytest.fixture
def diff(tmp_path):
    """Write the two contents to `old` and `new` and compare them inside tmp_path."""
    def run(old, new, *args):
        for name, content in (("old", old), ("new", new)):
            data = content if isinstance(content, bytes) else content.encode("utf-8")
            (tmp_path / name).write_bytes(data)
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "old", "new", "--no-color", *args],
            cwd=tmp_path, capture_output=True,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        # Decoded by hand: text mode would hide the line endings
        result.stdout = result.stdout.decode("utf-8")
        result.stderr = result.stderr.decode("utf-8")
        return result
    return run


class TestIgnoreOptionsApplyToDiffs:
    @pytest.mark.parametrize("mode", ALL_MODES)
    def test_ignored_differences_are_not_reported(self, diff, mode):
        result = diff("Hello World\nx\n", "hello   world\nx\n", "-w", "-i", "-m", mode)
        assert result.returncode == 0, result.stdout

    @pytest.mark.parametrize("mode,marked_as_changed", [
        ("unified", "+keep me"),
        ("context", "! keep me"),
        ("side_by_side", "\u2260    1 keep me"),
        ("minimal", "+ keep me"),
        ("html", 'class="diff_sub"'),
    ])
    def test_only_real_changes_are_reported(self, diff, mode, marked_as_changed):
        result = diff("KEEP  me\nold\n", "keep me\nold\nnew\n", "-w", "-i", "-m", mode)
        assert result.returncode == 1
        assert "new" in result.stdout
        assert marked_as_changed not in result.stdout.split("</style>")[-1].split("Legends")[0]


class TestLineEndingsAndEncodingsAreDifferences:
    CRLF, LF = b"a\r\nb\r\n", b"a\nb\n"
    LATIN1, UTF8 = "caf\u00e9\n".encode("latin-1"), "caf\u00e9\n".encode("utf-8")

    @pytest.mark.parametrize("old,new,option", [
        (CRLF, LF, None), (CRLF, LF, "-i"), (LATIN1, UTF8, None), (LATIN1, UTF8, "-i"), (LATIN1, UTF8, "-b"),
    ])
    def test_check_does_not_call_them_identical(self, diff, old, new, option):
        result = diff(old, new, "--check", *([option] if option else []))
        assert result.returncode == 1
        assert "different" in result.stdout

    @pytest.mark.parametrize("mode", ALL_MODES)
    def test_line_ending_change_is_reported(self, diff, mode):
        assert diff(self.CRLF, self.LF, "-m", mode).returncode == 1

    def test_line_ending_change_is_visible(self, diff):
        lines = diff(self.CRLF, self.LF, "-m", "minimal").stdout.splitlines()
        assert "- a^M" in lines
        assert "+ a" in lines
        assert "old has CRLF on 2 of 2 lines, new on 0 of 2" in diff(self.CRLF, self.LF).stdout

    @pytest.mark.parametrize("mode", ALL_MODES)
    def test_encoding_change_is_reported(self, diff, mode):
        result = diff(self.LATIN1, self.UTF8, "-m", mode)
        assert result.returncode == 1
        assert "same text but different encodings" in result.stdout

    @pytest.mark.parametrize("mode,shown", [
        ("unified", "old has CRLF on 2 of 2 lines, new on 1 of 2"),
        ("context", "old has CRLF on 2 of 2 lines, new on 1 of 2"),
        ("side_by_side", "b^M"),
        ("minimal", "- b^M\n+ b"),
        ("html", "b^M"),
    ])
    def test_one_changed_line_ending_is_visible(self, diff, mode, shown):
        """Both files contain a CR here"""
        result = diff("a\r\nb\r\n", "a\r\nb\n", "-m", mode)
        assert result.returncode == 1
        assert shown in result.stdout
        assert "No Differences Found" not in result.stdout

    @pytest.mark.parametrize("mode", ["side_by_side", "minimal", "html"])
    def test_other_invisible_changes_are_visible(self, diff, mode):
        for old, new, shown in [
            ("a\nb\n", "a\nb", "b[no newline]"),
            ("a\nb\n", "\ufeffa\nb\n", "BOM"),
            ("10%\r20%\n", "10%\n20%\n", "10%^M20%"),
            ("x" * 200 + "\r\n", "x" * 200 + "\n", "^M"),
        ]:
            result = diff(old, new, "-m", mode)
            assert result.returncode == 1
            # Without the HTML highlighting
            assert shown in re.sub(r"<(?!BOM)[^>]*>", "", result.stdout).replace("&nbsp;", " ")
            assert "No Differences Found" not in result.stdout

    @pytest.mark.parametrize("mode", ALL_MODES)
    def test_encoding_change_next_to_other_changes_is_reported(self, diff, mode):
        result = diff(self.LATIN1 + b"1\n", self.UTF8 + b"2\n", "-m", mode)
        assert "Encodings: old is latin-1, new is utf-8" in result.stdout


class TestUnifiedDiffIsAValidPatch:
    def test_no_blank_lines_between_diff_lines(self, diff):
        result = diff("1\n2\n3\n", "1\nX\n3\n")
        assert result.stdout.splitlines() == [
            "--- old", "+++ new", "@@ -1,3 +1,3 @@", " 1", "-2", "+X", " 3",
        ]

    @pytest.mark.parametrize("old,new", [
        ("1\n2\n3\n", "1\nX\n3\n4\n"),
        ("1\n2\n", "1\n2"),
        ("1\n2", "0\n1\n2\n"),
        ("a\r\nb\r\n", "a\r\nc\r\n"),
        ("a\r\nb\r\n", "a\nb\n"),
        ("x\n", "\033[31mx\033[0m\n"),
        # Progress output: a CR that does not end a line
        ("10%\r50%\r100%\nend\n", "10%\r60%\r100%\nend\n"),
        # Latin-1, changed and unchanged lines; a change of encoding with and without other changes
        (b"caf\xe9\nb\nc\nd\ne\nf\n", b"caf\xe9\nb\nc\nX\ne\nna\xefve\n"),
        (b"caf\xe9\nb\n", "caf\u00e9\nc\n"),
        (b"caf\xe9\n", "caf\u00e9\n"),
    ])
    def test_saved_diff_applies(self, diff, tmp_path, old, new):
        # git only looks at the paths in the headers, and both have to name the target
        assert diff(old, new, "-o", "change.patch").returncode == 1
        patch = (tmp_path / "change.patch").read_bytes().replace(b"+++ new\n", b"+++ old\n")

        applied = subprocess.run(
            ["git", "-c", "core.autocrlf=false", "apply", "-p0", "-"],
            cwd=tmp_path, input=patch, capture_output=True,
            env={**os.environ, "GIT_CEILING_DIRECTORIES": str(tmp_path.parent)},
        )

        assert applied.returncode == 0, applied.stderr
        assert (tmp_path / "old").read_bytes() == (tmp_path / "new").read_bytes()

    def test_user_is_told_when_the_output_is_not_a_patch(self, diff):
        assert "use -o to get a patch" in diff(b"caf\xe9\n", b"th\xe9\n").stdout
        assert "patch cannot apply it" in diff("a\n\nb\n", "a\n\nc\n", "-b", "-o", "c.patch").stderr


class TestOutputNeverOverwritesAnInput:
    @pytest.mark.parametrize("target", ["old", "new", "link"])
    def test_output_naming_an_input_is_refused(self, diff, tmp_path, target):
        (tmp_path / "link").symlink_to("new")

        result = diff("precious 1\n", "precious 2\n", "-o", target)

        assert result.returncode == 2
        assert "one of the compared files" in result.stderr
        assert (tmp_path / "old").read_text() == "precious 1\n"
        assert (tmp_path / "new").read_text() == "precious 2\n"


class TestRepetitiveFiles:
    def test_two_new_lines_around_many_equal_ones(self, diff):
        ok = "test ... ok\n" * 300
        result = diff(ok, "start\n" + ok + "end\n", "-m", "minimal", "-s")
        assert "Added lines: 2" in result.stdout
        assert "Unchanged lines: 300" in result.stdout

    def test_one_new_line_near_the_top_of_a_large_file(self, diff):
        ok = "test ... ok\n"
        result = diff(ok * 5000, ok * 10 + "FAILED\n" + ok * 4990 + ok, "-c", "0")
        assert result.stdout.splitlines()[2:] == ["@@ -10,0 +11,2 @@", "+FAILED", "+test ... ok"]


class TestBinaryFiles:
    OLD, NEW = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x01", b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x02"

    @pytest.mark.parametrize("mode", ALL_MODES)
    def test_content_is_not_dumped(self, diff, mode):
        result = diff(self.OLD, self.NEW, "-m", mode)
        assert result.returncode == 1
        assert "Binary files old and new differ" in result.stdout
        assert "IHDR" not in result.stdout

    def test_utf16_files_are_compared_as_text(self, diff):
        result = diff("one\ntwo\n".encode("utf-16"), "one\n2\n".encode("utf-16"))
        assert result.returncode == 1
        assert result.stdout.splitlines()[-3:] == [" one", "-two", "+2"]

    @pytest.mark.parametrize("old", ["one\n", "\u65e5\u672c\n"])
    def test_utf16_and_utf8_copies_are_not_identical(self, diff, old):
        result = diff(old.encode("utf-16"), old)
        assert result.returncode == 1
        assert "same text but different encodings" in result.stdout

    def test_saved_utf16_diff_says_that_it_is_not_a_patch(self, diff, tmp_path):
        diff("one\n".encode("utf-16"), "two\n".encode("utf-16"), "-o", "c.patch")
        assert (tmp_path / "c.patch").read_text(encoding="utf-8").splitlines() == [
            "UTF-16 text is shown as UTF-8; patch cannot apply this diff",
            "--- old", "+++ new", "@@ -1 +1 @@", "-one", "+two",
        ]


class TestStatisticsDescribeTheFiles:
    OLD = "".join(f"line {i}\n" for i in range(100))

    @staticmethod
    def stats(result):
        lines = result.stdout.split("Comparison Statistics")[1].splitlines()[2:]
        return {label: int(value) for label, value in (line.split(" lines: ") for line in lines if " lines: " in line)}

    def test_same_numbers_in_every_mode(self, diff):
        new = self.OLD.replace("line 50\n", "changed\n").replace("line 80\n", "") + "one\ntwo\n"
        for mode in ("unified", "context", "side_by_side", "minimal"):
            stats = self.stats(diff(self.OLD, new, "-s", "-m", mode))
            assert stats == {"Added": 2, "Deleted": 1, "Modified": 1, "Unchanged": 98}, mode

    @pytest.mark.parametrize("mode", ["unified", "context", "side_by_side", "minimal"])
    def test_numbers_add_up_to_the_file_lengths(self, diff, mode):
        """2 lines replaced by 5: 2 modified and 3 added, not 5 modified"""
        new = self.OLD.replace("line 50\nline 51\n", "a\nb\nc\nd\ne\n")
        stats = self.stats(diff(self.OLD, new, "-s", "-m", mode))
        assert stats["Unchanged"] + stats["Modified"] + stats["Deleted"] == 100
        assert stats["Unchanged"] + stats["Modified"] + stats["Added"] == 103
