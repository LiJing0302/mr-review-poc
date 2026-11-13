"""CLI entry for review-4.

Usage: python3 -m review4.run run --repo <path> --base <sha> --head <sha>
       [--diff <file>] [--mr-description <file>] --provider <p> --model <m>
       --output-dir <dir>

Argument parsing and execution live in review4.trigger; this module is
only the entry point.
"""
from __future__ import annotations

import sys

from .trigger import main

if __name__ == "__main__":
    sys.exit(main())
