"""Minimal GitHub REST client (Python standard library only)."""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request


class GitHubError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class GitHub:
    def __init__(self, token: str, api: str = "https://api.github.com"):
        if not token:
            raise GitHubError(0, "Secret FC_TOKEN is missing")
        self.token = token
        self.api = api.rstrip("/")
        self._login: str | None = None

    # -- transport --------------------------------------------------------
    def request(self, method: str, path: str, body: object = None, allow: tuple = ()):
        url = path if path.startswith("http") else self.api + path
        data = json.dumps(body).encode() if body is not None else None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "fork-center",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        last: Exception | None = None
        for attempt in range(4):
            req = urllib.request.Request(url, data=data, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    raw = resp.read()
                    return resp.status, (json.loads(raw) if raw else None)
            except urllib.error.HTTPError as exc:
                if exc.code in allow:
                    return exc.code, None
                if exc.code in (301, 307, 308):
                    location = exc.headers.get("Location")
                    if location:
                        redirect_url = urllib.parse.urljoin(url, location)
                        return self.request(method, redirect_url, body, allow)
                text = exc.read().decode(errors="replace")[:500]
                if exc.code >= 500 and attempt < 3:
                    last = exc
                    time.sleep(2 ** attempt)
                    continue
                raise GitHubError(exc.code, f"GitHub API {method} {path} -> {exc.code}: {text}") from None
            except urllib.error.URLError as exc:
                last = exc
                time.sleep(2 ** attempt)
        raise GitHubError(0, f"GitHub API not reachable: {last}")

    # -- identity / repos -------------------------------------------------
    def login(self) -> str:
        if not self._login:
            _, data = self.request("GET", "/user")
            self._login = data["login"]
        return self._login

    def get_repo(self, full: str) -> dict | None:
        status, data = self.request("GET", f"/repos/{full}", allow=(404,))
        return None if status == 404 else data

    def create_repo(self, full: str, description: str) -> dict:
        owner, name = full.split("/", 1)
        body = {"name": name, "private": True, "description": description[:350],
                "auto_init": False, "has_wiki": False, "has_projects": False}
        path = "/user/repos" if owner.lower() == self.login().lower() else f"/orgs/{owner}/repos"
        _, data = self.request("POST", path, body)
        if not data or not data.get("private"):
            raise GitHubError(0, "Repository was not created as private - aborting")
        return data

    def update_repo(self, full: str, **fields) -> dict:
        _, data = self.request("PATCH", f"/repos/{full}", fields)
        return data

    def list_repositories(self, owner: str) -> list[dict]:
        repos: list[dict] = []
        page = 1
        while True:
            query = urllib.parse.urlencode({"per_page": 100, "page": page, "type": "owner"})
            _, data = self.request(
                "GET",
                f"/users/{urllib.parse.quote(owner, safe='')}/repos?{query}",
            )
            batch = data or []
            repos.extend(batch)
            if len(batch) < 100:
                return repos
            page += 1

    def rename_repo(self, full: str, new_name: str) -> dict:
        return self.update_repo(full, name=new_name)

    def disable_actions(self, full: str) -> None:
        self.request("PUT", f"/repos/{full}/actions/permissions", {"enabled": False})

    def license_spdx(self, slug: str) -> str | None:
        status, data = self.request("GET", f"/repos/{slug}", allow=(404, 403))
        if status != 200 or not data:
            return None
        lic = data.get("license") or {}
        return lic.get("spdx_id") or None

    # -- pull requests / issues ------------------------------------------
    def find_open_pr(self, full: str, head_branch: str, base: str) -> dict | None:
        owner = full.split("/", 1)[0]
        q = urllib.parse.urlencode({"state": "open", "head": f"{owner}:{head_branch}", "base": base})
        _, data = self.request("GET", f"/repos/{full}/pulls?{q}")
        return data[0] if data else None

    def create_pr(self, full: str, head: str, base: str, title: str, body: str) -> dict:
        _, data = self.request("POST", f"/repos/{full}/pulls",
                               {"title": title, "head": head, "base": base, "body": body})
        return data

    def update_pr(self, full: str, number: int, title: str, body: str) -> None:
        self.request("PATCH", f"/repos/{full}/pulls/{number}", {"title": title, "body": body})

    def comment(self, full: str, number: int, body: str) -> None:
        self.request("POST", f"/repos/{full}/issues/{number}/comments", {"body": body})

    def ensure_label(self, full: str, name: str, color: str, description: str) -> None:
        self.request("POST", f"/repos/{full}/labels",
                     {"name": name, "color": color, "description": description}, allow=(422,))

    def add_labels(self, full: str, number: int, labels: list[str]) -> None:
        self.request("POST", f"/repos/{full}/issues/{number}/labels", {"labels": labels})

    def add_assignees(self, full: str, number: int, users: list[str]) -> None:
        self.request("POST", f"/repos/{full}/issues/{number}/assignees", {"assignees": users})

    def find_open_issue(self, full: str, title: str) -> dict | None:
        _, data = self.request("GET", f"/repos/{full}/issues?state=open&per_page=100", allow=(410,))
        for item in data or []:
            if item.get("title") == title and "pull_request" not in item:
                return item
        return None

    def create_issue(self, full: str, title: str, body: str) -> dict:
        _, data = self.request("POST", f"/repos/{full}/issues", {"title": title, "body": body})
        return data

    def close_issue(self, full: str, number: int) -> None:
        self.request("PATCH", f"/repos/{full}/issues/{number}", {"state": "closed"})

    # -- secrets of the hub repository ------------------------------------
    def list_secret_names(self, full: str) -> list[str]:
        names: list[str] = []
        page = 1
        while True:
            _, data = self.request("GET", f"/repos/{full}/actions/secrets?per_page=100&page={page}")
            batch = [s["name"] for s in (data or {}).get("secrets", [])]
            names.extend(batch)
            if len(batch) < 100:
                return names
            page += 1

    def set_secret(self, full: str, name: str, value: str) -> None:
        """Uses the GitHub CLI (preinstalled on runners) which handles the required encryption."""
        env = dict(os.environ, GH_TOKEN=self.token)
        proc = subprocess.run(["gh", "secret", "set", name, "--repo", full], input=value,
                              text=True, capture_output=True, env=env)
        if proc.returncode != 0:
            raise GitHubError(0, f"Could not store secret: {proc.stderr.strip()[:300]}")

    def delete_secret(self, full: str, name: str) -> None:
        self.request("DELETE", f"/repos/{full}/actions/secrets/{name}", allow=(404,))
