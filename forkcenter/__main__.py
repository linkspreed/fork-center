"""Command line entry point used by the workflows.

    python3 -m forkcenter mask-inputs   hide the workflow_dispatch inputs in the log
    python3 -m forkcenter prepare       resolve the request and output the opaque fork ID
    python3 -m forkcenter manage        add / sync / remove / unregister (manual workflow)
    python3 -m forkcenter plan          list registered forks for the scheduled sync
    python3 -m forkcenter sync          sync one fork (config in FC_CONFIG)
    python3 -m forkcenter keepalive     keep scheduled workflows from being auto-disabled
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone

from . import log
from .config import (SECRET_PREFIX, SPLIT_RE, ConfigError, ForkConfig, Request, as_bool, assign_dirs,
                     fork_id, mask_config, mask_source, parse_source, parse_sources, parse_target,
                     resolve_layout)
from .engine import Engine, Outcome, SyncError
from .git import GitError
from .github import GitHub, GitHubError
from .notify import Notifier
from .report import FAILURE_TITLE, failure_body

OPERATIONS = ("add", "sync", "remove", "update", "batch", "profile", "unregister")


# ---------------------------------------------------------------- helpers
def env(name: str, required: bool = True) -> str:
    value = os.environ.get(name, "")
    if required and not value:
        raise ConfigError(f"Required secret or variable {name} is not set")
    return value


REQUEST_KEYS = ("operation", "sources", "target", "new_target", "old_source", "new_source",
                "batch_owner", "batch_name_filter", "batch_target_name", "profile_owner",
                "profile_target_name", "layout", "auto_merge_safe", "disable_actions")


def read_inputs() -> dict:
    """Inputs of the manual run.

    Stealth mode: if both 'sources' and 'target' are empty, the request is read
    from the secret FC_REQUEST (JSON) instead, so it never appears anywhere public.
    """
    inputs: dict = {}
    if os.environ.get("FC_INPUTS_JSON"):
        inputs = json.loads(os.environ["FC_INPUTS_JSON"])
    else:
        path = os.environ.get("GITHUB_EVENT_PATH")
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                inputs = (json.load(fh) or {}).get("inputs") or {}
    if not str(inputs.get("sources") or "").strip() and not str(inputs.get("target") or "").strip():
        raw = os.environ.get("FC_REQUEST", "").strip()
        if raw:
            try:
                secret_request = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ConfigError("Secret FC_REQUEST is not valid JSON") from exc
            merged = dict(inputs)
            merged.update({k: v for k, v in secret_request.items() if k in REQUEST_KEYS})
            return merged
    return inputs


def output(name: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{name}={value}\n")
    else:
        print(f"{name}={value}")


def build_request(inputs: dict) -> Request:
    op = (inputs.get("operation") or "add").strip().lower()
    if op not in OPERATIONS:
        raise ConfigError(f"Unknown operation. Use one of: {', '.join(OPERATIONS)}")
    raw_sources = inputs.get("sources") or ""
    sources = parse_sources(raw_sources) if raw_sources.strip() else []
    if op in ("add", "remove") and not sources:
        raise ConfigError("Please paste at least one source repository link")
    for s in sources:
        mask_source(s)
    old_source = (inputs.get("old_source") or "").strip()
    new_source = (inputs.get("new_source") or "").strip()
    if old_source:
        mask_source(parse_source(old_source))
    if new_source:
        mask_source(parse_source(new_source))
    batch_owner = (inputs.get("batch_owner") or "").strip()
    batch_name_filter = (inputs.get("batch_name_filter") or "").strip()
    batch_target_name = (inputs.get("batch_target_name") or "").strip()
    profile_owner = (inputs.get("profile_owner") or "").strip()
    profile_target_name = (inputs.get("profile_target_name") or "").strip()
    if profile_owner:
        log.mask(profile_owner)
    if op == "batch":
        if not batch_owner or not batch_name_filter:
            raise ConfigError("batch requires batch_owner and batch_name_filter")
    if op == "profile":
        profile_owner = profile_owner or batch_owner
        profile_target_name = profile_target_name or batch_target_name
        if not profile_owner:
            raise ConfigError("profile requires profile_owner")
    return Request(operation=op, sources=sources, target=None,
                   new_target=(inputs.get("new_target") or "").strip() or None,
                   old_source=old_source or None,
                   new_source=new_source or None,
                   batch_owner=batch_owner,
                   batch_name_filter=batch_name_filter,
                   batch_target_name=batch_target_name,
                   profile_owner=profile_owner,
                   profile_target_name=profile_target_name,
                   layout=(inputs.get("layout") or "auto"),
                   auto_merge_safe=as_bool(inputs.get("auto_merge_safe"), False),
                   disable_actions=as_bool(inputs.get("disable_actions"), True))


def resolve_target(req: Request, inputs: dict, login: str) -> str:
    target_input = inputs.get("target") or ""
    if req.operation == "batch":
        target_input = req.batch_target_name or target_input
    elif req.operation == "profile":
        target_input = req.profile_target_name or target_input
    target = parse_target(target_input, login)
    if not target:
        if req.operation == "batch":
            safe_filter = re.sub(r"[^A-Za-z0-9._-]+", "-", req.batch_name_filter).strip(".-") or "repos"
            target = f"{login}/{req.batch_owner}-{safe_filter}-monorepo"
        elif req.operation == "profile":
            target = f"{login}/{req.profile_owner}-profile-monorepo"
        elif req.operation == "add" and resolve_layout(req.layout, len(req.sources)) == "mirror":
            target = f"{login}/{req.sources[0].repo_name()}"
        else:
            raise ConfigError("Please enter a target repository (required for monorepos and for "
                              "sync/remove/unregister)")
    log.mask(target, target.split("/", 1)[1])
    return target


def make_engine(gh: GitHub, token: str) -> Engine:
    return Engine(gh, token, notifier=Notifier.from_env(), notify_user=os.environ.get("FC_NOTIFY_USER", ""))


def license_warnings(gh: GitHub, cfg: ForkConfig) -> tuple[str, int]:
    labels, missing = [], 0
    for s in cfg.sources:
        slug = s.github_slug()
        spdx = gh.license_spdx(slug) if slug else None
        if not spdx or spdx == "NOASSERTION":
            missing += 1
        labels.append(f"{slug or s.web_url()} [{spdx or 'no license detected'}]")
    return "; ".join(labels), missing


def public_summary(title: str, outcome: Outcome | None, extra: list[str] = ()) -> None:
    lines = [f"### Fork Center · {title}", ""]
    if outcome:
        lines.append(f"Result: **{outcome.status}**" + (f" · overwrite risk **{outcome.risk}**" if outcome.risk else ""))
    lines += list(extra)
    lines += ["", "_Repository names and links are intentionally hidden because this repository is public. "
              "Check your private repositories and notifications for details._"]
    log.summary("\n".join(lines))


# ---------------------------------------------------------------- commands
def cmd_mask_inputs() -> None:
    inputs = read_inputs()
    for key in ("sources", "target", "batch_target_name", "profile_owner", "profile_target_name"):
        value = inputs.get(key) or ""
        log.mask(value)
        for token in SPLIT_RE.split(value):
            if not token:
                continue
            log.mask(token, token.removesuffix(".git"))
            try:
                mask_source(parse_source(token))
            except ConfigError:
                pass
            for part in token.replace("https://", "").split("/"):
                if part.lower() not in ("github.com", "www.github.com", "tree"):
                    log.mask(part.split("#")[0].split("=")[0])
    log.info("Request details are hidden in this log.")


def cmd_prepare() -> None:
    inputs = read_inputs()
    req = build_request(inputs)
    gh = GitHub(env("FC_TOKEN"))
    target = resolve_target(req, inputs, gh.login())
    output("id", fork_id(env("FC_SALT"), target))
    log.info(f"Operation '{req.operation}' accepted.")


def cmd_manage() -> None:
    inputs = read_inputs()
    req = build_request(inputs)
    token = env("FC_TOKEN")
    gh = GitHub(token)
    target = resolve_target(req, inputs, gh.login())
    fid = fork_id(env("FC_SALT"), target)
    hub = env("GITHUB_REPOSITORY")
    secret_name = SECRET_PREFIX + fid
    existing_json = os.environ.get("FC_EXISTING", "").strip()
    existing = ForkConfig.from_json(existing_json) if existing_json else None
    if existing:
        mask_config(existing)
    engine = make_engine(gh, token)

    if req.operation == "unregister":
        if not existing:
            raise ConfigError("This target is not registered in Fork Center")
        gh.delete_secret(hub, secret_name)
        public_summary("unregister", None, ["✅ Automatic updates stopped. The private repository itself was not touched."])
        return

    if req.operation == "sync":
        if not existing:
            raise ConfigError("This target is not registered in Fork Center")
        outcome = engine.sync(existing, allow_direct=existing.auto_merge_safe, user_initiated=True)
        if existing.batch_owner and existing.batch_name_filter:
            gh.set_secret(hub, secret_name, existing.to_json())
        public_summary("sync", outcome)
        return

    if req.operation == "remove":
        if not existing or existing.layout != "monorepo":
            raise ConfigError("'remove' only works for registered monorepos")
        keep = [s for s in existing.sources if not any(s.same_as(r) or s.url.lower() == r.url.lower()
                                                     for r in req.sources)]
        if len(keep) == len(existing.sources):
            raise ConfigError("None of the given sources is part of this monorepo")
        if not keep:
            raise ConfigError("That would remove every source - use 'unregister' instead")
        existing.sources = keep
        outcome = engine.sync(existing, allow_direct=existing.auto_merge_safe, user_initiated=True)
        gh.set_secret(hub, secret_name, existing.to_json())
        public_summary("remove", outcome, ["✅ Source(s) removed. Their folder disappears via the normal update flow."])
        return

    if req.operation == "update":
        if not existing:
            raise ConfigError("This target is not registered in Fork Center")

        if req.old_source or req.new_source:
            if not req.old_source or not req.new_source:
                raise ConfigError("Both old_source and new_source are required")
            old = parse_source(req.old_source)
            new = parse_source(req.new_source)
            matches = [s for s in existing.sources if s.same_as(old) or s.url.lower() == old.url.lower()]
            if not matches:
                raise ConfigError("The old source link is not registered for this target")
            index = existing.sources.index(matches[0])
            new.dir = existing.sources[index].dir
            existing.sources[index] = new

        old_target = existing.target
        new_target = existing.target
        if req.new_target:
            new_target = parse_target(req.new_target, gh.login())
            if not new_target:
                raise ConfigError("Invalid new target")
            if new_target != old_target:
                if "/" not in req.new_target and new_target.startswith(gh.login() + "/"):
                    pass
                gh.rename_repo(old_target, new_target.split("/", 1)[1])
                existing.target = new_target

        existing.auto_merge_safe = req.auto_merge_safe
        outcome = engine.sync(existing, allow_direct=existing.auto_merge_safe, user_initiated=True)
        gh.set_secret(hub, SECRET_PREFIX + fork_id(env("FC_SALT"), new_target), existing.to_json())
        if new_target != old_target:
            gh.delete_secret(hub, secret_name)
        public_summary("update", outcome, ["✅ Repository settings updated."])
        return

    if req.operation in ("batch", "profile"):
        is_profile = req.operation == "profile"
        cfg = existing or ForkConfig(
            target=target,
            layout="monorepo",
            sources=[],
            auto_merge_safe=req.auto_merge_safe,
            disable_actions=req.disable_actions,
        )
        cfg.target = target
        cfg.layout = "monorepo"
        cfg.auto_merge_safe = req.auto_merge_safe
        cfg.disable_actions = req.disable_actions
        cfg.batch_owner = req.profile_owner if is_profile else req.batch_owner
        cfg.batch_name_filter = "*" if is_profile else req.batch_name_filter
        engine.refresh_batch_sources(cfg)
        if not cfg.sources:
            if is_profile:
                raise ConfigError("No repositories found for the profile owner")
            raise ConfigError("No repositories matched the owner and name filter")

        licenses, missing = license_warnings(gh, cfg)
        repo = gh.get_repo(target)
        extra: list[str] = []
        if repo is None:
            kind = "profile" if is_profile else "batch"
            gh.create_repo(target, f"Private Fork Center {kind} monorepo. Upstream: {licenses}")
            extra.append(f"🔒 A new **private** {kind} monorepo was created.")
            if cfg.disable_actions:
                try:
                    gh.disable_actions(target)
                    extra.append("⏸️ GitHub Actions are disabled in the new repository.")
                except GitHubError as exc:
                    log.warn(f"Could not disable Actions in the new repository: {exc}")
        elif not repo.get("private"):
            raise ConfigError("The target repository is PUBLIC. Fork Center only uses private repositories.")

        outcome = engine.sync(cfg, allow_direct=True, user_initiated=True)
        gh.set_secret(hub, secret_name, cfg.to_json())
        label = "Profile" if is_profile else "Batch"
        extra.append(f"🔁 {label} registered: {len(cfg.sources)} matching repository source(s).")
        if missing:
            extra.append(f"⚠️ {missing} source(s) have no detectable open-source license.")
        public_summary("batch", outcome, extra)
        return

    # ---- add ----
    if existing:
        cfg = existing
        if cfg.layout == "mirror":
            if req.layout == "mirror":
                if len(req.sources) != 1 or not req.sources[0].same_as(cfg.sources[0]):
                    raise ConfigError("The mirror source can only be changed with the update operation.")
            elif req.layout == "monorepo" or len(req.sources) > 1:
                cfg.layout = "monorepo"
                cfg.sources[0].dir = cfg.sources[0].dir or cfg.sources[0].repo_name()
                new = [s for s in req.sources if not any(s.same_as(e) for e in cfg.sources)]
                assign_dirs(new, cfg.sources)
                cfg.sources = cfg.sources + new
            else:
                raise ConfigError("A single-repository mirror cannot be changed to another source.")
        else:
            if req.layout == "mirror":
                raise ConfigError("This target is a monorepo; it cannot become a mirror")
            new = [s for s in req.sources if not any(s.same_as(e) for e in cfg.sources)]
            assign_dirs(new, cfg.sources)
            cfg.sources = cfg.sources + new
        cfg.auto_merge_safe = req.auto_merge_safe
    else:
        layout = resolve_layout(req.layout, len(req.sources))
        if layout == "monorepo":
            assign_dirs(req.sources)
        else:
            req.sources[0].dir = ""
        cfg = ForkConfig(target=target, layout=layout, sources=req.sources,
                         auto_merge_safe=req.auto_merge_safe, disable_actions=req.disable_actions)
    cfg.validate()
    mask_config(cfg)

    licenses, missing = license_warnings(gh, cfg)
    repo = gh.get_repo(target)
    extra: list[str] = []
    if repo is None:
        gh.create_repo(target, f"Private Fork Center mirror. Upstream: {licenses}")
        extra.append("🔒 A new **private** repository was created.")
        if cfg.disable_actions:
            try:
                gh.disable_actions(target)
                extra.append("⏸️ GitHub Actions are disabled in the new repository (upstream workflows will not run).")
            except GitHubError as exc:
                log.warn(f"Could not disable Actions in the new repository: {exc}")
    elif not repo.get("private"):
        raise ConfigError("The target repository is PUBLIC. Fork Center only uses private repositories.")
    outcome = engine.sync(cfg, allow_direct=True, user_initiated=True)
    gh.set_secret(hub, secret_name, cfg.to_json())
    extra.append("🔁 Registered for automatic updates.")
    if missing:
        extra.append(f"⚠️ {missing} source(s) have no detectable open-source license. Without a license you may "
                     "not have the right to use the code - check before using it.")
    public_summary("add", outcome, extra)


def cmd_plan() -> None:
    gh = GitHub(env("FC_TOKEN"))
    names = gh.list_secret_names(env("GITHUB_REPOSITORY"))
    ids = sorted(n[len(SECRET_PREFIX):] for n in names if n.startswith(SECRET_PREFIX))
    if len(ids) > 256:
        log.warn("More than 256 forks registered; only the first 256 are synced per run.")
        ids = ids[:256]
    output("ids", json.dumps(ids))
    output("count", str(len(ids)))
    log.info(f"{len(ids)} registered fork(s).")


def cmd_sync() -> None:
    raw = os.environ.get("FC_CONFIG", "").strip()
    if not raw:
        log.info("No configuration found for this slot (it was probably just unregistered).")
        return
    cfg = ForkConfig.from_json(raw)
    mask_config(cfg)
    token = env("FC_TOKEN")
    gh = GitHub(token)
    engine = make_engine(gh, token)
    try:
        outcome = engine.sync(cfg, allow_direct=cfg.auto_merge_safe)
    except Exception as exc:
        _report_failure(gh, engine, cfg, exc)
        raise
    if cfg.batch_owner and cfg.batch_name_filter:
        try:
            hub = env("GITHUB_REPOSITORY")
            fid = fork_id(env("FC_SALT"), cfg.target)
            gh.set_secret(hub, SECRET_PREFIX + fid, cfg.to_json())
        except Exception as exc:
            log.warn(f"Could not persist refreshed batch source list: {exc}")
    _resolve_failure(gh, cfg)
    log.info(f"Result: {outcome.status}" + (f" (overwrite risk {outcome.risk})" if outcome.risk else ""))
    public_summary("sync", outcome)


def _report_failure(gh: GitHub, engine: Engine, cfg: ForkConfig, exc: Exception) -> None:
    try:
        if gh.get_repo(cfg.target) is None:
            return
        if gh.find_open_issue(cfg.target, FAILURE_TITLE):
            return
        issue = gh.create_issue(cfg.target, FAILURE_TITLE, failure_body(f"{type(exc).__name__}: {exc}",
                                                                          engine.mention(cfg)))
        engine.notifier.send("Fork Center: sync failing", f"{cfg.target}: {exc}", issue.get("html_url"))
    except Exception as inner:
        log.warn(f"Could not record the failure in the private repository: {inner}")


def _resolve_failure(gh: GitHub, cfg: ForkConfig) -> None:
    try:
        issue = gh.find_open_issue(cfg.target, FAILURE_TITLE)
        if issue:
            gh.comment(cfg.target, issue["number"], "✅ Sync works again. Closing automatically.")
            gh.close_issue(cfg.target, issue["number"])
    except Exception as exc:
        log.warn(f"Could not close the failure issue: {exc}")


def cmd_keepalive() -> None:
    """GitHub disables scheduled workflows in public repos after 60 days without activity.
    This adds an empty commit to the default branch when the last one is older than 45 days."""
    gh = GitHub(env("GITHUB_TOKEN"))
    repo = env("GITHUB_REPOSITORY")
    branch = gh.request("GET", f"/repos/{repo}")[1]["default_branch"]
    _, head = gh.request("GET", f"/repos/{repo}/commits/{branch}")
    when = datetime.fromisoformat(head["commit"]["committer"]["date"].replace("Z", "+00:00"))
    age = (datetime.now(timezone.utc) - when).days
    if age < 45:
        log.info(f"Keepalive not needed (last commit {age} day(s) ago).")
        return
    _, commit = gh.request("POST", f"/repos/{repo}/git/commits", {
        "message": "chore: keepalive for scheduled sync [skip ci]",
        "tree": head["commit"]["tree"]["sha"], "parents": [head["sha"]]})
    gh.request("PATCH", f"/repos/{repo}/git/refs/heads/{branch}", {"sha": commit["sha"]})
    log.info("Keepalive commit created.")


COMMANDS = {
    "mask-inputs": cmd_mask_inputs,
    "prepare": cmd_prepare,
    "manage": cmd_manage,
    "plan": cmd_plan,
    "sync": cmd_sync,
    "keepalive": cmd_keepalive,
}


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[1] not in COMMANDS:
        print(__doc__)
        return 2
    try:
        COMMANDS[argv[1]]()
        return 0
    except (ConfigError, SyncError, GitError, GitHubError) as exc:
        log.error(f"{type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
