#!/usr/bin/env python3
"""
FileDiff - Advanced File Comparison Tool
A powerful side-by-side file comparison utility with colored output.

Author: Vishal Kumar
License: MIT
"""

import os
import sys
import argparse
import codecs
import difflib
import html
import io
from collections import Counter
from typing import List, Tuple
from enum import Enum
import shutil

# Color codes for terminal output
class Colors:
    RESET = '\033[0m'
    BOLD = '\033[1m'
    DIM = '\033[2m'
    UNDERLINE = '\033[4m'

    # Text colors
    BLACK = '\033[30m'
    RED = '\033[31m'
    GREEN = '\033[32m'
    YELLOW = '\033[33m'
    BLUE = '\033[34m'
    MAGENTA = '\033[35m'
    CYAN = '\033[36m'
    WHITE = '\033[37m'

    # Bright colors
    BRIGHT_RED = '\033[91m'
    BRIGHT_GREEN = '\033[92m'
    BRIGHT_YELLOW = '\033[93m'
    BRIGHT_BLUE = '\033[94m'
    BRIGHT_MAGENTA = '\033[95m'
    BRIGHT_CYAN = '\033[96m'
    BRIGHT_WHITE = '\033[97m'

    # Background colors
    BG_RED = '\033[41m'
    BG_GREEN = '\033[42m'
    BG_YELLOW = '\033[43m'
    BG_BLUE = '\033[44m'
    BG_DARK_RED = '\033[101m'
    BG_DARK_GREEN = '\033[102m'

BOM = '\ufeff'  # byte order mark, decoded

# Matching without difflib's autojunk heuristic compares every pair of equal lines,
# repeatedly. Up to this many pairs the worst case stays within a few seconds.
MAX_EXACT_PAIRS = 100_000

class LineMatcher(difflib.SequenceMatcher):
    """SequenceMatcher that copes with files repeating the same line many times.

    For files of 200 lines and up, difflib ignores ("autojunk") every line that
    makes up more than 1% of the file, and can then report nearly identical files
    as entirely different. So match the common start and end of the files
    directly, and use the heuristic on the rest only when it is too repetitive.
    """

    def get_matching_blocks(self):
        a, b = self.a, self.b
        shorter = min(len(a), len(b))
        head = 0
        while head < shorter and a[head] == b[head]:
            head += 1
        tail = 0
        while tail < shorter - head and a[-1 - tail] == b[-1 - tail]:
            tail += 1

        a_rest, b_rest = a[head:len(a) - tail], b[head:len(b) - tail]
        b_count = Counter(b_rest)
        pairs = sum(n * b_count[line] for line, n in Counter(a_rest).items())
        rest = difflib.SequenceMatcher(None, a_rest, b_rest, autojunk=pairs > MAX_EXACT_PAIRS)

        blocks = [(0, 0, head)]
        blocks += [(i + head, j + head, n) for i, j, n in rest.get_matching_blocks()]
        blocks += [(len(a) - tail, len(b) - tail, tail)]
        return [difflib.Match(*block) for block in blocks if block[2]] + [difflib.Match(len(a), len(b), 0)]

class DiffMode(Enum):
    """Different diff display modes"""
    UNIFIED = "unified"
    CONTEXT = "context"
    SIDE_BY_SIDE = "side_by_side"
    MINIMAL = "minimal"
    HTML = "html"

