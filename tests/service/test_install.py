"""Tests for service/install.sh, into a scratch HOME with a stub launchctl that reports the agent off."""
import json
import os
import subprocess
import unittest

from tests import jail
from tests.service.stub import Host

FIRST_SETTINGS = {"capture_dir": None, "middleware": [{"module": "status_label"}]}
# The former product name, which the install migrates from.
LEGACY_NAME = "model-gateway"


class InstallTest(unittest.TestCase):
    def test_installer_preserves_plugin_log_dir_in_the_service_environment(self):
        for platform in ("Darwin", "Linux"):
            for configured in (False, True):
                with self.subTest(platform=platform, configured=configured):
                    h = Host(self, platform=platform)
                    chosen = os.path.join(h.home, "logs & <xml> ' quote % $ space")
                    if configured:
                        h.env["PLUGIN_LOG_DIR"] = chosen
                    code, out = h.install()
                    self.assertEqual(code, 0, out)
                    if platform == "Darwin":
                        self.assertEqual(h.plist_value("EnvironmentVariables.PLUGIN_LOG_DIR"), chosen if configured else "")
                        self.assertEqual(h.plist_value("EnvironmentVariables.GPT_GATEWAY_LOG"), "")  # the log is no knob
                    else:
                        with open(os.path.join(h.dest, "service.json")) as source:
                            config = json.load(source)
                        self.assertEqual(config.get("PLUGIN_LOG_DIR"), chosen if configured else None)
                        self.assertNotIn("GPT_GATEWAY_LOG", config)  # the log is no knob
                        if configured:
                            unit = os.path.join(h.home, ".config/systemd/user/gpt-gateway.service")
                            with open(unit) as source:
                                self.assertIn("Environment=" + json.dumps("PLUGIN_LOG_DIR=" + chosen.replace("%", "%%")),
                                              source.read())

    def test_a_first_install_lays_out_the_copy_settings_and_agent(self):
        h = Host(self)
        code, out = h.install()
        self.assertEqual(code, 0, out)
        self.assertIn("installed; the gateway is off", out)
        for name in ("gateway.py", "run.sh", "ctl.sh", "README.md", "LICENSE", "gpt_gateway/proxy.py",
                     "gpt_gateway/harness.py", "gpt_gateway/chatgpt/stream.py", "THIRD_PARTY_NOTICES.md"):
            with self.subTest(name=name):
                self.assertTrue(os.path.isfile(os.path.join(h.dest, name)), name)
        secret = os.path.join(h.dest, "route-secret")
        self.assertEqual(os.stat(secret).st_mode & 0o777, 0o600)
        with open(secret) as source:
            first_secret = source.read().strip()
        self.assertRegex(first_secret, r"^[0-9a-f]{64}$")
        self.assertEqual(h.install()[0], 0)
        with open(secret) as source:
            self.assertEqual(source.read().strip(), first_secret, "an update replaced the route secret")
        self.assertTrue(os.access(os.path.join(h.dest, "run.sh"), os.X_OK))
        self.assertTrue(os.path.isdir(os.path.join(h.dest, "middleware")))
        with open(os.path.join(h.dest, "settings.json")) as f:
            self.assertEqual(json.load(f), FIRST_SETTINGS)
        self.assertEqual(self.shipped(h), self.source("status_label.py"))
        self.assertEqual(h.plist_value("Label"), "local.gpt-gateway")
        self.assertEqual(h.plist_value("EnvironmentVariables.GPT_GATEWAY_PORT"), str(h.port))
        self.assertEqual(h.plist_value("EnvironmentVariables.GPT_GATEWAY_CLAUDE_SETTINGS"), os.path.realpath(h.claude))
        self.assertEqual(h.plist_value("StandardErrorPath"),
                         os.path.join(h.home, "Library", "Logs", "gpt-gateway.stderr.log"))
        self.assertFalse([c for c in h.launchctl_calls() if c.startswith(("bootstrap", "kill", "bootout"))])
        p = subprocess.run(["/usr/bin/python3", "-I", "-B", os.path.join(h.dest, "gateway.py"), "check"],
                           capture_output=True, text=True, env={"HOME": h.home, "PATH": "/usr/bin:/bin"})
        self.assertEqual(p.stdout, "ok: %s\n" % os.path.join(h.dest, "settings.json"))

    def test_a_first_install_writes_settings_private_under_a_permissive_umask(self):
        h = Host(self)
        previous = os.umask(0)
        try:
            code, out = h.install()
        finally:
            os.umask(previous)
        self.assertEqual(code, 0, out)
        self.assertEqual(os.stat(os.path.join(h.dest, "settings.json")).st_mode & 0o777, 0o600)

    def test_the_advisor_middleware_ships_with_every_install_but_a_fresh_one_does_not_list_it(self):
        h = Host(self)
        code, out = h.install()
        self.assertEqual(code, 0, out)
        installed = os.path.join(h.dest, "middleware", "advisor_cache.py")
        self.assertTrue(os.path.isfile(installed), installed)
        self.assertEqual(self.shipped(h, "advisor_cache.py"), self.source("advisor_cache.py"))
        with open(os.path.join(h.dest, "settings.json")) as f:
            self.assertEqual([entry["module"] for entry in json.load(f)["middleware"]], ["status_label"])
        listed = {"capture_dir": None, "middleware": [{"module": "status_label"},
                                                      {"module": "advisor_cache", "settings": {"ttl": "1h"}}]}
        with open(os.path.join(h.dest, "settings.json"), "w") as f:
            json.dump(listed, f)
        p = subprocess.run(["/usr/bin/python3", "-I", "-B", os.path.join(h.dest, "gateway.py"), "check"],
                           capture_output=True, text=True, env={"HOME": h.home, "PATH": "/usr/bin:/bin"})
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "ok: %s\n" % os.path.join(h.dest, "settings.json"), ""))

    def test_jail_stages_the_package_tree_and_notices(self):
        dest = jail.stage_install(os.path.join(jail.scratch(self), "app"))
        for name in ("gpt_gateway/chatgpt/__init__.py", "gpt_gateway/chatgpt/stream.py",
                     "THIRD_PARTY_NOTICES.md"):
            with self.subTest(name=name):
                installed = os.path.join(dest, name)
                self.assertTrue(os.path.isfile(installed), name)
                with open(installed, "rb") as actual, open(os.path.join(jail.ROOT, name), "rb") as source:
                    self.assertEqual(actual.read(), source.read())

    def shipped(self, h, name="status_label.py"):
        with open(os.path.join(h.dest, "middleware", name), "rb") as f:
            return f.read()

    def source(self, name):
        with open(os.path.join(jail.ROOT, "middleware", name), "rb") as f:
            return f.read()

    def test_an_update_keeps_a_valid_settings_file_with_its_middleware(self):
        h = Host(self)
        self.assertEqual(h.install()[0], 0)
        with open(os.path.join(h.dest, "middleware", "model_note.py"), "w") as f:
            f.write('NAME = "model-note"\n')
        with open(os.path.join(h.dest, "middleware", "status_label.py"), "w") as f:
            f.write('NAME = "status-label"\n# an older copy\n')
        mine = {"capture_dir": None, "middleware": [{"module": "model_note"}]}
        with open(os.path.join(h.dest, "settings.json"), "w") as f:
            json.dump(mine, f)
        code, out = h.install()
        self.assertEqual(code, 0, out)
        with open(os.path.join(h.dest, "settings.json")) as f:
            self.assertEqual(json.load(f), mine)
        self.assertEqual(self.shipped(h, "model_note.py"), b'NAME = "model-note"\n')
        self.assertEqual(self.shipped(h), self.source("status_label.py"))

    def test_an_invalid_settings_file_stops_the_update(self):
        h = Host(self)
        self.assertEqual(h.install()[0], 0)
        with open(os.path.join(h.dest, "settings.json"), "w") as f:
            json.dump({"middleware": [{"module": "ghost"}]}, f)
        code, out = h.install()
        self.assertEqual(code, 1)
        self.assertIn("settings.json is invalid", out)

    def test_failing_tests_stop_the_install(self):
        h = Host(self, tests_pass=False)
        code, out = h.install()
        self.assertEqual(code, 1)
        self.assertIn("install.sh: tests fail", out)
        self.assertIn("FAIL: test_bad", out)
        log = os.path.join(h.home, "Library", "Logs", "gpt-gateway-install-tests.log")
        self.assertIn(log, out)
        with open(log) as f:
            self.assertIn("AssertionError: no", f.read())
        self.assertFalse(os.path.exists(h.dest))

    def test_a_hung_test_run_is_a_failure_that_names_the_test_and_keeps_the_stacks(self):
        h = Host(self, hangs=True)
        h.env.update(GPT_GATEWAY_TEST_SECONDS="600")  # the stuck test, not the wall clock, makes the limit expire
        code, out = h.install()
        self.assertEqual(code, 1)
        self.assertIn("install.sh: tests hung past 600s", out)
        self.assertIn("test_stuck", out)
        log = os.path.join(h.home, "Library", "Logs", "gpt-gateway-install-tests.log")
        with open(log) as f:
            self.assertIn("most recent call first", f.read())
        self.assertFalse(os.path.exists(h.dest))

    def test_another_base_url_is_removed_with_a_backup(self):
        h = Host(self)
        h.write_claude({"env": {"KEEP": "1", "ANTHROPIC_BASE_URL": "http://127.0.0.1:1", "ENABLE_TOOL_SEARCH": "true"}})
        code, out = h.install()
        self.assertEqual(code, 0, out)
        self.assertEqual(h.read_claude()["env"], {"KEEP": "1"})
        backups = os.path.join(h.home, ".local", "state", "gpt-gateway", "backups")
        (backup,) = os.listdir(backups)
        self.assertTrue(backup.startswith("settings.json.pre-install-"))
        chosen = Host(self)
        chosen.write_claude({"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:1", "ENABLE_TOOL_SEARCH": "auto:5"}})
        code, out = chosen.install()
        self.assertEqual(code, 0, out)
        self.assertEqual(chosen.read_claude()["env"], {"ENABLE_TOOL_SEARCH": "auto:5"})

    def test_the_link_with_the_route_secret_is_kept_and_a_secretless_one_is_left_for_run_sh(self):
        h = Host(self)
        self.assertEqual(h.install()[0], 0)
        with open(os.path.join(h.dest, "route-secret")) as source:
            link = "http://127.0.0.1:%d/%s" % (h.port, source.read().strip())
        for current in (link, "http://127.0.0.1:%d" % h.port):
            with self.subTest(current=current.split("/")[-1][:4]):
                h.write_claude({"env": {"ANTHROPIC_BASE_URL": current}})
                code, out = h.install()
                self.assertEqual(code, 0, out)
                self.assertNotIn("removed the earlier", out)
                self.assertEqual(h.read_claude()["env"], {"ANTHROPIC_BASE_URL": current})

    def test_another_secret_link_is_removed_without_printing_it(self):
        h = Host(self)
        stale = "http://127.0.0.1:%d/%s" % (h.port, "c" * 64)
        h.write_claude({"env": {"ANTHROPIC_BASE_URL": stale}})
        code, out = h.install()
        self.assertEqual(code, 0, out)
        self.assertNotIn("c" * 64, out)
        self.assertEqual(h.read_claude()["env"], {})

    def test_a_route_secret_that_is_not_a_private_hex_file_stops_the_install(self):
        for mode, text in ((0o644, "a" * 64 + "\n"), (0o600, "not hex\n")):
            with self.subTest(mode=oct(mode)):
                h = Host(self)
                os.makedirs(h.dest)
                secret = os.path.join(h.dest, "route-secret")
                with open(secret, "w") as target:
                    target.write(text)
                os.chmod(secret, mode)
                code, out = h.install()
                self.assertNotEqual(code, 0, out)
                self.assertIn("route secret", out)

    def test_removing_another_base_url_keeps_the_settings_mode(self):
        for mode in (0o600, 0o644):
            with self.subTest(mode=oct(mode)):
                h = Host(self)
                h.write_claude({"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:1"}})
                os.chmod(h.claude, mode)
                code, out = h.install()
                self.assertEqual(code, 0, out)
                self.assertEqual(os.stat(h.claude).st_mode & 0o777, mode)

    def test_unreadable_claude_settings_stop_the_install_and_say_so(self):
        h = Host(self)
        with open(h.claude, "w") as f:
            f.write('{"env":')
        code, out = h.install()
        self.assertNotEqual(code, 0, out)
        self.assertIn("cannot read Claude Code settings at", out)

    def former(self, h):
        """Plants a former install in h's HOME: its agent, its copy with the user's settings and module, its state."""
        share = os.path.join(h.home, ".local", "share", LEGACY_NAME)
        state = os.path.join(h.home, ".local", "state", LEGACY_NAME)
        plist = os.path.join(h.home, "Library", "LaunchAgents", "local.%s.plist" % LEGACY_NAME)
        os.makedirs(os.path.join(share, "middleware"))
        os.makedirs(state)
        os.makedirs(os.path.dirname(plist))
        with open(os.path.join(share, "settings.json"), "w") as f:
            json.dump({"capture_dir": None, "middleware": [{"module": "mine"}]}, f)
        with open(os.path.join(share, "middleware", "mine.py"), "w") as f:
            f.write('NAME = "mine"\n')
        with open(os.path.join(state, "gateway.db"), "w") as f:
            f.write("former")
        with open(plist, "w") as f:
            f.write("<plist/>\n")
        return share, state, plist

    def test_an_install_migrates_the_former_install(self):
        h = Host(self)
        share, state, plist = self.former(h)
        code, out = h.install()
        self.assertEqual(code, 0, out)
        self.assertIn("bootout gui/%d/local.%s" % (os.getuid(), LEGACY_NAME), h.launchctl_calls())
        for gone in (share, state, plist):
            with self.subTest(gone=gone):
                self.assertFalse(os.path.exists(gone), gone)
        with open(os.path.join(h.home, ".local", "state", "gpt-gateway", "gateway.db")) as f:
            self.assertEqual(f.read(), "former")
        with open(os.path.join(h.dest, "settings.json")) as f:
            self.assertEqual(json.load(f), {"capture_dir": None, "middleware": [{"module": "mine"}]})
        self.assertEqual(self.shipped(h, "mine.py"), b'NAME = "mine"\n')
        self.assertEqual(self.shipped(h), self.source("status_label.py"))
        self.assertEqual(h.plist_value("Label"), "local.gpt-gateway")

    def test_a_migration_keeps_an_existing_state_and_settings(self):
        h = Host(self)
        _, state, _ = self.former(h)
        self.assertEqual(h.install()[0], 0)
        os.makedirs(state)
        with open(os.path.join(state, "gateway.db"), "w") as f:
            f.write("former")
        with open(os.path.join(h.dest, "settings.json"), "w") as f:
            json.dump(FIRST_SETTINGS, f)
        self.former_settings_only(h)
        code, out = h.install()
        self.assertEqual(code, 0, out)
        with open(os.path.join(h.home, ".local", "state", "gpt-gateway", "gateway.db")) as f:
            self.assertEqual(f.read(), "former", "the first migration's state is kept")
        self.assertTrue(os.path.isfile(os.path.join(state, "gateway.db")),
                        "a former state is left in place when the new one exists")
        with open(os.path.join(h.dest, "settings.json")) as f:
            self.assertEqual(json.load(f), FIRST_SETTINGS)
        self.assertFalse(os.path.exists(os.path.join(h.home, ".local", "share", LEGACY_NAME)))

    def former_settings_only(self, h):
        share = os.path.join(h.home, ".local", "share", LEGACY_NAME)
        os.makedirs(share)
        with open(os.path.join(share, "settings.json"), "w") as f:
            json.dump({"capture_dir": None, "middleware": [{"module": "ghost"}]}, f)

    def test_bad_options_are_refused(self):
        h = Host(self)
        self.assertEqual(h.run("install.sh", "--port", "x")[0], 2)
        self.assertEqual(h.run("install.sh", "--ttl", "1h")[0], 2)


if __name__ == "__main__":
    unittest.main()
