#!/usr/bin/env python3
"""
Enhanced Python Code Analyzer
A comprehensive tool for analyzing Python codebases and generating documentation.

Author: Vishal Kumar
License: MIT
"""

import ast
import os
import sys
import argparse
import json
import re
import fnmatch
import tokenize
from collections import deque
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple, Union
from dataclasses import dataclass, asdict

# Never scanned below the given path; each matches one complete path component
DEFAULT_EXCLUDES = ('__pycache__', '.git', '.venv', 'venv', '*.pyc', '*.pyo')

# match statements only exist on Python 3.10+; isinstance(node, ()) is always False
_MATCH_CASE = getattr(ast, 'match_case', ())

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

@dataclass
class ParameterInfo:
    name: str
    type_annotation: Optional[str] = None
    default_value: Optional[str] = None
    is_vararg: bool = False
    is_kwarg: bool = False
    is_posonly: bool = False
    is_kwonly: bool = False

@dataclass
class FunctionInfo:
    name: str
    line_number: int
    parameters: List[ParameterInfo]
    return_type: Optional[str] = None
    decorators: Union[List[str], None] = None
    docstring: Optional[str] = None
    complexity: int = 0
    calls_made: Union[List[str], None] = None
    prints: Union[List[str], None] = None
    logs: Union[List[str], None] = None
    errors_handled: Union[List[str], None] = None
    is_async: bool = False
    is_property: bool = False
    is_staticmethod: bool = False
    is_classmethod: bool = False
    definition: Optional[str] = None
    end_line: Optional[int] = None

@dataclass
class ClassInfo:
    name: str
    line_number: int
    bases: List[str]
    methods: List[FunctionInfo]
    decorators: Union[List[str], None] = None
    docstring: Optional[str] = None
    properties: Union[List[str], None] = None

@dataclass
class ImportInfo:
    module: str
    names: List[str]
    aliases: Union[Dict[str, str], None] = None
    is_from_import: bool = False
    line_number: int = 0

@dataclass
class FileAnalysis:
    filepath: str
    lines_of_code: int
    imports: List[ImportInfo]
    functions: List[FunctionInfo]
    classes: List[ClassInfo]
    global_variables: List[str]
    constants: List[str]
    docstring: Optional[str] = None
    encoding: str = 'utf-8'
    syntax_errors: Union[List[str], None] = None
    complexity_score: int = 0

