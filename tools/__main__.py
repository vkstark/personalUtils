#!/usr/bin/env python3
"""
Single entry point for the utilities: `python -m tools <name> [args...]`

Run without arguments to list what is available. Names are matched ignoring
case, dashes and underscores, and any unambiguous prefix works, so `git-stats`,
`GitStats` and `git` all run tools/GitStats/git_stats.py.

Author: Vishal Kumar
License: MIT
"""

import ast
import difflib
import runpy
import sys
from pathlib import Path
from typing import Dict, List, Optional

TOOLS_DIR = Path(__file__).resolve().parent


def find_tools() -> Dict[str, Path]:
    """Map each utility's directory name to its script."""
    return {
        script.parent.name: script
        for script in sorted(TOOLS_DIR.glob("[A-Z]*/*.py"))
        if script.name != "__init__.py"
    }


def _normalize(name: str) -> str:
    return name.lower().replace("-", "").replace("_", "")


def match(name: str, names: List[str]) -> List[str]:
    """Return the utilities `name` could mean; an exact match wins outright."""
    wanted = _normalize(name)
    if not wanted:
        return []
    exact = [n for n in names if _normalize(n) == wanted]
    return exact or [n for n in names if _normalize(n).startswith(wanted)]


def describe(script: Path) -> str:
    """First line of the script's docstring, without the leading 'Name - '."""
    doc = ast.get_docstring(ast.parse(script.read_text(encoding="utf-8"))) or ""
    line = doc.strip().split("\n")[0]
    return line.split(" - ", 1)[-1]


def main(argv: Optional[List[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    tools = find_tools()

    if not args or args[0] in ("-h", "--help"):
        print("Usage: python -m tools <name> [args...]\n")
        width = max(len(n) for n in tools)
        for name, script in tools.items():
            print(f"  {name:<{width}}  {describe(script)}")
        print("\nRun `python -m tools <name> --help` for a utility's options.")
        return 0

    found = match(args[0], list(tools))
    if len(found) != 1:
        if found:
            print(f"Ambiguous name '{args[0]}': {', '.join(found)}", file=sys.stderr)
        else:
            by_key = {_normalize(n): n for n in tools}
            close = difflib.get_close_matches(_normalize(args[0]), list(by_key), n=1)
            hint = f" Did you mean {by_key[close[0]]}?" if close else " Run `python -m tools` to list them."
            print(f"Unknown utility '{args[0]}'.{hint}", file=sys.stderr)
        return 2

    script = tools[found[0]]
    sys.argv = [str(script)] + args[1:]
    runpy.run_path(str(script), run_name="__main__")
    return 0


if __name__ == "__main__":
    sys.exit(main())
