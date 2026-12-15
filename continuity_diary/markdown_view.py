"""Passive Markdown formatting for the native text widget."""
from __future__ import annotations

import re

INLINE = re.compile(r"\\([\\\x60*_#\[\]])|(\x60+)(.+?)\2|(\*\*|__)(.+?)\4|(\*|_)([^*_]+?)\6")
HEADER = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
LIST = re.compile(r"^([ \t]*)([-+*]|\d+[.)])\s+(.*)$")
FENCE = re.compile(r"^\s{0,3}(\x60{3,}|~{3,})(.*)$")


def runs(text):
    """Yield display text and Tk tag names. Links and HTML remain inert text."""
    active_fence = ""
    for line in text.splitlines(keepends=True):
        plain = line.rstrip("\r\n")
        end = "\n" if line.endswith(("\n", "\r")) else ""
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
        heading = HEADER.match(plain)
        bullet = LIST.match(plain)
        tags = ()
        if heading:
            tags, plain = ("md-h" + str(min(3, len(heading[1]))),), heading[2]
        elif bullet:
            indent, mark, plain = bullet.groups()
            prefix = "•" if mark in {"-", "+", "*"} else mark
            yield indent.expandtabs(2) + prefix + " ", ("md-list",)
        offset = 0
        for token in INLINE.finditer(plain):
            if token.start() > offset:
                yield plain[offset:token.start()], tags
            if token[1]:
                yield token[1], tags
            elif token[2]:
                yield token[3], ("md-code",)
            elif token[4]:
                yield token[5], (*tags, "md-bold")
            else:
                yield token[7], (*tags, "md-emphasis")
            offset = token.end()
        if offset < len(plain) or end:
            yield plain[offset:] + end, tags


def configure(widget):
    widget.tag_configure("md-h1", font=("Segoe UI", 16, "bold"), spacing1=7, spacing3=5)
    widget.tag_configure("md-h2", font=("Segoe UI", 14, "bold"), spacing1=6, spacing3=4)
    widget.tag_configure("md-h3", font=("Segoe UI", 12, "bold"), spacing1=5, spacing3=3)
    widget.tag_configure("md-list", lmargin1=14, lmargin2=23)
    widget.tag_configure("md-bold", font=("Segoe UI", 11, "bold"))
    widget.tag_configure("md-emphasis", font=("Segoe UI", 11, "italic"))
    widget.tag_configure("md-code", font=("Consolas", 10), background="#edf0f5")
    widget.tag_configure("md-codeblock", font=("Consolas", 10), background="#edf0f5", lmargin1=12, lmargin2=12)


def insert(widget, markdown):
    for text, tags in runs(markdown):
        widget.insert("end", text, tags)
