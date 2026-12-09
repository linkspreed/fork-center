"""Local test harness: real git repositories on disk + a fake GitHub API."""
from __future__ import annotations

import os
import subprocess
import tempfile

ENV = dict(os.environ, GIT_AUTHOR_NAME="Tester", GIT_AUTHOR_EMAIL="t@example.com",
           GIT_COMMITTER_NAME="Tester", GIT_COMMITTER_EMAIL="t@example.com",
           GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")


def git(cwd, *args, check=True):
    p = subprocess.run(["git", *args], cwd=cwd, env=ENV, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr}")
    return p.stdout.strip()


class Upstream:
    """A bare 'remote' repo plus a working clone used to create commits."""

    def __init__(self, root, name, branch="main"):
        self.bare = os.path.join(root, "upstream", name + ".git")
        self.work = os.path.join(root, "upstream-work", name)
        os.makedirs(self.bare)
        git(self.bare, "init", "-q", "--bare", "-b", branch)
        os.makedirs(self.work)
        git(self.work, "init", "-q", "-b", branch)
        git(self.work, "remote", "add", "origin", self.bare)
        self.url = "file://" + self.bare
        self.branch = branch

    def commit(self, files: dict, message="change", push=True):
        for path, content in files.items():
            full = os.path.join(self.work, path)
            if content is None:
                os.remove(full)
                continue
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w") as fh:
                fh.write(content)
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", message)
        if push:
            git(self.work, "push", "-q", "origin", "HEAD")
        return git(self.work, "rev-parse", "HEAD")


class FakeGitHub:
    def __init__(self, root, login="me"):
        self.root = root
        self._login = login
        self.repos: dict[str, dict] = {}
        self.prs: list[dict] = []
        self.comments: list[tuple] = []
        self.issues: list[dict] = []
        self.disabled_actions: set[str] = set()

    def path(self, full):
        return os.path.join(self.root, "targets", full + ".git")

    def url_for(self, full):
        return "file://" + self.path(full)

    def login(self):
        return self._login

    def add_existing(self, full, private=True, default_branch="main"):
        os.makedirs(self.path(full))
        git(self.path(full), "init", "-q", "--bare", "-b", default_branch)
        self.repos[full] = {"private": private, "default_branch": default_branch}

    def get_repo(self, full):
        repo = self.repos.get(full)
        if not repo:
            return None
        head = git(self.path(full), "symbolic-ref", "--short", "HEAD")
        return dict(repo, default_branch=head)

    def create_repo(self, full, description):
        self.add_existing(full)
        self.repos[full]["description"] = description
        return {"private": True}

    def update_repo(self, full, **fields):
        if "default_branch" in fields:
            git(self.path(full), "symbolic-ref", "HEAD", "refs/heads/" + fields["default_branch"])

    def disable_actions(self, full):
        self.disabled_actions.add(full)

    def license_spdx(self, slug):
        return None

    def find_open_pr(self, full, head, base):
        for pr in self.prs:
            if pr["repo"] == full and pr["head"] == head and pr["base"] == base and pr["state"] == "open":
                return pr
        return None

    def create_pr(self, full, head, base, title, body):
        pr = {"repo": full, "head": head, "base": base, "title": title, "body": body,
              "state": "open", "number": len(self.prs) + 1, "html_url": f"https://pr/{len(self.prs) + 1}"}
        self.prs.append(pr)
        return pr

    def update_pr(self, full, number, title, body):
        self.prs[number - 1].update(title=title, body=body)

    def comment(self, full, number, body):
        self.comments.append((full, number, body))

    def ensure_label(self, *a):
        pass

    def add_labels(self, *a):
        pass

    def add_assignees(self, *a):
        pass

    def find_open_issue(self, full, title):
        return None


class Clone:
    """A user's local clone of a shadow fork, to simulate own modifications."""

    def __init__(self, url, root, name="clone"):
        self.dir = tempfile.mkdtemp(dir=root, prefix=name)
        git(root, "clone", "-q", url, self.dir)

    def commit(self, files, message="my change", branch=None):
        if branch:
            git(self.dir, "checkout", "-q", branch)
        for path, content in files.items():
            full = os.path.join(self.dir, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w") as fh:
                fh.write(content)
        git(self.dir, "add", "-A")
        git(self.dir, "commit", "-q", "-m", message)
        git(self.dir, "push", "-q", "origin", "HEAD")


def show(bare_path, ref, path):
    return git(bare_path, "show", f"{ref}:{path}")


def rev(bare_path, ref):
    return git(bare_path, "rev-parse", "--verify", "-q", ref, check=False) or None
