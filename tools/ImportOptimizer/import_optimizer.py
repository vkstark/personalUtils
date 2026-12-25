#!/usr/bin/env python3
"""
ImportOptimizer - Python Import Optimizer
Find unused imports, circular dependencies, and organize import statements.

Author: Vishal Kumar
License: MIT
"""

import os
import sys
import argparse
import ast
import pkgutil
import re
from pathlib import Path
from typing import Dict, Iterator, List, Set, Tuple, Optional

# Color codes for terminal output
class Colors:
    RESET = '\033[0m'
    BOLD = '\033[1m'
    DIM = '\033[2m'

    RED = '\033[31m'
    GREEN = '\033[32m'
    YELLOW = '\033[33m'
    BLUE = '\033[34m'
    CYAN = '\033[36m'

    BRIGHT_RED = '\033[91m'
    BRIGHT_GREEN = '\033[92m'
    BRIGHT_YELLOW = '\033[93m'
    BRIGHT_CYAN = '\033[96m'

# A bare noqa comment, or one whose code list includes F401 (unused import)
_NOQA = re.compile(r'#\s*noqa(?!\s*:)|#\s*noqa\s*:[^#]*\bF401\b', re.IGNORECASE)

# Modules whose subscripts hold types, so strings inside them are annotations
_TYPING_MODULES = {'typing', 'typing_extensions', 'collections.abc'}


# Files that mark the top of a project
_PROJECT_MARKERS = ('.git', 'pyproject.toml', 'setup.py', 'setup.cfg')


def _stdlib_modules() -> Set[str]:
    """Names of all top-level standard library modules"""
    names = getattr(sys, 'stdlib_module_names', None)
    if names is None:  # Python 3.9: read them off the installation
        stdlib_dir = os.path.dirname(os.__file__)
        names = set(sys.builtin_module_names)
        names.update(module.name for module in pkgutil.iter_modules(
            [stdlib_dir, os.path.join(stdlib_dir, 'lib-dynload')]))
    return set(names)


def _movable_imports(tree: ast.Module) -> Set[ast.stmt]:
    """The import statements that can be reordered without changing the program

    These are the ones at the very top, with nothing but docstrings between
    them. Any other statement may set up something a later import needs
    (sys.path, an environment variable, a name in this package), so it and all
    that follows stay put. So does everything from the first import whose order
    matters: a star import, or one that rebinds a name imported before.
    """
    movable: Set[ast.stmt] = set()
    sources: Dict[str, Tuple[str, str]] = {}  # bound name -> what it refers to
    for node in tree.body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            break
        for alias in node.names:
            if isinstance(node, ast.ImportFrom):
                name = alias.asname or alias.name
                source = ('.' * node.level + (node.module or ''), alias.name)
            else:  # `import a.b` binds a; `import a.b as c` binds a.b
                name = alias.asname or alias.name.split('.')[0]
                source = (alias.name if alias.asname else name, '')
            if name == '*' or sources.setdefault(name, source) != source:
                return movable
        movable.add(node)
    return movable


def _terminal_name(node: ast.AST) -> str:
    """'Optional' for both `Optional` and `typing.Optional`"""
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ''


def _names_in_quoted_types(node: Optional[ast.AST]) -> Iterator[str]:
    """Names inside the string parts of a type expression, e.g. Optional["Foo"]"""
    if node is None:
        return
    if isinstance(node, ast.Subscript) and _terminal_name(node.value) == 'Literal':
        return  # Literal["json"] is a value, not a reference to json
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        try:
            quoted = ast.parse(node.value.strip(), mode='eval').body
        except (SyntaxError, ValueError):
            return
        for child in ast.walk(quoted):
            if isinstance(child, ast.Name):
                yield child.id
        yield from _names_in_quoted_types(quoted)
        return
    for child in ast.iter_child_nodes(node):
        yield from _names_in_quoted_types(child)


def _indirectly_used_names(tree: ast.AST, typing_names: Set[str]) -> Set[str]:
    """Names used only through strings: quoted type hints and __all__"""
    used: Set[str] = set()
    for node in ast.walk(tree):
        types: List[Optional[ast.AST]] = []
        exports: Optional[ast.AST] = None

        if isinstance(node, ast.arg):
            types = [node.annotation]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            types = [node.returns]
        elif isinstance(node, ast.Subscript) and _terminal_name(node.value) in typing_names:
            types = [node]
        elif isinstance(node, ast.Call):
            called = _terminal_name(node.func)
            if called == 'cast':
                types = list(node.args[:1])
            elif called == 'TypeVar':
                types = [*node.args[1:], *(k.value for k in node.keywords if k.arg == 'bound')]
            elif (isinstance(node.func, ast.Attribute)
                    and _terminal_name(node.func.value) == '__all__'):
                exports = node  # __all__.append("x") / __all__.extend([...])
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            if isinstance(node, ast.AnnAssign):
                types = [node.annotation]
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(_terminal_name(target) == '__all__' for target in targets):
                exports = node.value

        for type_expr in types:
            used.update(_names_in_quoted_types(type_expr))
        if exports is not None:
            used.update(child.value for child in ast.walk(exports)
                        if isinstance(child, ast.Constant) and isinstance(child.value, str))
    return used


