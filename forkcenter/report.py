"""Markdown for pull requests and issues. These go to PRIVATE repositories only."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from .analysis import Report
from .config import ForkConfig, Source

MARKER = "<!-- fork-center:update -->"
RISK_BADGE = {
    "high": "🔴 HIGH",
    "medium": "🟡 MEDIUM",
    "low": "🟢 LOW",
}
STATUS_WORD = {"A": "added", "M": "modified", "D": "deleted", "-": "unchanged"}
MAX_ROWS = 100


@dataclass
class SourceState:
    source: Source
    branch: str
    old: str | None
    new: str

    @property
    def changed(self) -> bool:
        return self.old != self.new


def _short(sha: str | None) -> str:
    return sha[:7] if sha else "—"


def _source_label(s: Source) -> str:
    return s.github_slug() or s.web_url()


def _compare_link(st: SourceState) -> str:
    slug = st.source.github_slug()
    if slug and st.old and st.new and st.changed:
        return f" ([compare](https://github.com/{slug}/compare/{st.old}...{st.new}))"
    return ""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def pr_title(report: Report) -> str:
    return f"⬆️ Upstream update (Fork Center) – overwrite risk {RISK_BADGE[report.risk].split()[1]}"


def _risk_sentence(report: Report) -> str:
    if report.risk == "high":
        return (f"**{len(report.conflicts)} file(s) conflict with your modifications.** "
                "Merging needs your decision in these files. Choosing the upstream version there "
                "would overwrite your own changes.")
    if report.risk == "medium":
        return (f"**{len(report.files)} file(s) were changed by you and by upstream.** Git can merge them "
                "automatically (different lines), but please check that the combined result still works.")
    return "Upstream changes do **not** touch any file you modified. Merging is safe from an overwrite point of view."


def pr_body(cfg: ForkConfig, report: Report, states: list[SourceState], mention: str,
            working_branch: str, notes: list[str]) -> str:
    out = [MARKER, "## ⬆️ New upstream changes", ""]
    who = f"@{mention} " if mention else ""
    out.append(f"{who}new changes arrived from the original project. Because this repository contains your "
               f"own modifications, Fork Center did **not** change `{working_branch}`. "
               "Review this pull request whenever you have time.")
    out += ["", f"### Overwrite risk: {RISK_BADGE[report.risk]}", "", _risk_sentence(report), ""]

    for note in notes:
        out.append(f"> ⚠️ {note}")
    if notes:
        out.append("")

    out += ["### What changed upstream", ""]
    if cfg.layout == "monorepo":
        out += ["| Folder | Source | Branch | Update |", "|---|---|---|---|"]
        for st in states:
            change = f"`{_short(st.old)}` → `{_short(st.new)}`{_compare_link(st)}" if st.changed else "no change"
            if st.old is None:
                change = f"new folder (`{_short(st.new)}`)"
            out.append(f"| `{st.source.dir}/` | {_source_label(st.source)} | `{st.branch}` | {change} |")
    else:
        st = states[0]
        out.append(f"Source: {_source_label(st.source)} · branch `{st.branch}` · "
                   f"`{_short(st.old)}` → `{_short(st.new)}`{_compare_link(st)}")
        if report.upstream_commit_total:
            out += ["", f"{report.upstream_commit_total} new upstream commit(s). Latest:", ""]
            for sha, subject in report.upstream_commits:
                out.append(f"- `{sha[:7]}` {subject}")
    out.append("")

    out += ["### Overwrite check", "",
            f"- Files you modified since the last common upstream state: **{report.mine_count}**",
            f"- Files changed upstream: **{report.theirs_count}**",
            f"- Files changed on both sides: **{len(report.files)}** "
            f"(conflicts: **{len(report.conflicts)}**)", ""]
    if report.files:
        out += ["| | File | Your change | Upstream change | Result |", "|---|---|---|---|---|"]
        ordered = sorted(report.files, key=lambda f: (f.conflict is None, f.path))
        for fr in ordered[:MAX_ROWS]:
            icon = "🔴" if fr.conflict else "🟡"
            if fr.conflict:
                result = f"**Conflict** – {fr.conflict}"
            elif fr.distance is not None:
                result = f"Auto-merged, nearest edits {fr.distance} line(s) apart – review"
            else:
                result = "Auto-merged – review"
            mine = f"{STATUS_WORD.get(fr.mine, fr.mine)} {fr.mine_stat}".strip()
            theirs = f"{STATUS_WORD.get(fr.theirs, fr.theirs)} {fr.theirs_stat}".strip()
            out.append(f"| {icon} | `{fr.path}` | {mine} | {theirs} | {result} |")
        if len(ordered) > MAX_ROWS:
            out.append(f"\n… and {len(ordered) - MAX_ROWS} more file(s).")
        out.append("")

    out += [
        "### How to finish",
        "",
        "- **No conflicts:** merge with **Create a merge commit** (not *Squash* or *Rebase*). "
        "This keeps the history connected so future updates stay small and accurate.",
        "- **Conflicts:** use the *Resolve conflicts* button on GitHub, or locally:",
        "",
        "```bash",
        "git fetch origin",
        f"git switch {working_branch}",
        "git merge origin/fork-center/update",
        "# fix the conflicted files, keep your changes where needed",
        "git add -A",
        "git commit",
        f"git push origin {working_branch}",
        "```",
        "",
        "  The pull request is marked as merged automatically after the push.",
        "- **Don't want this update?** Just close the pull request. Fork Center opens a new one "
        "only when upstream changes again.",
        "",
        f"<sub>Fork Center · refreshed {_now()} · branch `fork-center/upstream` always holds the "
        "untouched upstream state</sub>",
    ]
    return "\n".join(out)


def pr_update_comment(report: Report, mention: str) -> str:
    who = f"@{mention} " if mention else ""
    return (f"{who}more upstream changes were added to this pull request. "
            f"Overwrite risk is now **{RISK_BADGE[report.risk]}** "
            f"({len(report.conflicts)} conflict(s), {len(report.files)} file(s) changed on both sides). "
            "The description above is up to date.")


FAILURE_TITLE = "Fork Center: sync is failing"


def failure_body(error_text: str, mention: str) -> str:
    who = f"@{mention} " if mention else ""
    return (f"{who}the automatic upstream sync for this repository failed.\n\n"
            f"```\n{error_text[:3000]}\n```\n\n"
            f"First seen: {_now()}. Fork Center retries on every scheduled run and closes this issue "
            "automatically once a sync works again. See the troubleshooting section of the Fork Center README.")
