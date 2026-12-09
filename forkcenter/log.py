"""Safe logging for a PUBLIC repository.

Everything printed by Fork Center ends up in public GitHub Actions logs.
This module makes sure that repository names, links, folder names and
commit IDs never appear there:

* ``mask()`` registers a value with GitHub Actions (``::add-mask::``) so the
  runner replaces it with ``***`` in every later log line, and also remembers
  it locally.
* ``redact()`` removes all remembered values and every hex string that looks
  like a commit ID (commit IDs can be searched on GitHub and would reveal the
  upstream project).
"""
from __future__ import annotations

import os
import re

_SENSITIVE: set[str] = set()
_HEX = re.compile(r"\b[0-9a-fA-F]{7,64}\b")
_URL = re.compile(r"https?://[^\s'\"<>]+")


def in_actions() -> bool:
    return os.environ.get("GITHUB_ACTIONS") == "true"


def mask(*values: object) -> None:
    """Hide values in all following log output."""
    for value in values:
        if value is None:
            continue
        for part in str(value).splitlines():
            part = part.strip()
            if len(part) < 4 or part in _SENSITIVE:
                continue
            _SENSITIVE.add(part)
            if in_actions():
                print(f"::add-mask::{part}", flush=True)


def redact(text: object) -> str:
    out = str(text)
    for value in sorted(_SENSITIVE, key=len, reverse=True):
        out = out.replace(value, "***")
    out = _URL.sub("<link>", out)
    return _HEX.sub("<id>", out)


def info(message: str) -> None:
    print(redact(message), flush=True)


def warn(message: str) -> None:
    text = redact(message).replace("\n", " ")
    print(f"::warning::{text}" if in_actions() else f"WARNING: {text}", flush=True)


def error(message: str) -> None:
    text = redact(message).replace("\n", " ")
    print(f"::error::{text}" if in_actions() else f"ERROR: {text}", flush=True)


def summary(markdown: str) -> None:
    """Write to the public job summary. Only pass non-sensitive text."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    text = redact(markdown)
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")
    else:
        print(text)
