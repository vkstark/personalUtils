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
            with open(filepath, 'r', encoding='utf-8') as f:
                source = f.read()
        except Exception as e:
            return {'error': str(e)}

        try:
            tree = ast.parse(source, filepath)
        except SyntaxError as e:
            return {'error': f"Syntax error: {e}"}

        imports = []
        used_names = set()
        typing_names = {'list', 'dict', 'tuple', 'set', 'frozenset', 'type'}
        source_lines = source.split('\n')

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
                        'line': node.lineno
                    })

            elif isinstance(node, ast.ImportFrom):
                module = node.module or ''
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
        """Find unused imports in directory"""
        directory_path = Path(directory)
        results = {}

        # Bolt: Optimized scanning with directory pruning to avoid scanning virtualenvs, build artifacts, etc.
        if recursive:
            for root, dirs, files in os.walk(directory_path):
                # In-place modification of dirs to prune excluded directories immediately
                dirs[:] = [d for d in dirs if d not in self.exclude_dirs]
                for file in files:
                    if file.endswith('.py'):
                        filepath = os.path.join(root, file)
                        analysis = self.analyze_file(filepath)
                        if 'error' not in analysis and analysis.get('unused'):
                            results[filepath] = analysis['unused']
        else:
            # Bolt: Optimize non-recursive path using os.scandir which avoids glob overhead
            try:
                for entry in os.scandir(directory_path):
                    if entry.is_file() and entry.name.endswith('.py'):
                        filepath = entry.path
                        analysis = self.analyze_file(filepath)
                        if 'error' not in analysis and analysis.get('unused'):
                            results[filepath] = analysis['unused']
            except OSError as e:
                if self.verbose:
                    print(f"Error scanning directory {directory}: {e}", file=sys.stderr)

        return results

    def organize_imports(self, filepath: str) -> Tuple[List[str], List[str], List[str]]:
        """Organize imports into stdlib, third-party, and local"""
        analysis = self.analyze_file(filepath)

        if 'error' in analysis:
            return [], [], []

        stdlib = []
        third_party = []
        local = []

        # Common stdlib modules (simplified list)
        STDLIB_MODULES = {
            'os', 'sys', 're', 'json', 'time', 'datetime', 'collections',
            'itertools', 'functools', 'pathlib', 'typing', 'io', 'math',
            'random', 'string', 'copy', 'pickle', 'subprocess', 'shutil',
            'glob', 'fnmatch', 'argparse', 'logging', 'unittest', 'csv',
            'xml', 'html', 'http', 'urllib', 'hashlib', 'base64', 'tempfile'
        }

        for imp in analysis['imports']:
            module = imp['module'].split('.')[0]

            if module in STDLIB_MODULES:
                stdlib.append(imp)
            elif module.startswith('.'):
                local.append(imp)
            else:
                third_party.append(imp)

        return stdlib, third_party, local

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
                else:
                    print(analyzer._colorize("✓ No unused imports found", Colors.GREEN))

        elif args.command == 'organize':
            stdlib, third_party, local = analyzer.organize_imports(args.file)

            print(f"\n{analyzer._colorize('Organized Imports:', Colors.BRIGHT_CYAN + Colors.BOLD)}\n")

            if stdlib:
                print(analyzer._colorize("# Standard library", Colors.GREEN))
                for imp in sorted(stdlib, key=lambda x: x['module']):
                    if imp['type'] == 'import':
                        print(f"import {imp['module']}")
                    else:
                        print(f"from {imp['module']} import {imp['imported']}")
                print()

            if third_party:
                print(analyzer._colorize("# Third-party", Colors.YELLOW))
                for imp in sorted(third_party, key=lambda x: x['module']):
                    if imp['type'] == 'import':
                        print(f"import {imp['module']}")
                    else:
                        print(f"from {imp['module']} import {imp['imported']}")
                print()

            if local:
                print(analyzer._colorize("# Local", Colors.BLUE))
                for imp in sorted(local, key=lambda x: x['module']):
                    if imp['type'] == 'import':
                        print(f"import {imp['module']}")
                    else:
                        print(f"from {imp['module']} import {imp['imported']}")

    except KeyboardInterrupt:
        print("\n\nCancelled by user", file=sys.stderr)
        sys.exit(130)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

if __name__ == '__main__':
    main()
