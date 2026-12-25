#!/usr/bin/env python3
"""
BulkRename - Batch File Renaming Utility
A powerful tool for renaming multiple files with regex, patterns, and undo support.

Author: Vishal Kumar
License: MIT
"""

import os
import sys
import argparse
import re
import json
from pathlib import Path
from typing import Dict, List, NamedTuple, Tuple, Optional, Union
from datetime import datetime
from enum import Enum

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

class RenameMode(Enum):
    """Different renaming modes"""
    REPLACE = "replace"
    REGEX = "regex"
    SEQUENTIAL = "sequential"
    CASE = "case"
    PREFIX = "prefix"
    SUFFIX = "suffix"
    EXTENSION = "extension"
    REMOVE = "remove"

class RenameStep(NamedTuple):
    """One filesystem rename. origin is the file's path before the operation."""
    src: Path
    dst: Path
    origin: Path
    parks: bool = False  # dst is a temporary name, a later step finishes the rename

class BulkRename:
    """Batch file renaming utility"""

    # Version-control metadata is never renamed when a directory is scanned:
    # changing any name in there (e.g. .git/HEAD -> head) breaks the repository
    PROTECTED_NAMES = {'.git', '.hg', '.svn'}

    def __init__(self,
                 dry_run: bool = False,
                 interactive: bool = False,
                 recursive: bool = False,
                 include_dirs: bool = False,
                 backup: bool = True,
                 colors: bool = True,
                 verbose: bool = False):

        self.dry_run = dry_run
        self.interactive = interactive
        self.recursive = recursive
        self.include_dirs = include_dirs
        self.backup = backup
        self.colors = colors and self._supports_color()
        self.verbose = verbose

        # History for undo
        self.history_file = Path.home() / '.bulk_rename_history.json'
        self.current_operation = []

        # Statistics
        self.stats = {
            'total_files': 0,
            'renamed': 0,
            'skipped': 0,
            'errors': 0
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

    def _get_files(self, path: str, pattern: Optional[str] = None) -> List[Path]:
        """Get list of files to rename"""
        path_obj = Path(path)

        if path_obj.is_file():
            return [path_obj]

        files = []
        if self.recursive:
            if pattern:
                files = list(path_obj.rglob(pattern))
            else:
                files = list(path_obj.rglob('*'))
        else:
            if pattern:
                files = list(path_obj.glob(pattern))
            else:
                files = list(path_obj.glob('*'))

        # Filter based on options
        result = []
        for f in files:
            # Relative parts only, so a target given explicitly is still honored
            if self.PROTECTED_NAMES.intersection(f.relative_to(path_obj).parts):
                continue
            if f.is_file():
                result.append(f)
            elif f.is_dir() and self.include_dirs:
                result.append(f)

        return sorted(result)

    def _collect_files(self, paths: List[str], pattern: Optional[str] = None) -> List[Path]:
        """Get the files of all targets, each one once even if the targets overlap"""
        result = []
        seen = set()
        for path in paths:
            for f in self._get_files(path, pattern):
                key = (os.path.realpath(f.parent), f.name)
                if key not in seen:
                    seen.add(key)
                    result.append(f)
        return result

    def _generate_new_name(self, filepath: Path, mode: RenameMode, **kwargs) -> Optional[str]:
        """Generate new filename based on mode"""
        old_name = filepath.name
        stem = filepath.stem
        ext = filepath.suffix

        try:
            if mode == RenameMode.REPLACE:
                # Simple string replacement
                find = kwargs.get('find', '')
                replace = kwargs.get('replace', '')
                new_name = old_name.replace(find, replace)

            elif mode == RenameMode.REGEX:
                # Regex replacement
                pattern = kwargs.get('regex', '')
                replace = kwargs.get('replace', '')
                new_name = re.sub(pattern, replace, old_name)

            elif mode == RenameMode.SEQUENTIAL:
                # Sequential numbering
                index = kwargs.get('index', 0)
                template = kwargs.get('template', '{name}_{n}')
                digits = kwargs.get('digits', 3)
                start = kwargs.get('start', 1)

                number = start + index
                new_name = template.format(
                    name=stem,
                    n=str(number).zfill(digits),
                    ext=ext.lstrip('.')
                )
                if ext and '{ext}' not in template:
                    new_name += ext

            elif mode == RenameMode.CASE:
                # Change case
                case_type = kwargs.get('case', 'lower')
                if case_type == 'lower':
                    new_name = old_name.lower()
                elif case_type == 'upper':
                    new_name = old_name.upper()
                elif case_type == 'title':
                    new_name = old_name.title()
                elif case_type == 'capitalize':
                    new_name = old_name.capitalize()
                else:
                    new_name = old_name

            elif mode == RenameMode.PREFIX:
                # Add prefix
                prefix = kwargs.get('prefix', '')
                new_name = prefix + old_name

            elif mode == RenameMode.SUFFIX:
                # Add suffix (before extension)
                suffix = kwargs.get('suffix', '')
                new_name = stem + suffix + ext

            elif mode == RenameMode.EXTENSION:
                # Change extension
                new_ext = kwargs.get('extension', '')
                if not new_ext.startswith('.'):
                    new_ext = '.' + new_ext
                new_name = stem + new_ext

            elif mode == RenameMode.REMOVE:
                # Remove pattern
                new_name = old_name.replace(kwargs.get('text', ''), '')

            else:
                return None

            # Validate new name
            if not new_name or new_name == old_name:
                return None

            # Check for invalid characters
            invalid_chars = '<>:"|?*'
            if any(char in new_name for char in invalid_chars):
                if self.verbose:
                    print(f"Warning: Invalid characters in new name: {new_name}")
                return None

            return new_name

        except Exception as e:
            if self.verbose:
                print(f"Error generating new name for {old_name}: {e}")
            return None

    def _name_error(self, new_name: str) -> Optional[str]:
        """Return why new_name can't be used as a filename, or None if it can"""
        # A separator would move the file to another directory instead of renaming it
        if any(sep in new_name for sep in (os.sep, os.altsep) if sep):
            return f"New name contains a path separator: {new_name}"
        if new_name in ('.', '..'):
            return f"New name is not a valid filename: {new_name}"
        return None

    def _report_error(self, filepath: Path, error: str):
        """Count and print a file that can't be renamed"""
        self.stats['errors'] += 1
        status = self._colorize("✗", Colors.BRIGHT_RED)
        print(f"{status} {filepath.name} - {self._colorize(error, Colors.RED)}")

    def _is_occupied(self, src: Path, dst: Path) -> bool:
        """True if renaming src to dst would overwrite something else"""
        # lexists: a dangling symlink is still an entry that rename() would destroy
        if not os.path.lexists(dst):
            return False
        if src.parent == dst.parent and src.name.lower() == dst.name.lower():
            # On a case-insensitive filesystem dst "exists" because it is src
            try:
                return dst.name in os.listdir(dst.parent)
            except OSError:
                return True
        return True

    def _plan_steps(self, rename_plan: List[Tuple[Path, str]]
                    ) -> Tuple[List[RenameStep], List[Tuple[Path, str]]]:
        """Order the renames so that none overwrites another file.

        Returns the steps and the (path, reason) of files that can't be renamed. In a
        chain (a->b, b->c) the last file moves first; a cycle (a->b, b->a) is opened by
        parking one file under a temporary name. Nothing is changed here, so a dry
        run reports the same conflicts as the real run.
        """
        steps: List[RenameStep] = []
        errors: List[Tuple[Path, str]] = []

        groups: Dict[str, List[Tuple[Path, str]]] = {}
        for entry in rename_plan:
            groups.setdefault(os.path.abspath(entry[0].parent), []).append(entry)

        # Deepest first: renaming a directory would invalidate the paths of the
        # entries inside it that are still to be renamed
        for parent in sorted(groups, key=lambda p: len(Path(p).parts), reverse=True):
            wanted_by: Dict[str, Path] = {}
            new_names: Dict[str, str] = {}
            for old_path, new_name in groups[parent]:
                if new_name in wanted_by:
                    errors.append((old_path, f"Target already exists: {new_name} "
                                             f"(new name of {wanted_by[new_name].name})"))
                else:
                    wanted_by[new_name] = old_path
                    new_names[old_path.name] = new_name

            # Start at each file whose new name isn't held by another file of the
            # batch, then continue with whoever wants the name it gives up
            for start in list(wanted_by.values()):
                if start.name not in new_names or new_names[start.name] in new_names:
                    continue
                free = not self._is_occupied(start, start.parent / new_names[start.name])
                current: Optional[Path] = start
                while current is not None:
                    new_name = new_names.pop(current.name)
                    if free:
                        steps.append(RenameStep(current, current.parent / new_name, current))
                    else:
                        errors.append((current, f"Target already exists: {new_name}"))
                    current = wanted_by.get(current.name)

            # Everything left waits for each other
            while new_names:
                start = wanted_by[next(iter(new_names.values()))]
                parked = self._temp_path(start)
                steps.append(RenameStep(start, parked, start, parks=True))
                last_name = new_names.pop(start.name)
                current = wanted_by[start.name]
                while current != start:
                    steps.append(RenameStep(current, current.parent / new_names.pop(current.name), current))
                    current = wanted_by[current.name]
                steps.append(RenameStep(parked, start.parent / last_name, start))

        return steps, errors

    @staticmethod
    def _temp_path(path: Path) -> Path:
        """Get an unused name next to path"""
        i = 0
        while os.path.lexists(path.parent / f".bulk_rename_{os.getpid()}_{i}.tmp"):
            i += 1
        return path.parent / f".bulk_rename_{os.getpid()}_{i}.tmp"

    def _run_step(self, step: RenameStep) -> Tuple[bool, str]:
        """Perform one step and record it for undo"""
        if self.dry_run:
            return True, ""

        # Check again: the directory may have changed since the plan was made
        if self._is_occupied(step.src, step.dst):
            return False, f"Target already exists: {step.dst.name}"

        try:
            step.src.rename(step.dst)
        except Exception as e:
            return False, str(e)

        # Absolute: --undo may be run from another directory
        operation = {
            'old': os.path.abspath(step.src),
            'new': os.path.abspath(step.dst),
            'timestamp': datetime.now().isoformat()
        }
        if step.parks:
            operation['parks'] = True
        elif step.src != step.origin:
            operation['origin'] = os.path.abspath(step.origin)
        self.current_operation.append(operation)
        return True, ""

    def _unpark(self, step: RenameStep):
        """Give a parked file its original name back after its last step failed"""
        if os.path.lexists(step.src) and not os.path.lexists(step.origin):
            step.src.rename(step.origin)
            parked = os.path.abspath(step.src)
            self.current_operation = [op for op in self.current_operation if op['new'] != parked]

    def rename(self, path: Union[str, List[str]], mode: RenameMode,
               pattern: Optional[str] = None, **kwargs) -> int:
        """Perform bulk rename operation on one target or a list of targets.

        A list is one operation: one numbering sequence and one undo step.
        pattern is a glob selecting the files. REGEX mode takes its expression as
        regex= and REMOVE mode the text to remove as text=.
        """
        # Reset statistics
        for key in self.stats:
            self.stats[key] = 0
        self.current_operation = []

        # Get files
        targets = path if isinstance(path, (list, tuple)) else [path]
        files = self._collect_files(targets, pattern)
        self.stats['total_files'] = len(files)

        if not files:
            print(self._colorize("No files found to rename", Colors.YELLOW))
            return 0

        # Generate rename plan
        rename_plan = []
        for i, filepath in enumerate(files):
            kwargs['index'] = i
            new_name = self._generate_new_name(filepath, mode, **kwargs)

            if new_name and new_name != filepath.name:
                name_error = self._name_error(new_name)
                if name_error:
                    self._report_error(filepath, name_error)
                else:
                    rename_plan.append((filepath, new_name))

        if not rename_plan:
            if not self.stats['errors']:
                print(self._colorize("No files need to be renamed", Colors.YELLOW))
            return 0

        # Show preview
        self._show_preview(rename_plan)

        # Confirm if interactive
        if self.interactive and not self.dry_run:
            response = input(f"\n{self._colorize('Proceed with rename?', Colors.BRIGHT_YELLOW)} (y/N): ")
            if response.lower() not in ['y', 'yes']:
                print(self._colorize("Operation cancelled", Colors.YELLOW))
                return 0

        # Perform renames
        print(f"\n{self._colorize('Renaming files...', Colors.BRIGHT_CYAN + Colors.BOLD)}")

        steps, conflicts = self._plan_steps(rename_plan)
        for old_path, error in conflicts:
            self._report_error(old_path, error)

        for step in steps:
            success, error = self._run_step(step)
            old_path, new_name = step.origin, step.dst.name

            if success and step.parks:
                continue
            if success:
                self.stats['renamed'] += 1
                status = self._colorize("✓", Colors.BRIGHT_GREEN)
                if self.verbose or self.dry_run:
                    print(f"{status} {old_path.name} → {self._colorize(new_name, Colors.GREEN)}")
            else:
                if step.src != step.origin:
                    self._unpark(step)
                if not step.parks:
                    self._report_error(old_path, error)

        # Save history
        if not self.dry_run and self.backup and self.current_operation:
            self._save_history()

        # Show statistics
        self._show_statistics()

        return self.stats['renamed']

    def _show_preview(self, rename_plan: List[Tuple[Path, str]]):
        """Show preview of rename operations"""
        print(f"\n{self._colorize('Preview of changes:', Colors.BRIGHT_CYAN + Colors.BOLD)}")
        print(self._colorize("─" * 80, Colors.BRIGHT_CYAN))

        # Show up to 20 examples
        preview_count = min(20, len(rename_plan))

        for i, (old_path, new_name) in enumerate(rename_plan[:preview_count]):
            old_name = old_path.name
            arrow = self._colorize("→", Colors.BRIGHT_YELLOW)
            print(f"  {old_name} {arrow} {self._colorize(new_name, Colors.BRIGHT_GREEN)}")

        if len(rename_plan) > preview_count:
            remaining = len(rename_plan) - preview_count
            print(f"  {self._colorize(f'... and {remaining} more files', Colors.DIM)}")

        print(self._colorize("─" * 80, Colors.BRIGHT_CYAN))

        if self.dry_run:
            print(self._colorize("DRY RUN MODE - No changes will be made", Colors.BRIGHT_YELLOW + Colors.BOLD))

    def _show_statistics(self):
        """Show operation statistics"""
        print(f"\n{self._colorize('Statistics:', Colors.BRIGHT_CYAN + Colors.BOLD)}")
        print(f"  Total files: {self.stats['total_files']}")
        print(f"  {self._colorize('Renamed:', Colors.GREEN)} {self.stats['renamed']}")
        if self.stats['errors'] > 0:
            print(f"  {self._colorize('Errors:', Colors.RED)} {self.stats['errors']}")

    def _save_history(self):
        """Save rename history for undo"""
        try:
            history = []
            if self.history_file.exists():
                with open(self.history_file, 'r') as f:
                    history = json.load(f)

            # Add current operation
            history.append({
                'timestamp': datetime.now().isoformat(),
                'operations': self.current_operation
            })

            # Keep only last 50 operations
            history = history[-50:]

            with open(self.history_file, 'w') as f:
                json.dump(history, f, indent=2)

            if self.verbose:
                print(f"\n{self._colorize('History saved', Colors.DIM)} (use --undo to revert)")

        except Exception as e:
            if self.verbose:
                print(f"Warning: Could not save history: {e}")

    @staticmethod
    def _count_files(operations: List[dict]) -> int:
        """Number of files behind the recorded steps (a parked file has two)"""
        return sum(1 for op in operations if 'origin' not in op)

    @staticmethod
    def _exists_after(path: Path, moves: List[Tuple[Path, Path]]) -> bool:
        """Would path exist once moves, a list of (from, to), had been carried out?"""
        # Trace the path back to where it is now, newest move first
        for src, dst in reversed(moves):
            if path == dst or dst in path.parents:
                path = src / path.relative_to(dst)
            elif path == src or src in path.parents:
                return False
        return os.path.lexists(path)

    def undo_last(self) -> bool:
        """Undo the last rename operation. Returns True if every file was reverted.

        Files that can't be reverted because something else now has the original
        name are left alone and stay in the history, so --undo can be repeated.
        In dry-run mode the outcome is only reported.
        """
        if not self.history_file.exists():
            print(self._colorize("No history found", Colors.YELLOW))
            return False

        try:
            with open(self.history_file, 'r') as f:
                history = json.load(f)

            if not history:
                print(self._colorize("No operations to undo", Colors.YELLOW))
                return False

            # Get last operation
            last_op = history.pop()
            operations = last_op['operations']

            print(f"{self._colorize('Undoing operation from', Colors.BRIGHT_CYAN)} {last_op['timestamp']}")
            print(f"Reverting {self._count_files(operations)} file(s)...")

            success_count = 0
            missing_count = 0
            blocked = []
            parked_names: Dict[str, str] = {}
            previewed: List[Tuple[Path, Path]] = []  # stays empty in a real run
            done = "Would revert" if self.dry_run else "Reverted"
            for op in reversed(operations):
                old_path = Path(op['old'])
                new_path = Path(op['new'])

                if self._exists_after(new_path, previewed):
                    # Not on disk yet but exists after the previewed moves: taken as well
                    if self._exists_after(old_path, previewed) and (
                            self._is_occupied(new_path, old_path) or not os.path.lexists(old_path)):
                        blocked.append(op)
                        print(f"{self._colorize('✗', Colors.RED)} Not reverting {new_path.name}: "
                              f"{old_path} already exists")
                        continue
                    try:
                        if self.dry_run:
                            previewed.append((new_path, old_path))
                        else:
                            new_path.rename(old_path)
                        if 'origin' in op:
                            # Now parked; the step that parked it finishes the job
                            parked_names[op['old']] = new_path.name
                            continue
                        success_count += 1
                        new_name = parked_names.get(op['new'], new_path.name)
                        print(f"{self._colorize('✓', Colors.GREEN)} {done}: {new_name} → {old_path.name}")
                    except Exception as e:
                        blocked.append(op)
                        print(f"{self._colorize('✗', Colors.RED)} Error reverting {new_path.name}: {e}")
                elif blocked:
                    # Probably inside a directory, or behind a file, that is blocked
                    blocked.append(op)
                    print(f"{self._colorize('✗', Colors.RED)} Not reverting {new_path.name}: not found yet")
                else:
                    missing_count += 1
                    print(f"{self._colorize('⚠', Colors.YELLOW)} File not found: {new_path}")

            if self.dry_run:
                print(f"\n{self._colorize('DRY RUN MODE - No changes were made', Colors.BRIGHT_YELLOW)}")
                return not blocked and not missing_count

            if blocked:
                history.append({'timestamp': last_op['timestamp'], 'operations': blocked[::-1]})

            # Update history
            with open(self.history_file, 'w') as f:
                json.dump(history, f, indent=2)

            print(f"\n{self._colorize(f'Successfully reverted {success_count} file(s)', Colors.GREEN)}")
            if blocked:
                print(self._colorize(f"{len(blocked)} file(s) not reverted; resolve the problem "
                                     "and run --undo again", Colors.YELLOW))
            return not blocked and not missing_count

        except Exception as e:
            print(f"{self._colorize('Error:', Colors.RED)} {e}")
            return False

    def list_history(self):
        """List rename history"""
        if not self.history_file.exists():
            print(self._colorize("No history found", Colors.YELLOW))
            return

        try:
            with open(self.history_file, 'r') as f:
                history = json.load(f)

            if not history:
                print(self._colorize("No operations in history", Colors.YELLOW))
                return

            print(f"\n{self._colorize('Rename History:', Colors.BRIGHT_CYAN + Colors.BOLD)}")
            print(self._colorize("─" * 80, Colors.BRIGHT_CYAN))

            for i, op in enumerate(reversed(history), 1):
                timestamp = op['timestamp']
                count = self._count_files(op['operations'])
                print(f"{i}. {self._colorize(timestamp, Colors.CYAN)} - {count} file(s)")

                if self.verbose and count > 0:
                    # Show first few operations
                    shown = [o for o in op['operations'] if not o.get('parks')]
                    for rename_op in shown[:3]:
                        old_name = Path(rename_op.get('origin', rename_op['old'])).name
                        new_name = Path(rename_op['new']).name
                        print(f"   {old_name} → {new_name}")
                    if count > 3:
                        print(f"   ... and {count - 3} more")

        except Exception as e:
            print(f"{self._colorize('Error:', Colors.RED)} {e}")

def main():
    """Main function with command line interface"""
    parser = argparse.ArgumentParser(
        description="BulkRename - Batch File Renaming Utility",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Replace text in filenames
  %(prog)s replace -f "old" -r "new" /path/to/files

  # Sequential numbering
  %(prog)s sequential -t "photo_{n}" *.jpg

  # Add prefix
  %(prog)s prefix --prefix "backup_" *.txt

  # Change extension
  %(prog)s extension -e ".txt" *.text

  # Lowercase all filenames
  %(prog)s case -c lower *.TXT

  # Preview without making changes
  %(prog)s replace -f "test" -r "prod" --dry-run *.conf

  # Interactive mode with confirmation
  %(prog)s replace -f "v1" -r "v2" -i *.py

  # Undo last operation
  %(prog)s --undo

  # Show history
  %(prog)s --history
        """)

    parser.add_argument('mode', nargs='?',
                       choices=['replace', 'regex', 'sequential', 'case', 'prefix', 'suffix', 'extension', 'remove'],
                       help='Rename mode')

    # Mode-specific arguments
    parser.add_argument('-f', '--find', help='String to find (for replace/remove mode)')
    parser.add_argument('-r', '--replace', help='Replacement string (for replace/regex mode)')
    parser.add_argument('-p', '--pattern', help='Regex pattern (for regex mode) or glob pattern for files')
    parser.add_argument('--prefix', help='Prefix to add (for prefix mode)')
    parser.add_argument('--suffix', help='Suffix to add (for suffix mode)')
    parser.add_argument('-e', '--extension', help='New extension (for extension mode)')
    parser.add_argument('-c', '--case', choices=['lower', 'upper', 'title', 'capitalize'],
                       help='Case conversion type (for case mode)')
    parser.add_argument('-t', '--template', help='Template for sequential mode (use {n} for number, {name} for original name, {ext} for extension)')
    parser.add_argument('--digits', type=int, default=3, help='Number of digits for sequential numbering (default: 3)')
    parser.add_argument('--start', type=int, default=1, help='Starting number for sequential mode (default: 1)')

    # File selection
    parser.add_argument('files', nargs='*', help='Files or directories to process')
    parser.add_argument('--recursive', '-R', action='store_true', help='Process directories recursively')
    parser.add_argument('--include-dirs', action='store_true', help='Also rename directories')

    # Operation options
    parser.add_argument('--dry-run', '-n', action='store_true', help='Preview changes without renaming')
    parser.add_argument('--interactive', '-i', action='store_true', help='Ask for confirmation before renaming')
    parser.add_argument('--no-backup', action='store_true', help='Disable backup/history')
    parser.add_argument('--verbose', '-v', action='store_true', help='Verbose output')
    parser.add_argument('--no-color', action='store_true', help='Disable colored output')

    # History operations
    parser.add_argument('--undo', action='store_true', help='Undo the last rename operation')
    parser.add_argument('--history', action='store_true', help='Show rename history')

    # Version
    parser.add_argument('--version', action='version', version='%(prog)s 1.0.0')

    # Intermixed: plain parse_args() can't handle "mode OPTIONS files", the documented
    # order, before Python 3.13, because it settles both positionals at the mode
    args = parser.parse_intermixed_args()

    # Handle history operations
    renamer = BulkRename(
        dry_run=args.dry_run,
        interactive=args.interactive,
        recursive=args.recursive,
        include_dirs=args.include_dirs,
        backup=not args.no_backup,
        colors=not args.no_color,
        verbose=args.verbose
    )

    if args.undo:
        sys.exit(0 if renamer.undo_last() else 1)

    if args.history:
        renamer.list_history()
        return

    # Validate mode is provided
    if not args.mode:
        parser.print_help()
        return

    # Validate files are provided
    if not args.files:
        print("Error: No files specified", file=sys.stderr)
        sys.exit(1)

    # Map mode to enum
    mode_map = {
        'replace': RenameMode.REPLACE,
        'regex': RenameMode.REGEX,
        'sequential': RenameMode.SEQUENTIAL,
        'case': RenameMode.CASE,
        'prefix': RenameMode.PREFIX,
        'suffix': RenameMode.SUFFIX,
        'extension': RenameMode.EXTENSION,
        'remove': RenameMode.REMOVE
    }
    mode = mode_map[args.mode]

    # Build kwargs based on mode
    kwargs = {}
    file_glob = args.pattern
    if mode == RenameMode.REPLACE:
        if not args.find:
            print("Error: --find is required for replace mode", file=sys.stderr)
            sys.exit(1)
        kwargs['find'] = args.find
        kwargs['replace'] = args.replace or ''

    elif mode == RenameMode.REGEX:
        if not args.pattern:
            print("Error: --pattern is required for regex mode", file=sys.stderr)
            sys.exit(1)
        # Here -p is the expression, so it can't select files as well
        file_glob = None
        kwargs['regex'] = args.pattern
        kwargs['replace'] = args.replace or ''

    elif mode == RenameMode.SEQUENTIAL:
        kwargs['template'] = args.template or '{name}_{n}'
        kwargs['digits'] = args.digits
        kwargs['start'] = args.start

    elif mode == RenameMode.CASE:
        if not args.case:
            print("Error: --case is required for case mode", file=sys.stderr)
            sys.exit(1)
        kwargs['case'] = args.case

    elif mode == RenameMode.PREFIX:
        if not args.prefix:
            print("Error: --prefix is required for prefix mode", file=sys.stderr)
            sys.exit(1)
        kwargs['prefix'] = args.prefix

    elif mode == RenameMode.SUFFIX:
        if not args.suffix:
            print("Error: --suffix is required for suffix mode", file=sys.stderr)
            sys.exit(1)
        kwargs['suffix'] = args.suffix

    elif mode == RenameMode.EXTENSION:
        if not args.extension:
            print("Error: --extension is required for extension mode", file=sys.stderr)
            sys.exit(1)
        kwargs['extension'] = args.extension

    elif mode == RenameMode.REMOVE:
        if not args.find:
            print("Error: --find is required for remove mode", file=sys.stderr)
            sys.exit(1)
        kwargs['text'] = args.find

    # Process all targets as one operation
    try:
        targets = []
        for target in args.files:
            if os.path.exists(target):
                targets.append(target)
            else:
                print(f"Warning: {target} does not exist, skipping", file=sys.stderr)

        total_renamed = renamer.rename(targets, mode, file_glob, **kwargs) if targets else 0

        sys.exit(0 if total_renamed > 0 or args.dry_run else 1)

    except KeyboardInterrupt:
        print("\n\nOperation cancelled by user", file=sys.stderr)
        sys.exit(130)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

if __name__ == '__main__':
    main()