class FileDiff:
    """Advanced file comparison utility"""

    def __init__(self,
                 ignore_whitespace: bool = False,
                 ignore_blank_lines: bool = False,
                 ignore_case: bool = False,
                 context_lines: int = 3,
                 colors: bool = True,
                 show_line_numbers: bool = True,
                 tab_size: int = 4,
                 exact_bytes: bool = False):

        self.ignore_whitespace = ignore_whitespace
        self.ignore_blank_lines = ignore_blank_lines
        self.ignore_case = ignore_case
        self.context_lines = context_lines
        self.colors = colors and self._supports_color()
        self.show_line_numbers = show_line_numbers
        self.tab_size = tab_size
        # For saving patches: unified and context output holds the original bytes
        # of each file, readable by encoding it as UTF-8 with 'surrogateescape'
        self.exact_bytes = exact_bytes
        self._show_cr = self._show_missing_newline = self._show_bom = False

        # Statistics
        self.stats = {
            'added_lines': 0,
            'deleted_lines': 0,
            'modified_lines': 0,
            'unchanged_lines': 0,
            'total_changes': 0
        }

    def _supports_color(self) -> bool:
        """Check if terminal supports color output"""
        return (hasattr(sys.stdout, 'isatty') and sys.stdout.isatty() and
                os.getenv('TERM') != 'dumb')

    def _colorize(self, text: str, color: str) -> str:
        """Apply color to text if colors are enabled"""
        if not self.colors:
            return text
        return f"{color}{text}{Colors.RESET}"

    def _normalize_line(self, line: str) -> str:
        """Normalize line based on comparison options"""
        if self.ignore_case:
            line = line.lower()
        if self.ignore_whitespace:
            line = ' '.join(line.split())
        return line

    def _read_bytes(self, filepath: str) -> bytes:
        """Read raw file content"""
        with open(filepath, 'rb') as f:
            return f.read()

    def _decode(self, data: bytes) -> Tuple[str, str]:
        """Decode file content; returns the text and the encoding that was used"""
        if data.isascii():
            return data.decode('ascii'), 'ascii'
        for bom, encoding in ((codecs.BOM_UTF16_LE, 'utf-16-le'), (codecs.BOM_UTF16_BE, 'utf-16-be')):
            if data.startswith(bom):
                try:
                    return data[len(bom):].decode(encoding), encoding
                except UnicodeDecodeError:
                    break
        try:
            return data.decode('utf-8'), 'utf-8'
        except UnicodeDecodeError:
            return data.decode('latin-1'), 'latin-1'  # accepts any bytes

    def _encodings_differ(self, encoding1: str, encoding2: str) -> bool:
        """Check for a change of encoding; ASCII text is the same in UTF-8 and latin-1"""
        pair = {encoding1, encoding2}
        return len(pair) == 2 and pair not in ({'ascii', 'utf-8'}, {'ascii', 'latin-1'})

    def _is_binary(self, text: str) -> bool:
        """Check decoded content for NUL characters, which text does not contain"""
        return '\0' in text

    def _split_lines(self, text: str) -> List[str]:
        """Split text into lines, keeping the original line endings"""
        lines = io.StringIO(text, newline='\n').readlines()

        # Process lines based on options
        if self.ignore_blank_lines:
            lines = [line for line in lines if line.strip()]

        return lines

    def _read_file(self, filepath: str) -> List[str]:
        """Read file and return lines"""
        return self._split_lines(self._decode(self._read_bytes(filepath))[0])

    def _display(self, line: str, width: int = 0) -> str:
        """Line for the display modes, shortened to width if given.

        Differences that would be invisible are spelled out, so that two lines
        reported as different also look different.
        """
        mark = ''
        if line.endswith('\r\n'):
            text = line[:-2]
            if self._show_cr:
                mark = '^M'
        elif line.endswith('\n'):
            text = line[:-1]
        else:
            text = line
            if self._show_missing_newline:
                mark = '[no newline]'

        text = text.replace('\r', '^M')
        if self._show_bom:
            text = text.replace(BOM, '<BOM>')
        if width and len(text + mark) > width:
            text = text[:max(width - 3 - len(mark), 0)] + "..."
        return text + mark

    def _keep_bytes(self, lines: List[str], encoding: str) -> List[str]:
        """Turn lines into the form described at exact_bytes"""
        return [line.encode(encoding).decode('utf-8', 'surrogateescape') for line in lines]

    def _ignores_anything(self) -> bool:
        """Check if any option hides differences between the files"""
        return self.ignore_whitespace or self.ignore_blank_lines or self.ignore_case

    def _file_note(self, message: str, mode: DiffMode) -> str:
        """Format a result that is about the files as a whole"""
        if mode == DiffMode.HTML:
            return ('<!DOCTYPE html>\n<html><head><meta charset="utf-8"></head>'
                    f'<body><p>{html.escape(message)}</p></body></html>')
        return message

    def _matcher(self, lines1: List[str], lines2: List[str]) -> difflib.SequenceMatcher:
        """Match the lines of both files, honoring the ignore options"""
        return LineMatcher(
            None,
            [self._normalize_line(line) for line in lines1],
            [self._normalize_line(line) for line in lines2]
        )

    def _get_terminal_width(self) -> int:
        """Get terminal width"""
        try:
            return shutil.get_terminal_size().columns
        except Exception:
            return 80

    def compare_files(self, file1: str, file2: str, mode: DiffMode = DiffMode.UNIFIED) -> str:
        """Compare two files and return formatted diff"""
        # Validate files
        if not os.path.exists(file1):
            raise FileNotFoundError(f"File not found: {file1}")
        if not os.path.exists(file2):
            raise FileNotFoundError(f"File not found: {file2}")

        # Read files
        data1 = self._read_bytes(file1)
        data2 = self._read_bytes(file2)
        text1, encoding1 = self._decode(data1)
        text2, encoding2 = self._decode(data2)

        # Reset statistics
        for key in self.stats:
            self.stats[key] = 0

        if self._is_binary(text1) or self._is_binary(text2):
            if data1 == data2:
                return self._file_note(f"Binary files {file1} and {file2} are identical", mode)
            self.stats['total_changes'] = 1
            return self._file_note(f"Binary files {file1} and {file2} differ", mode)

        lines1 = self._split_lines(text1)
        lines2 = self._split_lines(text2)

        is_patch = mode in (DiffMode.UNIFIED, DiffMode.CONTEXT)
        matcher = self._matcher(lines1, lines2)
        # patch works on bytes and does not recognize the lines of UTF-16 files
        has_utf16 = 'utf-16' in encoding1 + encoding2
        if self.exact_bytes and is_patch and not has_utf16:
            lines1 = self._keep_bytes(lines1, encoding1)
            lines2 = self._keep_bytes(lines2, encoding2)
            if not self._ignores_anything():
                matcher = self._matcher(lines1, lines2)

        encodings_differ = self._encodings_differ(encoding1, encoding2)
        if encodings_differ and all(opcode[0] == 'equal' for opcode in matcher.get_opcodes()):
            self.stats['total_changes'] = 1
            return self._file_note(f"Files {file1} and {file2} have the same text but different "
                                   f"encodings ({encoding1} and {encoding2})", mode)

        # Point out what cannot be seen in the lines themselves
        endings = {line.endswith('\r\n') for line in lines1 + lines2 if line.endswith('\n')}
        self._show_cr = len(endings) > 1 and not self.ignore_whitespace
        self._show_missing_newline = lines1[-1:] != lines2[-1:] and not self.ignore_whitespace
        self._show_bom = text1.startswith(BOM) != text2.startswith(BOM)
        notes = []
        if encodings_differ:
            notes.append(f"Encodings: {file1} is {encoding1}, {file2} is {encoding2}")
        if is_patch:
            if has_utf16:
                notes.append("UTF-16 text is shown as UTF-8; patch cannot apply this diff")
            elif 'latin-1' in (encoding1, encoding2) and not self.exact_bytes:
                notes.append("Latin-1 text is shown as UTF-8 here; use -o to get a patch that applies")
            # These print the lines unchanged, so nothing in them shows the difference
            if self._show_cr:
                crlf1 = sum(line.endswith('\r\n') for line in lines1)
                crlf2 = sum(line.endswith('\r\n') for line in lines2)
                notes.append(f"Line endings: {file1} has CRLF on {crlf1} of {len(lines1)} lines, "
                             f"{file2} on {crlf2} of {len(lines2)}")
            if self._show_bom:
                notes.append(f"Byte order mark: only in {file1 if text1.startswith(BOM) else file2}")
        # patch skips text above the headers
        note = ''.join(line + '\n' for line in notes)

        # Generate diff based on mode
        if mode == DiffMode.UNIFIED:
            return note + self._unified_diff(file1, file2, lines1, lines2, matcher)
        elif mode == DiffMode.CONTEXT:
            return note + self._context_diff(file1, file2, lines1, lines2, matcher)
        elif mode == DiffMode.SIDE_BY_SIDE:
            return note + self._side_by_side_diff(file1, file2, lines1, lines2, matcher)
        elif mode == DiffMode.MINIMAL:
            return note + self._minimal_diff(file1, file2, lines1, lines2, matcher)
        elif mode == DiffMode.HTML:
            page = self._html_diff(file1, file2, lines1, lines2, matcher)
            return page.replace('<body>', f'<body>\n    <p>{html.escape(note)}</p>', 1) if note else page
        else:
            raise ValueError(f"Unknown diff mode: {mode}")

    def _unified_diff(self, file1: str, file2: str, lines1: List[str], lines2: List[str],
                      matcher: difflib.SequenceMatcher) -> str:
        """Generate unified diff format"""
        output = []

        # Header
        header = self._colorize(f"--- {file1}", Colors.BRIGHT_RED + Colors.BOLD)
        output.append(header)
        header = self._colorize(f"+++ {file2}", Colors.BRIGHT_GREEN + Colors.BOLD)
        output.append(header)

        def add_lines(prefix: str, lines: List[str], stat: str, color: str):
            for line in lines:
                self.stats[stat] += 1
                output.append(self._colorize(prefix + line.rstrip('\n'), color))
                if not line.endswith('\n'):
                    output.append("\\ No newline at end of file")

        for group in matcher.get_grouped_opcodes(self.context_lines):
            # Hunk header
            old_range = self._unified_range(group[0][1], group[-1][2])
            new_range = self._unified_range(group[0][3], group[-1][4])
            output.append(self._colorize(f"@@ -{old_range} +{new_range} @@", Colors.BRIGHT_CYAN + Colors.BOLD))

            for tag, i1, i2, j1, j2 in group:
                if tag == 'equal':
                    add_lines(' ', lines1[i1:i2], 'unchanged_lines', Colors.DIM)
                    continue
                add_lines('-', lines1[i1:i2], 'deleted_lines', Colors.BRIGHT_RED)
                add_lines('+', lines2[j1:j2], 'added_lines', Colors.BRIGHT_GREEN)
                self.stats['total_changes'] += (i2 - i1) + (j2 - j1)

        return '\n'.join(output)

    def _unified_range(self, start: int, stop: int) -> str:
        """Format a unified hunk range (an empty one names the line before it)"""
        length = stop - start
        if length == 1:
            return str(stop)
        return f"{start + 1 if length else start},{length}"

    def _context_range(self, start: int, stop: int) -> str:
        """Format a context hunk range (an empty one names the line before it)"""
        if stop - start <= 1:
            return str(stop)
        return f"{start + 1},{stop}"

    def _context_diff(self, file1: str, file2: str, lines1: List[str], lines2: List[str],
                      matcher: difflib.SequenceMatcher) -> str:
        """Generate context diff format"""
        output = []

        # Header
        header = self._colorize(f"*** {file1}", Colors.BRIGHT_RED + Colors.BOLD)
        output.append(header)
        header = self._colorize(f"--- {file2}", Colors.BRIGHT_GREEN + Colors.BOLD)
        output.append(header)

        def add_lines(prefix: str, lines: List[str], stat: str, color: str):
            for line in lines:
                self.stats[stat] += 1
                if stat != 'unchanged_lines':
                    self.stats['total_changes'] += 1
                output.append(self._colorize(prefix + line.rstrip('\n'), color))
                if not line.endswith('\n'):
                    output.append("\\ No newline at end of file")

        for group in matcher.get_grouped_opcodes(self.context_lines):
            tags = {opcode[0] for opcode in group}

            # Separator
            output.append(self._colorize("***************", Colors.BRIGHT_CYAN + Colors.BOLD))

            # Old section; its lines are left out when it has no changes
            old_range = self._context_range(group[0][1], group[-1][2])
            output.append(self._colorize(f"*** {old_range} ****", Colors.BRIGHT_RED + Colors.BOLD))
            if tags & {'replace', 'delete'}:
                for tag, i1, i2, _, _ in group:
                    if tag == 'equal':
                        add_lines('  ', lines1[i1:i2], 'unchanged_lines', Colors.DIM)
                    elif tag == 'delete':
                        add_lines('- ', lines1[i1:i2], 'deleted_lines', Colors.BRIGHT_RED)
                    elif tag == 'replace':
                        add_lines('! ', lines1[i1:i2], 'modified_lines', Colors.BRIGHT_RED)

            # New section, likewise
            new_range = self._context_range(group[0][3], group[-1][4])
            output.append(self._colorize(f"--- {new_range} ----", Colors.BRIGHT_GREEN + Colors.BOLD))
            if tags & {'replace', 'insert'}:
                for tag, _, _, j1, j2 in group:
                    if tag == 'equal':
                        add_lines('  ', lines2[j1:j2], 'unchanged_lines', Colors.DIM)
                    elif tag == 'insert':
                        add_lines('+ ', lines2[j1:j2], 'added_lines', Colors.BRIGHT_GREEN)
                    elif tag == 'replace':
                        add_lines('! ', lines2[j1:j2], 'modified_lines', Colors.BRIGHT_GREEN)

        return '\n'.join(output)

    def _side_by_side_diff(self, file1: str, file2: str, lines1: List[str], lines2: List[str],
                           matcher: difflib.SequenceMatcher) -> str:
        """Generate side-by-side diff"""
        output = []

        # Get terminal width
        term_width = self._get_terminal_width()
        col_width = (term_width - 5) // 2  # 5 chars for separator and margins

        # Header
        header_line = f"{os.path.basename(file1):<{col_width}} │ {os.path.basename(file2):<{col_width}}"
        output.append(self._colorize(header_line, Colors.BRIGHT_CYAN + Colors.BOLD))
        output.append(self._colorize("─" * term_width, Colors.BRIGHT_CYAN))

        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == 'equal':
                # Lines are the same
                for i in range(i1, i2):
                    line1 = self._display(lines1[i], col_width - 5)
                    line2 = self._display(lines2[j1 + (i - i1)], col_width - 5)

                    line_num = f"{i+1:4d} " if self.show_line_numbers else ""
                    left = f"{line_num}{line1:<{col_width - len(line_num)}}"
                    right = f"{j1 + (i - i1) + 1:4d} {line2}" if self.show_line_numbers else line2

                    output.append(self._colorize(f"{left} │ {right}", Colors.DIM))
                    self.stats['unchanged_lines'] += 1

            elif tag == 'delete':
                # Lines only in file1
                for i in range(i1, i2):
                    line = self._display(lines1[i], col_width - 5)

                    line_num = f"{i+1:4d} " if self.show_line_numbers else ""
                    left = f"{line_num}{line:<{col_width - len(line_num)}}"
                    right = " " * col_width

                    output.append(self._colorize(f"{left}", Colors.BG_DARK_RED + Colors.BRIGHT_WHITE) +
                                self._colorize(" < ", Colors.BRIGHT_RED + Colors.BOLD) +
                                " " * (col_width - 1))
                    self.stats['deleted_lines'] += 1
                    self.stats['total_changes'] += 1

            elif tag == 'insert':
                # Lines only in file2
                for j in range(j1, j2):
                    line = self._display(lines2[j], col_width - 5)

                    left = " " * col_width
                    line_num = f"{j+1:4d} " if self.show_line_numbers else ""
                    right = f"{line_num}{line}"

                    output.append(" " * col_width +
                                self._colorize(" > ", Colors.BRIGHT_GREEN + Colors.BOLD) +
                                self._colorize(f"{right}", Colors.BG_DARK_GREEN + Colors.BRIGHT_WHITE))
                    self.stats['added_lines'] += 1
                    self.stats['total_changes'] += 1

            elif tag == 'replace':
                # Lines are different
                for i in range(i1, i2):
                    line = self._display(lines1[i], col_width - 5)

                    line_num = f"{i+1:4d} " if self.show_line_numbers else ""
                    left = f"{line_num}{line:<{col_width - len(line_num)}}"

                    output.append(self._colorize(f"{left}", Colors.BG_DARK_RED + Colors.BRIGHT_WHITE) +
                                self._colorize(" ≠ ", Colors.BRIGHT_YELLOW + Colors.BOLD) +
                                " " * (col_width - 1))

                for j in range(j1, j2):
                    line = self._display(lines2[j], col_width - 5)

                    left = " " * col_width
                    line_num = f"{j+1:4d} " if self.show_line_numbers else ""
                    right = f"{line_num}{line}"

                    output.append(" " * col_width +
                                self._colorize(" ≠ ", Colors.BRIGHT_YELLOW + Colors.BOLD) +
                                self._colorize(f"{right}", Colors.BG_DARK_GREEN + Colors.BRIGHT_WHITE))

                self.stats['modified_lines'] += max(i2 - i1, j2 - j1)
                self.stats['total_changes'] += max(i2 - i1, j2 - j1)

        return '\n'.join(output)

    def _minimal_diff(self, file1: str, file2: str, lines1: List[str], lines2: List[str],
                      matcher: difflib.SequenceMatcher) -> str:
        """Generate minimal diff showing only changes"""
        output = []

        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == 'equal':
                self.stats['unchanged_lines'] += (i2 - i1)
                continue

            # Show line range
            range_info = f"Lines {i1+1}-{i2} → {j1+1}-{j2}"
            output.append(self._colorize(f"\n{range_info}", Colors.BRIGHT_CYAN + Colors.BOLD))
            output.append(self._colorize("─" * len(range_info), Colors.BRIGHT_CYAN))

            if tag == 'delete':
                for i in range(i1, i2):
                    line = self._display(lines1[i])
                    output.append(self._colorize(f"- {line}", Colors.BRIGHT_RED))
                    self.stats['deleted_lines'] += 1
                    self.stats['total_changes'] += 1

            elif tag == 'insert':
                for j in range(j1, j2):
                    line = self._display(lines2[j])
                    output.append(self._colorize(f"+ {line}", Colors.BRIGHT_GREEN))
                    self.stats['added_lines'] += 1
                    self.stats['total_changes'] += 1

            elif tag == 'replace':
                for i in range(i1, i2):
                    line = self._display(lines1[i])
                    output.append(self._colorize(f"- {line}", Colors.BRIGHT_RED))
                for j in range(j1, j2):
                    line = self._display(lines2[j])
                    output.append(self._colorize(f"+ {line}", Colors.BRIGHT_GREEN))
                self.stats['modified_lines'] += max(i2 - i1, j2 - j1)
                self.stats['total_changes'] += max(i2 - i1, j2 - j1)

        return '\n'.join(output)

    def _html_diff(self, file1: str, file2: str, lines1: List[str], lines2: List[str],
                   matcher: difflib.SequenceMatcher) -> str:
        """Generate HTML diff"""
        differ = difflib.HtmlDiff(
            tabsize=self.tab_size,
            wrapcolumn=80
        )

        # HtmlDiff compares raw text, so give it file1's version of ignored differences
        lines2 = list(lines2)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == 'equal':
                lines2[j1:j2] = lines1[i1:i2]

        page = differ.make_file(
            [self._display(line) for line in lines1],
            [self._display(line) for line in lines2],
            fromdesc=file1,
            todesc=file2,
            context=True,
            numlines=self.context_lines
        )

        # Count changes for stats
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == 'equal':
                self.stats['unchanged_lines'] += (i2 - i1)
            elif tag == 'delete':
                self.stats['deleted_lines'] += (i2 - i1)
                self.stats['total_changes'] += (i2 - i1)
            elif tag == 'insert':
                self.stats['added_lines'] += (j2 - j1)
                self.stats['total_changes'] += (j2 - j1)
            elif tag == 'replace':
                self.stats['modified_lines'] += max(i2 - i1, j2 - j1)
                self.stats['total_changes'] += max(i2 - i1, j2 - j1)

        return page

    def get_statistics(self) -> str:
        """Get formatted statistics"""
        output = []
        output.append(self._colorize("\n📊 Comparison Statistics", Colors.BRIGHT_CYAN + Colors.BOLD))
        output.append(self._colorize("─" * 30, Colors.BRIGHT_CYAN))

        output.append(f"{self._colorize('Added lines:', Colors.GREEN)} {self.stats['added_lines']}")
        output.append(f"{self._colorize('Deleted lines:', Colors.RED)} {self.stats['deleted_lines']}")
        output.append(f"{self._colorize('Modified lines:', Colors.YELLOW)} {self.stats['modified_lines']}")
        output.append(f"{self._colorize('Unchanged lines:', Colors.DIM)} {self.stats['unchanged_lines']}")
        output.append(f"{self._colorize('Total changes:', Colors.BRIGHT_WHITE + Colors.BOLD)} {self.stats['total_changes']}")

        return '\n'.join(output)

    def are_files_identical(self, file1: str, file2: str) -> bool:
        """Check if two files are identical"""
        data1 = self._read_bytes(file1)
        data2 = self._read_bytes(file2)
        if data1 == data2 or not self._ignores_anything():
            return data1 == data2

        text1, encoding1 = self._decode(data1)
        text2, encoding2 = self._decode(data2)
        if self._is_binary(text1) or self._is_binary(text2) or self._encodings_differ(encoding1, encoding2):
            return False

        return ([self._normalize_line(line) for line in self._split_lines(text1)] ==
                [self._normalize_line(line) for line in self._split_lines(text2)])

