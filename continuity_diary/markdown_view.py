"""Passive Markdown formatting for the native text widget."""
from __future__ import annotations

import re
import string

INLINE = re.compile(r"\\([" + re.escape(string.punctuation) +
                    r"])|(\x60+)(.+?)\2|(\*\*|__)(.+?)\4|(\*|_)([^*_]+?)\6")
HEADER = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
LIST = re.compile(r"^([ \t]*)([-+*]|\d+[.)])\s+(.*)$")
FENCE = re.compile(r"^\s{0,3}(\x60{3,}|~{3,})(.*)$")
TABLE_SEPARATOR = re.compile(r"^:?-{3,}:?$")
CELL_TOKEN = re.compile(r"\\\||\x60+[^\x60]*\x60+|\|")


def table_cells(line):
    cells = []
    start = 0
    for match in CELL_TOKEN.finditer(line):
        if match[0] == "|":
            cells.append(line[start:match.start()].strip())
            start = match.end()
    cells.append(line[start:].strip())
    if len(cells) > 1 and line.lstrip().startswith("|"):
        cells.pop(0)
    if len(cells) > 1 and line.rstrip().endswith("|") and not line.rstrip().endswith(r"\|"):
        cells.pop()
    return cells


def inline_runs(plain, tags=(), end=""):
    offset = 0
    for token in INLINE.finditer(plain):
        if token.start() > offset:
            yield plain[offset:token.start()], tags
        if token[1]:
            yield token[1], tags
        elif token[2]:
            yield token[3], (*tags, "md-code")
        elif token[4]:
            yield token[5], (*tags, "md-bold")
        else:
            yield token[7], (*tags, "md-emphasis")
        offset = token.end()
    if offset < len(plain) or end:
        yield plain[offset:] + end, tags


def runs(text):
    """Yield display text and Tk tag names. Links and HTML remain inert text."""
    active_fence = ""
    lines = iter(text.splitlines(keepends=True))
    line = next(lines, None)
    while line is not None:
        plain = line.rstrip("\r\n")
        end = "\n" if line.endswith(("\n", "\r")) else ""
        line = next(lines, None)
        fence = FENCE.match(plain)
        if active_fence:
            if fence and fence[1][0] == active_fence[0] and len(fence[1]) >= len(active_fence) and not fence[2].strip():
                active_fence = ""
            else:
                yield plain + end, ("md-codeblock",)
            continue
        if fence:
            active_fence = fence[1]
            continue
        if "|" in plain and line and "|" in line:
            headers = table_cells(plain)
            separators = table_cells(line)
            if len(headers) == len(separators) >= 2 and all(TABLE_SEPARATOR.fullmatch(cell) for cell in separators):
                rows = [headers]
                line = next(lines, None)
                while line and "|" in line and not FENCE.match(line):
                    cells = table_cells(line)
                    if len(cells) != len(headers):
                        break
                    rows.append(cells)
                    line = next(lines, None)
                displayed = [["".join(value for value, _ in inline_runs(cell.replace(r"\|", "|")))
                              for cell in row] for row in rows]
                widths = [max(map(len, col)) for col in zip(*displayed)]
                for number, row in enumerate(displayed):
                    aligned = []
                    for cell, width, separator in zip(row, widths, separators):
                        aligned.append(cell.center(width) if separator.startswith(":") and separator.endswith(":")
                                       else cell.rjust(width) if separator.endswith(":") else cell.ljust(width))
                    yield "  │  ".join(aligned).rstrip() + "\n", ("md-table", "md-table-header" if number == 0 else "md-table-row")
                continue
        heading = HEADER.match(plain)
        bullet = LIST.match(plain)
        tags = ()
        if heading:
            tags, plain = ("md-h" + str(min(3, len(heading[1]))),), heading[2]
        elif bullet:
            indent, mark, plain = bullet.groups()
            prefix = "•" if mark in {"-", "+", "*"} else mark
            yield indent.expandtabs(2) + prefix + " ", ("md-list",)
        yield from inline_runs(plain, tags, end)


def configure(widget):
    widget.tag_configure("md-h1", font=("Segoe UI", 16, "bold"), spacing1=7, spacing3=5)
    widget.tag_configure("md-h2", font=("Segoe UI", 14, "bold"), spacing1=6, spacing3=4)
    widget.tag_configure("md-h3", font=("Segoe UI", 12, "bold"), spacing1=5, spacing3=3)
    widget.tag_configure("md-list", lmargin1=14, lmargin2=23)
    widget.tag_configure("md-bold", font=("Segoe UI", 11, "bold"))
    widget.tag_configure("md-emphasis", font=("Segoe UI", 11, "italic"))
    widget.tag_configure("md-code", font=("Consolas", 10), background="#edf0f5")
    widget.tag_configure("md-codeblock", font=("Consolas", 10), background="#edf0f5", lmargin1=12, lmargin2=12)
    widget.tag_configure("md-table", font=("Consolas", 10), background="#edf0f5", lmargin1=10, lmargin2=10)
    widget.tag_configure("md-table-header", font=("Consolas", 10, "bold"), background="#dce6f0")


def insert(widget, markdown):
    for text, tags in runs(markdown):
        widget.insert("end", text, tags)
