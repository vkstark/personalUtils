# ImportOptimizer - Python Import Optimizer

Find unused imports and organize import statements in Python files following PEP 8 guidelines.

## Features

- **Find Unused Imports**
  - Detect imports that are never used
  - File and directory scanning
  - Recursive search support

- **Organize Imports**
  - Group by stdlib, third-party, and local
  - Sort alphabetically
  - PEP 8 compliant formatting

- **Smart Analysis**
  - AST-based parsing
  - Handles aliases
  - Detects attribute access

## Installation

```bash
chmod +x import_optimizer.py
# Optional: Create symlink
ln -s $(pwd)/import_optimizer.py ~/bin/impopt
```

## Usage

### Find Unused Imports

**Single file:**
```bash
# Check one file
./import_optimizer.py unused script.py
```

**Directory:**
```bash
# Check all Python files
./import_optimizer.py unused /path/to/project -r

# Current directory
./import_optimizer.py unused . -r
```

An import is treated as used when its name appears in code, in a quoted type hint
(`def f(x: "Decimal")`) or in `__all__`. `from __future__` imports, explicit re-exports
(`from .models import User as User`) and lines marked `# noqa` or `# noqa: F401` are
never reported.

### Organize Imports

```bash
# Show how imports should be organized
./import_optimizer.py organize script.py
```

The output is a block you can paste over the imports at the top of the file. Imports of the
same module are merged, duplicates removed, and aliases and relative dots kept. A module
counts as local if it is imported relatively or found in the file's own project.

Only the unbroken run of imports at the top is organized. Later imports may depend on the
code before them (`sys.path.insert(...)`, `if TYPE_CHECKING:`, a `try:` block, a function),
so they are listed separately with their line numbers. The same goes for everything from
the first `import *`, or the first import that replaces a name imported above it, because
their order matters. Like other import sorters, it assumes that importing one module isn't
what makes the next one importable. Comments on import lines are not carried over.

## Output Examples

### Unused Imports
```
Unused imports:
  json (line 3)
  sys (line 2)
  unused_function (line 15)
```

### Directory Scan
```
Found unused imports in 3 file(s):

src/main.py
  - json (line 5)
  - tempfile (line 8)

src/utils.py
  - sys (line 2)

tests/test_main.py
  - pytest (line 1)
```

### Organized Imports
```
Organized Imports:

# Standard library
import json
import os
import sys
from pathlib import Path
from typing import Dict, List

# Third-party
import requests
from flask import Flask, request

# Local
from .models import User
from .utils import helper

# Leave in place (moving these could change what the code does)
#   line 14: from decimal import Decimal
```

## Tips

1. **Run before commits** to keep code clean
2. **Use in CI/CD** to enforce import hygiene
3. **Combine with formatters** like black or isort
4. **Review suggestions** before removing imports

## Limitations

- May not detect dynamic imports
- Names inside other strings (`eval`, doctests, `# type:` comments) are not analyzed
- Some complex usage patterns might be missed

## Exit Codes

- `0` - Success, whether or not unused imports were found
- `1` - Error: the path doesn't exist, or the file (for a directory, every file) can't be
  read or parsed

When only some files in a directory can't be analyzed, the rest are reported as usual, each
failure is printed on stderr, and the output ends with how many were skipped.

## Author

Vishal Kumar

## License

MIT
