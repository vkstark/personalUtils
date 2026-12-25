# PathSketch
No hassle, No pip install, Just Copy Paste the code and run
## Basic usage
`python path_sketch.py`

## Show all files with sizes, limit depth to 3
`python path_sketch.py -a -s -L 3`

## Only Python files, sorted by size
`python path_sketch.py -P "*.py" --sort size`

A pattern applies to file names at any depth. A directory is listed if it contains a match
or its own name matches. `-P` and `--ignore` take a regex (`-P '\.py$'`) or a glob starting with `*` or
`?` (`-P "*.py"`).

## Ignore log files, save to file
`python path_sketch.py --ignore "*.log" -o tree.txt`

## ASCII style without colors
`python path_sketch.py --style ascii --no-color`

## Symlinks
Links are shown as `name -> target`. Symlinked directories are not opened unless you ask:

`python path_sketch.py --follow-links`

Even then, a link that points back to a directory it sits in is not opened again.