class ImportAnalyzer:
    """Analyze Python imports"""

    # Bolt: Default directories to exclude during scanning to prevent traversing virtual environments, build artifacts, etc.
    DEFAULT_EXCLUDE_DIRS = {
        '.git', 'node_modules', '__pycache__', '.venv', 'venv',
        'dist', 'build', '.next', '.nuxt', 'target'
    }

    def __init__(self, colors: bool = True, verbose: bool = False, exclude_dirs: Optional[List[str]] = None):
        self.colors = colors and self._supports_color()
        self.verbose = verbose
        # Bolt: Store excluded directories as a set for O(1) membership lookups
        self.exclude_dirs = set(exclude_dirs) if exclude_dirs is not None else self.DEFAULT_EXCLUDE_DIRS
        # Filled by find_unused_in_directory()
        self.files_scanned = 0
        self.scan_errors: Dict[str, str] = {}

    def _supports_color(self) -> bool:
        """Check if terminal supports color output"""
        return (hasattr(sys.stdout, 'isatty') and sys.stdout.isatty() and
                os.getenv('TERM') != 'dumb')

    def _colorize(self, text: str, color: str) -> str:
        """Apply color to text"""
        if not self.colors:
            return text
        return f"{color}{text}{Colors.RESET}"

    def analyze_file(self, filepath: str) -> Dict:
        """Analyze imports in a Python file"""
        try:
            # Bytes, so that a BOM or "# -*- coding: ... -*-" line is honoured
            with open(filepath, 'rb') as f:
                source = f.read()
        except Exception as e:
            return {'error': str(e)}

        try:
            tree = ast.parse(source, filepath)
        except (SyntaxError, ValueError, RecursionError) as e:
            return {'error': f"Syntax error: {e}"}

        imports = []
        used_names = set()
        typing_names = {'list', 'dict', 'tuple', 'set', 'frozenset', 'type'}
        source_lines = source.decode('utf-8', errors='replace').split('\n')

        movable = _movable_imports(tree)

        # Collect imports
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                noqa = self._has_noqa(node, source_lines)
                for alias in node.names:
                    imports.append({
                        'type': 'import',
                        'module': alias.name,
                        'name': alias.asname or alias.name,
                        # `import a.b` binds `a`; `import a.b as c` binds `c`
                        'binding': alias.asname or alias.name.split('.')[0],
                        'keep': noqa or alias.asname == alias.name,
                        'imported': alias.name,
                        'alias': alias.asname,
                        'movable': node in movable,
                        'line': node.lineno
                    })

            elif isinstance(node, ast.ImportFrom):
                module = '.' * node.level + (node.module or '')
                noqa = self._has_noqa(node, source_lines)
                if module in _TYPING_MODULES:
                    typing_names.update(alias.asname or alias.name for alias in node.names)
                for alias in node.names:
                    imports.append({
                        'type': 'from',
                        'module': module,
                        'name': alias.asname or alias.name,
                        'imported': alias.name,
                        'binding': alias.asname or alias.name,
                        # __future__ imports switch on behaviour, and
                        # `import x as x` is the explicit re-export spelling
                        'keep': (noqa or module == '__future__'
                                 or alias.asname == alias.name),
                        'alias': alias.asname,
                        'movable': node in movable,
                        'line': node.lineno
                    })

            # Collect used names
            elif isinstance(node, ast.Name):
                used_names.add(node.id)
            elif isinstance(node, ast.Attribute):
                # Handle module.function calls
                if isinstance(node.value, ast.Name):
                    used_names.add(node.value.id)

        used_names |= _indirectly_used_names(tree, typing_names)

        # Find unused imports
        unused = []
        for imp in imports:
            name = imp['name']
            # Skip special imports
            if name.startswith('_') or name in ('*',):
                continue
            if not imp['keep'] and imp['binding'] not in used_names:
                unused.append(imp)

        return {
            'imports': imports,
            'unused': unused,
            'used_names': used_names
        }

    @staticmethod
    def _has_noqa(node: ast.stmt, source_lines: List[str]) -> bool:
        """True if any line of the statement is marked # noqa or # noqa: F401"""
        end = node.end_lineno or node.lineno
        return any(_NOQA.search(line) for line in source_lines[node.lineno - 1:end])

    def find_unused_in_directory(self, directory: str, recursive: bool = True) -> Dict[str, List]:
        """Find unused imports in directory

        Files and folders that could not be analyzed are left in
        self.scan_errors (path -> reason), and self.files_scanned counts the rest.
        """
        directory_path = Path(directory)
        results: Dict[str, List] = {}
        self.files_scanned = 0
        self.scan_errors = {}

        def on_error(e: OSError) -> None:
            self.scan_errors[str(e.filename or directory)] = e.strerror or str(e)

        def check(filepath: str) -> None:
            analysis = self.analyze_file(filepath)
            if 'error' in analysis:
                self.scan_errors[filepath] = analysis['error']
                return
            self.files_scanned += 1
            if analysis['unused']:
                results[filepath] = analysis['unused']

        # Bolt: Optimized scanning with directory pruning to avoid scanning virtualenvs, build artifacts, etc.
        if recursive:
            for root, dirs, files in os.walk(directory_path, onerror=on_error):
                # In-place modification of dirs to prune excluded directories immediately
                dirs[:] = [d for d in dirs if d not in self.exclude_dirs]
                for file in files:
                    if file.endswith('.py'):
                        check(os.path.join(root, file))
        else:
            # Bolt: Optimize non-recursive path using os.scandir which avoids glob overhead
            try:
                for entry in os.scandir(directory_path):
                    if entry.is_file() and entry.name.endswith('.py'):
                        check(entry.path)
            except OSError as e:
                on_error(e)

        return results

    def organize_imports(self, filepath: str) -> Tuple[List[Dict], List[Dict], List[Dict]]:
        """Organize the leading imports into stdlib, third-party, and local"""
        analysis = self.analyze_file(filepath)

        if 'error' in analysis:
            return [], [], []

        return self.group_imports(analysis['imports'], filepath)

    def group_imports(self, imports: List[Dict], filepath: str
                      ) -> Tuple[List[Dict], List[Dict], List[Dict]]:
        """Split analyze_file() imports into stdlib, third-party, and local.

        Imports that must stay where they are (see 'movable') are left out.
        """
        stdlib: List[Dict] = []
        third_party: List[Dict] = []
        local: List[Dict] = []
        stdlib_modules = _stdlib_modules()
        source_dirs = self._source_dirs(filepath)

        for imp in imports:
            if not imp['movable']:
                continue
            module = imp['module'].split('.')[0]

            if imp['module'].startswith('.'):
                local.append(imp)
            elif module in stdlib_modules:
                stdlib.append(imp)
            elif any(self._defines_module(folder, module) for folder in source_dirs):
                local.append(imp)
            else:
                third_party.append(imp)

        return stdlib, third_party, local

    @staticmethod
    def _source_dirs(filepath: str) -> List[Path]:
        """Directories the file's own project may import from: the file's
        directory and those above it, up to the project root"""
        folder = Path(filepath).resolve().parent
        folders = [folder]
        for candidate in (folder, *folder.parents):
            if candidate not in folders:
                folders.append(candidate)
            if any((candidate / marker).exists() for marker in _PROJECT_MARKERS):
                return [*folders, candidate / 'src']
        return [folder]

    @staticmethod
    def _defines_module(folder: Path, module: str) -> bool:
        """True if `import module` could be satisfied from this directory"""
        package = folder / module
        return (folder / f'{module}.py').is_file() or (
            package.is_dir() and any(package.glob('*.py')))

    @staticmethod
    def format_imports(imports: List[Dict]) -> List[str]:
        """Render imports as sorted statements, one per module, no duplicates"""
        plain = set()
        stars = set()
        names_by_module: Dict[str, Set[str]] = {}
        for imp in imports:
            name = imp['imported']
            if imp['alias']:
                name += f" as {imp['alias']}"
            if imp['type'] == 'import':
                plain.add(f"import {name}")
            elif name == '*':
                stars.add(imp['module'])
            else:
                names_by_module.setdefault(imp['module'], set()).add(name)

        lines = sorted(plain, key=str.lower)
        for module in sorted(stars | set(names_by_module), key=str.lower):
            if module in stars:
                lines.append(f"from {module} import *")
            if module in names_by_module:
                names = sorted(names_by_module[module], key=str.lower)
                line = f"from {module} import {', '.join(names)}"
                if len(line) > 79:
                    line = '\n'.join([f"from {module} import (",
                                      *(f"    {name}," for name in names), ")"])
                lines.append(line)
        return lines