def main():
    """Main function with command line interface"""
    parser = argparse.ArgumentParser(
        description="FileDiff - Advanced File Comparison Tool",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s file1.txt file2.txt                    # Unified diff
  %(prog)s -m side_by_side file1.py file2.py      # Side-by-side comparison
  %(prog)s -m minimal old.json new.json           # Show only changes
  %(prog)s -w -b file1.txt file2.txt              # Ignore whitespace and blank lines
  %(prog)s -m html -o diff.html file1.py file2.py # HTML output
  %(prog)s --check file1.txt file2.txt            # Check if files are identical
        """)

    parser.add_argument('file1', help='First file to compare')
    parser.add_argument('file2', help='Second file to compare')

    # Diff mode
    parser.add_argument('-m', '--mode',
                       choices=['unified', 'context', 'side_by_side', 'minimal', 'html'],
                       default='unified',
                       help='Diff display mode (default: unified)')

    # Comparison options
    parser.add_argument('-w', '--ignore-whitespace', action='store_true',
                       help='Ignore whitespace differences')
    parser.add_argument('-b', '--ignore-blank-lines', action='store_true',
                       help='Ignore blank lines')
    parser.add_argument('-i', '--ignore-case', action='store_true',
                       help='Ignore case differences')
    parser.add_argument('-c', '--context', type=int, default=3, metavar='N',
                       help='Number of context lines (default: 3)')

    # Display options
    parser.add_argument('--no-color', action='store_true',
                       help='Disable colored output')
    parser.add_argument('--no-line-numbers', action='store_true',
                       help='Hide line numbers')
    parser.add_argument('--tab-size', type=int, default=4, metavar='N',
                       help='Tab size for display (default: 4)')

    # Output options
    parser.add_argument('-o', '--output', metavar='FILE',
                       help='Save output to file')
    parser.add_argument('-s', '--stats', action='store_true',
                       help='Show statistics')
    parser.add_argument('--check', action='store_true',
                       help='Only check if files are identical (exit 0 if same, 1 if different)')

    # Version
    parser.add_argument('--version', action='version', version='%(prog)s 1.0.0')

    args = parser.parse_args()

    try:
        # Create differ
        differ = FileDiff(
            ignore_whitespace=args.ignore_whitespace,
            ignore_blank_lines=args.ignore_blank_lines,
            ignore_case=args.ignore_case,
            context_lines=args.context,
            colors=not args.no_color and not args.output,
            show_line_numbers=not args.no_line_numbers,
            tab_size=args.tab_size,
            exact_bytes=bool(args.output)
        )

        # Check mode
        if args.check:
            identical = differ.are_files_identical(args.file1, args.file2)
            if identical:
                print(f"{differ._colorize('✓', Colors.BRIGHT_GREEN)} Files are identical")
                sys.exit(0)
            else:
                print(f"{differ._colorize('✗', Colors.BRIGHT_RED)} Files are different")
                sys.exit(1)

        # Saving must not destroy what is being compared
        if args.output and os.path.exists(args.output):
            for source in (args.file1, args.file2):
                if os.path.exists(source) and os.path.samefile(args.output, source):
                    raise ValueError(f"Output file {args.output} is one of the compared files")

        # Map mode string to enum
        mode_map = {
            'unified': DiffMode.UNIFIED,
            'context': DiffMode.CONTEXT,
            'side_by_side': DiffMode.SIDE_BY_SIDE,
            'minimal': DiffMode.MINIMAL,
            'html': DiffMode.HTML
        }
        mode = mode_map[args.mode]

        # Generate diff
        diff_output = differ.compare_files(args.file1, args.file2, mode)

        # Add statistics if requested
        if args.stats and args.mode != 'html':
            diff_output += "\n" + differ.get_statistics()

        # Output
        if args.output:
            if args.ignore_blank_lines and args.mode in ('unified', 'context'):
                print("Warning: a diff made with -b leaves out blank lines, so patch cannot apply it",
                      file=sys.stderr)
            with open(args.output, 'wb') as f:
                f.write((diff_output + '\n').encode('utf-8', 'surrogateescape'))
            print(f"Diff saved to: {args.output}")
        else:
            print(diff_output)

        # Exit with appropriate code
        if differ.stats['total_changes'] > 0:
            sys.exit(1)
        else:
            sys.exit(0)

    except FileNotFoundError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(2)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(2)

if __name__ == '__main__':
    main()
