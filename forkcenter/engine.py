"""The sync engine: builds the upstream state and brings it into the shadow fork.

Branch model inside every shadow fork (private repository):

  fork-center/upstream  untouched upstream state, only ever written by Fork Center
  <default branch>      YOUR branch (usually main). Updated automatically only
                        while you have not modified it.
  fork-center/update    pull request branch, used when you have modifications
"""
from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass, field
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import log
from .analysis import analyze, try_merge
from .config import ForkConfig, Source, mask_config
from .git import Git
from .notify import Notifier
from .report import SourceState, pr_body, pr_title, pr_update_comment

UPSTREAM_BRANCH = "fork-center/upstream"
UPDATE_BRANCH = "fork-center/update"
LABEL = "fork-center"
TRAILER = "Fork-Center-Source:"
MERGE_MESSAGE = "Merge upstream updates (Fork Center)"


class SyncError(Exception):
    pass


@dataclass
class Outcome:
    status: str          # created | up-to-date | fast-forward | reset | merged | pr-opened | pr-updated | waiting
    summary: str
    link: str | None = None
    risk: str | None = None
    notes: list[str] = field(default_factory=list)


class Engine:
    def __init__(self, gh, token: str | None = None, url_for=None, notifier: Notifier | None = None,
                 notify_user: str = "", workroot: str | None = None):
        self.gh = gh
        self.token = token
        self.url_for = url_for or (lambda full: f"https://github.com/{full}.git")
        self.notifier = notifier or Notifier()
        self.notify_user = notify_user
        self.workroot = workroot

    def mention(self, cfg: ForkConfig) -> str:
        try:
            return cfg.notify or self.notify_user or self.gh.login()
        except Exception:
            return ""

    def refresh_batch_sources(self, cfg: ForkConfig) -> bool:
        if not cfg.batch_owner or not cfg.batch_name_filter:
            return False
        needle = cfg.batch_name_filter.lower()
        repos = self.gh.list_repositories(cfg.batch_owner)
        matches = [
            repo for repo in repos
            if not repo.get("archived")
            and not repo.get("disabled")
            and needle in str(repo.get("name") or "").lower()
        ]
        old_urls = {s.url.lower() for s in cfg.sources}
        new_urls: set[str] = set()
        sources: list = []
        existing_dirs = {s.dir.lower(): s.dir for s in cfg.sources if s.dir}
        for repo in matches:
            url = str(repo.get("clone_url") or "")
            if not url:
                continue
            new_urls.add(url.lower())
            existing = next((s for s in cfg.sources if s.url.lower() == url.lower()), None)
            if existing:
                sources.append(existing)
                continue
            name = str(repo.get("name") or "repo").lstrip(".")
            dir_name = name
            base = dir_name
            n = 2
            used = {s.dir.lower() for s in sources if s.dir}
            while dir_name.lower() in used:
                dir_name = f"{base}-{n}"
                n += 1
            sources.append(Source(url=url, dir=dir_name))
        cfg.sources = sources
        cfg.layout = "monorepo"
        cfg.validate()
        return old_urls != new_urls

    # ------------------------------------------------------------------
    def sync(self, cfg: ForkConfig, allow_direct: bool = False, user_initiated: bool = False) -> Outcome:
        self.refresh_batch_sources(cfg)
        cfg.validate()
        mask_config(cfg)
        repo = self.gh.get_repo(cfg.target)
        if not repo:
            raise SyncError("Target repository does not exist or the token cannot access it.")
        if not repo.get("private"):
            raise SyncError("Target repository is PUBLIC. Fork Center only writes into private repositories. "
                            "Make it private first.")
        if repo.get("archived"):
            raise SyncError("Target repository is archived.")
        wb = repo.get("default_branch") or "main"

        with tempfile.TemporaryDirectory(prefix="fc-", dir=self.workroot) as tmp:
            g = Git(os.path.join(tmp, "repo"), self.token)
            g.init()
            turl = self.url_for(cfg.target)
            specs = ["+refs/heads/*:refs/remotes/origin/*"]
            if cfg.layout == "mirror":
                specs.append("+refs/tags/*:refs/origin-tags/*")
            g.fetch(turl, specs)
            heads = g.refs("refs/remotes/origin/")
            old_up = heads.get(UPSTREAM_BRANCH)
            notes: list[str] = []

            if cfg.layout == "mirror":
                result = self._mirror(g, cfg, turl, heads, old_up, notes, wb)
                if isinstance(result, Outcome):
                    self._announce(cfg, result)
                    return result
                new_up, states, force_up = result
            else:
                new_up, states = self._monorepo(g, cfg, heads, old_up, wb)
                force_up = False

            outcome = self._integrate(g, cfg, tmp, turl, heads, wb, old_up, new_up, states,
                                      force_up, allow_direct, user_initiated, notes)
            self._announce(cfg, outcome)
            return outcome

    # ------------------------------------------------------------------
    def _mirror(self, g: Git, cfg: ForkConfig, turl: str, heads: dict, old_up: str | None,
                notes: list[str], wb: str):
        src = cfg.sources[0]
        branch = src.branch or g.remote_default_branch(src.url)
        g.fetch(src.url, ["+refs/heads/*:refs/up/heads/*", "+refs/tags/*:refs/up/tags/*"])
        up_heads = g.refs("refs/up/heads/")
        up_tags = g.refs("refs/up/tags/")
        up_heads, up_tags = g.rewrite_history(up_heads, up_tags)
        new_up = up_heads.get(branch)
        if not new_up:
            raise SyncError("The configured source branch does not exist upstream.")

        if not heads:  # brand-new, empty target: push a full mirror
            specs = [f"{sha}:refs/heads/{b}" for b, sha in up_heads.items() if not b.startswith("fork-center/")]
            specs += [f"{sha}:refs/tags/{t}" for t, sha in up_tags.items()]
            specs.append(f"{new_up}:refs/heads/{UPSTREAM_BRANCH}")
            for chunk in _chunks(specs, 300):
                g.push(turl, chunk, atomic=True)
            self._set_default_branch(cfg.target, branch)
            return Outcome("created", f"Private mirror created with {len(up_heads)} branch(es) and {len(up_tags)} tag(s).")

        if old_up is None:
            raise SyncError("The target repository already has content but is not a Fork Center mirror. "
                            "Use a new/empty repository, or layout 'monorepo'.")

        # Mirror other branches (fast-forward only) and new tags. Never overwrite diverged branches.
        specs, diverged = [], []
        for name, sha in up_heads.items():
            if name in (branch, wb) or name.startswith("fork-center/"):
                continue
            current = heads.get(name)
            if current == sha:
                continue
            if current is None or g.is_ancestor(current, sha):
                specs.append(f"{sha}:refs/heads/{name}")
            else:
                diverged.append(name)
        origin_tags = g.refs("refs/origin-tags/")
        specs += [f"{sha}:refs/tags/{t}" for t, sha in up_tags.items() if t not in origin_tags]
        for chunk in _chunks(specs, 100):
            p = g.push(turl, chunk, check=False)
            if p.returncode != 0:
                log.warn("Some side branches or tags could not be mirrored; they will be retried next run.")
        if diverged:
            notes.append(f"{len(diverged)} other branch(es) were changed by you and upstream and were left untouched: "
                         + ", ".join(f"`{d}`" for d in sorted(diverged)[:20]))

        force = bool(old_up) and not g.is_ancestor(old_up, new_up)
        if force:
            notes.append("Upstream rewrote its history (force-push).")
        state = SourceState(src, branch, old_up, new_up)
        return new_up, [state], force

    # ------------------------------------------------------------------
    def _monorepo(self, g: Git, cfg: ForkConfig, heads: dict, old_up: str | None, wb: str):
        previous: dict[str, str] = {}
        is_mirror_migration = False
        if old_up:
            for line in g.out("log", "-1", "--format=%B", old_up).splitlines():
                if line.startswith(TRAILER):
                    parts = line[len(TRAILER):].split()
                    if len(parts) >= 2:
                        previous[parts[0]] = parts[1]
            is_mirror_migration = not previous and cfg.layout == "monorepo"

        main = heads.get(wb)
        if main and not old_up:  # adding upstream folders into an existing, non-Fork-Center repo
            existing = {n.lower() for n in g.out("ls-tree", "--name-only", main).splitlines()}
            clash = [s.dir for s in cfg.sources if s.dir.lower() in existing]
            if clash:
                raise SyncError("Folder name(s) already exist in the target repository: " + ", ".join(clash)
                                + ". Choose another folder with =folder.")

        entries, states, trailers = [], [], []
        source_results: dict[int, tuple[str, str, str]] = {}

        def fetch_source(index: int, src: Source) -> tuple[int, str, str, str]:
            branch = src.branch or g.remote_default_branch(src.url)
            ref = f"refs/fc/src/{index}"
            g.fetch(src.url, [f"+refs/heads/{branch}:{ref}"], depth=1)
            sha = g.rev(ref)
            if not sha:
                raise SyncError(f"A source branch could not be fetched: {src.web_url()}")
            return index, branch, sha, ref

        with ThreadPoolExecutor(max_workers=min(8, max(1, len(cfg.sources)))) as pool:
            futures = [pool.submit(fetch_source, i, src) for i, src in enumerate(cfg.sources)]
            for future in as_completed(futures):
                i, branch, sha, ref = future.result()
                source_results[i] = (branch, sha, ref)

        for i, src in enumerate(cfg.sources):
            branch, sha, _ = source_results[i]
            entries.append(f"040000 tree {g.tree(sha)}\t{src.dir}")
            states.append(SourceState(src, branch, previous.get(src.dir), sha))
            trailers.append(f"{TRAILER} {src.dir} {sha} {src.web_url()} {branch}")

        if is_mirror_migration and main:
            wt = os.path.join(os.path.dirname(g.path), "mirror-to-monorepo")
            g.run("worktree", "add", "-q", "--detach", wt, main)
            try:
                g.run("read-tree", "--empty", cwd=wt)
                g.run("read-tree", "--prefix=" + cfg.sources[0].dir + "/", main, cwd=wt)
                for i, src in enumerate(cfg.sources[1:], start=1):
                    sha = g.rev(f"refs/fc/src/{i}")
                    g.run("read-tree", "--prefix=" + src.dir + "/", sha, cwd=wt)
                new_tree = g.out("write-tree", cwd=wt)
            finally:
                g.run("worktree", "remove", "--force", wt, check=False)
            message = "Fork Center: mirror converted to monorepo\n\n" + "\n".join(trailers)
            new_up = g.out("commit-tree", new_tree, "-p", main, "-m", message)
            return new_up, states

        new_tree = g.out("mktree", input="\n".join(entries) + "\n")
        if old_up and g.tree(old_up) == new_tree:
            return old_up, states
        changed = [st.source.dir for st in states if st.changed]
        message = "Fork Center: upstream snapshot\n\nUpdated: " + (", ".join(changed) or "layout") + "\n\n" + "\n".join(trailers)
        args = ["commit-tree", new_tree, "-m", message]
        if old_up:
            args += ["-p", old_up]
        return g.out(*args), states

    # ------------------------------------------------------------------
    def _integrate(self, g: Git, cfg: ForkConfig, tmp: str, turl: str, heads: dict, wb: str,
                   old_up: str | None, new_up: str, states: list[SourceState], force_up: bool,
                   allow_direct: bool, user_initiated: bool, notes: list[str]) -> Outcome:
        main = heads.get(wb)
        up_changed = new_up != old_up
        up_spec = f"{'+' if force_up else ''}{new_up}:refs/heads/{UPSTREAM_BRANCH}"

        if main is None:
            g.push(turl, [f"{new_up}:refs/heads/{wb}", up_spec], atomic=True)
            self._set_default_branch(cfg.target, wb)
            return Outcome("created", "Private repository filled with the upstream content.")

        if up_changed:
            g.push(turl, [up_spec])

        if main == new_up or g.is_ancestor(new_up, main):
            return Outcome("up-to-date", "Already up to date.")
        if g.is_ancestor(main, new_up):
            g.push(turl, [f"{new_up}:refs/heads/{wb}"])
            return Outcome("fast-forward", "No own modifications found - updated directly.")
        if old_up and main == old_up:
            g.push(turl, [f"+{new_up}:refs/heads/{wb}"])
            return Outcome("reset", "Upstream rewrote its history; you had no modifications, so the branch was replaced.")
        if not up_changed and not user_initiated:
            return Outcome("waiting", "No new upstream changes since the last update pull request.")

        report = analyze(g, main, new_up, tmp, MERGE_MESSAGE, with_commits=(cfg.layout == "mirror"))
        if allow_direct and report.clean and not report.files:
            p = g.push(turl, [f"{report.merge_commit}:refs/heads/{wb}"], check=False)
            if p.returncode == 0:
                return Outcome("merged", "Upstream changes did not touch your modifications and were merged directly.",
                               risk="low")
            notes.append("A direct merge was rejected because the branch moved meanwhile; opened a pull request instead.")

        return self._pull_request(g, cfg, tmp, turl, heads, wb, old_up, new_up, states, report,
                                  up_changed, notes)

    def _pull_request(self, g, cfg, tmp, turl, heads, wb, old_up, new_up, states, report, up_changed, notes):
        existing = heads.get(UPDATE_BRANCH)
        main = heads.get(wb)
        if main and g.merge_base(main, new_up) is None:
            shared = try_merge(g, main, new_up, tmp, MERGE_MESSAGE, allow_unrelated=True)
            if shared:
                g.push(turl, [f"+{shared}:refs/heads/{UPDATE_BRANCH}"])
                notes.append("The target and upstream histories had no common commit; a merge commit based on your target branch was created.")
            else:
                g.push(turl, [f"+{main}:refs/heads/{UPDATE_BRANCH}"])
                notes.append("The histories had no common commit and could not be merged safely; the update branch now starts from your target branch.")
        elif existing is None or existing == new_up or g.is_ancestor(existing, new_up) \
                or (old_up and g.is_ancestor(existing, old_up)):
            if existing != new_up:
                g.push(turl, [f"+{new_up}:refs/heads/{UPDATE_BRANCH}"])
        else:
            # You committed on the update branch (e.g. resolved conflicts) - never overwrite that work.
            merged = try_merge(g, existing, new_up, tmp, MERGE_MESSAGE,
                               allow_unrelated=g.merge_base(existing, new_up) is None)
            if merged:
                g.push(turl, [f"{merged}:refs/heads/{UPDATE_BRANCH}"])
                notes.append("You had commits on the update branch; the new upstream changes were merged on top of them.")
            else:
                notes.append("You have commits on `fork-center/update` that conflict with the newest upstream changes. "
                             "The branch was left as it is; merge `fork-center/upstream` into it manually.")

        mention = self.mention(cfg)
        title = pr_title(report)
        body = pr_body(cfg, report, states, mention, wb, notes)
        pr = self.gh.find_open_pr(cfg.target, UPDATE_BRANCH, wb)
        if pr:
            self.gh.update_pr(cfg.target, pr["number"], title, body)
            if up_changed:
                self.gh.comment(cfg.target, pr["number"], pr_update_comment(report, mention))
            return Outcome("pr-updated", "Update pull request refreshed.", pr.get("html_url"), report.risk, notes)

        pr = self.gh.create_pr(cfg.target, UPDATE_BRANCH, wb, title, body)
        try:
            self.gh.ensure_label(cfg.target, LABEL, "8250df", "Upstream update by Fork Center")
            self.gh.add_labels(cfg.target, pr["number"], [LABEL])
            if mention:
                self.gh.add_assignees(cfg.target, pr["number"], [mention])
        except Exception as exc:
            log.warn(f"Could not label/assign the pull request: {exc}")
        return Outcome("pr-opened", "You have modifications - opened an update pull request.",
                       pr.get("html_url"), report.risk, notes)

    # ------------------------------------------------------------------
    def _set_default_branch(self, full: str, branch: str) -> None:
        try:
            self.gh.update_repo(full, default_branch=branch)
        except Exception as exc:
            log.warn(f"Could not set the default branch: {exc}")

    def _announce(self, cfg: ForkConfig, outcome: Outcome) -> None:
        if outcome.status not in ("created", "pr-opened", "pr-updated", "merged", "reset"):
            return
        if not self.notifier.enabled:
            return
        title = {
            "created": "Fork Center: shadow fork ready",
            "pr-opened": f"Fork Center: update PR ({(outcome.risk or '').upper()} overwrite risk)",
            "pr-updated": f"Fork Center: update PR refreshed ({(outcome.risk or '').upper()} overwrite risk)",
            "merged": "Fork Center: upstream changes merged",
            "reset": "Fork Center: upstream rewrote history",
        }[outcome.status]
        link = outcome.link or f"https://github.com/{cfg.target}"
        self.notifier.send(title, f"{cfg.target}: {outcome.summary}", link)


def _chunks(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i:i + size]