def main():
    """Main function"""
    parser = argparse.ArgumentParser(
        description="ImportOptimizer - Python Import Optimizer",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Find unused imports in file
  %(prog)s unused script.py

  # Find unused in directory
  %(prog)s unused /path/to/project -r

  # Organize imports
  %(prog)s organize script.py

  # Check all Python files
  %(prog)s unused . -r
        """)

    parser.add_argument('--no-color', action='store_true', help='Disable colored output')
    parser.add_argument('-v', '--verbose', action='store_true', help='Verbose output')

    subparsers = parser.add_subparsers(dest='command')

    # Unused command
    unused_parser = subparsers.add_parser('unused', help='Find unused imports')
    unused_parser.add_argument('path', help='File or directory to analyze')
    unused_parser.add_argument('-r', '--recursive', action='store_true', help='Recursive')

    # Organize command
    organize_parser = subparsers.add_parser('organize', help='Show organized imports')
    organize_parser.add_argument('file', help='Python file to organize')

    # Version
    parser.add_argument('--version', action='version', version='%(prog)s 1.0.0')

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(1)

    try:
        analyzer = ImportAnalyzer(colors=not args.no_color, verbose=args.verbose)

        if args.command == 'unused':
            path = Path(args.path)

            if path.is_file():
                analysis = analyzer.analyze_file(str(path))
                if 'error' in analysis:
                    print(f"Error: {analysis['error']}", file=sys.stderr)
                    sys.exit(1)

                if analysis['unused']:
                    print(f"\n{analyzer._colorize('Unused imports:', Colors.BRIGHT_YELLOW + Colors.BOLD)}")
                    for imp in analysis['unused']:
                        line_info = analyzer._colorize(f"line {imp['line']}", Colors.DIM)
                        print(f"  {imp['name']} ({line_info})")
                else:
                    print(analyzer._colorize("✓ No unused imports found", Colors.GREEN))

            elif path.is_dir():
                results = analyzer.find_unused_in_directory(str(path), args.recursive)

                if results:
                    print(f"\n{analyzer._colorize(f'Found unused imports in {len(results)} file(s):', Colors.BRIGHT_YELLOW + Colors.BOLD)}\n")

                    for filepath, unused in results.items():
                        print(analyzer._colorize(filepath, Colors.CYAN))
                        for imp in unused:
                            line_info = analyzer._colorize(f"line {imp['line']}", Colors.DIM)
                            print(f"  - {imp['name']} ({line_info})")
                        print()
                elif analyzer.files_scanned:
                    print(analyzer._colorize("✓ No unused imports found", Colors.GREEN))
                elif not analyzer.scan_errors:
                    hint = "" if args.recursive else " (use -r to include subdirectories)"
                    print(f"No Python files found in {path}{hint}")

                for filepath, reason in analyzer.scan_errors.items():
                    print(f"Could not analyze {filepath}: {reason}", file=sys.stderr)
                if analyzer.scan_errors:
                    print(f"{len(analyzer.scan_errors)} file(s) could not be analyzed, "
                          f"{analyzer.files_scanned} checked")
                    if not analyzer.files_scanned:
                        sys.exit(1)

            else:
                print(f"Error: No such file or directory: {path}", file=sys.stderr)
                sys.exit(1)

        elif args.command == 'organize':
            analysis = analyzer.analyze_file(args.file)
            if 'error' in analysis:
                print(f"Error: {analysis['error']}", file=sys.stderr)
                sys.exit(1)

            imports = analysis['imports']
            stdlib, third_party, local = analyzer.group_imports(imports, args.file)
            future = [imp for imp in stdlib if imp['module'] == '__future__']
            stdlib = [imp for imp in stdlib if imp['module'] != '__future__']

            print(f"\n{analyzer._colorize('Organized Imports:', Colors.BRIGHT_CYAN + Colors.BOLD)}\n")

            for title, color, group in (
                ("# Future (must stay first)", Colors.GREEN, future),
                ("# Standard library", Colors.GREEN, stdlib),
                ("# Third-party", Colors.YELLOW, third_party),
                ("# Local", Colors.BLUE, local),
            ):
                if group:
                    print(analyzer._colorize(title, color))
                    print('\n'.join(analyzer.format_imports(group)))
                    print()

            fixed = [imp for imp in imports if not imp['movable']]
            if fixed:
                print(analyzer._colorize(
                    "# Leave in place (moving these could change what the code does)",
                    Colors.DIM))
                for imp in sorted(fixed, key=lambda x: x['line']):
                    print(f"#   line {imp['line']}: {analyzer.format_imports([imp])[0]}")

    except KeyboardInterrupt:
        print("\n\nCancelled by user", file=sys.stderr)
        sys.exit(130)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

if __name__ == '__main__':
    main()