class PythonAnalyzer:
    """Enhanced Python code analyzer with comprehensive features"""
    
    def __init__(self, 
                 include_docstrings: bool = True,
                 include_complexity: bool = True,
                 include_calls: bool = True,
                 include_prints_logs: bool = True,
                 colors: bool = True,
                 detailed_output: bool = False,
                 include_function_definitions: bool = False):
        
        self.include_docstrings = include_docstrings
        self.include_complexity = include_complexity
        self.include_calls = include_calls
        self.include_prints_logs = include_prints_logs
        self.colors = colors and self._supports_color()
        self.detailed_output = detailed_output
        self.include_function_definitions = include_function_definitions
        
        # Statistics
        self.stats = {
            'files_analyzed': 0,
            'total_lines': 0,
            'total_functions': 0,
            'total_classes': 0,
            'total_imports': 0,
            'syntax_errors': 0,
            'avg_complexity': 0.0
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
    
    def _safe_unparse(self, node: ast.AST) -> str:
        """Safely unparse AST node with fallback"""
        if node is None:
            return None
        try:
            if hasattr(ast, 'unparse'):  # Python 3.9+
                return ast.unparse(node)
            else:
                # Fallback for older Python versions
                if isinstance(node, ast.Name):
                    return node.id
                elif isinstance(node, ast.Constant):
                    return repr(node.value)
                elif isinstance(node, ast.Attribute):
                    return f"{self._safe_unparse(node.value)}.{node.attr}"
                else:
                    return "<complex_expression>"
        except Exception:
            return "<unparseable>"

    @staticmethod
    def _source_segment(node: ast.AST, source_lines: List[str]) -> str:
        """Source text of a node. ast.get_source_segment re-splits the whole file on
        every call, which is quadratic in files with many prints/logs."""
        first, last = node.lineno - 1, node.end_lineno - 1
        # AST column offsets count UTF-8 bytes, not characters
        if first == last:
            return source_lines[first].encode('utf-8')[node.col_offset:node.end_col_offset].decode('utf-8')
        return '\n'.join(
            [source_lines[first].encode('utf-8')[node.col_offset:].decode('utf-8')]
            + source_lines[first + 1:last]
            + [source_lines[last].encode('utf-8')[:node.end_col_offset].decode('utf-8')]
        )

    @staticmethod
    def _walk_function_scope(func: Union[ast.FunctionDef, ast.AsyncFunctionDef]) -> Iterator[ast.AST]:
        """Breadth-first walk of a function body (like ast.walk) that does not enter
        nested functions: those get their own FunctionInfo, and only their decorators
        and defaults run as part of this function."""
        todo = deque(func.body)
        while todo:
            node = todo.popleft()
            yield node
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                todo.extend(node.decorator_list)
                todo.extend(node.args.defaults)
                todo.extend(default for default in node.args.kw_defaults if default)
            else:
                todo.extend(ast.iter_child_nodes(node))

    def _analyze_function_body(self, node: ast.AST, source_lines: List[str]) -> Tuple[int, List[str], List[str], List[str], List[str]]:
        """Single-pass traversal to calculate complexity, calls, prints, logs, and handled errors"""
        complexity = 1
        calls = []
        prints = []
        logs = []
        handled_exceptions = []

        for child in self._walk_function_scope(node):
            if isinstance(child, (ast.If, ast.While, ast.For, ast.AsyncFor, ast.IfExp)):
                complexity += 1
            elif isinstance(child, ast.comprehension):
                complexity += 1 + len(child.ifs)
            elif isinstance(child, _MATCH_CASE):
                # A bare "case _:" or "case name:" is the else branch, not a decision
                is_catch_all = (child.guard is None and isinstance(child.pattern, ast.MatchAs)
                                and child.pattern.pattern is None)
                if not is_catch_all:
                    complexity += 1
            elif isinstance(child, ast.ExceptHandler):
                complexity += 1
                if child.type:
                    if isinstance(child.type, ast.Name):
                        handled_exceptions.append(child.type.id)
                    elif isinstance(child.type, ast.Tuple):
                        for exc in child.type.elts:
                            if isinstance(exc, ast.Name):
                                handled_exceptions.append(exc.id)
                else:
                    handled_exceptions.append("Exception")
            elif isinstance(child, ast.BoolOp):
                complexity += len(child.values) - 1
            elif isinstance(child, ast.Call):
                if isinstance(child.func, ast.Name):
                    func_id = child.func.id
                    calls.append(func_id)
                    if func_id == 'print':
                        try:
                            segment = self._source_segment(child, source_lines)
                            if segment:
                                prints.append(segment)
                        except (TypeError, ValueError):
                            prints.append("print(...)")
                    elif func_id in ('log', 'logger', 'logging'):
                        try:
                            segment = self._source_segment(child, source_lines)
                            if segment:
                                logs.append(segment)
                        except (TypeError, ValueError):
                            logs.append("log(...)")
                elif isinstance(child.func, ast.Attribute):
                    attr_name = child.func.attr
                    try:
                        value_name = self._safe_unparse(child.func.value)
                        if value_name:
                            calls.append(f"{value_name}.{attr_name}")
                        else:
                            calls.append(f"*.{attr_name}")
                    except (AttributeError, TypeError, ValueError):
                        calls.append(f"*.{attr_name}")

                    if attr_name in ('debug', 'info', 'warning', 'error', 'critical'):
                        try:
                            segment = self._source_segment(child, source_lines)
                            if segment:
                                logs.append(segment)
                        except (TypeError, ValueError):
                            logs.append(f"*.{attr_name}(...)")

        return complexity, calls, prints, logs, handled_exceptions

    def _get_function_definition(self, node: Union[ast.FunctionDef, ast.AsyncFunctionDef], source_lines: List[str]) -> Union[str, None]:
        """Extract the function definition source code"""
        try:
            # Get the function definition including decorators
            start_line = node.lineno - 1
            
            # Check for decorators before the function
            if node.decorator_list:
                # Find the first decorator line
                for decorator in node.decorator_list:
                    if hasattr(decorator, 'lineno'):
                        start_line = min(start_line, decorator.lineno - 1)
            
            # Find the end of the function
            end_line = start_line
            if hasattr(node, 'end_lineno') and node.end_lineno is not None:
                end_line = node.end_lineno - 1
            else:
                # Fallback: find the next function/class or end of file
                for i in range(start_line + 1, len(source_lines)):
                    line = source_lines[i].strip()
                    if line and not line.startswith(' ') and not line.startswith('\t'):
                        if line.startswith(('def ', 'class ', 'async def ')):
                            end_line = i - 1
                            break
                else:
                    end_line = len(source_lines) - 1
            
            # Extract the lines
            func_lines = source_lines[start_line:end_line + 1]
            
            # Remove common indentation
            if func_lines:
                # Find minimum indentation (excluding empty lines)
                min_indent = float('inf')
                for line in func_lines:
                    if line.strip():
                        indent = len(line) - len(line.lstrip())
                        min_indent = min(min_indent, indent)
                
                # Remove the common indentation
                if min_indent != float('inf'):
                    func_lines = [line[min_indent:] if line.strip() else line for line in func_lines]
            
            return '\n'.join(func_lines)
        except Exception:
            return None
    
    def _analyze_function(self, node: Union[ast.FunctionDef, ast.AsyncFunctionDef], source_lines: List[str]) -> FunctionInfo:
        """Analyze a function definition"""
        # Extract parameters
        parameters = []
        
        # Positional-only and regular arguments (args.defaults covers both)
        num_posonly = len(node.args.posonlyargs)
        for i, arg in enumerate(node.args.posonlyargs + node.args.args):
            param = ParameterInfo(
                name=arg.arg,
                type_annotation=self._safe_unparse(arg.annotation) if arg.annotation else None,
                is_posonly=i < num_posonly
            )
            parameters.append(param)
        
        # Default values
        defaults = node.args.defaults
        if defaults:
            num_defaults = len(defaults)
            for i, default in enumerate(defaults):
                param_index = len(parameters) - num_defaults + i
                if param_index >= 0:
                    parameters[param_index].default_value = self._safe_unparse(default)
        
        # *args
        if node.args.vararg:
            param = ParameterInfo(
                name=f"*{node.args.vararg.arg}",
                type_annotation=self._safe_unparse(node.args.vararg.annotation) if node.args.vararg.annotation else None,
                is_vararg=True
            )
            parameters.append(param)
        
        # Keyword-only arguments (kw_defaults holds None for required ones)
        for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults):
            param = ParameterInfo(
                name=arg.arg,
                type_annotation=self._safe_unparse(arg.annotation) if arg.annotation else None,
                default_value=self._safe_unparse(default) if default else None,
                is_kwonly=True
            )
            parameters.append(param)
        
        # **kwargs
        if node.args.kwarg:
            param = ParameterInfo(
                name=f"**{node.args.kwarg.arg}",
                type_annotation=self._safe_unparse(node.args.kwarg.annotation) if node.args.kwarg.annotation else None,
                is_kwarg=True
            )
            parameters.append(param)
        
        # Extract decorators
        decorators = []
        for decorator in node.decorator_list:
            decorators.append(self._safe_unparse(decorator))
        
        # Determine function type
        is_property = any('property' in dec for dec in decorators)
        is_staticmethod = any('staticmethod' in dec for dec in decorators)
        is_classmethod = any('classmethod' in dec for dec in decorators)
        
        # Extract docstring
        docstring = None
        if (self.include_docstrings and node.body and 
            isinstance(node.body[0], ast.Expr) and 
            isinstance(node.body[0].value, ast.Constant) and 
            isinstance(node.body[0].value.value, str)):
            docstring = node.body[0].value.value
        
        # Single-pass traversal to collect all AST metadata
        comp, calls, prs, lgs, errs = self._analyze_function_body(node, source_lines)
        
        complexity = comp if self.include_complexity else 0
        calls_made = calls if self.include_calls else []
        prints, logs = (prs, lgs) if self.include_prints_logs else ([], [])
        errors_handled = errs
        
        # Extract function definition if needed
        definition = None
        if self.include_function_definitions:
            definition = self._get_function_definition(node, source_lines)
        
        return FunctionInfo(
            name=node.name,
            line_number=node.lineno,
            parameters=parameters,
            return_type=self._safe_unparse(node.returns) if node.returns else None,
            decorators=decorators,
            docstring=docstring,
            complexity=complexity,
            calls_made=calls_made,
            prints=prints,
            logs=logs,
            errors_handled=errors_handled,
            is_async=isinstance(node, ast.AsyncFunctionDef),
            is_property=is_property,
            is_staticmethod=is_staticmethod,
            is_classmethod=is_classmethod,
            definition=definition,
            end_line=node.end_lineno if hasattr(node, 'end_lineno') else None
        )
    
    def _analyze_class(self, node: ast.ClassDef, source_lines: List[str]) -> ClassInfo:
        """Analyze a class definition"""
        # Extract base classes
        bases = []
        for base in node.bases:
            bases.append(self._safe_unparse(base))
        
        # Extract decorators
        decorators = []
        for decorator in node.decorator_list:
            decorators.append(self._safe_unparse(decorator))
        
        # Extract docstring
        docstring = None
        if (self.include_docstrings and node.body and 
            isinstance(node.body[0], ast.Expr) and 
            isinstance(node.body[0].value, ast.Constant) and 
            isinstance(node.body[0].value.value, str)):
            docstring = node.body[0].value.value
        
        # Extract methods
        methods = []
        properties = []
        
        for item in node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                method_info = self._analyze_function(item, source_lines)
                methods.append(method_info)
                
                if method_info.is_property:
                    properties.append(method_info.name)
        
        return ClassInfo(
            name=node.name,
            line_number=node.lineno,
            bases=bases,
            methods=methods,
            decorators=decorators,
            docstring=docstring,
            properties=properties
        )
    
    @staticmethod
    def _read_source(filepath: str) -> Tuple[str, str]:
        """Decode a file the way Python does: BOM first, then the PEP 263 declaration"""
        try:
            with tokenize.open(filepath) as file:
                encoding = 'latin-1' if file.encoding == 'iso-8859-1' else file.encoding
                return file.read(), encoding
        except (SyntaxError, LookupError, UnicodeError):
            # Unknown, wrong or missing declaration
            with open(filepath, 'r', encoding='utf-8') as file:
                return file.read(), 'utf-8'

    @staticmethod
    def _module_level_names(tree: ast.Module) -> Iterator[str]:
        """Names assigned at module scope, including in top-level if/try/with/for blocks"""
        todo = deque(tree.body)
        while todo:
            node = todo.popleft()
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, ast.AnnAssign) and node.value:
                targets = [node.target]
            else:
                # Functions and classes are scopes of their own
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    todo.extend(ast.iter_child_nodes(node))
                continue
            for target in targets:
                # Tuples nest; "obj.attr = ..." only loads obj, so it is not a new name
                for item in ast.walk(target):
                    if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store):
                        yield item.id

    def analyze_file(self, filepath: str) -> FileAnalysis:
        """Analyze a single Python file"""
        try:
            source, encoding = self._read_source(filepath)
        except UnicodeDecodeError:
            try:
                with open(filepath, 'r', encoding='latin-1') as file:
                    source = file.read()
                encoding = 'latin-1'
            except Exception as e:
                return FileAnalysis(
                    filepath=filepath,
                    lines_of_code=0,
                    imports=[],
                    functions=[],
                    classes=[],
                    global_variables=[],
                    constants=[],
                    syntax_errors=[f"Encoding error: {str(e)}"]
                )
        except OSError as e:
            # Unreadable file (broken symlink, permissions, ...): degrade to a
            # per-file error instead of aborting the whole analysis
            return FileAnalysis(
                filepath=filepath,
                lines_of_code=0,
                imports=[],
                functions=[],
                classes=[],
                global_variables=[],
                constants=[],
                syntax_errors=[f"Read error: {str(e)}"]
            )
        
        source_lines = source.split('\n')
        lines_of_code = len([line for line in source_lines if line.strip() and not line.strip().startswith('#')])
        
        try:
            tree = ast.parse(source, filename=filepath)
        except SyntaxError as e:
            return FileAnalysis(
                filepath=filepath,
                lines_of_code=lines_of_code,
                imports=[],
                functions=[],
                classes=[],
                global_variables=[],
                constants=[],
                encoding=encoding,
                syntax_errors=[f"Syntax error at line {e.lineno}: {e.msg}"]
            )
        
        imports = []
        functions = []
        classes = []
        global_variables = []
        constants = []
        docstring = None
        
        # Extract module docstring
        if (self.include_docstrings and tree.body and 
            isinstance(tree.body[0], ast.Expr) and 
            isinstance(tree.body[0].value, ast.Constant) and 
            isinstance(tree.body[0].value.value, str)):
            docstring = tree.body[0].value.value

        # Collect all class methods beforehand for O(1) membership lookup
        class_methods = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        class_methods.add(item)
        
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    import_info = ImportInfo(
                        module=alias.name,
                        names=[alias.name],
                        aliases={alias.name: alias.asname} if alias.asname else {},
                        line_number=node.lineno
                    )
                    imports.append(import_info)
            
            elif isinstance(node, ast.ImportFrom):
                module = '.' * node.level + (node.module or '')
                names = [alias.name for alias in node.names]
                aliases = {alias.name: alias.asname for alias in node.names if alias.asname}
                
                import_info = ImportInfo(
                    module=module,
                    names=names,
                    aliases=aliases,
                    is_from_import=True,
                    line_number=node.lineno
                )
                imports.append(import_info)
            
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                # Only analyze top-level functions (not methods)
                # Check if this function is not inside a class
                if node not in class_methods:
                    try:
                        func_info = self._analyze_function(node, source_lines)
                        functions.append(func_info)
                    except Exception as e:
                        # Skip problematic functions but continue analysis
                        print(f"Warning: Could not analyze function '{node.name}': {e}", file=sys.stderr)
            
            elif isinstance(node, ast.ClassDef):
                try:
                    class_info = self._analyze_class(node, source_lines)
                    classes.append(class_info)
                except Exception as e:
                    # Skip problematic classes but continue analysis
                    print(f"Warning: Could not analyze class '{node.name}': {e}", file=sys.stderr)
        
        # Extract global variables and constants
        for name in self._module_level_names(tree):
            if name.isupper():
                constants.append(name)
            else:
                global_variables.append(name)
        
        # Calculate complexity score
        complexity_score = sum(func.complexity for func in functions)
        for cls in classes:
            complexity_score += sum(method.complexity for method in cls.methods)
        
        return FileAnalysis(
            filepath=filepath,
            lines_of_code=lines_of_code,
            imports=imports,
            functions=functions,
            classes=classes,
            global_variables=global_variables,
            constants=constants,
            docstring=docstring,
            encoding=encoding,
            complexity_score=complexity_score
        )
    
    @staticmethod
    def _average_complexity(analyses: List[FileAnalysis]) -> float:
        """Mean complexity over all functions and methods"""
        total = sum(analysis.complexity_score for analysis in analyses)
        count = sum(len(analysis.functions) + sum(len(cls.methods) for cls in analysis.classes)
                    for analysis in analyses)
        return total / max(count, 1)
    
    def analyze_directory(self, directory: Union[str, Path], pattern: str = "*.py", 
                         exclude_patterns: Union[List[str], None] = None) -> Dict[str, FileAnalysis]:
        """Analyze all Python files in a directory.

        exclude_patterns are applied in addition to DEFAULT_EXCLUDES.
        """
        directory = Path(directory)
        results = {}
        
        root_prefix = os.path.join(str(directory), '')
        
        def matches(text: str, pattern: str) -> bool:
            """Glob match if the pattern contains * or ?, substring match otherwise"""
            if '*' in pattern or '?' in pattern:
                return fnmatch.fnmatch(text, pattern)
            return pattern in text
        
        def should_exclude(file_path: Path) -> bool:
            """Check if file should be excluded based on patterns"""
            file_name = file_path.name
            if any(fnmatch.fnmatch(file_name, default) for default in DEFAULT_EXCLUDES):
                return True
            
            # Match below the scanned directory only: where the project itself
            # lives must not decide what gets analyzed
            full_path = str(file_path)
            rel_path = './' + file_path.relative_to(directory).as_posix()
            for pattern in exclude_patterns or []:
                if matches(file_name, pattern) or matches(rel_path, pattern):
                    return True
                # Patterns spelled with the scanned directory, e.g. "proj/build"
                if matches(full_path, pattern) and not matches(root_prefix, pattern):
                    return True
            return False
        
        for root, dirs, files in os.walk(directory):
            # Prune excluded directories in-place to avoid traversing them
            dirs[:] = [d for d in dirs if not should_exclude(Path(root) / d)]
            
            for file in files:
                if fnmatch.fnmatch(file, pattern):
                    file_path = Path(root) / file
                    if should_exclude(file_path):
                        continue

                    # os.walk yields broken symlinks among files; skip anything
                    # that isn't a real file so one dangling link can't abort the scan
                    if not file_path.is_file():
                        continue

                    analysis = self.analyze_file(str(file_path))
                    results[str(file_path)] = analysis

                    # Update statistics
                    self.stats['files_analyzed'] += 1
                    self.stats['total_lines'] += analysis.lines_of_code
                    self.stats['total_functions'] += len(analysis.functions)
                    self.stats['total_classes'] += len(analysis.classes)
                    self.stats['total_imports'] += len(analysis.imports)

                    if analysis.syntax_errors:
                        self.stats['syntax_errors'] += 1
        
        # Calculate average complexity
        self.stats['avg_complexity'] = self._average_complexity(list(results.values()))
        
        return results
    
    def _format_header(self, text: str, level: int = 1) -> str:
        """Format section headers with colors and borders"""
        colors = [
            Colors.BRIGHT_CYAN + Colors.BOLD,
            Colors.BRIGHT_YELLOW + Colors.BOLD,
            Colors.BRIGHT_GREEN + Colors.BOLD,
            Colors.BRIGHT_MAGENTA + Colors.BOLD
        ]
        
        color = colors[min(level - 1, len(colors) - 1)]
        
        if level == 1:
            border = "═" * len(text)
            return f"\n{self._colorize(border, color)}\n{self._colorize(text, color)}\n{self._colorize(border, color)}\n"
        elif level == 2:
            border = "─" * len(text)
            return f"\n{self._colorize(text, color)}\n{self._colorize(border, color)}\n"
        else:
            return f"\n{self._colorize('▶ ' + text, color)}\n"
    
    def _format_box(self, content: str, title: str = "") -> str:
        """Format content in a box"""
        lines = content.split('\n')
        max_width = max(len(line) for line in lines) if lines else 0
        
        if title:
            max_width = max(max_width, len(title) + 4)
        
        box_width = max_width + 4
        
        result = []
        
        # Top border
        if title:
            title_line = f"┌─ {title} " + "─" * (box_width - len(title) - 4) + "┐"
            result.append(self._colorize(title_line, Colors.CYAN))
        else:
            result.append(self._colorize("┌" + "─" * (box_width - 2) + "┐", Colors.CYAN))
        
        # Content
        for line in lines:
            result.append(self._colorize("│", Colors.CYAN) + f" {line:<{max_width}} " + self._colorize("│", Colors.CYAN))
        
        # Bottom border
        result.append(self._colorize("└" + "─" * (box_width - 2) + "┘", Colors.CYAN))
        
        return "\n".join(result)
    
    def _format_method_details(self, method: FunctionInfo, indent: str = "  │    ") -> List[str]:
        """Format detailed method information including docstring, parameters, etc."""
        details = []
        
        # Docstring
        if method.docstring and self.include_docstrings:
            doc_preview = method.docstring.split('\n')[0][:80]  # First line, max 80 chars
            if len(method.docstring) > 80 or '\n' in method.docstring:
                doc_preview += "..."
            details.append(f"{indent}📖 {self._colorize(doc_preview, Colors.DIM)}")
        
        # Decorators (excluding property/staticmethod/classmethod as they're shown in the method type)
        other_decorators = []
        if method.decorators:
            for dec in method.decorators:
                if dec not in ['property', 'staticmethod', 'classmethod', '@property', '@staticmethod', '@classmethod']:
                    other_decorators.append(dec)
        if other_decorators:
            details.append(f"{indent}🎨 Decorators: {self._colorize(', '.join(other_decorators), Colors.YELLOW)}")
        
        # Detailed parameters (only in detailed mode)
        if self.detailed_output and method.parameters:
            param_details = self._format_parameters(method.parameters)
            details.append(f"{indent}📝 Parameters: {self._colorize(', '.join(param_details), Colors.DIM)}")
        
        # Return type (if not already shown in main line)
        if self.detailed_output and method.return_type:
            details.append(f"{indent}🔄 Returns: {self._colorize(method.return_type, Colors.GREEN)}")
        
        # Complexity (if high)
        if self.include_complexity and method.complexity > 5:
            details.append(f"{indent}⚠️  High Complexity: {self._colorize(str(method.complexity), Colors.YELLOW)}")
        
        # Prints and logs
        if self.include_prints_logs:
            if method.prints:
                details.append(f"{indent}🖨️  Prints: {len(method.prints)} statement(s)")
            if method.logs:
                details.append(f"{indent}📋 Logs: {len(method.logs)} statement(s)")
        
        # Error handling
        if method.errors_handled:
            details.append(f"{indent}🛡️  Handles: {self._colorize(', '.join(method.errors_handled), Colors.YELLOW)}")
        
        # Function definition (if enabled)
        if self.include_function_definitions and method.definition:
            details.append(f"{indent}{self._colorize('📄 Definition:', Colors.BRIGHT_BLUE)}")
            # Indent the definition
            for line in method.definition.split('\n')[:10]:  # Show first 10 lines
                details.append(f"{indent}  {self._colorize(line, Colors.DIM)}")
            if len(method.definition.split('\n')) > 10:
                details.append(f"{indent}  {self._colorize('... (truncated)', Colors.DIM)}")
        
        return details

    def _format_parameter_string(self, param: ParameterInfo) -> str:
        """Format a parameter with type and default value"""
        param_str = param.name
        if param.type_annotation:
            param_str += f": {param.type_annotation}"
        if param.default_value:
            param_str += f" = {param.default_value}"
        return param_str
    
    def _format_parameters(self, params: List[ParameterInfo]) -> List[str]:
        """Format a parameter list, adding the bare "/" and "*" markers where needed"""
        parts = []
        for i, param in enumerate(params):
            if param.is_kwonly and not (i and (params[i - 1].is_kwonly or params[i - 1].is_vararg)):
                parts.append('*')
            parts.append(self._format_parameter_string(param))
            if param.is_posonly and not (i + 1 < len(params) and params[i + 1].is_posonly):
                parts.append('/')
        return parts
    
    def format_analysis(self, results: Dict[str, FileAnalysis], 
                       output_format: str = 'terminal') -> str:
        """Format analysis results for display"""
        if output_format == 'json':
            return self._format_json(results)
        elif output_format == 'markdown':
            return self._format_markdown(results)
        else:
            return self._format_terminal(results)
    
    def _format_terminal(self, results: Dict[str, FileAnalysis]) -> str:
        """Format results for terminal display"""
        output = []
        
        # Header
        title = "🐍 Python Code Analysis Report"
        output.append(self._format_header(title, 1))
        
        # Statistics
        stats_content = f"""Files Analyzed: {self.stats['files_analyzed']}
Total Lines of Code: {self.stats['total_lines']}
Total Functions: {self.stats['total_functions']}
Total Classes: {self.stats['total_classes']}
Total Imports: {self.stats['total_imports']}
Average Complexity: {self.stats['avg_complexity']:.2f}
Syntax Errors: {self.stats['syntax_errors']}"""
        
        output.append(self._format_box(stats_content, "📊 Project Statistics"))
        
        # File-by-file analysis
        for filepath, analysis in results.items():
            output.append(self._format_header(f"📄 {os.path.basename(filepath)}", 2))
            output.append(f"📁 Path: {self._colorize(filepath, Colors.DIM)}")
            output.append(f"📏 Lines of Code: {self._colorize(str(analysis.lines_of_code), Colors.YELLOW)}")
            
            if analysis.syntax_errors:
                output.append(f"\n{self._colorize('❌ SYNTAX ERRORS:', Colors.BRIGHT_RED + Colors.BOLD)}")
                for error in analysis.syntax_errors:
                    output.append(f"  • {self._colorize(error, Colors.RED)}")
                continue
            
            # Module docstring
            if analysis.docstring:
                doc_preview = analysis.docstring[:100] + "..." if len(analysis.docstring) > 100 else analysis.docstring
                output.append(f"\n{self._colorize('📖 Module Description:', Colors.BRIGHT_BLUE)}")
                output.append(f"  {self._colorize(doc_preview, Colors.BLUE)}")
            
            # Imports
            if analysis.imports:
                output.append(f"\n{self._colorize('📦 IMPORTS', Colors.BRIGHT_GREEN + Colors.BOLD)}")
                for imp in analysis.imports:
                    if imp.is_from_import:
                        names_str = ", ".join(imp.names[:3])
                        if len(imp.names) > 3:
                            names_str += f" ... (+{len(imp.names) - 3} more)"
                        output.append(f"  ├─ from {self._colorize(imp.module, Colors.GREEN)} import {self._colorize(names_str, Colors.CYAN)}")
                    else:
                        output.append(f"  ├─ import {self._colorize(imp.module, Colors.GREEN)}")
            
            # Global variables and constants
            if analysis.global_variables or analysis.constants:
                output.append(f"\n{self._colorize('🌐 GLOBAL SCOPE', Colors.BRIGHT_YELLOW + Colors.BOLD)}")
                if analysis.constants:
                    const_str = ", ".join(analysis.constants[:5])
                    if len(analysis.constants) > 5:
                        const_str += f" ... (+{len(analysis.constants) - 5} more)"
                    output.append(f"  ├─ Constants: {self._colorize(const_str, Colors.YELLOW)}")
                if analysis.global_variables:
                    var_str = ", ".join(analysis.global_variables[:5])
                    if len(analysis.global_variables) > 5:
                        var_str += f" ... (+{len(analysis.global_variables) - 5} more)"
                    output.append(f"  ├─ Variables: {self._colorize(var_str, Colors.YELLOW)}")
            
            # Classes
            if analysis.classes:
                output.append(f"\n{self._colorize('🏛️  CLASSES', Colors.BRIGHT_MAGENTA + Colors.BOLD)}")
                for cls in analysis.classes:
                    inheritance = f"({', '.join(cls.bases)})" if cls.bases else ""
                    complexity_info = f" [Complexity: {sum(m.complexity for m in cls.methods)}]" if self.include_complexity else ""
                    output.append(f"  ├─ {self._colorize(cls.name, Colors.MAGENTA + Colors.BOLD)}{inheritance}{complexity_info}")
                    
                    if cls.docstring and self.detailed_output:
                        doc_preview = cls.docstring[:80] + "..." if len(cls.docstring) > 80 else cls.docstring
                        output.append(f"  │  📖 {self._colorize(doc_preview, Colors.DIM)}")
                    
                    # Methods
                    if cls.methods:
                        for i, method in enumerate(cls.methods):
                            is_last = i == len(cls.methods) - 1
                            connector = "└─" if is_last else "├─"
                            
                            method_type = ""
                            if method.is_property:
                                method_type = self._colorize("@property ", Colors.CYAN)
                            elif method.is_staticmethod:
                                method_type = self._colorize("@staticmethod ", Colors.CYAN)
                            elif method.is_classmethod:
                                method_type = self._colorize("@classmethod ", Colors.CYAN)
                            
                            # Format parameters
                            param_strs = self._format_parameters(method.parameters)
                            params_display = f"({', '.join(param_strs)})" if param_strs else "()"
                            
                            # Return type and complexity
                            return_info = f" -> {method.return_type}" if method.return_type else ""
                            complexity_info = f" [C:{method.complexity}]" if self.include_complexity and method.complexity > 1 else ""
                            
                            output.append(f"  │  {connector} {method_type}{self._colorize(method.name, Colors.CYAN)}{params_display}{return_info}{complexity_info}")
                            
                            # ADD THIS PART - Method details similar to functions
                            if self.detailed_output or self.include_function_definitions:
                                indent = "  │  │  " if not is_last else "  │     "
                                
                                # Docstring
                                if method.docstring:
                                    doc_preview = method.docstring[:80] + "..." if len(method.docstring) > 80 else method.docstring
                                    doc_preview = doc_preview.replace('\n', ' ')
                                    output.append(f"{indent}📖 {self._colorize(doc_preview, Colors.DIM)}")
                                
                                # Decorators
                                if method.decorators and len([d for d in method.decorators if d not in ['property', 'staticmethod', 'classmethod']]) > 0:
                                    other_decorators = [d for d in method.decorators if d not in ['property', 'staticmethod', 'classmethod']]
                                    output.append(f"{indent}🎨 Decorators: {self._colorize(', '.join(other_decorators), Colors.YELLOW)}")
                                
                                # Prints and logs
                                if method.prints:
                                    output.append(f"{indent}🖨️  Prints: {len(method.prints)} statement(s)")
                                if method.logs:
                                    output.append(f"{indent}📋 Logs: {len(method.logs)} statement(s)")
                                
                                # Error handling
                                if method.errors_handled:
                                    output.append(f"{indent}🛡️  Handles: {self._colorize(', '.join(method.errors_handled), Colors.YELLOW)}")
                                
                                # Function definition
                                if self.include_function_definitions and method.definition:
                                    output.append(f"{indent}{self._colorize('📄 Definition:', Colors.BRIGHT_BLUE)}")
                                    # Show first few lines of the definition
                                    for line in method.definition.split('\n')[:5]:
                                        output.append(f"{indent}  {self._colorize(line, Colors.DIM)}")
                                    if len(method.definition.split('\n')) > 5:
                                        output.append(f"{indent}  {self._colorize('...', Colors.DIM)}")
            
            # Functions
            if analysis.functions:
                output.append(f"\n{self._colorize('⚡ FUNCTIONS', Colors.BRIGHT_CYAN + Colors.BOLD)}")
                for func in analysis.functions:
                    async_info = self._colorize("async ", Colors.YELLOW) if func.is_async else ""
                    
                    # Format parameters
                    param_strs = self._format_parameters(func.parameters)
                    params_display = f"({', '.join(param_strs)})" if param_strs else "()"
                    
                    # Return type and complexity
                    return_info = f" -> {func.return_type}" if func.return_type else ""
                    complexity_info = f" [C:{func.complexity}]" if self.include_complexity and func.complexity > 1 else ""
                    
                    output.append(f"  ├─ {async_info}{self._colorize(func.name, Colors.CYAN + Colors.BOLD)}{params_display}{return_info}{complexity_info}")
                    
                    if self.detailed_output or self.include_function_definitions:
                        # Docstring
                        if func.docstring:
                            doc_preview = func.docstring[:80] + "..." if len(func.docstring) > 80 else func.docstring
                            doc_preview = doc_preview.replace('\n', ' ')
                            output.append(f"  │  📖 {self._colorize(doc_preview, Colors.DIM)}")
                        
                        # Decorators
                        if func.decorators:
                            output.append(f"  │  🎨 Decorators: {self._colorize(', '.join(func.decorators), Colors.YELLOW)}")
                        
                        # Prints and logs
                        if func.prints:
                            output.append(f"  │  🖨️  Prints: {len(func.prints)} statement(s)")
                        if func.logs:
                            output.append(f"  │  📋 Logs: {len(func.logs)} statement(s)")
                        
                        # Error handling
                        if func.errors_handled:
                            output.append(f"  │  🛡️  Handles: {self._colorize(', '.join(func.errors_handled), Colors.YELLOW)}")
                        
                        # Function definition
                        if self.include_function_definitions and func.definition:
                            output.append(f"  │  {self._colorize('📄 Definition:', Colors.BRIGHT_BLUE)}")
                            # Indent the definition
                            for line in func.definition.split('\n'):
                                output.append(f"  │    {self._colorize(line, Colors.DIM)}")
        
        return "\n".join(output)
    
    def _format_json(self, results: Dict[str, FileAnalysis]) -> str:
        """Format results as JSON"""
        json_data = {
            'statistics': self.stats,
            'files': {}
        }
        
        for filepath, analysis in results.items():
            json_data['files'][filepath] = asdict(analysis)
        
        return json.dumps(json_data, indent=2, default=str)
    
    def _format_markdown(self, results: Dict[str, FileAnalysis]) -> str:
        """Format results as Markdown"""
        output = []

        # Header
        output.append("# 🐍 Python Code Analysis Report\n")

        # Statistics
        output.append("## 📊 Project Statistics\n")
        output.append(f"- **Files Analyzed:** {self.stats['files_analyzed']}")
        output.append(f"- **Total Lines of Code:** {self.stats['total_lines']}")
        output.append(f"- **Total Functions:** {self.stats['total_functions']}")
        output.append(f"- **Total Classes:** {self.stats['total_classes']}")
        output.append(f"- **Total Imports:** {self.stats['total_imports']}")
        output.append(f"- **Average Complexity:** {self.stats['avg_complexity']:.2f}")
        output.append(f"- **Syntax Errors:** {self.stats['syntax_errors']}\n")

        # Files
        for filepath, analysis in results.items():
            filename = os.path.basename(filepath)
            output.append(f"## 📄 {filename}\n")
            output.append(f"**Path:** `{filepath}`  ")
            output.append(f"**Lines of Code:** {analysis.lines_of_code}  ")

            if analysis.syntax_errors:
                output.append("\n❌ **SYNTAX ERRORS:**\n")
                for error in analysis.syntax_errors:
                    output.append(f"- {error}")
                continue

            # Module docstring
            if analysis.docstring:
                output.append(f"\n**Description:** {analysis.docstring}\n")

            # Imports
            if analysis.imports:
                output.append("### 📦 Imports\n")
                for imp in analysis.imports:
                    if imp.is_from_import:
                        output.append(f"- `from {imp.module} import {', '.join(imp.names)}`")
                    else:
                        output.append(f"- `import {imp.module}`")
                output.append("")

            # Classes
            if analysis.classes:
                output.append("### 🏛️ Classes\n")
                for cls in analysis.classes:
                    inheritance = f" (inherits from {', '.join(cls.bases)})" if cls.bases else ""
                    output.append(f"#### `{cls.name}`{inheritance}\n")

                    if cls.docstring:
                        output.append(f"{cls.docstring}\n")

                    if cls.methods:
                        output.append("**Methods:**\n")
                        for method in cls.methods:
                            # Determine decorator prefix
                            method_type = ""
                            if method.is_property:
                                method_type = "@property "
                            elif method.is_staticmethod:
                                method_type = "@staticmethod "
                            elif method.is_classmethod:
                                method_type = "@classmethod "

                            # Format parameters
                            param_strs = self._format_parameters(method.parameters)
                            params_display = f"({', '.join(param_strs)})" if param_strs else "()"

                            # Return type and complexity
                            return_info = f" -> {method.return_type}" if method.return_type else ""
                            complexity_info = (
                                f" [C:{method.complexity}]"
                                if self.include_complexity and method.complexity > 1
                                else ""
                            )

                            # Method signature
                            output.append(
                                f"- `{method_type}{method.name}{params_display}{return_info}{complexity_info}`"
                            )

                            # Detailed method info
                            if self.detailed_output or self.include_function_definitions:
                                # Docstring preview
                                if method.docstring:
                                    doc_preview = method.docstring[:80] + "..." if len(method.docstring) > 80 else method.docstring
                                    doc_preview = doc_preview.replace("\n", " ")
                                    output.append(f"    - 📖 *{doc_preview}*")

                                # Other decorators
                                other_decorators = [
                                    d for d in (method.decorators or [])
                                    if d not in ["property", "staticmethod", "classmethod"]
                                ]
                                if other_decorators:
                                    output.append(f"    - 🎨 **Decorators:** `{', '.join(other_decorators)}`")

                                # Prints and logs
                                if method.prints:
                                    output.append(f"    - 🖨️ **Prints:** {len(method.prints)} statement(s)")
                                if method.logs:
                                    output.append(f"    - 📋 **Logs:** {len(method.logs)} statement(s)")

                                # Error handling
                                if method.errors_handled:
                                    output.append(
                                        f"    - 🛡️ **Handles Errors:** `{', '.join(method.errors_handled)}`"
                                    )

                                # Function definition excerpt
                                if self.include_function_definitions and method.definition:
                                    output.append("    - 📄 **Definition:**")
                                    output.append("```python")
                                    for line in method.definition.split("\n")[:5]:
                                        output.append(f"{line}")
                                    if len(method.definition.split("\n")) > 5:
                                        output.append("...")
                                    output.append("```\n")
                        output.append("")

            # Functions
            if analysis.functions:
                output.append("### ⚡ Functions\n")
                for func in analysis.functions:
                    # Format parameters
                    param_strs = self._format_parameters(func.parameters)
                    params_display = ", ".join(param_strs) if param_strs else ""

                    return_info = f" -> {func.return_type}" if func.return_type else ""
                    output.append(f"#### `{func.name}({params_display}){return_info}`\n")

                    if func.docstring:
                        output.append(f"{func.docstring}\n")

                    if self.include_complexity and func.complexity > 1:
                        output.append(f"**Complexity:** {func.complexity}\n")

                    if self.include_function_definitions and func.definition:
                        output.append("**Definition:**\n")
                        output.append("```python")
                        output.append(func.definition)
                        output.append("```\n")

        return "\n".join(output)


