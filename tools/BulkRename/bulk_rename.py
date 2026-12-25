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
import shutil
import signal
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

class HoldSignals:
    """Hold back Ctrl+C, SIGTERM and SIGHUP (closed terminal) inside a with block.

    A signal that arrives between a rename and its history entry, or while the
    history is written, would make the rename impossible to undo. The block checks
    `received` to stop early; the signal takes its normal effect when it ends.
    """

    def __init__(self):
        self.received = None
        self._previous = {}

    def _note(self, signum, frame):
        self.received = self.received or signum

    def __enter__(self):
        for name in ('SIGINT', 'SIGTERM', 'SIGHUP'):
            signum = getattr(signal, name, None)
            if signum is None:
                continue  # not on this platform
            previous = signal.getsignal(signum)
            if previous in (None, signal.SIG_IGN):
                continue  # e.g. SIGHUP under nohup
            try:
                signal.signal(signum, self._note)
            except ValueError:
                break  # not the main thread, which is the only one signals interrupt
            self._previous[signum] = previous
        return self

    def __exit__(self, *exc_info):
        for signum, previous in self._previous.items():
            signal.signal(signum, previous)
        if self.received:
            signal.raise_signal(self.received)

class Progress:
    """State of each step of an operation, also readable after the process was killed.

    A step is marked IN_DOUBT right before its rename and settled right after it. The
    file holds one byte per step and has its full size from the start, so recording
    works even when the disk fills up in the meantime.
    """

    ORIGINAL, RENAMED, IN_DOUBT = b'orx'

    def __init__(self, count: int, state: int):
        self.states = bytearray([state] * count)
        self.path: Optional[str] = None
        self._file = None

    def create_file(self, prefix: str):
        """Keep the states in a new file from now on"""
        i = 0
        while self._file is None:
            path = f"{prefix}.{os.getpid()}-{i}.progress"
            try:
                self._file = open(path, 'xb', buffering=0)
                self.path = path
            except FileExistsError:
                i += 1
        self._file.write(self.states)

    def set(self, i: int, state: int):
        try:
            if self._file:
                self._file.seek(i)
                self._file.write(bytes([state]))
        except OSError:
            # Without the mark the step must not start. A step that is done stays in
            # doubt on disk, which is resolved by looking at its two names.
            if state == self.IN_DOUBT:
                raise
        self.states[i] = state

    def delete_file(self):
        """Drop the file, once the history says the same"""
        if self._file:
            self._file.close()
            self._file = None
            remove_file(self.path)

    @classmethod
    def still_renamed(cls, operations: List[dict], states: bytes) -> List[dict]:
        """Pick the steps that are carried out and not reverted"""
        # In doubt means at most one rename: it did not happen if only the old name
        # exists. Anything unclear counts as renamed, so that undo looks into it.
        return [op for op, state in zip(operations, states)
                if state == cls.RENAMED or state == cls.IN_DOUBT and not (
                    os.path.lexists(op['old']) and not os.path.lexists(op['new']))]

