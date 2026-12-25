#!/usr/bin/env python3
"""
TodoExtractor - Extract TODO/FIXME/HACK Comments
Find and organize all TODO, FIXME, HACK, and other task comments in your codebase.

Author: Vishal Kumar
License: MIT
"""

import os
import sys
import argparse
import re
import json
from pathlib import Path
from typing import List, Dict, Optional, Pattern, Tuple
from collections import defaultdict
from datetime import datetime

# Color codes for terminal output
class Colors:
    RESET = '\033[0m'
    BOLD = '\033[1m'
    DIM = '\033[2m'
    UNDERLINE = '\033[4m'

    # Text colors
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
    BG_YELLOW = '\033[43m'
    BG_BLUE = '\033[44m'

# String literals, matched so that comment markers inside them are ignored. A quote
# that isn't closed on its line (apostrophe in prose, regex literal) matches nothing.
_DOUBLE = r'"[^"\\]*(?:\\.[^"\\]*)*"'
_SINGLE = r"'[^'\\]*(?:\\.[^'\\]*)*'"
_BACKTICK = r'`[^`\\]*(?:\\.[^`\\]*)*`'

def _comment_syntax(strings: List[str], line: Optional[str],
                    blocks: Dict[str, str]) -> Tuple[Pattern, Dict[str, str]]:
    """Build (regex finding the next string or comment start, block opener -> closer)"""
    parts = []
    if blocks:
        parts.append(f"(?P<block>{'|'.join(re.escape(opener) for opener in blocks)})")
    if line:
        parts.append(f"(?P<line>{line})")
    return re.compile('|'.join(parts + strings)), blocks

_C_BLOCK = {'/*': '*/'}
_HTML_BLOCK = {'<!--': '-->'}
_C_STYLE = _comment_syntax([_DOUBLE, _SINGLE], '//', _C_BLOCK)
_JS_STYLE = _comment_syntax([_DOUBLE, _SINGLE, _BACKTICK], '//', _C_BLOCK)
# Docstrings are scanned like comments
_PYTHON_STYLE = _comment_syntax([_DOUBLE, _SINGLE], '#', {'"""': '"""', "'''": "'''"})
# '#' only starts a comment at the start of a word ($#, ${x#y}, page.html#top don't)
_SHELL_STYLE = _comment_syntax([_DOUBLE, r"(?<![\w\\])'[^']*'"], r'(?<![^\s;&|()])#', {})
# '//' after ':' is a URL
_SCSS_STYLE = _comment_syntax([_DOUBLE, _SINGLE], '(?<!:)//', _C_BLOCK)

# Extension -> comment syntax. Files with any other extension have no known comment
# syntax (or, like .md and .txt, are all prose), so every line of them is searched.
COMMENT_SYNTAX = {
    '.py': _PYTHON_STYLE, '.toml': _PYTHON_STYLE,
    '.js': _JS_STYLE, '.jsx': _JS_STYLE, '.ts': _JS_STYLE, '.tsx': _JS_STYLE, '.go': _JS_STYLE,
    '.java': _C_STYLE, '.c': _C_STYLE, '.cpp': _C_STYLE, '.h': _C_STYLE, '.hpp': _C_STYLE,
    '.json': _C_STYLE,
    # A lone ' starts a lifetime in Rust, so only character literals are strings
    '.rs': _comment_syntax([_DOUBLE, r"'(?:\\.[^']*|[^'\\])'"], '//', _C_BLOCK),
    '.php': _comment_syntax([_DOUBLE, _SINGLE], '(?<!:)//|#', {**_C_BLOCK, **_HTML_BLOCK}),
    '.rb': (re.compile(rf'(?P<block>^=begin\b)|(?P<line>#)|{_DOUBLE}|{_SINGLE}'),
            {'=begin': '=end'}),
    '.sh': _SHELL_STYLE, '.bash': _SHELL_STYLE, '.zsh': _SHELL_STYLE,
    '.yaml': _SHELL_STYLE, '.yml': _SHELL_STYLE,
    '.css': _comment_syntax([_DOUBLE, _SINGLE], None, _C_BLOCK),
    '.scss': _SCSS_STYLE, '.sass': _SCSS_STYLE, '.less': _SCSS_STYLE,
    # Text is full of apostrophes, so only attribute values count as strings
    '.html': _comment_syntax([r'=\s*"[^"]*"', r"=\s*'[^']*'"], '(?<!:)//',
                             {**_HTML_BLOCK, **_C_BLOCK}),
    '.xml': _comment_syntax([], None, _HTML_BLOCK),
}

