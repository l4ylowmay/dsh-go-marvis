#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""dshgw 的冒烟测试：python3 -m unittest discover -s tests -v

全部在临时目录里跑，不碰真实 $DSH_HOME。
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
TOOL = HERE / "dshgw.py"

PATCH_HEADER = (
    "# Your patch layer for this dsh profile, applied after every bundle layer:\n"
    "# a top-level YAML array of loader patch entries (id-targeted config\n"
    "# overrides, disables, and insert lists; `!!js` expressions allowed).\n"
)

BASE_PATCH = PATCH_HEADER + """- id: agent-default-model
  name: "@deepseek-ai/dsh-agent-default-model"
  config:
    provider: somewhere
    model: old-model
    rememberLastSelection: true
- id: some-other-plugin
  name: "@deepseek-ai/whatever"
  config:
    keep: me
"""

BASE_CREDS = """version: 1
records:
  scope/thing:
    kind: grant
    payload:
      token: abc
"""


class Fixture:
    """一套临时 DSH_HOME。"""

    def __init__(self, patch: str = BASE_PATCH, creds: str = BASE_CREDS):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / ".dsh"
        self.profile = self.home / "profiles" / "web"
        self.profile.mkdir(parents=True)
        self.patch = self.profile / "cordis.patch.yml"
        self.creds = self.home / ".credentials.yaml"
        if patch is not None:
            self.patch.write_text(patch, encoding="utf-8")
        if creds is not None:
            self.creds.write_text(creds, encoding="utf-8")

    def run(self, *args, ok=True):
        env = dict(os.environ)
        env["DSH_HOME"] = str(self.home)
        env.pop("DSH_PROFILE", None)
        r = subprocess.run(
            [sys.executable, str(TOOL), "--profile", "web", *args],
            capture_output=True, text=True, env=env,
        )
        if ok and r.returncode != 0:
            raise AssertionError("命令失败: %s\n%s\n%s" % (args, r.stdout, r.stderr))
        return r

    def patch_text(self) -> str:
        return self.patch.read_text(encoding="utf-8")

    def creds_text(self) -> str:
        return self.creds.read_text(encoding="utf-8")

    def close(self):
        self.tmp.cleanup()


def add(fx, route="mygw", models=("m1",), extra=()):
    return fx.run(
        "add", "--route", route,
        "--base-url", "http://127.0.0.1:9999/v1",
        "--key-env", "MYGW_KEY",
        *[a for m in models for a in ("--model", m)],
        *extra,
    )


