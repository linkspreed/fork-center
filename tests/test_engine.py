"""End-to-end tests of the sync engine against real local git repositories."""
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")

from forkcenter.config import ForkConfig, Source  # noqa: E402
from forkcenter.engine import Engine, SyncError  # noqa: E402
from tests.helpers import Clone, FakeGitHub, Upstream, git, rev, show  # noqa: E402

LINES = "".join(f"line {i}\n" for i in range(1, 41))


def edit(text, line_no, new):
    lines = text.splitlines(keepends=True)
    lines[line_no - 1] = new + "\n"
    return "".join(lines)


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="fc-test-")
        self.gh = FakeGitHub(self.root)
        self.engine = Engine(self.gh, url_for=self.gh.url_for, notify_user="me", workroot=self.root)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)


class MirrorTests(Base):
    def make(self):
        up = Upstream(self.root, "proj")
        up.commit({"README.md": "hello\n", "src/app.py": LINES})
        git(up.work, "tag", "v1.0")
        git(up.work, "push", "-q", "origin", "v1.0")
        git(up.work, "checkout", "-q", "-b", "feature")
        up.commit({"feature.txt": "f\n"})
        git(up.work, "push", "-q", "origin", "feature")
        git(up.work, "checkout", "-q", "main")
        self.gh.create_repo("me/proj", "x")
        cfg = ForkConfig("me/proj", "mirror", [Source(up.url)])
        return up, cfg

    def test_full_lifecycle(self):
        up, cfg = self.make()
        target = self.gh.path("me/proj")

        out = self.engine.sync(cfg, allow_direct=True, user_initiated=True)
        self.assertEqual(out.status, "created")
        self.assertEqual(show(target, "main", "README.md"), "hello")
        self.assertEqual(show(target, "feature", "feature.txt"), "f")
        self.assertIsNotNone(rev(target, "refs/tags/v1.0"))
        self.assertEqual(show(target, "fork-center/upstream", "README.md"), "hello")
        self.assertEqual(git(target, "log", "-1", "--format=%an <%ae>", "main"),
                         "linkspreed <developer@linkspreed.com>")

        self.assertEqual(self.engine.sync(cfg).status, "up-to-date")

        # Upstream moves, I changed nothing -> fast-forward
        up.commit({"README.md": "hello v2\n"})
        git(up.work, "tag", "v2.0"); git(up.work, "push", "-q", "origin", "v2.0")
        self.assertEqual(self.engine.sync(cfg).status, "fast-forward")
        self.assertEqual(show(target, "main", "README.md"), "hello v2")
        self.assertIsNotNone(rev(target, "refs/tags/v2.0"))

        # I modify a different file, upstream changes README -> PR, LOW risk
        me = Clone(self.gh.url_for("me/proj"), self.root)
        me.commit({"MINE.md": "my notes\n"})
        up.commit({"README.md": "hello v3\n"})
        out = self.engine.sync(cfg)
        self.assertEqual(out.status, "pr-opened")
        self.assertEqual(out.risk, "low")
        self.assertEqual(show(target, "main", "README.md"), "hello v2")  # main untouched
        self.assertEqual(show(target, "fork-center/update", "README.md"), "hello v3")
        self.assertIn("@me", self.gh.prs[0]["body"])

        # No upstream change -> nothing new, no spam
        self.assertEqual(self.engine.sync(cfg).status, "waiting")
        self.assertEqual(len(self.gh.comments), 0)

        # I edit line 5 of app.py, upstream edits line 5 too -> conflict, HIGH, same PR updated + comment
        git(me.dir, "pull", "-q", "--no-rebase", "origin", "main")
        me.commit({"src/app.py": edit(LINES, 5, "mine 5")})
        up.commit({"src/app.py": edit(LINES, 5, "theirs 5")})
        out = self.engine.sync(cfg)
        self.assertEqual(out.status, "pr-updated")
        self.assertEqual(out.risk, "high")
        self.assertEqual(len(self.gh.prs), 1)
        self.assertEqual(len(self.gh.comments), 1)
        self.assertIn("src/app.py", self.gh.prs[0]["body"])
        self.assertIn("Conflict", self.gh.prs[0]["body"])
        self.assertIn("mine 5", show(target, "main", "src/app.py"))  # never overwritten

    def test_auto_merge_safe_and_medium_risk(self):
        up, cfg = self.make()
        target = self.gh.path("me/proj")
        self.engine.sync(cfg, user_initiated=True)
        me = Clone(self.gh.url_for("me/proj"), self.root)
        me.commit({"src/app.py": edit(LINES, 2, "mine 2")})

        # Same file, far apart -> MEDIUM, not auto-merged even with auto_merge_safe
        up.commit({"src/app.py": edit(LINES, 35, "theirs 35")})
        out = self.engine.sync(cfg, allow_direct=True)
        self.assertEqual((out.status, out.risk), ("pr-opened", "medium"))
        self.assertIn("line(s) apart", self.gh.prs[0]["body"])

        # Simulate: I merge the PR with a merge commit; then upstream touches a different file
        git(me.dir, "pull", "-q", "--no-rebase", "origin", "main")
        git(me.dir, "fetch", "-q", "origin")
        git(me.dir, "merge", "-q", "--no-edit", "origin/fork-center/update")
        git(me.dir, "push", "-q", "origin", "main")
        up.commit({"README.md": "other\n"})
        out = self.engine.sync(cfg, allow_direct=True)
        self.assertEqual(out.status, "merged")
        self.assertTrue(git(target, "merge-base", "--is-ancestor",
                            rev(target, "fork-center/upstream"), "main", check=False) == "")
        content = show(target, "main", "src/app.py")
        self.assertIn("mine 2", content)
        self.assertIn("theirs 35", content)

    def test_upstream_force_push_without_modifications(self):
        up, cfg = self.make()
        target = self.gh.path("me/proj")
        self.engine.sync(cfg, user_initiated=True)
        git(up.work, "commit", "-q", "--amend", "-m", "rewritten")
        git(up.work, "push", "-q", "-f", "origin", "main")
        out = self.engine.sync(cfg)
        self.assertEqual(out.status, "reset")
        self.assertEqual(show(target, "main", "README.md"), "hello")

    def test_user_commits_on_update_branch_are_kept(self):
        up, cfg = self.make()
        target = self.gh.path("me/proj")
        self.engine.sync(cfg, user_initiated=True)
        me = Clone(self.gh.url_for("me/proj"), self.root)
        me.commit({"MINE.md": "x\n"})
        up.commit({"a.txt": "1\n"})
        self.engine.sync(cfg)
        git(me.dir, "fetch", "-q", "origin")
        git(me.dir, "checkout", "-q", "-b", "upd", "origin/fork-center/update")
        me.commit({"fix.txt": "my fix\n"})
        git(me.dir, "push", "-q", "origin", "upd:fork-center/update")
        up.commit({"b.txt": "2\n"})
        out = self.engine.sync(cfg)
        self.assertEqual(out.status, "pr-updated")
        self.assertEqual(show(target, "fork-center/update", "fix.txt"), "my fix")
        self.assertEqual(show(target, "fork-center/update", "b.txt"), "2")

    def test_refuses_public_and_non_empty_targets(self):
        up, cfg = self.make()
        self.gh.repos["me/proj"]["private"] = False
        with self.assertRaises(SyncError):
            self.engine.sync(cfg)
        self.gh.repos["me/proj"]["private"] = True
        other = Upstream(self.root, "other")
        other.commit({"x": "1"})
        git(other.work, "push", "-q", self.gh.url_for("me/proj"), "main")
        with self.assertRaises(SyncError):
            self.engine.sync(cfg)