def remove_file(path: Optional[str]):
    """Remove a file of our own, if it is there"""
    try:
        if path:
            os.remove(path)
    except OSError:
        pass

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

    def _say(self, text: str, error: bool = False):
        """Print, but never raise.

        While files are being renamed or reverted, a closed terminal or pipe, a full
        disk behind a redirection or an unprintable filename must not stop the work.
        """
        stream = sys.stderr if error else sys.stdout
        try:
            print(text, file=stream)
        except UnicodeEncodeError:
            encoding = getattr(stream, 'encoding', None) or 'ascii'
            self._say(text.encode(encoding, 'backslashreplace').decode(encoding), error)
        except (OSError, ValueError):
            self._drop_output(stream)

    def _flush(self):
        """Write out what was printed, so a closed pipe can't fail the exit"""
        try:
            if sys.stdout is not None:
                sys.stdout.flush()
        except (OSError, ValueError):
            self._drop_output(sys.stdout)

    @staticmethod
    def _drop_output(stream):
        """Send the rest of a stream that can't be written to the null device"""
        try:
            null = os.open(os.devnull, os.O_WRONLY)
            os.dup2(null, stream.fileno())
            os.close(null)
        except (OSError, ValueError, AttributeError):
            pass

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
        self._say(f"{status} {filepath.name} - {self._colorize(error, Colors.RED)}")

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

    @staticmethod
    def _operation_for(step: RenameStep) -> dict:
        """Describe a step for the history"""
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
        return operation

    def _move(self, src: Path, dst: Path, progress: Progress, i: int, result: int) -> Optional[str]:
        """Rename src to dst as step i, unless dst is taken. Returns the error, if any."""
        if self._is_occupied(src, dst):
            return f"Target already exists: {dst.name}"
        before = progress.states[i]
        try:
            progress.set(i, Progress.IN_DOUBT)
            src.rename(dst)
        except Exception as e:
            progress.set(i, before)
            return str(e)
        progress.set(i, result)
        return None

    def _roll_back_swap(self, steps: List[RenameStep], last: int, progress: Progress) -> List[Path]:
        """Put back the files of a name swap whose last step failed.

        Otherwise the parked file would keep its temporary name. Returns the files
        that had been renamed already and have their original name again.
        """
        put_back: List[Path] = []
        for i in range(last - 1, -1, -1):
            step = steps[i]
            if progress.states[i] == Progress.RENAMED:
                if self._move(step.dst, step.src, progress, i, Progress.ORIGINAL):
                    break  # still recorded, so --undo can try again
                if not step.parks:
                    put_back.append(step.origin)
            if step.parks:
                break
        return put_back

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
        self._say(f"\n{self._colorize('Renaming files...', Colors.BRIGHT_CYAN + Colors.BOLD)}")

        steps, conflicts = self._plan_steps(rename_plan)
        for old_path, error in conflicts:
            self._report_error(old_path, error)

        operations = [self._operation_for(step) for step in steps]
        progress = Progress(len(steps), Progress.ORIGINAL)
        record = bool(steps) and self.backup and not self.dry_run

        with HoldSignals() as hold:
            # Saved up front, in case the process is killed or the disk fills up
            save_error = self._save_history(operations, progress, finished=False) if record else None
            try:
                parked = park_failed = False
                for i, step in enumerate(steps):
                    # Never stop with a file left under its temporary name
                    if hold.received and not parked:
                        break
                    error = None
                    if not self.dry_run:
                        error = self._move(step.src, step.dst, progress, i, Progress.RENAMED)
                    if step.parks:
                        parked = not error
                        if error:
                            # The rest of the swap can't work now, its last step included
                            park_failed = True
                            self._report_error(step.origin, error)
                        continue
                    if step.src != step.origin:
                        parked = False
                        if park_failed:
                            park_failed = False
                            continue
                    if not error:
                        self.stats['renamed'] += 1
                        status = self._colorize("✓", Colors.BRIGHT_GREEN)
                        if self.verbose or self.dry_run:
                            self._say(f"{status} {step.origin.name} → {self._colorize(step.dst.name, Colors.GREEN)}")
                        continue
                    self._report_error(step.origin, error)
                    if step.src != step.origin:
                        for path in self._roll_back_swap(steps, i, progress):
                            self.stats['renamed'] -= 1
                            self._report_error(path, "Renamed back, the swap could not be completed")
            finally:
                # Whatever happened, what was renamed must stay undoable
                self.current_operation = Progress.still_renamed(operations, progress.states)
                if record and self._save_history(self.current_operation, progress, finished=True) and save_error:
                    self._say(f"Warning: Could not save history, --undo won't revert this operation: "
                              f"{save_error}", error=True)

        # Show statistics
        self._show_statistics()
        self._flush()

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
        self._say(f"\n{self._colorize('Statistics:', Colors.BRIGHT_CYAN + Colors.BOLD)}")
        self._say(f"  Total files: {self.stats['total_files']}")
        self._say(f"  {self._colorize('Renamed:', Colors.GREEN)} {self.stats['renamed']}")
        if self.stats['errors'] > 0:
            self._say(f"  {self._colorize('Errors:', Colors.RED)} {self.stats['errors']}")

    def _save_history(self, operations: List[dict], progress: Progress,
                      finished: bool) -> Optional[Exception]:
        """Save rename history for undo. Returns the error if that failed.

        Until the operation is finished, its entry refers to the progress file.
        """
        try:
            history = []
            if self.history_file.exists():
                try:
                    with open(self.history_file, 'r') as f:
                        history = json.load(f)
                    if not isinstance(history, list):
                        raise ValueError("not a list of operations")
                except ValueError as e:
                    # Set it aside instead of giving up, or no rename would ever be
                    # recorded again
                    history = []
                    damaged = f"{self.history_file}.damaged"
                    os.replace(self.history_file, damaged)
                    self._say(f"Warning: history file was damaged ({e}); moved to {damaged}, "
                              "starting a new one", error=True)

            if not finished:
                progress.create_file(os.path.realpath(self.history_file))
            elif progress.path:
                history = [entry for entry in history if entry.get('progress') != progress.path]

            # Add current operation
            if operations:
                entry = {'timestamp': datetime.now().isoformat(), 'operations': operations}
                if not finished:
                    entry['progress'] = progress.path
                history.append(entry)

            # Keep only last 50 operations
            self._write_history(history[-50:])
            for entry in history[:-50]:
                remove_file(entry.get('progress'))

            if finished:
                progress.delete_file()
            if self.verbose and finished:
                self._say(f"\n{self._colorize('History saved', Colors.DIM)} (use --undo to revert)")
            return None

        except Exception as e:
            if not finished:
                progress.delete_file()
            return e

    def _write_history(self, history: List[dict]):
        """Replace the history file in one step, so a crash can't leave half a file"""
        target = os.path.realpath(self.history_file)
        temp_file = f"{target}.{os.getpid()}.tmp"
        try:
            with open(temp_file, 'w') as f:
                json.dump(history, f, indent=2)
            if os.path.exists(target):
                try:
                    shutil.copymode(target, temp_file)
                except OSError:
                    pass  # not worth losing the history for
            os.replace(temp_file, target)
        except BaseException:
            if os.path.exists(temp_file):
                os.remove(temp_file)
            raise

    @staticmethod
    def _operations_of(entry: dict) -> List[dict]:
        """Get the steps of a history entry that are carried out"""
        operations = entry['operations']
        if not entry.get('progress'):
            return operations
        # The process that made or reverted these renames was killed
        try:
            with open(entry['progress'], 'rb') as f:
                states = f.read()
        except OSError:
            states = b''
        if len(states) != len(operations):
            return operations
        return Progress.still_renamed(operations, states)

    @staticmethod
    def _count_files(operations: List[dict]) -> int:
        """Number of files behind the recorded steps (a parked file has two)"""
        return sum(1 for op in operations if 'origin' not in op)

    @staticmethod
    def _locate(path: Path, moves: List[Tuple[Path, Path]]) -> Optional[Path]:
        """Find what would be at path once moves, a list of (from, to), had been made.

        Returns where it is now, or None if nothing would be there.
        """
        # Trace the path back to where it is now, newest move first
        for src, dst in reversed(moves):
            if path == dst or dst in path.parents:
                path = src / path.relative_to(dst)
            elif path == src or src in path.parents:
                return None
        return path if os.path.lexists(path) else None

    def undo_last(self) -> bool:
        """Undo the last rename operation. Returns True if every file was reverted.

        Files that can't be reverted because something else now has the original
        name are left alone and stay in the history, so --undo can be repeated. The
        same goes for files not reached yet when the undo is interrupted.
        In dry-run mode the outcome is only reported.
        """
        if not self.history_file.exists():
            self._say(self._colorize("No history found", Colors.YELLOW))
            return False

        try:
            with open(self.history_file, 'r') as f:
                history = json.load(f)

            if not history:
                self._say(self._colorize("No operations to undo", Colors.YELLOW))
                return False

            operations = self._operations_of(history[-1])
            if len(operations) < len(history[-1]['operations']):
                self._say("The operation was interrupted, only some of its files are renamed")
            self._say(f"{self._colorize('Undoing operation from', Colors.BRIGHT_CYAN)} {history[-1]['timestamp']}")
            self._say(f"Reverting {self._count_files(operations)} file(s)...")

            with HoldSignals() as hold:
                return self._revert(history, operations, hold)

        except Exception as e:
            self._say(f"{self._colorize('Error:', Colors.RED)} {e}")
            return False
        finally:
            self._flush()

    def _revert(self, history: List[dict], operations: List[dict], hold: HoldSignals) -> bool:
        """Revert the operations of the last history entry and update the history file"""
        entry = history[-1]
        progress = Progress(len(operations), Progress.RENAMED)
        if not self.dry_run:
            # Files are only touched if progress can be recorded: repeating a finished
            # step later could give swapped files each other's names
            try:
                progress.create_file(os.path.realpath(self.history_file))
                history[-1] = {**entry, 'operations': operations, 'progress': progress.path}
                self._write_history(history)
            except Exception as e:
                progress.delete_file()
                self._say(f"Error: could not update the history, nothing was reverted: {e}", error=True)
                return False
            remove_file(entry.get('progress'))

        parked_names: Dict[str, str] = {}
        swap: List[int] = []  # reverted steps of a swap that has a file parked
        blocked: set = set()  # both paths of every step that can't be reverted
        previewed: List[Tuple[Path, Path]] = []  # stays empty in a real run
        reverted = gone = 0
        interrupted = history_saved = False
        done = "Would revert" if self.dry_run else "Reverted"

        try:
            for i in reversed(range(len(operations))):
                # Never stop with a file left under its temporary name
                if hold.received and not swap:
                    interrupted = True
                    break

                op = operations[i]
                old_path, new_path = Path(op['old']), Path(op['new'])
                new_name = parked_names.get(op['new'], new_path.name)
                at_old = self._locate(old_path, previewed)
                error = None

                if blocked.intersection((new_path, *new_path.parents)):
                    # Whatever has this path now is not what was renamed
                    error = "it depends on a file that was not reverted"
                elif self._locate(new_path, previewed) is None:
                    gone += 1
                    progress.set(i, Progress.ORIGINAL)  # nothing left to revert
                    self._say(f"{self._colorize('⚠', Colors.YELLOW)} File not found: {new_path}")
                    continue
                # at_old differs from old_path if it is only taken after the previewed moves
                elif at_old is not None and (at_old != old_path or self._is_occupied(new_path, old_path)):
                    error = f"{old_path} already exists"
                elif self.dry_run:
                    previewed.append((new_path, old_path))
                else:
                    error = self._move(new_path, old_path, progress, i, Progress.ORIGINAL)

                if error:
                    blocked.update((old_path, new_path))
                    self._say(f"{self._colorize('✗', Colors.RED)} Not reverting {new_name}: {error}")
                    if 'parks' in op:
                        # Redo the swap rather than leave a file under its temporary name
                        for j in reversed(swap):
                            src, dst = Path(operations[j]['old']), Path(operations[j]['new'])
                            if self._move(src, dst, progress, j, Progress.RENAMED):
                                break  # stays marked as reverted; --undo can go on from here
                            blocked.update((src, dst))
                            if 'origin' not in operations[j]:
                                reverted -= 1
                        swap = []
                    continue

                if 'origin' in op:
                    # Now parked; the step that parked it finishes the job
                    parked_names[op['old']] = new_path.name
                    swap = [i]
                    continue
                swap = [] if 'parks' in op else swap + [i] if swap else []
                reverted += 1
                self._say(f"{self._colorize('✓', Colors.GREEN)} {done}: {new_name} → {old_path.name}")

        finally:
            if not self.dry_run:
                left = Progress.still_renamed(operations, progress.states)
                history[-1:] = [{'timestamp': entry['timestamp'], 'operations': left}] if left else []
                try:
                    self._write_history(history)
                    history_saved = True
                    progress.delete_file()
                except Exception as e:
                    # The entry still refers to the progress file, which is up to date
                    self._say(f"Error: could not update the history: {e}. Run --undo again to "
                              "finish", error=True)

        if self.dry_run:
            self._say(f"\n{self._colorize('DRY RUN MODE - No changes were made', Colors.BRIGHT_YELLOW)}")
            return not blocked and not gone

        self._say(f"\n{self._colorize(f'Successfully reverted {reverted} file(s)', Colors.GREEN)}")
        if interrupted:
            self._say(self._colorize(f"Interrupted: {self._count_files(left)} file(s) not reverted yet, "
                                     "run --undo again", Colors.YELLOW))
        elif left:
            self._say(self._colorize(f"{self._count_files(left)} file(s) not reverted; resolve the problem "
                                     "and run --undo again", Colors.YELLOW))
        return history_saved and not left and not gone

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
                operations = self._operations_of(op)
                count = self._count_files(operations)
                print(f"{i}. {self._colorize(timestamp, Colors.CYAN)} - {count} file(s)")

                if self.verbose and count > 0:
                    # Show first few operations
                    shown = [o for o in operations if not o.get('parks')]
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
        try:
            sys.exit(0 if renamer.undo_last() else 1)
        except KeyboardInterrupt:
            print("\n\nOperation cancelled by user", file=sys.stderr)
            sys.exit(130)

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
