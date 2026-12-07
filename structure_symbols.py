"""Bounded source comparisons for the reply evidence book."""

import ast
from difflib import SequenceMatcher
import os
from pathlib import Path
import stat
import time

import folder_snapshot

PYTHON = {".py", ".pyi", ".pyw"}
FILE_BYTES = 64 * 1024
TOTAL_BYTES = 512 * 1024
LINE_LIMIT = 600
READ_SECONDS = .015


def read_source(path, expected):
    """Read the same small regular file described by the folder snapshot."""
    if (expected is None or not stat.S_ISREG(expected[4]) or expected[0] > FILE_BYTES
            or Path(path).suffix.lower() not in PYTHON):
        return None

    def open_source(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    try:
        with open(path, "rb", opener=open_source) as source:
            if folder_snapshot._stat_values(os.fstat(source.fileno())) != expected:
                return None
            data = source.read(FILE_BYTES + 1)
            if folder_snapshot._stat_values(os.fstat(source.fileno())) == expected and len(data) <= FILE_BYTES:
                return data
    except OSError:
        return None


def before_sources(folder, look):
    if look.get("kind") != "walk" or look.get("error") or look.get("over"):
        return {}
    deadline = time.monotonic() + READ_SECONDS
    budget = TOTAL_BYTES
    sources = {}
    for name, info in look["files"].items():
        if time.monotonic() >= deadline or budget <= 0:
            break
        if info[0] <= budget and (data := read_source(folder / name, info)) is not None:
            sources[name] = data
            budget -= len(data)
    return sources


def _line_symbols(source, size):
    lines = [None] * size

    def visit(node, prefix):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            prefix = (*prefix, node.name)
            kind = "class" if isinstance(node, ast.ClassDef) else "function"
            first = min((d.lineno for d in node.decorator_list), default=node.lineno)
            lines[first - 1:node.end_lineno] = [(kind, ".".join(prefix))] * (node.end_lineno - first + 1)
        for child in ast.iter_child_nodes(node):
            visit(child, prefix)

    visit(ast.parse(source), ())
    return lines


def changed_parts(before, after):
    """Use the innermost definition on each changed line, with no source text saved."""
    old, new = before.splitlines(keepends=True), after.splitlines(keepends=True)
    if max(len(old), len(new)) > LINE_LIMIT or old == new:
        return {}
    try:
        old_symbols, new_symbols = _line_symbols(before, len(old)), _line_symbols(after, len(new))
    except (SyntaxError, UnicodeError, ValueError, RecursionError):
        return {}
    changed = {}
    for action, old_start, old_end, new_start, new_end in SequenceMatcher(None, old, new).get_opcodes():
        if action == "equal":
            continue
        for lines, symbols, start, end in ((old, old_symbols, old_start, old_end),
                                           (new, new_symbols, new_start, new_end)):
            for index in range(start, end):
                if lines[index].strip():
                    changed[symbols[index]] = None
    return {"symbols": [list(symbol) for symbol in changed if symbol is not None],
            "symbols_partial": None in changed}
