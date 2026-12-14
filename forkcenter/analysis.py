"""The overwrite check: would an upstream update touch my own modifications?

It compares three states:
  base  = last upstream state that is already part of my branch (merge base)
  mine  = my working branch (main)
  new   = the new upstream state

Files changed base->mine are "my modifications". Files changed base->new are
"upstream changes". The intersection is checked with a real trial merge.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from .git import Git, GitError

CONFLICT_CODES = {
    "UU": "both sides changed the same lines",
    "AA": "both sides added a file with this name",
    "UD": "you modified it, upstream deleted it",
    "DU": "you deleted it, upstream modified it",
    "AU": "added by you, changed upstream",
    "UA": "added upstream, changed by you",
    "DD": "deleted on both sides",
}
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+")


@dataclass
class FileReport:
    path: str
    mine: str            # A / M / D
    theirs: str          # A / M / D
    mine_stat: str
    theirs_stat: str
    conflict: str | None = None
    distance: int | None = None  # nearest distance (lines) between my and upstream edits

    @property
    def level(self) -> str:
        return "high" if self.conflict else "medium"


@dataclass
class Report:
    base: str | None
    mine_count: int
    theirs_count: int
    files: list[FileReport] = field(default_factory=list)
    merge_commit: str | None = None
    upstream_commits: list[tuple[str, str]] = field(default_factory=list)
    upstream_commit_total: int = 0

    @property
    def conflicts(self) -> list[FileReport]:
        return [f for f in self.files if f.conflict]

    @property
    def overlap(self) -> list[FileReport]:
        return self.files

    @property
    def clean(self) -> bool:
        return self.merge_commit is not None

    @property
    def risk(self) -> str:
        if self.conflicts:
            return "high"
        if self.files:
            return "medium"
        return "low"


def _name_status(g: Git, a: str, b: str) -> dict[str, str]:
    text = g.run("diff", "--name-status", "--no-renames", "-z", a, b).stdout
    items = [x for x in text.split("\0") if x]
    result: dict[str, str] = {}
    for status, path in zip(items[0::2], items[1::2]):
        result[path] = status[0]
    return result


def _numstat(g: Git, a: str, b: str) -> dict[str, str]:
    text = g.run("diff", "--numstat", "--no-renames", "-z", a, b).stdout
    result: dict[str, str] = {}
    for item in text.split("\0"):
        parts = item.split("\t")
        if len(parts) == 3:
            add, rem, path = parts
            result[path] = "binary" if add == "-" else f"+{add}/-{rem}"
    return result


def _hunks(g: Git, a: str, b: str, path: str) -> list[tuple[int, int]]:
    text = g.run("diff", "-U0", "--no-color", "--no-renames", a, b, "--", path).stdout
    ranges = []
    for line in text.splitlines():
        m = _HUNK.match(line)
        if m:
            start, count = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
            ranges.append((start, start) if count == 0 else (start, start + count - 1))
    return ranges


def _distance(r1: list[tuple[int, int]], r2: list[tuple[int, int]]) -> int | None:
    best = None
    for a0, a1 in r1:
        for b0, b1 in r2:
            d = max(0, max(a0, b0) - min(a1, b1))
            best = d if best is None else min(best, d)
    return best


def analyze(g: Git, main: str, new: str, workdir: str, message: str,
            with_commits: bool = False) -> Report:
    base = g.merge_base(main, new)
    base_ref = base or g.empty_tree()
    mine = _name_status(g, base_ref, main)
    theirs = _name_status(g, base_ref, new)
    mine_stat = _numstat(g, base_ref, main)
    theirs_stat = _numstat(g, base_ref, new)

    report = Report(base=base, mine_count=len(mine), theirs_count=len(theirs))

    # Trial merge in a separate worktree: tells us exactly what would conflict.
    wt = os.path.join(workdir, "trial-merge")
    g.run("worktree", "add", "-q", "--detach", wt, main)
    conflicts: dict[str, str] = {}
    try:
        args = ["merge", "--no-ff", "--no-edit", "-m", message]
        if base is None:
            args.append("--allow-unrelated-histories")
        proc = g.run(*args, new, cwd=wt, check=False)
        if proc.returncode == 0:
            report.merge_commit = g.out("rev-parse", "HEAD", cwd=wt)
        else:
            status = g.run("-c", "status.renames=false", "status", "--porcelain=v1", "-z", cwd=wt).stdout
            for entry in status.split("\0"):
                if len(entry) > 3 and entry[:2] in CONFLICT_CODES:
                    conflicts[entry[3:]] = entry[:2]
            g.run("merge", "--abort", cwd=wt, check=False)
            if not conflicts:
                raise GitError("Trial merge failed without reporting conflicts: "
                               + (proc.stderr or proc.stdout).strip()[-500:])
    finally:
        g.run("worktree", "remove", "--force", wt, check=False)

    for path in sorted(set(mine) | set(conflicts)):
        if path not in theirs and path not in conflicts:
            continue
        fr = FileReport(path=path, mine=mine.get(path, "-"), theirs=theirs.get(path, "-"),
                        mine_stat=mine_stat.get(path, ""), theirs_stat=theirs_stat.get(path, ""))
        if path in conflicts:
            fr.conflict = CONFLICT_CODES[conflicts[path]]
        elif base and fr.mine == "M" and fr.theirs == "M":
            fr.distance = _distance(_hunks(g, base, main, path), _hunks(g, base, new, path))
        report.files.append(fr)

    if with_commits and base:
        report.upstream_commit_total = int(g.out("rev-list", "--count", f"{base}..{new}") or 0)
        log_text = g.out("log", "--no-merges", "-n", "15", "--format=%H%x09%s", f"{base}..{new}")
        report.upstream_commits = [tuple(l.split("\t", 1)) for l in log_text.splitlines() if "\t" in l]
    return report


def try_merge(g: Git, ours: str, theirs: str, workdir: str, message: str,
              allow_unrelated: bool = False) -> str | None:
    """Merge `theirs` into `ours` in a scratch worktree. Returns the merge commit or None on conflict."""
    wt = os.path.join(workdir, "branch-merge")
    g.run("worktree", "add", "-q", "--detach", wt, ours)
    try:
        args = ["merge", "--no-ff", "--no-edit", "-m", message]
        if allow_unrelated:
            args.append("--allow-unrelated-histories")
        proc = g.run(*args, theirs, cwd=wt, check=False)
        if proc.returncode == 0:
            return g.out("rev-parse", "HEAD", cwd=wt)
        g.run("merge", "--abort", cwd=wt, check=False)
        return None
    finally:
        g.run("worktree", "remove", "--force", wt, check=False)