def main():
    """Main function with command line interface"""
    parser = argparse.ArgumentParser(
        description="Enhanced Python Code Analyzer - Comprehensive codebase analysis",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s                          # Analyze current directory
  %(prog)s /path/to/project         # Analyze specific directory
  %(prog)s -d                       # Detailed output
  %(prog)s --format json -o report.json    # JSON output to file
  %(prog)s --format markdown -o README.md  # Markdown documentation
  %(prog)s --exclude "test_*" --exclude "migrations"  # Exclude test files and migrations
  %(prog)s --function-definitions    # Include full function definitions
        """)
    
    parser.add_argument('path', nargs='?', default='.',
                       help='Directory or file path to analyze (default: current directory)')
    
    # Analysis options
    parser.add_argument('-d', '--detailed', action='store_true',
                       help='Show detailed information (parameters, docstrings, etc.)')
    parser.add_argument('--no-docstrings', action='store_true',
                       help='Exclude docstring analysis')
    parser.add_argument('--no-complexity', action='store_true',
                       help='Exclude complexity calculation')
    parser.add_argument('--no-calls', action='store_true',
                       help='Exclude function call analysis')
    parser.add_argument('--no-prints-logs', action='store_true',
                       help='Exclude print/log statement analysis')
    parser.add_argument('--no-color', action='store_true',
                       help='Disable colored output')
    parser.add_argument('--function-definitions', action='store_true',
                       help='Include full function definitions in output')
    
    # Filtering options
    parser.add_argument('--pattern', default='*.py', metavar='PATTERN',
                       help='File pattern to match (default: *.py)')
    parser.add_argument('--exclude', action='append', metavar='PATTERN',
                       help='Exclude files matching pattern, on top of .git, venv, .venv and '
                            '__pycache__ (can be used multiple times)')
    
    # Output options
    parser.add_argument('--format', choices=['terminal', 'json', 'markdown'],
                       default='terminal', help='Output format (default: terminal)')
    parser.add_argument('-o', '--output', metavar='FILE',
                       help='Save output to file')
    parser.add_argument('--stats-only', action='store_true',
                       help='Show only statistics summary')
    
    # Version
    parser.add_argument('--version', action='version', version='%(prog)s 2.0.0')
    
    args = parser.parse_args()
    
    # Escape what the console encoding can't represent (emoji on cp1252 or ASCII)
    # rather than losing the whole report to a UnicodeEncodeError
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(errors='backslashreplace')
    
    # Progress messages must not end up inside a machine-readable report on stdout
    status = sys.stdout if args.format == 'terminal' else sys.stderr
    
    try:
        # Create analyzer
        analyzer = PythonAnalyzer(
            include_docstrings=not args.no_docstrings,
            include_complexity=not args.no_complexity,
            include_calls=not args.no_calls,
            include_prints_logs=not args.no_prints_logs,
            colors=not args.no_color,
            detailed_output=args.detailed,
            include_function_definitions=args.function_definitions
        )
        
        # Debug: Print what we're analyzing
        if args.path != '.':
            print(f"Analyzing: {args.path}", file=status)
        
        # Analyze
        path = Path(args.path)
        if not path.exists():
            print(f"Error: Path '{path}' does not exist.", file=sys.stderr)
            sys.exit(1)
            
        if path.is_file():
            # Single file analysis
            if not str(path).endswith('.py'):
                print(f"Error: '{path}' is not a Python file.", file=sys.stderr)
                sys.exit(1)
                
            analysis = analyzer.analyze_file(str(path))
            results = {str(path): analysis}
            
            # Update stats manually for single file
            analyzer.stats['files_analyzed'] = 1
            analyzer.stats['total_lines'] = analysis.lines_of_code
            analyzer.stats['total_functions'] = len(analysis.functions)
            analyzer.stats['total_classes'] = len(analysis.classes)
            analyzer.stats['total_imports'] = len(analysis.imports)
            analyzer.stats['avg_complexity'] = analyzer._average_complexity([analysis])
            if analysis.syntax_errors:
                analyzer.stats['syntax_errors'] = 1
        else:
            # Directory analysis
            print(f"Searching for {args.pattern} files...", file=status)
            results = analyzer.analyze_directory(str(path), args.pattern, args.exclude)
        
        if not results:
            print("No Python files found to analyze.", file=status)
            if args.format == 'terminal':
                return
        
        # Format and display results
        if args.stats_only and args.format == 'json':
            output = json.dumps({'statistics': analyzer.stats}, indent=2)
        elif args.stats_only and args.format == 'markdown':
            output = analyzer.format_analysis({}, 'markdown')  # header and statistics only
        elif args.stats_only:
            output = f"""📊 Analysis Summary:
├─ Files Analyzed: {analyzer.stats['files_analyzed']}
├─ Lines of Code: {analyzer.stats['total_lines']}
├─ Functions: {analyzer.stats['total_functions']}
├─ Classes: {analyzer.stats['total_classes']}
├─ Imports: {analyzer.stats['total_imports']}
├─ Avg Complexity: {analyzer.stats['avg_complexity']:.2f}
└─ Syntax Errors: {analyzer.stats['syntax_errors']}"""
        else:
            output = analyzer.format_analysis(results, args.format)
        
        if args.output:
            # Remove color codes for file output if terminal format
            if args.format == 'terminal':
                output = re.sub(r'\033\[[0-9;]*m', '', output)
            with open(args.output, 'w', encoding='utf-8') as f:
                f.write(output)
            print(f"Analysis saved to: {args.output}", file=status)
        else:
            print(output)
        
        # Surface a closed pipe here rather than during interpreter shutdown
        sys.stdout.flush()
    
    except BrokenPipeError:
        # The reader (e.g. "| head") has seen enough; keep the shutdown flush quiet too
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(0)
    except FileNotFoundError as e:
        print(f"Error: File or directory not found - {e}", file=sys.stderr)
        sys.exit(1)
    except PermissionError as e:
        print(f"Error: Permission denied - {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nOperation cancelled by user", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"Unexpected error: {e}", file=sys.stderr)
        sys.exit(1)

if __name__ == '__main__':
    main()