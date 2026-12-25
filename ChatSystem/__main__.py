#!/usr/bin/env python3
"""
Main entry point for ChatSystem
Run with: python -m ChatSystem (--help lists the options)
"""

import sys

from .interface.cli import main

if __name__ == "__main__":
    main(sys.argv[1:])