def _emit(text: str = ''):
    """Print to stdout, going on quietly once the reader has gone (`| head`, quitting `less`)"""
    try:
        print(text, flush=True)
    except BrokenPipeError:
        # Later output, and Python's own flush at exit, must not hit the closed pipe again
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())

class TodoItem:
    """Represents a single TODO/FIXME/etc comment"""

    def __init__(self, tag: str, text: str, filepath: str, line_num: int,
                 priority: int = 0, author: Optional[str] = None):
        self.tag = tag
        self.text = text.strip()
        self.filepath = filepath
        self.line_num = line_num
        self.priority = priority
        self.author = author

    def __repr__(self):
        return f"TodoItem({self.tag}, {self.filepath}:{self.line_num})"

class TodoExtractor:
    """Extract and organize TODO comments from codebase"""

    # Default tags to search for with their priorities (higher = more urgent)
    DEFAULT_TAGS = {
        'FIXME': 3,
        'BUG': 3,
        'XXX': 3,
        'HACK': 2,
        'TODO': 1,
        'NOTE': 0,
        'OPTIMIZE': 1,
        'REFACTOR': 1,
        'REVIEW': 1,
        'DEPRECATED': 2
    }

    # File extensions to search by default
    DEFAULT_EXTENSIONS = [
        '.py', '.js', '.ts', '.jsx', '.tsx',
        '.java', '.c', '.cpp', '.h', '.hpp',
        '.go', '.rs', '.rb', '.php',
        '.sh', '.bash', '.zsh',
        '.css', '.scss', '.sass', '.less',
        '.html', '.xml', '.md', '.txt',
        '.yaml', '.yml', '.json', '.toml'
    ]

    # Directory names that are never scanned (a set for O(1) checks)
    DEFAULT_EXCLUDE_DIRS = {
        '.git', 'node_modules', '__pycache__', '.venv', 'venv',
        'dist', 'build', '.next', '.nuxt', 'target'
    }

    # Start of an --export-md report, by which later scans recognise and skip it
    REPORT_HEADER = "# TODO Report\n\nGenerated: "

    def __init__(self,
                 tags: Optional[Dict[str, int]] = None,
                 extensions: Optional[List[str]] = None,
                 exclude_dirs: Optional[List[str]] = None,
                 recursive: bool = True,
                 case_sensitive: bool = False,
                 colors: bool = True,
                 verbose: bool = False):

        self.tags = tags or self.DEFAULT_TAGS
        # Use set for O(1) extension checks
        # Accept "py", ".PY" and "*.py" for ".py"
        self.extensions = {
            '.' + ext.lstrip('*.').lower() for ext in extensions or self.DEFAULT_EXTENSIONS
        }
        # Always skip the defaults; normpath turns "vendor/" (shell completion) into "vendor"
        self.exclude_dirs = self.DEFAULT_EXCLUDE_DIRS | {
            os.path.normpath(name) for name in exclude_dirs or []
        }
        self.recursive = recursive
        self.case_sensitive = case_sensitive
        self.colors = colors and self._supports_color()
        self.verbose = verbose

        # Precompile regex pattern for tags
        tag_pattern = '|'.join(re.escape(tag) for tag in self.tags.keys())
        flags = 0 if self.case_sensitive else re.IGNORECASE
        self._pattern = re.compile(
            # tag, then any (author) and [P1], then the text
            r'\b(' + tag_pattern + r')\b((?:\s*(?:\([^)]+\)|\[P[0-9]\]))*)'
            r'\s*:?\s*(.+?)(?:\s*\*\/|$)', flags
        )

        # Precompile author and priority regex patterns
        self._author_pattern = re.compile(r'\(([^)]+)\)')
        self._priority_pattern = re.compile(r'\[P([0-9])\]')

        # Results storage
        self.todos = []
        self.unreadable = []  # files and directories that could not be read
        self.stats = {
            'files_scanned': 0,
            'total_todos': 0,
            'by_tag': defaultdict(int),
            'by_file': defaultdict(int)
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

    def _should_skip_dir(self, dir_name: str) -> bool:
        """Check if directory name should be skipped"""
        return dir_name in self.exclude_dirs or dir_name.startswith('.')

    def _should_scan_file(self, filepath: str) -> bool:
        """Check if file should be scanned"""
        ext = os.path.splitext(filepath)[1].lower()
        return ext in self.extensions

    @staticmethod
    def _comment_parts(line: str, syntax: Tuple[Pattern, Dict[str, str]],
                       closer: Optional[str]) -> Tuple[List[str], Optional[str]]:
        """Return the comment text in a line and the closer of a block comment left open

        closer is the one returned for the previous line (None outside a block comment).
        """
        token_pattern, blocks = syntax
        parts = []
        pos = 0
        while True:
            if closer:
                end = line.find(closer, pos)
                if end < 0:
                    parts.append(line[pos:])
                    return parts, closer
                parts.append(line[pos:end])
                pos = end + len(closer)
                closer = None

            token = token_pattern.search(line, pos)
            if not token:
                return parts, None
            pos = token.end()
            if token.lastgroup == 'line':
                parts.append(line[pos:])
                return parts, None
            if token.lastgroup == 'block':
                closer = blocks[token.group()]

    def _extract_todos_from_line(self, line: str, line_num: int, filepath: str) -> List[TodoItem]:
        """Extract TODO items from a single line"""
        todos = []

        # Search for tags in the line using precompiled pattern
        for match in self._pattern.finditer(line):
            tag = match.group(1).upper()
            attributes = match.group(2)
            text = match.group(3).strip()

            # Extract author if present (e.g., TODO(john): fix this). Parentheses
            # further on belong to the text.
            author_match = self._author_pattern.search(attributes)
            author = author_match.group(1) if author_match else None

            # Extract priority if present (e.g., TODO[P1]: high priority), also
            # at the end or inside of the text
            priority = self.tags.get(tag, 0)
            priority_match = self._priority_pattern.search(attributes)
            if not priority_match:
                priority_match = self._priority_pattern.search(text)
                if priority_match:
                    text = text.replace(priority_match.group(0), '').strip()
            if priority_match:
                priority = int(priority_match.group(1))

            if text:  # Only add if there's actual text
                todo = TodoItem(tag, text, filepath, line_num, priority, author)
                todos.append(todo)

        return todos

    def scan_file(self, filepath: str) -> List[TodoItem]:
        """Scan a single file for TODO comments"""
        todos = []
        syntax = COMMENT_SYNTAX.get(os.path.splitext(filepath)[1].lower())
        closer = None

        try:
            with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
                # Our own report repeats the TODOs of the files it was made from
                if f.read(len(self.REPORT_HEADER)) == self.REPORT_HEADER:
                    return []
                f.seek(0)

                for line_num, line in enumerate(f, 1):
                    if syntax:
                        parts, closer = self._comment_parts(line, syntax, closer)
                    else:
                        parts = [line]
                    for part in parts:
                        todos.extend(self._extract_todos_from_line(part, line_num, filepath))

            self.stats['files_scanned'] += 1

            if todos and self.verbose:
                _emit(f"  Found {len(todos)} item(s) in {filepath}")

        except FileNotFoundError:
            pass  # dangling symlink (e.g. an editor's lock file) or just deleted
        except OSError as e:
            self._report_unreadable(e)

        return todos

    def _report_unreadable(self, error: OSError):
        """Record a path that could not be scanned (also os.walk's error callback)"""
        self.unreadable.append(error.filename)
        print(f"Warning: Could not read {error.filename}: {error.strerror}", file=sys.stderr)

    def scan_directory(self, directory: str) -> List[TodoItem]:
        """Scan directory for TODO comments"""
        directory = Path(directory).resolve()

        if not directory.exists():
            raise ValueError(f"Directory does not exist: {directory}")

        if not directory.is_dir():
            raise ValueError(f"Not a directory: {directory}")

        _emit(self._colorize(f"Scanning: {directory}", Colors.CYAN))

        all_todos = []

        if self.recursive:
            for root, dirs, files in os.walk(directory, onerror=self._report_unreadable):
                # Filter out excluded directories using pre-filtered directory names directly
                dirs[:] = [d for d in dirs if not self._should_skip_dir(d)]

                for filename in files:
                    filepath = os.path.join(root, filename)

                    if self._should_scan_file(filepath):
                        todos = self.scan_file(filepath)
                        all_todos.extend(todos)
        else:
            for item in directory.iterdir():
                if item.is_file() and self._should_scan_file(str(item)):
                    todos = self.scan_file(str(item))
                    all_todos.extend(todos)

        return all_todos

    def extract(self, path: str):
        """Extract TODOs from path (file or directory)"""
        path_obj = Path(path)

        if path_obj.is_file():
            self.todos = self.scan_file(str(path_obj))
        elif path_obj.is_dir():
            self.todos = self.scan_directory(str(path_obj))
        else:
            raise ValueError(f"Path does not exist: {path}")

        # Update statistics
        self.stats['total_todos'] = len(self.todos)
        for todo in self.todos:
            self.stats['by_tag'][todo.tag] += 1
            self.stats['by_file'][todo.filepath] += 1

    def get_summary(self) -> str:
        """Get summary of found TODOs"""
        output = []

        output.append(self._colorize("\n" + "=" * 60, Colors.BRIGHT_CYAN))
        output.append(self._colorize("TODO/FIXME Summary", Colors.BRIGHT_CYAN + Colors.BOLD))
        output.append(self._colorize("=" * 60, Colors.BRIGHT_CYAN))

        output.append(f"\nFiles Scanned: {self._colorize(str(self.stats['files_scanned']), Colors.GREEN)}")
        output.append(f"Total Items: {self._colorize(str(self.stats['total_todos']), Colors.YELLOW)}")

        if self.stats['by_tag']:
            output.append(f"\n{self._colorize('By Tag:', Colors.BRIGHT_YELLOW)}")
            for tag, count in sorted(self.stats['by_tag'].items(), key=lambda x: -x[1]):
                color = self._get_tag_color(tag)
                output.append(f"  {self._colorize(tag, color)}: {count}")

        return '\n'.join(output)

    def _get_tag_color(self, tag: str) -> str:
        """Get color for tag based on priority"""
        priority = self.tags.get(tag, 0)
        if priority >= 3:
            return Colors.BRIGHT_RED
        elif priority == 2:
            return Colors.BRIGHT_YELLOW
        elif priority == 1:
            return Colors.BRIGHT_CYAN
        else:
            return Colors.DIM

    def get_detailed_report(self, group_by: str = 'file', show_line_numbers: bool = True) -> str:
        """Get detailed report of all TODOs"""
        output = []

        if group_by == 'file':
            output.append(f"\n{self._colorize('TODOs by File:', Colors.BRIGHT_MAGENTA + Colors.BOLD)}")
            output.append(self._colorize("-" * 60, Colors.BRIGHT_MAGENTA))

            grouped = defaultdict(list)
            for todo in self.todos:
                grouped[todo.filepath].append(todo)

            for filepath in sorted(grouped.keys()):
                items = grouped[filepath]
                output.append(f"\n{self._colorize(filepath, Colors.BRIGHT_BLUE)} ({len(items)} items)")

                for todo in sorted(items, key=lambda x: x.line_num):
                    self._format_todo_item(todo, output, show_line_numbers)

        elif group_by == 'tag':
            output.append(f"\n{self._colorize('TODOs by Tag:', Colors.BRIGHT_MAGENTA + Colors.BOLD)}")
            output.append(self._colorize("-" * 60, Colors.BRIGHT_MAGENTA))

            grouped = defaultdict(list)
            for todo in self.todos:
                grouped[todo.tag].append(todo)

            # Sort by priority (highest first)
            for tag in sorted(grouped.keys(), key=lambda x: -self.tags.get(x, 0)):
                items = grouped[tag]
                color = self._get_tag_color(tag)
                output.append(f"\n{self._colorize(tag, color + Colors.BOLD)} ({len(items)} items)")

                for todo in sorted(items, key=lambda x: (x.filepath, x.line_num)):
                    self._format_todo_item(todo, output, show_line_numbers)

        elif group_by == 'priority':
            output.append(f"\n{self._colorize('TODOs by Priority:', Colors.BRIGHT_MAGENTA + Colors.BOLD)}")
            output.append(self._colorize("-" * 60, Colors.BRIGHT_MAGENTA))

            grouped = defaultdict(list)
            for todo in self.todos:
                grouped[todo.priority].append(todo)

            for priority in sorted(grouped.keys(), reverse=True):
                items = grouped[priority]
                priority_label = f"Priority {priority}"
                color = Colors.BRIGHT_RED if priority >= 3 else (Colors.BRIGHT_YELLOW if priority == 2 else Colors.CYAN)
                output.append(f"\n{self._colorize(priority_label, color + Colors.BOLD)} ({len(items)} items)")

                for todo in sorted(items, key=lambda x: (x.filepath, x.line_num)):
                    self._format_todo_item(todo, output, show_line_numbers)

        return '\n'.join(output)

    def _format_todo_item(self, todo: TodoItem, output: List[str], show_line_numbers: bool):
        """Format a single TODO item for display"""
        tag_color = self._get_tag_color(todo.tag)

        # Build tag with author if present
        tag_str = self._colorize(f"[{todo.tag}]", tag_color)
        if todo.author:
            tag_str += self._colorize(f"({todo.author})", Colors.CYAN)

        # Add priority indicator if high
        if todo.priority >= 2:
            tag_str += self._colorize(f" [P{todo.priority}]", Colors.YELLOW)

        output.append(f"  {tag_str} {todo.text}")
        if show_line_numbers:
            output.append(f"    {self._colorize('→', Colors.DIM)} {todo.filepath}:{todo.line_num}")

    def export_json(self, filepath: str):
        """Export TODOs to JSON"""
        data = {
            'timestamp': datetime.now().isoformat(),
            'stats': dict(self.stats),
            'todos': [
                {
                    'tag': todo.tag,
                    'text': todo.text,
                    'file': todo.filepath,
                    'line': todo.line_num,
                    'priority': todo.priority,
                    'author': todo.author
                }
                for todo in self.todos
            ]
        }

        with open(filepath, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2)

        _emit(f"\n{self._colorize('✓', Colors.GREEN)} Exported to: {filepath}")

    def export_markdown(self, filepath: str):
        """Export TODOs to Markdown"""
        output = []

        output.append(f"{self.REPORT_HEADER}{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        output.append("\n## Summary")
        output.append(f"\n- Files Scanned: {self.stats['files_scanned']}")
        output.append(f"- Total Items: {self.stats['total_todos']}")

        if self.stats['by_tag']:
            output.append("\n### By Tag")
            for tag, count in sorted(self.stats['by_tag'].items(), key=lambda x: -x[1]):
                output.append(f"- **{tag}**: {count}")

        # Group by tag for markdown
        output.append("\n## Detailed List")
        grouped = defaultdict(list)
        for todo in self.todos:
            grouped[todo.tag].append(todo)

        for tag in sorted(grouped.keys(), key=lambda x: -self.tags.get(x, 0)):
            items = grouped[tag]
            output.append(f"\n### {tag} ({len(items)})")

            for todo in sorted(items, key=lambda x: (x.filepath, x.line_num)):
                author_str = f" *by {todo.author}*" if todo.author else ""
                priority_str = f" `[P{todo.priority}]`" if todo.priority >= 2 else ""
                output.append(f"\n- **{todo.text}**{author_str}{priority_str}")
                output.append(f"  - `{todo.filepath}:{todo.line_num}`")

        with open(filepath, 'w', encoding='utf-8') as f:
            f.write('\n'.join(output))

        _emit(f"\n{self._colorize('✓', Colors.GREEN)} Exported to: {filepath}")

def main():
    """Main function with command line interface"""
    parser = argparse.ArgumentParser(
        description="TodoExtractor - Extract TODO/FIXME/HACK Comments",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Exit codes: 0 = no TODOs, 1 = TODOs found, 2 = the scan failed or was incomplete

Default Tags (with priorities):
  FIXME, BUG, XXX     [Priority 3 - Urgent]
  HACK, DEPRECATED    [Priority 2 - Important]
  TODO, OPTIMIZE, REFACTOR, REVIEW [Priority 1 - Normal]
  NOTE                [Priority 0 - Info]

Examples:
  # Scan current directory
  %(prog)s .

  # Scan specific directory recursively
  %(prog)s /path/to/project

  # Scan single file
  %(prog)s script.py

  # Group by tag instead of file
  %(prog)s . --group-by tag

  # Show only high-priority items
  %(prog)s . --group-by priority

  # Export to JSON
  %(prog)s . --export-json todos.json

  # Export to Markdown
  %(prog)s . --export-md TODO.md

  # Custom tags
  %(prog)s . --tags FIXME TODO HACK

  # Include specific extensions only
  %(prog)s . --extensions .py .js .ts
        """)

    parser.add_argument('path', nargs='?', default='.',
                       help='File or directory to scan (default: current directory)')

    # Scanning options
    parser.add_argument('--tags', nargs='+',
                       help='Tags to search for (default: TODO, FIXME, HACK, etc.)')
    parser.add_argument('--extensions', nargs='+',
                       help='File extensions to scan (default: common code files)')
    parser.add_argument('--exclude-dirs', nargs='+',
                       help='Additional directories to exclude')
    parser.add_argument('--no-recursive', action='store_true',
                       help='Do not scan subdirectories')
    parser.add_argument('--case-sensitive', action='store_true',
                       help='Case-sensitive tag matching')

    # Display options
    parser.add_argument('--group-by', choices=['file', 'tag', 'priority'],
                       default='file',
                       help='Group results by (default: file)')
    parser.add_argument('--no-line-numbers', action='store_true',
                       help='Hide line numbers in output')
    parser.add_argument('--summary-only', action='store_true',
                       help='Show only summary statistics')
    parser.add_argument('--no-color', action='store_true',
                       help='Disable colored output')
    parser.add_argument('-v', '--verbose', action='store_true',
                       help='Verbose output')

    # Export options
    parser.add_argument('--export-json', metavar='FILE',
                       help='Export results to JSON file')
    parser.add_argument('--export-md', metavar='FILE',
                       help='Export results to Markdown file')

    # Version
    parser.add_argument('--version', action='version', version='%(prog)s 1.0.0')

    args = parser.parse_args()

    try:
        # Prepare tags dict
        tags_dict = None
        if args.tags:
            tags_dict = {
                tag.upper(): TodoExtractor.DEFAULT_TAGS.get(tag.upper(), 1) for tag in args.tags
            }

        # Create extractor
        extractor = TodoExtractor(
            tags=tags_dict,
            extensions=args.extensions,
            exclude_dirs=args.exclude_dirs,
            recursive=not args.no_recursive,
            case_sensitive=args.case_sensitive,
            colors=not args.no_color,
            verbose=args.verbose
        )

        # Extract TODOs
        extractor.extract(args.path)

        # Show results
        _emit(extractor.get_summary())

        if not args.summary_only:
            _emit(extractor.get_detailed_report(
                group_by=args.group_by,
                show_line_numbers=not args.no_line_numbers
            ))

        # Export if requested
        if args.export_json:
            extractor.export_json(args.export_json)

        if args.export_md:
            extractor.export_markdown(args.export_md)

        _emit()  # Final newline

        # Exit with code 1 if TODOs found (for CI/CD). Finding none is only a
        # clean result if everything could be read.
        if extractor.stats['total_todos'] > 0:
            sys.exit(1)
        sys.exit(2 if extractor.unreadable else 0)

    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(2)
    except KeyboardInterrupt:
        print("\n\nOperation cancelled by user", file=sys.stderr)
        sys.exit(130)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        if args.verbose:
            import traceback
            traceback.print_exc()
        sys.exit(2)

if __name__ == '__main__':
    main()