class MonorepoTests(Base):
    def test_monorepo_lifecycle(self):
        app = Upstream(self.root, "app")
        app.commit({"main.py": LINES})
        api = Upstream(self.root, "api", branch="trunk")
        api.commit({"server.go": "package main\n"})
        self.gh.create_repo("me/mono", "x")
        target = self.gh.path("me/mono")
        cfg = ForkConfig("me/mono", "monorepo", [Source(app.url, dir="app"), Source(api.url, dir="api")])

        self.assertEqual(self.engine.sync(cfg, allow_direct=True, user_initiated=True).status, "created")
        self.assertEqual(show(target, "main", "api/server.go"), "package main")
        self.assertEqual(show(target, "main", "app/main.py"), LINES.strip())
        self.assertEqual(self.engine.sync(cfg).status, "up-to-date")

        api.commit({"server.go": "package main // v2\n"})
        self.assertEqual(self.engine.sync(cfg).status, "fast-forward")
        self.assertIn("v2", show(target, "main", "api/server.go"))

        me = Clone(self.gh.url_for("me/mono"), self.root)
        me.commit({"app/main.py": edit(LINES, 10, "mine 10"), "README.md": "my monorepo\n"})
        app.commit({"main.py": edit(LINES, 10, "theirs 10")})
        out = self.engine.sync(cfg)
        self.assertEqual((out.status, out.risk), ("pr-opened", "high"))
        body = self.gh.prs[0]["body"]
        self.assertIn("app/main.py", body)
        self.assertIn("`app/`", body)
        self.assertIn("mine 10", show(target, "main", "app/main.py"))

        # Adding a third repository to the existing, modified monorepo merges directly
        web = Upstream(self.root, "web")
        web.commit({"index.html": "<h1>hi</h1>\n"})
        cfg.sources.append(Source(web.url, dir="web"))
        out = self.engine.sync(cfg, allow_direct=True, user_initiated=True)
        # app conflict is still pending upstream -> overall merge not clean -> PR stays
        self.assertEqual(out.status, "pr-updated")
        self.assertEqual(show(target, "fork-center/update", "web/index.html"), "<h1>hi</h1>")

    def test_add_into_existing_user_repo(self):
        lib = Upstream(self.root, "lib")
        lib.commit({"lib.py": "x = 1\n"})
        self.gh.add_existing("me/existing")
        seed = Upstream(self.root, "seed")
        seed.commit({"README.md": "my own repo\n", "docs/a.md": "a\n"})
        git(seed.work, "push", "-q", self.gh.url_for("me/existing"), "main")
        cfg = ForkConfig("me/existing", "monorepo", [Source(lib.url, dir="lib")])
        out = self.engine.sync(cfg, allow_direct=True, user_initiated=True)
        self.assertEqual(out.status, "merged")
        target = self.gh.path("me/existing")
        self.assertEqual(show(target, "main", "README.md"), "my own repo")
        self.assertEqual(show(target, "main", "lib/lib.py"), "x = 1")

        lib.commit({"lib.py": "x = 2\n"})
        out = self.engine.sync(cfg, allow_direct=True)  # auto_merge_safe: user files untouched
        self.assertEqual(out.status, "merged")
        self.assertEqual(show(target, "main", "lib/lib.py"), "x = 2")

    def test_folder_clash_with_existing_repo(self):
        lib = Upstream(self.root, "lib")
        lib.commit({"lib.py": "x\n"})
        self.gh.add_existing("me/existing")
        seed = Upstream(self.root, "seed")
        seed.commit({"lib/own.txt": "mine\n"})
        git(seed.work, "push", "-q", self.gh.url_for("me/existing"), "main")
        cfg = ForkConfig("me/existing", "monorepo", [Source(lib.url, dir="lib")])
        with self.assertRaises(SyncError):
            self.engine.sync(cfg, allow_direct=True, user_initiated=True)

    def test_remove_source_deletes_folder(self):
        a = Upstream(self.root, "a"); a.commit({"a.txt": "a\n"})
        b = Upstream(self.root, "b"); b.commit({"b.txt": "b\n"})
        self.gh.create_repo("me/m", "x")
        cfg = ForkConfig("me/m", "monorepo", [Source(a.url, dir="a"), Source(b.url, dir="b")])
        self.engine.sync(cfg, user_initiated=True)
        cfg.sources = cfg.sources[:1]
        self.assertEqual(self.engine.sync(cfg, user_initiated=True).status, "fast-forward")
        self.assertEqual(git(self.gh.path("me/m"), "ls-tree", "--name-only", "main"), "a")


if __name__ == "__main__":
    unittest.main()
