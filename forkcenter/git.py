"""Thin wrapper around the git command line.

All output is captured (never streamed to the public log). The access token
is passed as an HTTP header through environment variables, so it never
appears inside a remote URL.
"""
from __future__ import annotations

import base64
import os
import subprocess

from . import log


class GitError(Exception):
    pass


class Git:
    def __init__(self, path: str, token: str | None = None,
                 name: str = "Fork Center", email: str = "fork-center@users.noreply.github.com"):
        self.path = path
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG_")}
        env.update(
            GIT_TERMINAL_PROMPT="0",
            GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email,
            GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email,
            LC_ALL="C",
        )
        if token:
            basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            log.mask(token, basic)
            env["GIT_CONFIG_COUNT"] = "1"
            env["GIT_CONFIG_KEY_0"] = "http.https://github.com/.extraheader"
            env["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: basic {basic}"
        self.env = env
        self._empty_tree: str | None = None

    # -- basics -----------------------------------------------------------
    def run(self, *args: str, check: bool = True, cwd: str | None = None,
            input: str | None = None) -> subprocess.CompletedProcess:
        proc = subprocess.run(["git", *args], cwd=cwd or self.path, env=self.env,
                              capture_output=True, text=True, input=input)
        if check and proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[-1500:]
            raise GitError(f"git {args[0]} failed (exit {proc.returncode}): {detail}")
        return proc

    def out(self, *args: str, cwd: str | None = None, input: str | None = None) -> str:
        return self.run(*args, cwd=cwd, input=input).stdout.strip()

    def init(self) -> None:
        os.makedirs(self.path, exist_ok=True)
        self.run("init", "-q")
        for key, value in (("gc.auto", "0"), ("advice.detachedHead", "false"),
                           ("http.postBuffer", "524288000"), ("core.autocrlf", "false"),
                           ("merge.renames", "true"), ("init.defaultBranch", "main")):
            self.run("config", key, value)

    # -- queries ----------------------------------------------------------
    def rev(self, ref: str) -> str | None:
        p = self.run("rev-parse", "--verify", "-q", f"{ref}^{{commit}}", check=False)
        return p.stdout.strip() if p.returncode == 0 and p.stdout.strip() else None

    def tree(self, ref: str) -> str:
        return self.out("rev-parse", f"{ref}^{{tree}}")

    def empty_tree(self) -> str:
        if not self._empty_tree:
            self._empty_tree = self.out("mktree", input="")
        return self._empty_tree

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        p = self.run("merge-base", "--is-ancestor", ancestor, descendant, check=False)
        if p.returncode in (0, 1):
            return p.returncode == 0
        raise GitError("merge-base --is-ancestor failed")

    def merge_base(self, a: str, b: str) -> str | None:
        p = self.run("merge-base", a, b, check=False)
        return p.stdout.strip() if p.returncode == 0 and p.stdout.strip() else None

    def refs(self, prefix: str) -> dict[str, str]:
        text = self.out("for-each-ref", "--format=%(refname) %(objectname)", prefix)
        result: dict[str, str] = {}
        for line in text.splitlines():
            ref, sha = line.rsplit(" ", 1)
            result[ref[len(prefix):]] = sha
        return result

    def remote_default_branch(self, url: str) -> str:
        text = self.out("ls-remote", "--symref", url, "HEAD")
        for line in text.splitlines():
            if line.startswith("ref:"):
                return line.split()[1].removeprefix("refs/heads/")
        raise GitError("Could not detect the default branch of a source (is the repository empty?)")

    # -- network ----------------------------------------------------------
    def fetch(self, url: str, refspecs: list[str], depth: int | None = None) -> None:
        args = ["fetch", "-q", "--no-tags"]
        if depth:
            args.append(f"--depth={depth}")
        self.run(*args, url, *refspecs)

    def push(self, url: str, refspecs: list[str], atomic: bool = False,
             check: bool = True) -> subprocess.CompletedProcess:
        args = ["push", "-q"]
        if atomic:
            args.append("--atomic")
        return self.run(*args, url, *refspecs, check=check)
