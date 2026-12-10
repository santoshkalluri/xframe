"""Subprocess equivalent of Sandbox's system-bin patch for the actual CLI entry point."""

import os
import sys

if os.path.basename(sys.argv[0]) == "cli.py":
    sys.path.insert(0, os.path.dirname(os.path.realpath(sys.argv[0])))
    try:
        from agents import discovery
    except ImportError:
        pass  # compatibility tests run older copies that only search PATH
    else:
        discovery.SYSTEM_BINS = ()
    if records := os.environ.get("FAKE_WORKER_HOLDERS"):
        import json
        from pathlib import Path
        import worker_book

        worker_book.holders = lambda: json.loads(Path(records).read_text())
