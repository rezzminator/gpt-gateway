"""Tests for service/run.sh: it links Claude Code's settings to the gateway only while the gateway answers."""
import http.client
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import unittest
import urllib.request

from tests import fakes, jail

JQ = shutil.which("jq") or "/usr/bin/jq"


def restore_hangup():
    """A shell cannot trap a signal it inherits ignored, and nohup, cron and many agent harnesses start the suite with
    HUP ignored: run.sh gets the default back, as launchd starts it."""
    signal.signal(signal.SIGHUP, signal.SIG_DFL)


def group_alive(group):
    try:
        os.killpg(group, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


class RunTest(unittest.TestCase):
    def setUp(self):
        self.dir = jail.scratch(self)
        self.app = jail.stage_install(os.path.join(self.dir, "app"))
        self.settings = os.path.join(self.dir, "claude-settings.json")
        self.port = jail.free_port()
        self.url = "http://127.0.0.1:%d" % self.port
        self.proc = None
        self.stopped = False
        self.addCleanup(self.stop)

    def stop(self):
        """Kills run.sh's whole process group: run.sh, its gateways, serving, draining or starting, and their sleeps."""
        if self.proc is None or self.stopped:
            return
        self.stopped = True  # a test may stop early; the cleanup then finds the group gone, or only zombies
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):  # every process of the group has exited, or macOS refuses a
            pass  # group whose last members are zombies waiting to be reaped
        self.proc.wait()
        jail.wait_for(lambda: not group_alive(self.proc.pid))  # its gateways write under the scratch folder
        self.errors.close()

    def write_settings(self, env):
        with open(self.settings, "w") as f:
            json.dump({"model": "opus", "env": env}, f)

    def read_settings(self):
        with open(self.settings) as f:
            return json.load(f)

    def stub_clock(self):
        """(a PATH directory whose `date +%s` reads a file, that file): run.sh's stop deadline, moved by hand."""
        stubs, now = os.path.join(self.dir, "platform-bin"), os.path.join(self.dir, "now")
        os.makedirs(stubs, exist_ok=True)
        with open(now, "w") as output:
            output.write("1000\n")
        with open(os.path.join(stubs, "date"), "w") as output:
            output.write('#!/bin/sh\n[ "$*" = +%%s ] && exec cat "%s"\nexec /bin/date "$@"\n' % now)
        os.chmod(os.path.join(stubs, "date"), 0o755)
        return stubs, now

    def start(self, python="/usr/bin/python3", upstream=None, jq=JQ, stop_seconds='630', drain='600', retry='0',
              platform=None, path=None):
        """Starts run.sh; `platform` makes `uname` answer it, as the Linux tests of tests/service/stub.py do on macOS."""
        overrides = {}
        if platform is not None:
            stubs = os.path.join(self.dir, "platform-bin")
            os.makedirs(stubs, exist_ok=True)
            with open(os.path.join(stubs, "uname"), "w") as f:
                f.write('#!/bin/sh\nprintf "%s\\n" ' + platform + '\n')
            os.chmod(os.path.join(stubs, "uname"), 0o755)
            overrides["PATH"] = stubs + ":" + os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
        if path is not None:
            overrides["PATH"] = path + ":" + os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
        env = jail.clean_env(self.dir, GPT_GATEWAY_PYTHON=python, GPT_GATEWAY_JQ=jq,
                             GPT_GATEWAY_STOP_SECONDS=stop_seconds,
                             GPT_GATEWAY_DRAIN_SECONDS=drain,
                             GPT_GATEWAY_RETRY_SECONDS=retry, GPT_GATEWAY_CLAUDE_SETTINGS=self.settings,
                             GPT_GATEWAY_PORT=str(self.port),
                             GPT_GATEWAY_UPSTREAM=upstream or "http://127.0.0.1:%d" % jail.free_port(), **overrides)
        # A file, not a pipe: a read to the end of a pipe waits for every gateway still draining to let go of it.
        self.errors = open(os.path.join(self.dir, "run.err"), "wb")
        self.proc = subprocess.Popen(["/bin/sh", os.path.join(self.app, "run.sh"), "serve"], env=env,
                                     stdout=subprocess.DEVNULL, stderr=self.errors, start_new_session=True,
                                     preexec_fn=restore_hangup)
        jail.watch(-self.proc.pid)

    def stderr(self):
        """What run.sh and its gateways have written to stderr so far."""
        with open(os.path.join(self.dir, "run.err"), "rb") as f:
            return f.read()

    def healthy(self):
        try:
            with urllib.request.urlopen(self.url + "/__gateway/health") as r:
                return r.status == 200
        except OSError:
            return False

    def health_pid(self):
        try:
            with urllib.request.urlopen(self.url + "/__gateway/health") as r:
                return int(r.read().split(b"pid=")[1].split()[0])
        except (OSError, IndexError, ValueError):
            return None

    def linked(self):
        return self.read_settings()["env"].get("ANTHROPIC_BASE_URL") == self.url

    def stream(self, out):
        conn = http.client.HTTPConnection("127.0.0.1", self.port)
        conn.request("POST", "/v1/messages", body=b'{"model":"m","messages":[]}')
        out.append(conn.getresponse().read())
        conn.close()

    def test_links_once_healthy_and_unlinks_when_stopped(self):
        self.write_settings({"KEEP": "1"})
        self.start()
        self.assertTrue(jail.wait_for(self.linked), "never linked")
        self.assertTrue(self.healthy())
        self.assertEqual(self.read_settings()["env"]["ENABLE_TOOL_SEARCH"], "true")
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(self.proc.wait(), 0)
        settings = self.read_settings()
        self.assertEqual((settings["env"], settings["model"]), ({"KEEP": "1"}, "opus"))
        self.assertFalse(self.healthy())

    def test_the_cleanup_stops_the_gateway_run_sh_started(self):
        self.write_settings({})
        self.start()
        self.assertTrue(jail.wait_for(self.linked), "never linked")
        gateway = self.health_pid()
        self.stop()  # the cleanup, run while run.sh still serves, as when an assertion fails mid-test
        self.assertTrue(jail.wait_for(lambda: self.health_pid() != gateway), "gateway %s outlived its test" % gateway)

    def install_secret(self, secret="b" * 64, mode=0o600):
        path = os.path.join(self.app, "route-secret")
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "w") as target:
            os.fchmod(target.fileno(), mode)  # the umask strips the open mode: 0o644 under umask 0077 is a valid 0600
            target.write(secret + "\n")
        return secret

    def test_installed_secret_is_linked_and_stripped_for_anthropic(self):
        secret = self.install_secret()
        upstream = fakes.start_upstream(self)
        fakes.Upstream.seen.clear()
        self.write_settings({})
        self.start(upstream=upstream)
        self.assertTrue(jail.wait_for(lambda: self.read_settings()["env"].get("ANTHROPIC_BASE_URL")
                                      == self.url + "/" + secret), "never linked with the secret")
        conn = http.client.HTTPConnection("127.0.0.1", self.port)
        self.addCleanup(conn.close)
        body = b'{"model":"claude-test","messages":[]}'
        conn.request("POST", "/" + secret + "/v1/messages?probe=1", body)
        self.assertEqual(conn.getresponse().status, 200)
        self.assertEqual(fakes.Upstream.seen[-1]["path"], "/v1/messages?probe=1")
        self.assertEqual(fakes.Upstream.seen[-1]["body"], body)
        self.assertNotIn(secret.encode(), self.stderr())
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(self.proc.wait(), 0)
        self.assertEqual(self.read_settings()["env"], {})

    def test_a_link_without_the_secret_is_replaced_and_both_forms_are_removed_on_stop(self):
        secret = self.install_secret()
        self.write_settings({"ANTHROPIC_BASE_URL": self.url, "KEEP": "1"})
        self.start()
        self.assertTrue(jail.wait_for(lambda: self.read_settings()["env"].get("ANTHROPIC_BASE_URL")
                                      == self.url + "/" + secret), "the secretless link was kept")
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(self.proc.wait(), 0)
        self.assertEqual(self.read_settings()["env"], {"KEEP": "1"})

    def test_a_route_secret_that_cannot_be_used_fails_open_and_removes_a_secret_link(self):
        for mode, text in ((0o600, "not hex"), (0o644, "a" * 64)):
            with self.subTest(mode=oct(mode)):
                shutil.rmtree(self.app)
                self.app = jail.stage_install(os.path.join(self.dir, "app"))
                self.install_secret(text, mode)
                # linked through an earlier, readable secret: the supervisor cannot read the current one
                self.write_settings({"ANTHROPIC_BASE_URL": self.url + "/" + "c" * 64, "KEEP": "1"})
                self.start()
                self.assertEqual(self.proc.wait(), 1)
                self.assertEqual(self.read_settings()["env"], {"KEEP": "1"})
                self.stop()
                self.stopped = False

    def test_a_secret_link_whose_secret_is_gone_is_relinked_without_it(self):
        self.write_settings({"ANTHROPIC_BASE_URL": self.url + "/" + "d" * 64, "KEEP": "1"})
        self.start()
        self.assertTrue(jail.wait_for(lambda: self.read_settings()["env"].get("ANTHROPIC_BASE_URL") == self.url),
                        self.stderr())
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(self.proc.wait(), 0)
        self.assertEqual(self.read_settings()["env"], {"KEEP": "1"})

    def test_missing_python_fails_open(self):
        self.write_settings({"ANTHROPIC_BASE_URL": self.url, "ENABLE_TOOL_SEARCH": "true", "KEEP": "1"})
        self.start(python=os.path.join(self.dir, "no-such-python"))
        self.assertEqual(self.proc.wait(), 1)
        self.assertEqual(self.read_settings()["env"], {"KEEP": "1"})
        self.assertIn(b"missing or older", self.stderr())

    def test_missing_settings_stop_succeeds_without_retrying(self):
        self.write_settings({})
        self.start(drain='0')
        self.assertTrue(jail.wait_for(self.linked), self.stderr())
        os.remove(self.settings)
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(self.proc.wait(), 0, self.stderr())
        self.assertNotIn(b'retrying', self.stderr())

    def test_unlink_failure_leaves_time_for_the_full_stream_drain(self):
        handler, hold = fakes.holding(fakes.SlowUpstream, self)
        stubs, now = self.stub_clock()
        self.write_settings({})
        self.start(upstream=fakes.start_upstream(self, handler), stop_seconds='7', drain='600', platform='Linux'
                   if sys.platform == 'linux' else None, path=stubs)
        self.assertTrue(jail.wait_for(self.linked), self.stderr())
        got, errors = [], []
        def stream():
            try:
                self.stream(got)
            except Exception as error:
                errors.append(error)
        thread = threading.Thread(target=stream)
        thread.start()
        hold.entered.wait()
        jail.write_json(self.settings, '{broken')
        self.proc.send_signal(signal.SIGTERM)
        try:
            # run.sh's clock stands still: an unlink retried before the drain was told would never say this
            self.assertTrue(jail.wait_for(lambda: b'stopping: gateways draining' in self.stderr()),
                            'unlink consumed the stream drain budget: %r' % self.stderr())
            hold.release.set()
            thread.join()
            self.assertEqual(errors, [])
            self.assertIn(b'message_stop', got[0])
            self.assertIsNone(self.proc.poll(), 'the unlink gave up before its deadline')
            with open(now, 'w') as output:
                output.write('2000\n')  # past the 7 s stop deadline: only that ends the retries
            self.assertEqual(self.proc.wait(), 1, self.stderr())
        finally:
            hold.release.set()
            thread.join()

    def assert_refused(self):
        try:
            connection = socket.create_connection(('127.0.0.1', self.port))
        except ConnectionRefusedError:
            return
        connection.close()
        self.fail('a failed gateway still accepts TCP connections without serving them')

    def test_failed_start_closes_the_listener_before_the_retry_sleep(self):
        jail.write_json(os.path.join(self.app, 'settings.json'), {'capture_dir': 'relative'})
        self.write_settings({'ANTHROPIC_BASE_URL': self.url})
        self.start(retry='5')
        self.assertTrue(jail.wait_for(lambda: b'the gateway could not start' in self.stderr()), self.stderr())
        self.assertIsNone(self.proc.poll(), 'the retry window was not exercised')
        self.assert_refused()

    def test_a_crash_closes_the_listener_before_failed_settings_cleanup(self):
        self.write_settings({})
        self.start(stop_seconds='3')
        self.assertTrue(jail.wait_for(self.linked), self.stderr())
        child = self.health_pid()
        jail.write_json(self.settings, '{broken')
        os.kill(child, signal.SIGKILL)
        self.assertTrue(jail.wait_for(lambda: b'gateway exited with status' in self.stderr()), self.stderr())
        self.assert_refused()

    def test_a_broken_gateway_package_still_unlinks_on_linux(self):
        jail.write_json(os.path.join(self.app, 'gpt_gateway', 'server.py'), 'invalid python !')
        self.write_settings({'ANTHROPIC_BASE_URL': self.url, 'KEEP': '1'})
        self.start(stop_seconds='1')
        self.assertEqual(self.proc.wait(), 1, self.stderr())
        self.assertEqual(self.read_settings()['env'], {'KEEP': '1'}, self.stderr())

    def test_hup_before_the_listener_interpreter_starts_is_safe(self):
        ready, release = os.path.join(self.dir, 'ready'), os.path.join(self.dir, 'release')
        wrapper = os.path.join(self.dir, 'paused-python')
        with open(wrapper, 'w') as output:
            output.write('#!/bin/sh\ncase "$2" in */listener.py)\n'
                         'touch "' + ready + '"\n'
                         'while [ ! -f "' + release + '" ]; do sleep 0.01; done ;;\nesac\n'
                         'exec /usr/bin/python3 "$@"\n')
        os.chmod(wrapper, 0o755)
        self.write_settings({})
        self.start(python=wrapper, platform='Linux')
        self.assertTrue(jail.wait_for(lambda: os.path.exists(ready)), self.stderr())
        self.proc.send_signal(signal.SIGHUP)
        open(release, 'w').close()
        self.assertTrue(jail.wait_for(self.linked), 'HUP killed the listener entry: %r' % self.stderr())


    def test_stop_retries_settings_that_are_temporarily_unreadable(self):
        self.write_settings({'KEEP': '1'})
        self.start(drain='0')
        self.assertTrue(jail.wait_for(self.linked), self.stderr())
        saved = self.read_settings()
        jail.write_json(self.settings, '{broken')
        self.proc.send_signal(signal.SIGTERM)
        self.assertTrue(jail.wait_for(lambda: b'could not read settings' in self.stderr()), self.stderr())
        jail.write_json(self.settings, saved)
        self.assertEqual(self.proc.wait(), 0, self.stderr())
        self.assertEqual(self.read_settings()['env'], {'KEEP': '1'})
        self.assertIn(b'could not read settings', self.stderr())

    def test_stop_reports_settings_read_failure_at_its_deadline(self):
        self.write_settings({})
        self.start(stop_seconds='1')
        self.assertTrue(jail.wait_for(self.linked), self.stderr())
        jail.write_json(self.settings, '{broken')
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(self.proc.wait(), 1, self.stderr())
        self.assertIn(b'could not read settings', self.stderr())
        self.assertIn(b'deadline', self.stderr())

    def test_stop_retries_a_settings_rewrite_failure(self):
        self.write_settings({'KEEP': '1'})
        marker = os.path.join(self.dir, 'reject-edit')
        wrapper = os.path.join(self.dir, 'retry-jq')
        with open(wrapper, 'w') as output:
            output.write('#!/bin/sh\ncase "$*" in *"del(.env.ANTHROPIC_BASE_URL)"*)\n'
                         '  [ -f "' + marker + '" ] && exit 3 ;;\nesac\nexec "' + JQ + '" "$@"\n')
        os.chmod(wrapper, 0o755)
        self.start(jq=wrapper, stop_seconds='4', drain='0')
        self.assertTrue(jail.wait_for(self.linked), self.stderr())
        open(marker, 'w').close()
        self.proc.send_signal(signal.SIGTERM)
        self.assertTrue(jail.wait_for(lambda: b'could not rewrite settings' in self.stderr()), self.stderr())
        os.remove(marker)
        self.assertEqual(self.proc.wait(), 0, self.stderr())
        self.assertEqual(self.read_settings()['env'], {'KEEP': '1'})
        self.assertIn(b'could not rewrite settings', self.stderr())

    def test_gateway_that_dies_fails_open(self):
        self.write_settings({})
        self.start()
        self.assertTrue(jail.wait_for(self.linked), "never linked")
        child = subprocess.run(["pgrep", "-P", str(self.proc.pid)], capture_output=True, text=True).stdout.split()
        self.assertEqual(len(child), 1, child)
        os.kill(int(child[0]), signal.SIGKILL)
        self.assertEqual(self.proc.wait(), 1)
        self.assertNotIn("ANTHROPIC_BASE_URL", self.read_settings()["env"])

    def test_port_taken_fails_open(self):
        blocker = socket.socket()
        blocker.bind(("127.0.0.1", self.port))
        blocker.listen(1)
        self.addCleanup(blocker.close)
        self.write_settings({"ANTHROPIC_BASE_URL": self.url, "ENABLE_TOOL_SEARCH": "true"})
        self.start()
        self.assertEqual(self.proc.wait(), 1)
        self.assertEqual(self.read_settings()["env"], {})

    def test_rejected_settings_fail_open(self):
        jail.write_json(os.path.join(self.app, "settings.json"), {"capture_dir": "relative"})
        self.write_settings({"ANTHROPIC_BASE_URL": self.url, "KEEP": "1"})
        self.start()
        self.assertEqual(self.proc.wait(), 1)
        self.assertEqual(self.read_settings()["env"], {"KEEP": "1"})
        err = self.stderr()
        self.assertIn(b"settings error", err)
        self.assertIn(b"exited with status 1 before answering", err)

    def test_a_middleware_that_fails_to_load_fails_open(self):
        jail.write_json(os.path.join(self.app, "settings.json"), {"middleware": [{"module": "broken"}]})
        jail.write_middleware(os.path.join(self.app, "middleware"), "broken", "NAME = 3\n")
        self.write_settings({"ANTHROPIC_BASE_URL": self.url})
        self.start()
        self.assertEqual(self.proc.wait(), 1)
        self.assertNotIn("ANTHROPIC_BASE_URL", self.read_settings()["env"])
        self.assertIn(b"middleware error: middleware broken: NAME must be a string", self.stderr())

    def test_a_stop_while_the_gateway_starts_stops_it_too(self):
        slow, started = os.path.join(self.dir, "slow-python"), os.path.join(self.dir, "gateway-started")
        with open(slow, "w") as f:  # the version probe answers; the gateway itself never does
            f.write('#!/bin/sh\ncase "$2" in */gateway.py) : > "%s"; exec sleep 86400 ;; esac\n'
                    'exec /usr/bin/python3 "$@"\n' % started)
        os.chmod(slow, 0o755)
        self.write_settings({"KEEP": "1"})
        self.start(python=slow)
        self.assertTrue(jail.wait_for(lambda: os.path.exists(started)))  # run.sh polls a gateway that never answers
        self.assertIsNone(self.proc.poll())
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(self.proc.wait(), 0)
        self.assertEqual(self.read_settings()["env"], {"KEEP": "1"})

    def test_a_gateway_linked_before_tool_search_existed_gets_it_on_start(self):
        self.write_settings({"ANTHROPIC_BASE_URL": self.url, "KEEP": "1"})
        self.start()
        self.assertTrue(jail.wait_for(lambda: self.read_settings()["env"].get("ENABLE_TOOL_SEARCH") == "true"),
                        "tool search never linked")
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(self.proc.wait(), 0)
        self.assertEqual(self.read_settings()["env"], {"KEEP": "1"})

    def test_a_tool_search_value_the_user_chose_is_never_replaced_or_removed(self):
        self.write_settings({"ENABLE_TOOL_SEARCH": "auto:5"})
        self.start()
        self.assertTrue(jail.wait_for(self.linked), "never linked")
        self.assertEqual(self.read_settings()["env"]["ENABLE_TOOL_SEARCH"], "auto:5")
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(self.proc.wait(), 0)
        self.assertEqual(self.read_settings()["env"], {"ENABLE_TOOL_SEARCH": "auto:5"})

    def test_other_url_is_left_alone(self):
        other = "http://127.0.0.1:1/other-proxy"
        self.write_settings({"ANTHROPIC_BASE_URL": other})
        self.start()
        self.assertTrue(jail.wait_for(self.healthy), "gateway never answered")
        self.assertTrue(jail.wait_for(lambda: b"left unchanged" in self.stderr()), self.stderr())  # its link ran
        self.assertEqual(self.read_settings()["env"], {"ANTHROPIC_BASE_URL": other})
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(self.proc.wait(), 0)
        self.assertEqual(self.read_settings()["env"]["ANTHROPIC_BASE_URL"], other)

    def test_hup_restarts_without_cutting_a_stream(self):
        self.write_settings({})
        handler, hold = fakes.holding(fakes.SlowUpstream, self)
        self.start(upstream=fakes.start_upstream(self, handler))
        self.assertTrue(jail.wait_for(self.linked), "never linked")
        first = self.health_pid()
        got = []
        t = threading.Thread(target=self.stream, args=(got,))
        t.start()
        hold.entered.wait()
        self.proc.send_signal(signal.SIGHUP)
        self.assertTrue(jail.wait_for(lambda: self.health_pid() not in (None, first)), "no new gateway took over")
        hold.release.set()
        t.join()
        self.assertIn(b"message_stop", got[0])
        self.assertTrue(self.linked())
        self.assertIsNone(self.proc.poll(), "run.sh exited on HUP")
        self.assertTrue(jail.wait_for(lambda: b"restarted: gateway" in self.stderr()), self.stderr())
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(self.proc.wait(), 0)

    def test_connections_opened_during_hup_keep_their_first_request(self):
        self.write_settings({})
        # a slow `date` holds run.sh in its "linked" log line, so the HUP below lands before the supervisor's wait
        stubs = os.path.join(self.dir, "platform-bin")
        os.makedirs(stubs)
        with open(os.path.join(stubs, "date"), "w") as f:
            f.write('#!/bin/sh\nsleep 0.5\nexec /bin/date "$@"\n')
        os.chmod(os.path.join(stubs, "date"), 0o755)
        self.start(platform='Linux')
        self.assertTrue(jail.wait_for(self.linked), self.stderr())
        before = self.health_pid()
        os.kill(before, signal.SIGSTOP)
        def resume():
            try:
                os.kill(before, signal.SIGCONT)
            except ProcessLookupError:
                pass
        self.addCleanup(resume)
        self.proc.send_signal(signal.SIGHUP)
        def successor_started():
            children = subprocess.run(['pgrep', '-P', str(self.proc.pid)],
                                      capture_output=True, text=True).stdout.split()
            return len(children) >= 2
        self.assertTrue(jail.wait_for(successor_started), self.stderr())
        connections = [socket.create_connection(('127.0.0.1', self.port)) for _ in range(32)]
        for connection in connections:
            self.addCleanup(connection.close)
        self.assertTrue(jail.wait_for(lambda: b'restarted: gateway' in self.stderr()), self.stderr())
        resume()
        failures = []
        for connection in connections:
            try:
                connection.sendall(b'GET /__gateway/health HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n')
                response = http.client.HTTPResponse(connection)
                response.begin()
                body = response.read()
                if response.status != 200 or not body.startswith(b'ok pid='):
                    failures.append((response.status, body))
            except (OSError, http.client.HTTPException) as error:
                failures.append(str(error))
        self.assertEqual(failures, [], 'handover lost connections that had already reached a listener')
        self.proc.send_signal(signal.SIGTERM)
        self.assertEqual(self.proc.wait(), 0)

    def test_stop_unlinks_first_then_drains_the_stream(self):
        self.write_settings({})
        handler, hold = fakes.holding(fakes.SlowUpstream, self)
        self.start(upstream=fakes.start_upstream(self, handler))
        self.assertTrue(jail.wait_for(self.linked), "never linked")
        got = []
        t = threading.Thread(target=self.stream, args=(got,))
        t.start()
        hold.entered.wait()
        self.proc.send_signal(signal.SIGTERM)
        self.assertTrue(jail.wait_for(lambda: not self.linked()), "the URL stayed while draining")
        hold.release.set()
        self.assertEqual(self.proc.wait(), 0)
        t.join()
        self.assertIn(b"message_stop", got[0])


if __name__ == "__main__":
    unittest.main()
