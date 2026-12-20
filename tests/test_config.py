import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from forkcenter import log  # noqa: E402
from forkcenter.config import (ConfigError, ForkConfig, Source, assign_dirs, fork_id,  # noqa: E402
                               parse_source, parse_sources, parse_target, resolve_layout)


class ParseTests(unittest.TestCase):
    def test_github_forms(self):
        for raw in ("https://github.com/acme/tool", "https://github.com/acme/tool.git",
                    "acme/tool", "git@github.com:acme/tool.git", "https://github.com/acme/tool/"):
            s = parse_source(raw)
            self.assertEqual(s.url, "https://github.com/acme/tool.git")
            self.assertIsNone(s.branch)
            self.assertEqual(s.github_slug(), "acme/tool")

    def test_branch_and_folder(self):
        s = parse_source("https://github.com/acme/tool/tree/release/2.x")
        self.assertEqual(s.branch, "release/2.x")
        s = parse_source("acme/api#develop=backend")
        self.assertEqual((s.branch, s.dir), ("develop", "backend"))

    def test_other_hosts(self):
        s = parse_source("https://gitlab.com/group/sub/project/-/tree/dev")
        self.assertEqual(s.url, "https://gitlab.com/group/sub/project.git")
        self.assertEqual(s.branch, "dev")

    def test_rejects_bad_input(self):
        for raw in ("http://github.com/a/b", "file:///etc", "https://user:pw@github.com/a/b",
                    "acme/tool#bad..branch", "acme/tool=.github", "https://github.com/onlyowner"):
            with self.assertRaises(ConfigError, msg=raw):
                parse_source(raw)

    def test_multiple_and_dedupe(self):
        items = parse_sources("acme/app, acme/api\nacme/app  acme/web;")
        self.assertEqual([s.repo_name() for s in items], ["app", "api", "web"])

    def test_folder_names(self):
        items = parse_sources("acme/app other/app x/.github")
        assign_dirs(items)
        self.assertEqual([s.dir for s in items], ["app", "other-app", "github"])
        with self.assertRaises(ConfigError):
            assign_dirs([Source("https://github.com/z/q.git", dir="app")], items)

    def test_target(self):
        self.assertEqual(parse_target("tool", "me"), "me/tool")
        self.assertEqual(parse_target("org/tool", "me"), "org/tool")
        self.assertEqual(parse_target("https://github.com/org/tool.git", "me"), "org/tool")
        self.assertIsNone(parse_target("  ", "me"))
        with self.assertRaises(ConfigError):
            parse_target("https://gitlab.com/a/b", "me")

    def test_layout(self):
        self.assertEqual(resolve_layout("auto", 1), "mirror")
        self.assertEqual(resolve_layout("auto", 3), "monorepo")
        self.assertEqual(resolve_layout("monorepo", 1), "monorepo")
        with self.assertRaises(ConfigError):
            resolve_layout("mirror", 2)

    def test_fork_id_is_opaque_and_stable(self):
        salt = "x" * 32
        a = fork_id(salt, "Me/Tool")
        self.assertEqual(a, fork_id(salt, "me/tool"))
        self.assertNotEqual(a, fork_id("y" * 32, "me/tool"))
        self.assertRegex(a, r"^[0-9A-F]{20}$")
        with self.assertRaises(ConfigError):
            fork_id("short", "me/tool")

    def test_config_roundtrip(self):
        cfg = ForkConfig("me/mono", "monorepo", [Source("https://github.com/a/b.git", "dev", "b")], auto_merge_safe=True)
        again = ForkConfig.from_json(cfg.to_json())
        self.assertEqual(again, cfg)


class InputTests(unittest.TestCase):
    def test_profile_custom_target_name(self):
        from forkcenter.__main__ import build_request, resolve_target

        req = build_request({
            "operation": "profile",
            "profile_owner": "acme",
            "profile_target_name": "acme-all",
        })
        self.assertEqual(req.profile_owner, "acme")
        self.assertEqual(req.profile_target_name, "acme-all")
        self.assertEqual(resolve_target(req, {}, "me"), "me/acme-all")

    def test_batch_custom_target_name(self):
        from forkcenter.__main__ import build_request, resolve_target

        req = build_request({
            "operation": "batch",
            "batch_owner": "acme",
            "batch_name_filter": "service",
            "batch_target_name": "my-private-services",
        })
        self.assertEqual(req.batch_target_name, "my-private-services")
        self.assertEqual(resolve_target(req, {}, "me"), "me/my-private-services")

    def test_stealth_request(self):
        import json
        from forkcenter.__main__ import read_inputs
        os.environ["FC_INPUTS_JSON"] = json.dumps({"operation": "add", "sources": "", "target": "", "layout": "auto"})
        os.environ["FC_REQUEST"] = json.dumps({"sources": "acme/app acme/api", "target": "mono", "evil": "x"})
        try:
            data = read_inputs()
            self.assertEqual(data["target"], "mono")
            self.assertNotIn("evil", data)
            os.environ["FC_INPUTS_JSON"] = json.dumps({"operation": "add", "sources": "acme/x", "target": ""})
            self.assertEqual(read_inputs()["sources"], "acme/x")
        finally:
            os.environ.pop("FC_INPUTS_JSON"); os.environ.pop("FC_REQUEST")


class LogTests(unittest.TestCase):
    def test_redaction(self):
        log.mask("secret-org/secret-repo")
        text = log.redact("push to https://github.com/secret-org/secret-repo.git at 1a2b3c4d5e6f failed "
                          "for secret-org/secret-repo")
        self.assertNotIn("secret-org", text)
        self.assertNotIn("1a2b3c4d5e6f", text)


if __name__ == "__main__":
    unittest.main()
