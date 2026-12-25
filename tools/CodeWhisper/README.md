# 🧠 Enhanced Python Code Analyzer
Comprehensive Python codebase analysis tool with CLI support, detailed stats, and flexible output formats.

This tool scans Python files or directories to extract meaningful insights from your codebase including complexity, imports, classes, functions, docstrings, and more. It supports multiple output formats such as terminal, JSON, and Markdown, making it suitable for both CLI use and automated documentation/report generation.

# 📦 Features
- 🔍 Analyze single files or entire directories

- 📊 Generate statistics (functions, classes, imports, lines of code, etc.)

- ⚙️ Optional inclusion of:
    - Function call analysis
    - Complexity scores
    - Print/log statement analysis

- 🖨️ Output in terminal, JSON, or Markdown formats
- 📁 Exclude patterns (e.g., test_*.py, migrations/)
- 🎨 Colorized output (can be disabled)
- 🧩 Export results to files
- 🧠 Include full function definitions (optional)

<br></br>
# 🧪 Usage
```bash
python code_whisper.py [options]
```

<br></br>
# 📁 Basic Examples

| Command                                              | Description                       |
| ---------------------------------------------------- | --------------------------------- |
| `python code_whisper.py`                                 | Analyze current directory         |
| `python code_whisper.py path/to/project`                 | Analyze a specific directory      |
| `python code_whisper.py -d`                              | Show detailed analysis            |
| `python code_whisper.py --format json -o report.json`    | Save results in JSON format       |
| `python code_whisper.py --format markdown -o README.md`  | Export as Markdown documentation  |
| `python code_whisper.py --exclude "test_*" --exclude "migrations"` | Exclude specific file patterns    |
| `python code_whisper.py --function-definitions`          | Include full function definitions |

<br></br>
# 🎛️ Options
| Option                   | Description                                      |
| ------------------------ | ------------------------------------------------ |
| `-d, --detailed`         | Show detailed info (parameters, docstrings)      |
| `--no-docstrings`        | Skip docstring analysis                          |
| `--no-complexity`        | Skip complexity calculation                      |
| `--no-calls`             | Skip function call tracking                      |
| `--no-prints-logs`       | Skip print/log analysis                          |
| `--function-definitions` | Include full function bodies                     |
| `--pattern *.py`         | File pattern to match                            |
| `--exclude PATTERN`      | Exclude pattern (repeatable), on top of `.git`, `venv`, `.venv` and `__pycache__` |
| `--format`               | Output format: `terminal`, `json`, or `markdown` |
| `-o FILE`                | Output file path                                 |
| `--stats-only`           | Show summary stats only (works with `--format` and `-o`) |
| `--no-color`             | Disable colored terminal output                  |
| `--version`              | Show version number                              |

**Complexity** is cyclomatic: 1 per function, plus 1 for each `if`/`elif`, loop, `except`, extra `and`/`or` operand, conditional expression, comprehension loop or filter, and `match` case other than a catch-all `case _:`.

With `--format json` or `--format markdown`, stdout contains only the report; progress messages go to stderr, so the output can be piped straight into `jq` or redirected to a file.

<br></br>
# 📄 License<br>
MIT License © [Vishal Kumar]
<br></br>
# 🙌 Contributing
Contributions are welcome! Open an issue or submit a PR with improvements, bug fixes, or new features.