"""Request parsing and the per-fork configuration that is stored as a secret."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import asdict, dataclass, field
from urllib.parse import urlparse

from . import log

SECRET_PREFIX = "FC_FORK_"
NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/+-]{1,200}$")
SPLIT_RE = re.compile(r"[\s,;]+")
LAYOUTS = ("mirror", "monorepo")


class ConfigError(Exception):
    """The request or configuration is invalid."""


def _valid_branch(branch: str) -> bool:
    return (
        bool(BRANCH_RE.match(branch))
        and ".." not in branch
        and not branch.startswith(("-", "/"))
        and not branch.endswith(("/", ".lock"))
    )


@dataclass
class Source:
    url: str
    branch: str | None = None  # None = follow the upstream default branch
    dir: str = ""              # folder inside a monorepo

    def _parts(self) -> list[str]:
        return [p for p in urlparse(self.url).path.split("/") if p]

    def repo_name(self) -> str:
        parts = self._parts()
        return parts[-1].removesuffix(".git") if parts else "repo"

    def owner_name(self) -> str:
        parts = self._parts()
        return parts[-2] if len(parts) >= 2 else "upstream"

    def github_slug(self) -> str | None:
        p = urlparse(self.url)
        if (p.hostname or "").lower() == "github.com":
            parts = self._parts()
            if len(parts) >= 2:
                return f"{parts[0]}/{parts[1].removesuffix('.git')}"
        return None

    def web_url(self) -> str:
        return self.url.removesuffix(".git")

    def same_as(self, other: "Source") -> bool:
        return self.url.lower() == other.url.lower() and (self.branch or "") == (other.branch or "")


@dataclass
class ForkConfig:
    target: str
    layout: str
    sources: list[Source]
    notify: str = ""
    auto_merge_safe: bool = False
    disable_actions: bool = True
    batch_owner: str = ""
    batch_name_filter: str = ""
    v: int = 1

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"), sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> "ForkConfig":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ConfigError("Stored fork configuration is not valid JSON") from exc
        sources = [Source(**{k: s.get(k) for k in ("url", "branch", "dir") if k in s}) for s in data.get("sources", [])]
        cfg = cls(
            target=data["target"],
            layout=data["layout"],
            sources=sources,
            notify=data.get("notify", "") or "",
            auto_merge_safe=bool(data.get("auto_merge_safe", False)),
            disable_actions=bool(data.get("disable_actions", True)),
            batch_owner=data.get("batch_owner", "") or "",
            batch_name_filter=data.get("batch_name_filter", "") or "",
            v=int(data.get("v", 1)),
        )
        cfg.validate()
        return cfg

    def validate(self) -> None:
        if self.layout not in LAYOUTS:
            raise ConfigError(f"Unknown layout '{self.layout}'")
        if not self.sources:
            raise ConfigError("At least one source repository is required")
        if self.layout == "mirror" and len(self.sources) != 1:
            raise ConfigError("A mirror has exactly one source. Use layout 'monorepo' for several sources.")
        if self.layout == "monorepo":
            seen: set[str] = set()
            for s in self.sources:
                if not s.dir or not NAME_RE.match(s.dir) or s.dir.startswith("."):
                    raise ConfigError("Invalid folder name in monorepo configuration")
                if s.dir.lower() in seen:
                    raise ConfigError("Two sources use the same folder name")
                seen.add(s.dir.lower())


def mask_source(s: Source) -> None:
    log.mask(s.url, s.web_url(), s.github_slug(), s.repo_name(), s.dir, s.branch)


def mask_config(cfg: ForkConfig) -> None:
    log.mask(cfg.target, cfg.target.split("/", 1)[-1], cfg.notify)
    for s in cfg.sources:
        mask_source(s)


def parse_source(entry: str) -> Source:
    """Parse one source entry.

    Accepted forms (optional ``#branch`` and ``=folder`` suffixes)::

        https://github.com/owner/repo
        https://github.com/owner/repo/tree/develop
        owner/repo#develop=backend
        git@github.com:owner/repo.git
        https://gitlab.com/group/project
    """
    raw = entry.strip()
    if not raw:
        raise ConfigError("Empty source entry")
    folder: str | None = None
    if "=" in raw:
        raw, folder = raw.rsplit("=", 1)
        folder = folder.strip()
        if not NAME_RE.match(folder) or folder.startswith("."):
            raise ConfigError("Invalid folder name (allowed: letters, digits, '.', '_', '-'; not starting with '.')")
    branch: str | None = None
    if "#" in raw:
        raw, branch = raw.split("#", 1)
        branch = branch.strip() or None
    raw = raw.strip()

    ssh = re.match(r"^git@github\.com:([^/]+)/(.+?)(?:\.git)?/?$", raw)
    if ssh:
        raw = f"https://github.com/{ssh.group(1)}/{ssh.group(2)}"
    elif re.match(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$", raw):
        raw = f"https://github.com/{raw}"

    p = urlparse(raw)
    if p.scheme != "https" or not p.hostname:
        raise ConfigError("Only https:// links (or owner/repo) are supported as sources")
    if p.username or p.password:
        raise ConfigError("Never put credentials into a link")
    parts = [x for x in p.path.split("/") if x]
    host = p.hostname.lower()
    if host in ("github.com", "www.github.com"):
        if len(parts) < 2:
            raise ConfigError("A GitHub link must look like https://github.com/owner/repo")
        owner, name = parts[0], parts[1].removesuffix(".git")
        if len(parts) >= 4 and parts[2] == "tree" and branch is None:
            branch = "/".join(parts[3:])
        if not OWNER_RE.match(owner) or not NAME_RE.match(name):
            raise ConfigError("Invalid GitHub owner or repository name")
        url = f"https://github.com/{owner}/{name}.git"
    else:
        if "-" in parts:  # GitLab browser links: /group/project/-/tree/branch
            i = parts.index("-")
            if branch is None and len(parts) > i + 2 and parts[i + 1] == "tree":
                branch = "/".join(parts[i + 2:])
            parts = parts[:i]
        if not parts:
            raise ConfigError("Source link has no repository path")
        name = parts[-1].removesuffix(".git")
        if not NAME_RE.match(name):
            raise ConfigError("Invalid repository name in source link")
        url = f"https://{p.netloc}/{'/'.join(parts[:-1] + [name])}.git"
    if branch is not None and not _valid_branch(branch):
        raise ConfigError("Invalid branch name")
    return Source(url=url, branch=branch, dir=folder or "")


def parse_sources(text: str) -> list[Source]:
    entries = [e for e in SPLIT_RE.split(text or "") if e.strip()]
    if not entries:
        raise ConfigError("No source repository given")
    sources = [parse_source(e) for e in entries]
    unique: list[Source] = []
    for s in sources:
        if not any(s.same_as(u) for u in unique):
            unique.append(s)
    return unique


def assign_dirs(new: list[Source], existing: list[Source] | tuple = ()) -> None:
    """Give every new source a unique folder name (the repository name by default)."""
    used = {s.dir.lower() for s in existing if s.dir}
    for s in new:
        explicit = bool(s.dir)
        candidate = s.dir or s.repo_name().lstrip(".") or "repo"
        if candidate.lower() in used:
            if explicit:
                raise ConfigError("Folder name is already used in this monorepo")
            base = f"{s.owner_name()}-{s.repo_name().lstrip('.') or 'repo'}"
            candidate, n = base, 2
            while candidate.lower() in used:
                candidate, n = f"{base}-{n}", n + 1
        if not NAME_RE.match(candidate):
            raise ConfigError("Could not derive a valid folder name; add =folder to the source")
        s.dir = candidate
        used.add(candidate.lower())


def parse_target(text: str, default_owner: str) -> str | None:
    t = (text or "").strip()
    if not t:
        return None
    if t.startswith(("http://", "https://")):
        p = urlparse(t)
        if (p.hostname or "").lower() not in ("github.com", "www.github.com"):
            raise ConfigError("The target must be a GitHub repository")
        parts = [x for x in p.path.split("/") if x]
        if len(parts) < 2:
            raise ConfigError("Target link must look like https://github.com/owner/name")
        owner, name = parts[0], parts[1]
    elif "/" in t:
        owner, name = t.split("/", 1)
    else:
        owner, name = default_owner, t
    name = name.strip().removesuffix(".git")
    owner = owner.strip()
    if not OWNER_RE.match(owner) or not NAME_RE.match(name) or name in (".", ".."):
        raise ConfigError("Invalid target repository name")
    return f"{owner}/{name}"


def resolve_layout(requested: str, count: int) -> str:
    requested = (requested or "auto").strip().lower()
    if requested == "auto":
        return "mirror" if count == 1 else "monorepo"
    if requested not in LAYOUTS:
        raise ConfigError("Layout must be auto, mirror or monorepo")
    if requested == "mirror" and count != 1:
        raise ConfigError("A mirror takes exactly one source; use monorepo for several")
    return requested


def fork_id(salt: str, target: str) -> str:
    """Opaque, stable ID for a target repository (keyed hash, so it reveals nothing)."""
    if not salt or len(salt) < 16:
        raise ConfigError("Secret FC_SALT is missing or too short (use at least 32 random characters)")
    return hmac.new(salt.encode(), target.lower().encode(), hashlib.sha256).hexdigest()[:20].upper()


def as_bool(value: object, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Request:
    operation: str
    sources: list[Source] = field(default_factory=list)
    target: str | None = None
    new_target: str | None = None
    old_source: str | None = None
    new_source: str | None = None
    batch_owner: str = ""
    batch_name_filter: str = ""
    batch_target_name: str = ""
    profile_owner: str = ""
    profile_target_name: str = ""
    layout: str = "auto"
    auto_merge_safe: bool = False
    disable_actions: bool = True