class TestAdd(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()

    def tearDown(self):
        self.fx.close()

    def test_creates_llm_pi_ai_entry(self):
        add(self.fx)
        text = self.fx.patch_text()
        self.assertIn("- id: llm-pi-ai", text)
        self.assertIn("    providers:", text)
        self.assertIn("      mygw:", text)
        self.assertIn("        baseURL: http://127.0.0.1:9999/v1", text)

    def test_preserves_unrelated_entries(self):
        add(self.fx)
        text = self.fx.patch_text()
        # 别的插件原样保留
        self.assertIn("- id: some-other-plugin", text)
        self.assertIn("    keep: me", text)
        # 头部注释保留
        self.assertTrue(text.startswith(PATCH_HEADER))

    def test_no_duplicate_on_repeat(self):
        add(self.fx)
        add(self.fx)
        self.assertEqual(self.fx.patch_text().count("      mygw:"), 1)

    def test_reasoning_off_is_null_never_empty(self):
        """off 档必须是 null；空字符串会让整条路由的所有模型失效。"""
        add(self.fx, extra=("--reasoning", "full"))
        text = self.fx.patch_text()
        self.assertIn("off: null", text)
        self.assertNotIn('off: ""', text)
        self.assertNotIn("off: ''", text)

    def test_no_compat_when_reasoning_off(self):
        """路由上没有推理模型时，不能声明 supportsReasoningEffort。"""
        add(self.fx, extra=("--reasoning", "none"))
        text = self.fx.patch_text()
        self.assertIn("reasoningEfforts: false", text)
        route_part = text.split("      mygw:")[1].split("\n- id:")[0]
        self.assertNotIn("supportsReasoningEffort", route_part)

    def test_context_and_display_parsing(self):
        add(self.fx, models=("alpha@32000", "beta=Beta Name"))
        text = self.fx.patch_text()
        self.assertIn("- id: alpha", text)
        self.assertIn("contextWindow: 32000", text)
        self.assertIn("- id: beta", text)
        self.assertIn("name: Beta Name", text)

    def test_default_points_at_route(self):
        add(self.fx, extra=("--default",))
        text = self.fx.patch_text()
        self.assertIn("    provider: mygw", text)
        self.assertIn("    model: m1", text)

    def test_multi_route(self):
        add(self.fx, route="gw-a")
        add(self.fx, route="gw-b")
        text = self.fx.patch_text()
        self.assertIn("      gw-a:", text)
        self.assertIn("      gw-b:", text)


class TestFreshProfile(unittest.TestCase):
    """空 profile：没有任何 patch 文件时也要能建出合法结构。"""

    def setUp(self):
        self.fx = Fixture(patch="", creds="")

    def tearDown(self):
        self.fx.close()

    def test_builds_from_scratch(self):
        add(self.fx, extra=("--default",))
        text = self.fx.patch_text()
        self.assertIn("- id: llm-pi-ai", text)
        self.assertIn("- id: agent-default-model", text)
        # 不能挤成一行
        self.assertGreater(text.count("\n"), 10)
        for line in text.splitlines():
            if line.startswith("- id:"):
                self.assertIn(line.split(":", 1)[1].strip(), ("llm-pi-ai", "agent-default-model"))


class TestCreds(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()

    def tearDown(self):
        self.fx.close()

    def test_writes_into_refs_section(self):
        self.fx.run(
            "add", "--route", "g", "--base-url", "http://x/v1",
            "--key-env", "G_KEY", "--key", "sk-secret", "--model", "m",
        )
        text = self.fx.creds_text()
        self.assertIn("refs:", text)
        self.assertIn("  G_KEY: sk-secret", text)
        # 原有 records 不能丢
        self.assertIn("scope/thing:", text)
        self.assertIn("      token: abc", text)

    def test_migrates_flat_key(self):
        flat = "version: 1\nrecords:\n  a/b:\n    kind: grant\nOLD_KEY: sk-old\n"
        fx = Fixture(creds=flat)
        try:
            fx.run(
                "add", "--route", "g", "--base-url", "http://x/v1",
                "--key-env", "OLD_KEY", "--key", "sk-new", "--model", "m",
            )
            text = fx.creds_text()
            self.assertNotIn("\nOLD_KEY:", text)   # 顶层扁平键被清掉
            self.assertIn("  OLD_KEY: sk-new", text)
        finally:
            fx.close()

    def test_remove_drops_cred(self):
        self.fx.run(
            "add", "--route", "g", "--base-url", "http://x/v1",
            "--key-env", "G_KEY", "--key", "sk-x", "--model", "m",
        )
        self.fx.run("remove", "--route", "g", "--key-env", "G_KEY")
        self.assertNotIn("G_KEY", self.fx.creds_text())


class TestRemove(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()

    def tearDown(self):
        self.fx.close()

    def test_remove_restores_routes(self):
        add(self.fx, route="keepme")
        add(self.fx, route="dropme")
        self.fx.run("remove", "--route", "dropme")
        text = self.fx.patch_text()
        self.assertIn("      keepme:", text)
        self.assertNotIn("      dropme:", text)

    def test_remove_unknown_route_fails(self):
        r = self.fx.run("remove", "--route", "nope", ok=False)
        self.assertNotEqual(r.returncode, 0)


class TestStatus(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()

    def tearDown(self):
        self.fx.close()

    def test_status_lists_route(self):
        add(self.fx, extra=("--default",))
        r = self.fx.run("status")
        self.assertIn("mygw", r.stdout)
        self.assertIn("m1", r.stdout)

    def test_status_masks_secret(self):
        self.fx.run(
            "add", "--route", "g", "--base-url", "http://x/v1",
            "--key-env", "G_KEY", "--key", "sk-SUPERSECRETVALUE123", "--model", "m",
        )
        out = self.fx.run("status").stdout
        self.assertNotIn("sk-SUPERSECRETVALUE123", out)


if __name__ == "__main__":
    unittest.main()
