#!/usr/bin/env python3
"""
DuplicateFinder - Find Duplicate Files
Find duplicate files by hash, size, or similarity with deletion options.

Author: Vishal Kumar
License: MIT
"""

import os
import sys
import argparse
import hashlib
from pathlib import Path
from typing import Dict, List, Optional
from collections import defaultdict

# Color codes for terminal output
class Colors:
    RESET = '\033[0m'
    BOLD = '\033[1m'
    DIM = '\033[2m'

    # Text colors
    RED = '\033[31m'
    GREEN = '\033[32m'
    YELLOW = '\033[33m'
    BLUE = '\033[34m'
    MAGENTA = '\033[35m'
    CYAN = '\033[36m'

    # Bright colors
    BRIGHT_RED = '\033[91m'
    BRIGHT_GREEN = '\033[92m'
    BRIGHT_YELLOW = '\033[93m'
    BRIGHT_BLUE = '\033[94m'
    BRIGHT_CYAN = '\033[96m'

class DuplicateFinder:
    """Find duplicate files"""

    def __init__(self, colors: bool = True, verbose: bool = False):
        self.colors = colors and self._supports_color()
        self.verbose = verbose
        self.empty_files_skipped = 0

        # Statistics
        self.stats = {
            'total_files': 0,
            'total_size': 0,
            'duplicate_files': 0,
            'duplicate_size': 0,
            'unique_files': 0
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

    def _format_size(self, size: int) -> str:
        """Format file size in human readable format"""
        for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
            if size < 1024:
                return f"{size:.1f}{unit}" if unit != 'B' else f"{size}B"
            size /= 1024
        return f"{size:.1f}PB"

    def _calculate_hash(self, filepath: str, algorithm: str = 'md5',
                       chunk_size: int = 131072) -> str:
        """Calculate file hash"""
        # Bolt: Avoid dynamic lookup of hash constructors where possible for speed.
        # Larger chunk size (128KB) reduces the number of read calls on disk.
        if algorithm == 'md5':
            hash_func = hashlib.md5()
        elif algorithm == 'sha256':
            hash_func = hashlib.sha256()
        elif algorithm == 'sha1':
            hash_func = hashlib.sha1()
        else:
            hash_func = hashlib.new(algorithm)

        try:
            with open(filepath, 'rb') as f:
                while chunk := f.read(chunk_size):
                    hash_func.update(chunk)
            return hash_func.hexdigest()
        except Exception as e:
            if self.verbose:
                print(f"Error hashing {filepath}: {e}", file=sys.stderr)
            return ""

    def _drop_repeated_paths(self, files: List[Path]) -> List[Path]:
        """Keep one entry per file when the scanned paths overlap (e.g. '. ./photos')"""
        real_dirs: Dict[Path, str] = {}
        seen = set()
        result = []
        for f in files:
            parent = f.parent
            if parent not in real_dirs:
                real_dirs[parent] = os.path.realpath(parent)
            key = (real_dirs[parent], f.name)
            if key not in seen:
                seen.add(key)
                result.append(f)
        return result

    def _get_files(self, paths: List[str], recursive: bool = True,
                   min_size: int = 0, max_size: Optional[int] = None,
                   extensions: Optional[List[str]] = None,
                   exclude_dirs: Optional[List[str]] = None) -> List[Path]:
        """Get list of files to check"""
        files = []
        # Bolt: Convert exclude_dirs to a set for O(1) lookups
        exclude_set = set(exclude_dirs) if exclude_dirs else {'.git', '__pycache__', 'node_modules'}
        ext_set = {ext.lower() for ext in extensions} if extensions else None

        for path_str in paths:
            path = Path(path_str)

            # A symlink holds no data of its own. Counting it as a copy would let
            # --delete keep the link and remove the only real file, so links to
            # files are never scanned (a directory given as a link still is).
            if path.is_symlink() and not path.is_dir():
                print(f"Skipping symbolic link: {path}", file=sys.stderr)
            elif path.is_file():
                files.append(path)
            elif path.is_dir():
                if recursive:
                    # Bolt: Use os.walk with early directory pruning to avoid traversing excluded subdirectories
                    for root, dirs, filenames in os.walk(path):
                        # Modify dirs in-place to prune excluded directories from the traversal
                        dirs[:] = [d for d in dirs if d not in exclude_set]
                        for filename in filenames:
                            filepath = Path(root) / filename
                            # Fast fallback security check in case start path has excluded parts
                            if any(part in exclude_set for part in filepath.parts):
                                continue
                            # os.walk yields symlinks (broken ones too) among filenames
                            if filepath.is_symlink() or not filepath.is_file():
                                continue
                            files.append(filepath)
                else:
                    try:
                        for entry in os.scandir(path):
                            if entry.is_file(follow_symlinks=False):
                                files.append(Path(entry.path))
                    except Exception as e:
                        if self.verbose:
                            print(f"Error scanning directory {path}: {e}", file=sys.stderr)

        files = self._drop_repeated_paths(files)

        # Filter by size
        if min_size > 0:
            files = [f for f in files if f.stat().st_size >= min_size]

        if max_size is not None:
            files = [f for f in files if f.stat().st_size <= max_size]

        # Filter by extension
        if ext_set:
            files = [f for f in files if f.suffix.lower() in ext_set]

        return files

    def find_by_hash(self, paths: List[str], recursive: bool = True,
                     min_size: int = 0, max_size: Optional[int] = None,
                     extensions: Optional[List[str]] = None,
                     exclude_dirs: Optional[List[str]] = None,
                     algorithm: str = 'md5') -> Dict[str, List[str]]:
        """Find duplicates by file hash"""

        files = self._get_files(paths, recursive, min_size, max_size,
                               extensions, exclude_dirs)

        print(self._colorize(f"Scanning {len(files)} files...", Colors.CYAN))

        # Group by size first (optimization)
        size_groups = defaultdict(list)
        seen_inodes = set()
        for filepath in files:
            try:
                info = filepath.stat()
                size = info.st_size
                self.stats['total_files'] += 1
                # Hard links are one file on disk under several names: they waste
                # no space, and deleting one frees nothing. (st_ino is 0 where the
                # filesystem has no such notion.)
                if info.st_ino:
                    inode = (info.st_dev, info.st_ino)
                    if inode in seen_inodes:
                        continue
                    seen_inodes.add(inode)
                # Empty files have no content to compare. Matching them all would
                # let --delete remove every __init__.py or .gitkeep but one.
                if size == 0:
                    self.empty_files_skipped += 1
                    continue
                size_groups[size].append(str(filepath))
                self.stats['total_size'] += size
            except Exception as e:
                if self.verbose:
                    print(f"Error reading {filepath}: {e}", file=sys.stderr)

        # Calculate hashes only for files with same size
        hash_groups = defaultdict(list)
        files_to_hash = []

        for size, group in size_groups.items():
            if len(group) > 1:
                files_to_hash.extend(group)

        if self.verbose:
            print(f"Hashing {len(files_to_hash)} potentially duplicate files...")

        for filepath in files_to_hash:
            file_hash = self._calculate_hash(filepath, algorithm)
            if file_hash:
                hash_groups[file_hash].append(filepath)

        # Filter to only duplicates
        duplicates = {h: files for h, files in hash_groups.items() if len(files) > 1}

        # Update statistics
        for files in duplicates.values():
            self.stats['duplicate_files'] += len(files) - 1
            file_size = Path(files[0]).stat().st_size
            self.stats['duplicate_size'] += file_size * (len(files) - 1)

        self.stats['unique_files'] = self.stats['total_files'] - self.stats['duplicate_files']

        return duplicates

    def find_by_name(self, paths: List[str], recursive: bool = True,
                     case_sensitive: bool = False,
                     exclude_dirs: Optional[List[str]] = None) -> Dict[str, List[str]]:
        """Find duplicates by filename"""

        files = self._get_files(paths, recursive, exclude_dirs=exclude_dirs)

        print(self._colorize(f"Scanning {len(files)} files...", Colors.CYAN))

        # Group by filename
        name_groups = defaultdict(list)

        for filepath in files:
            name = filepath.name
            if not case_sensitive:
                name = name.lower()

            name_groups[name].append(str(filepath))
            self.stats['total_files'] += 1

        # Filter to only duplicates
        duplicates = {name: files for name, files in name_groups.items() if len(files) > 1}

        return duplicates

    def find_empty(self, paths: List[str], recursive: bool = True,
                   exclude_dirs: Optional[List[str]] = None) -> List[str]:
        """Find empty files"""

        files = self._get_files(paths, recursive, exclude_dirs=exclude_dirs)

        empty_files = []
        for filepath in files:
            try:
                if filepath.stat().st_size == 0:
                    empty_files.append(str(filepath))
            except Exception as e:
                if self.verbose:
                    print(f"Error checking {filepath}: {e}", file=sys.stderr)

        return empty_files

    def _same_content(self, file1: str, file2: str, chunk_size: int = 131072) -> bool:
        """Compare two files byte by byte"""
        with open(file1, 'rb') as f1, open(file2, 'rb') as f2:
            while True:
                chunk = f1.read(chunk_size)
                if chunk != f2.read(chunk_size):
                    return False
                if not chunk:
                    return True

    def _is_safe_to_delete(self, filepath: str, keep_file: str) -> bool:
        """Check that filepath has content, and that it survives in keep_file"""
        try:
            if os.path.getsize(filepath) == 0:
                # --by-name does group empty files, but an __init__.py or .gitkeep
                # matters for being there, and removing it frees nothing
                reason = "is empty"
            elif os.path.samefile(filepath, keep_file):
                reason = "is the kept file itself"
            elif self._same_content(filepath, keep_file):
                return True
            else:
                reason = "content differs from the kept file"
        except OSError as e:
            reason = f"could not compare with the kept file: {e}"
        print(f"  {self._colorize('Not deleting:', Colors.YELLOW)} {filepath} ({reason})")
        return False

    def delete_duplicates(self, duplicates: Dict[str, List[str]],
                         keep: str = 'first', dry_run: bool = True,
                         interactive: bool = False) -> int:
        """Delete duplicate files.

        Every file is compared with the kept one right before it is removed: files
        grouped by name may hold different data, and files can change after the scan.
        """

        deleted_count = 0

        for hash_or_name, files in duplicates.items():
            # Determine which file to keep
            if keep == 'first':
                keep_file = files[0]
                delete_files = files[1:]
            elif keep == 'last':
                keep_file = files[-1]
                delete_files = files[:-1]
            elif keep == 'shortest':
                keep_file = min(files, key=len)
                delete_files = [f for f in files if f != keep_file]
            elif keep == 'longest':
                keep_file = max(files, key=len)
                delete_files = [f for f in files if f != keep_file]
            else:
                keep_file = files[0]
                delete_files = files[1:]

            print(f"\n{self._colorize('Keeping:', Colors.GREEN)} {keep_file}")

            for filepath in delete_files:
                if not self._is_safe_to_delete(filepath, keep_file):
                    continue

                if interactive:
                    response = input(f"  Delete {filepath}? (y/N): ")
                    if response.lower() not in ['y', 'yes']:
                        print(f"  {self._colorize('Skipped:', Colors.YELLOW)} {filepath}")
                        continue
                    # The prompt may have been open for a while
                    if not self._is_safe_to_delete(filepath, keep_file):
                        continue

                if dry_run:
                    print(f"  {self._colorize('[DRY RUN]', Colors.YELLOW)} Would delete: {filepath}")
                else:
                    try:
                        os.remove(filepath)
                        print(f"  {self._colorize('Deleted:', Colors.RED)} {filepath}")
                        deleted_count += 1
                    except Exception as e:
                        print(f"  {self._colorize('Error:', Colors.RED)} Could not delete {filepath}: {e}")

        return deleted_count

    def format_duplicates(self, duplicates: Dict[str, List[str]],
                         show_hash: bool = False) -> str:
        """Format duplicates for display"""
        output = []

        if not duplicates:
            return self._colorize("No duplicates found", Colors.GREEN)

        output.append(self._colorize(f"\nFound {len(duplicates)} set(s) of duplicates:", Colors.BRIGHT_YELLOW + Colors.BOLD))

        for i, (hash_or_name, files) in enumerate(duplicates.items(), 1):
            # Get file size
            file_size = Path(files[0]).stat().st_size
            size_str = self._format_size(file_size)

            # Header
            if show_hash:
                output.append(f"\n{i}. {self._colorize('Hash:', Colors.DIM)} {hash_or_name[:16]}... ({size_str}, {len(files)} files)")
            else:
                output.append(f"\n{i}. {self._colorize('Name:', Colors.CYAN)} {hash_or_name} ({size_str}, {len(files)} files)")

            # Files
            for j, filepath in enumerate(files):
                marker = self._colorize('[K]', Colors.GREEN) if j == 0 else self._colorize('[D]', Colors.RED)
                output.append(f"   {marker} {filepath}")

        return '\n'.join(output)

    def get_stats(self) -> str:
        """Get statistics string"""
        output = []

        output.append(self._colorize("\n📊 Statistics:", Colors.BRIGHT_CYAN + Colors.BOLD))
        output.append(f"  Total files scanned: {self.stats['total_files']}")
        output.append(f"  Total size: {self._format_size(self.stats['total_size'])}")
        output.append(f"  Unique files: {self.stats['unique_files']}")
        output.append(f"  Duplicate files: {self._colorize(str(self.stats['duplicate_files']), Colors.YELLOW)}")
        output.append(f"  Wasted space: {self._colorize(self._format_size(self.stats['duplicate_size']), Colors.RED)}")

        if self.empty_files_skipped:
            output.append(f"  Empty files (not compared, list them with --empty): {self.empty_files_skipped}")

        if self.stats['duplicate_size'] > 0:
            percentage = (self.stats['duplicate_size'] / self.stats['total_size']) * 100
            output.append(f"  Waste percentage: {percentage:.1f}%")

        return '\n'.join(output)

def main():
    """Main function with command line interface"""
    parser = argparse.ArgumentParser(
        description="DuplicateFinder - Find Duplicate Files",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Find duplicates in current directory
  %(prog)s .

  # Find duplicates recursively
  %(prog)s /path/to/dir --recursive

  # Find by filename only
  %(prog)s . --by-name

  # Find empty files
  %(prog)s . --empty

  # Delete duplicates (dry run first)
  %(prog)s . --delete --dry-run

  # Delete duplicates interactively
  %(prog)s . --delete --interactive

  # Filter by size and extension
  %(prog)s . --min-size 1048576 --extensions .jpg .png .mp4
        """)

    parser.add_argument('paths', nargs='+', help='Paths to scan')

    # Scan options
    parser.add_argument('-r', '--recursive', action='store_true',
                       help='Scan directories recursively')
    parser.add_argument('--by-name', action='store_true',
                       help='Find duplicates by filename instead of hash')
    parser.add_argument('--empty', action='store_true',
                       help='Find empty files')
    parser.add_argument('--case-sensitive', action='store_true',
                       help='Case-sensitive filename matching (with --by-name)')

    # Filter options
    parser.add_argument('--min-size', type=int, default=0, metavar='BYTES',
                       help='Minimum file size in bytes')
    parser.add_argument('--max-size', type=int, metavar='BYTES',
                       help='Maximum file size in bytes')
    parser.add_argument('--extensions', nargs='+', metavar='EXT',
                       help='Filter by file extensions (e.g., .jpg .png)')
    parser.add_argument('--exclude-dirs', nargs='+', metavar='DIR',
                       help='Directories to exclude')

    # Hash options
    parser.add_argument('--algorithm', choices=['md5', 'sha1', 'sha256'], default='md5',
                       help='Hash algorithm (default: md5)')

    # Delete options
    parser.add_argument('--delete', action='store_true',
                       help='Delete duplicate files')
    parser.add_argument('--keep', choices=['first', 'last', 'shortest', 'longest'],
                       default='first',
                       help='Which file to keep when deleting (default: first)')
    parser.add_argument('--dry-run', action='store_true',
                       help='Show what would be deleted without deleting')
    parser.add_argument('--force', '--yes', action='store_true', dest='force',
                       help='Actually delete. Without this, --delete only previews '
                            '(dry run) so files are never removed unintentionally.')
    parser.add_argument('-i', '--interactive', action='store_true',
                       help='Ask before deleting each file')

    # Display options
    parser.add_argument('--show-hash', action='store_true',
                       help='Show file hashes in output')
    parser.add_argument('--no-color', action='store_true',
                       help='Disable colored output')
    parser.add_argument('-v', '--verbose', action='store_true',
                       help='Verbose output')

    # Version
    parser.add_argument('--version', action='version', version='%(prog)s 1.0.0')

    args = parser.parse_args()

    try:
        finder = DuplicateFinder(colors=not args.no_color, verbose=args.verbose)

        # Find empty files
        if args.empty:
            empty = finder.find_empty(args.paths, args.recursive, args.exclude_dirs)

            if empty:
                print(finder._colorize(f"\nFound {len(empty)} empty file(s):", Colors.YELLOW))
                for filepath in empty:
                    print(f"  {filepath}")
            else:
                print(finder._colorize("No empty files found", Colors.GREEN))

            sys.exit(0)

        # Find duplicates
        if args.by_name:
            duplicates = finder.find_by_name(args.paths, args.recursive,
                                            args.case_sensitive, args.exclude_dirs)
        else:
            duplicates = finder.find_by_hash(args.paths, args.recursive,
                                            args.min_size, args.max_size,
                                            args.extensions, args.exclude_dirs,
                                            args.algorithm)

        # Display results
        print(finder.format_duplicates(duplicates, args.show_hash))
        print(finder.get_stats())

        # Delete if requested. --delete is a dry run unless --force is given, so
        # duplicates are never removed without an explicit confirmation flag.
        if args.delete and duplicates:
            print()
            effective_dry_run = args.dry_run or not args.force
            if effective_dry_run and not args.dry_run:
                print(finder._colorize(
                    "Dry run (no --force): showing what would be deleted. "
                    "Re-run with --force to actually delete.", Colors.YELLOW))
            deleted = finder.delete_duplicates(duplicates, args.keep,
                                              effective_dry_run,
                                              args.interactive)

            if not effective_dry_run:
                print(f"\n{finder._colorize('✓', Colors.GREEN)} Deleted {deleted} file(s)")

    except KeyboardInterrupt:
        print("\n\nCancelled by user", file=sys.stderr)
        sys.exit(130)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

if __name__ == '__main__':
    main()
