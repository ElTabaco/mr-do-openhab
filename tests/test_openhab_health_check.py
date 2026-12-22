"""Tests for scripts/openhab-health-check.py. Standard library only, no live host.

The script runs as a real process. `ssh`, `server-lock`, `kubectl`, `systemctl` and `curl` are
stubs in a temporary directory: the ssh stub logs its arguments and runs the remote command in a
local shell, so the quoting of every remote command is tested too.

Run: python3 -m unittest discover -s tests -v
"""
import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "openhab-health-check.py"

PODS = """\
NAME                             READY   STATUS    RESTARTS   AGE
mqtt-6c9f7d5b8-abcde             1/1     Running   0          12d
mr-do-openhab-7f5c9d6b4-fghij    1/1     Running   0          3d
"""
REST_ROOT = {"version": "8", "timezone": "Europe/Berlin", "runtimeInfo": {"version": "5.2.2"}}
# The label "Defaulted" is on purpose: kubectl prints "Defaulted container ..." to stderr.
ITEMS = [{"name": "Defaulted", "state": "ON"}, {"name": "LiterWater", "state": "3200"}]
THINGS = [
    {"label": "MQTT Broker", "statusInfo": {"status": "ONLINE"}},
    {"label": "Wallbox", "statusInfo": {"status": "OFFLINE"}},
]
HTTP_401 = "wget: server returned error: HTTP/1.1 401 Unauthorized"
REFUSED = "wget: can't connect to remote host (127.0.0.1): Connection refused"

KUBECTL = """\
#!/bin/sh
answer() {  # NAME: print the sample output, or fail like kubectl exec does
    [ -f "$SAMPLES/$1.err" ] && cat "$SAMPLES/$1.err" >&2
    [ -f "$SAMPLES/$1" ] || { echo "command terminated with exit code 1" >&2; exit 1; }
    cat "$SAMPLES/$1"
}
case "$*" in
    *"-l app=mqtt"*) answer mqtt ;;
    "get pods"*) answer pods ;;
    *"/rest/items") answer items ;;
    *"/rest/things") answer things ;;
    *"/rest/sitemaps") answer sitemaps ;;
    *"/rest/") answer root ;;
    *"grep -c ERROR"*) answer errors; exit 1 ;;  # grep -c exits 1 when it counts 0
    *) echo "unexpected kubectl call: $*" >&2; exit 1 ;;
esac
"""
SSH = """\
#!/bin/sh
printf '%s\\n' "$*" >> "$SAMPLES/ssh.log"
for last; do :; done
exec sh -c "$last"
"""


class HealthCheckTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bin = Path(tmp.name, "bin")
        self.samples = Path(tmp.name, "samples")
        self.bin.mkdir()
        self.samples.mkdir()
        self.stub("ssh", SSH)
        self.stub("kubectl", KUBECTL)
        self.stub("server-lock", '#!/bin/sh\necho "$*" >> "$SAMPLES/lock.log"\n')
        self.stub("systemctl", "#!/bin/sh\necho active\n")
        self.stub("curl", '#!/bin/sh\nfor last; do :; done\necho "$last" >> "$SAMPLES/curl.log"\nprintf 200\n')
        self.sample("pods", PODS)
        self.sample("root", json.dumps(REST_ROOT))
        self.sample("items", json.dumps(ITEMS))
        self.sample("things.err", HTTP_401 + "\n")
        self.sample("sitemaps", json.dumps([{"name": "Wallbox"}]))
        self.sample("errors", "0\n")
        self.sample("mqtt", "Running")

    def stub(self, name, text):
        path = self.bin / name
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)

    def sample(self, name, text):
        (self.samples / name).write_text(text, encoding="utf-8")

    def log(self, name):
        path = self.samples / name
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def check(self, *args, **env):
        base = {"PATH": f"{self.bin}:/usr/bin:/bin", "SAMPLES": str(self.samples)}
        return subprocess.run(
            [sys.executable, "-I", str(SCRIPT), *args],
            env={**base, **env}, capture_output=True, text=True, timeout=60,
        )

    # --- interface ---------------------------------------------------------------------------

    def test_imports_only_the_standard_library(self):
        imported = set()
        for node in ast.walk(ast.parse(SCRIPT.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module.split(".")[0])
        self.assertIn("subprocess", imported)
        self.assertEqual(imported - set(sys.stdlib_module_names), set())

    def test_help_names_every_option_and_variable(self):
        res = self.check("--help")
        self.assertEqual(res.returncode, 0, res.stderr)
        for word in ("--host", "--ssh-command", "--lock-command", "--url", "--timeout",
                     "OPENHAB_SSH_HOST", "OPENHAB_SSH_COMMAND", "OPENHAB_LOCK_COMMAND",
                     "OPENHAB_URL", "OPENHAB_SSH_TIMEOUT"):
            self.assertIn(word, res.stdout)

    def test_missing_host_is_a_usage_error(self):
        res = self.check()
        self.assertEqual(res.returncode, 2)
        self.assertIn("OPENHAB_SSH_HOST", res.stderr)
        self.assertEqual(self.log("ssh.log"), [])

    def test_host_that_looks_like_an_ssh_option_is_rejected(self):
        res = self.check("--host=-oProxyCommand=true")
        self.assertEqual(res.returncode, 2)
        self.assertIn("invalid host", res.stderr)
        self.assertEqual(self.log("lock.log") + self.log("ssh.log"), [])

    def test_unbalanced_quote_in_the_ssh_command_is_a_usage_error(self):
        res = self.check("--host", "example", "--ssh-command", "ssh 'x")
        self.assertEqual(res.returncode, 2)
        self.assertIn("invalid ssh command", res.stderr)
        self.assertEqual(self.log("lock.log"), [])

    def test_unusable_timeout_is_a_usage_error(self):
        for value in ("nan", "inf", "-inf", "0", "-1", "1e300", "soon"):
            for source in ("option", "variable"):
                with self.subTest(value=value, source=source):
                    if source == "option":
                        res = self.check("--host", "example", f"--timeout={value}")
                    else:
                        res = self.check("--host", "example", OPENHAB_SSH_TIMEOUT=value)
                    self.assertEqual(res.returncode, 2, res.stderr)
                    self.assertIn("argument --timeout", res.stderr)
                    self.assertEqual(self.log("lock.log") + self.log("ssh.log"), [])

    # --- server lock -------------------------------------------------------------------------

    def test_locked_host_is_refused_before_any_connection(self):
        self.stub("server-lock", '#!/bin/sh\necho "$2: LOCKED by owner rule" >&2\nexit 3\n')
        res = self.check("--host", "example")
        self.assertEqual(res.returncode, 3)
        self.assertIn("example: LOCKED by owner rule", res.stderr)
        self.assertEqual(res.stdout, "")
        self.assertEqual(self.log("ssh.log"), [])

    def test_any_lock_command_failure_counts_as_locked(self):
        self.stub("server-lock", "#!/bin/sh\nexit 1\n")
        res = self.check("--host", "example")
        self.assertEqual(res.returncode, 3)
        self.assertEqual(self.log("ssh.log"), [])

    def test_missing_lock_command_counts_as_locked(self):
        (self.bin / "server-lock").unlink()
        res = self.check("--host", "example")
        self.assertEqual(res.returncode, 3)
        self.assertIn("server-lock", res.stderr)
        self.assertEqual(self.log("ssh.log"), [])

    def test_hanging_lock_command_counts_as_locked(self):
        self.stub("server-lock", "#!/bin/sh\nexec sleep 10\n")
        res = self.check("--host", "example", "--timeout", "0.5")
        self.assertEqual(res.returncode, 3)
        self.assertIn("server-lock", res.stderr)
        self.assertIn("no answer within 0.5 s", res.stderr)
        self.assertEqual(self.log("ssh.log"), [])

    def test_lock_is_checked_for_the_given_host_before_every_command(self):
        self.assertEqual(self.check("--host", "example").returncode, 0)
        commands = len(self.log("ssh.log"))
        self.assertGreater(commands, 1)
        self.assertEqual(self.log("lock.log"), ["check example"] * commands)

    def test_host_locked_during_the_run_gets_no_further_command(self):
        self.stub("server-lock", '#!/bin/sh\necho x >> "$SAMPLES/lock.log"\n'
                                 '[ "$(wc -l < "$SAMPLES/lock.log")" -le 3 ] || exit 3\n')
        res = self.check("--host", "example")
        self.assertEqual(res.returncode, 3)
        self.assertIn("example is locked", res.stderr)
        self.assertEqual(len(self.log("ssh.log")), 3)

    def test_notice_of_the_lock_command_is_not_part_of_the_report(self):
        self.stub("server-lock", "#!/bin/sh\necho \"$2: UNLOCKED for task 'x'\"\n")
        res = self.check("--host", "example")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("UNLOCKED", res.stdout)

    def test_wrapper_that_reports_the_lock_during_the_run_stops_the_script(self):
        self.stub("wrapper", "#!/bin/sh\necho 'example: LOCKED' >&2\nexit 3\n")
        res = self.check("--host", "example", "--ssh-command", "wrapper")
        self.assertEqual(res.returncode, 3)
        self.assertIn("example: LOCKED", res.stderr)

    # --- connection --------------------------------------------------------------------------

    def test_default_login_is_ssh_in_batch_mode(self):
        self.check("--host", "example")
        self.assertTrue(self.log("ssh.log")[0].startswith("-o BatchMode=yes example kubectl get pods"))

    def test_settings_come_from_the_environment(self):
        self.stub("wrapper", SSH)
        res = self.check(OPENHAB_SSH_HOST="example", OPENHAB_SSH_COMMAND="wrapper -l svcuser {host}",
                         OPENHAB_URL="http://192.0.2.10")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(self.log("ssh.log")[0].startswith("-l svcuser example kubectl"))
        self.assertEqual(self.log("curl.log"), ["http://192.0.2.10"])

    def test_argument_wins_over_the_environment(self):
        self.check("--host", "example", OPENHAB_SSH_HOST="former-server")
        self.assertEqual(set(self.log("lock.log")), {"check example"})

    def test_failed_login_is_reported(self):
        self.stub("ssh", "#!/bin/sh\necho 'Permission denied (publickey).' >&2\nexit 255\n")
        res = self.check("--host", "example")
        self.assertEqual(res.returncode, 1)
        self.assertIn("Permission denied", res.stderr)

    def test_hanging_login_ends_at_the_timeout(self):
        self.stub("ssh", "#!/bin/sh\nexec sleep 30\n")
        res = self.check("--host", "example", "--timeout", "0.5")
        self.assertEqual(res.returncode, 1)
        self.assertIn("no answer within 0.5 s", res.stderr)

    # --- report ------------------------------------------------------------------------------

    def test_report_of_a_healthy_instance(self):
        res = self.check("--host", "example", "--url", "http://192.0.2.10")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(PODS, res.stdout)
        for line in ("REST API: openHAB 5.2.2, TZ=Europe/Berlin", "Items: 2",
                     "Things: (HTTP 401: requires authentication)", "Sitemaps: 1", "Log errors: 0",
                     "NFS: active", "MQTT pod: Running", "openHAB HTTP: 200"):
            self.assertIn(line, res.stdout.splitlines())

    def test_things_are_listed_with_their_status(self):
        self.sample("things", json.dumps(THINGS))
        (self.samples / "things.err").unlink()
        out = self.check("--host", "example").stdout.splitlines()
        self.assertIn("Things: 2", out)
        self.assertIn("  MQTT Broker: ONLINE", out)
        self.assertIn("  Wallbox: OFFLINE", out)

    def test_kubectl_container_notice_does_not_hide_the_answer(self):
        self.sample("items.err", 'Defaulted container "openhab" out of: openhab, init (init)\n')
        self.assertIn("Items: 2", self.check("--host", "example").stdout.splitlines())

    def test_rest_failure_is_reported_with_its_reason(self):
        for name in ("root", "items", "sitemaps"):
            (self.samples / name).unlink()
            self.sample(name + ".err", REFUSED + "\n")
        out = self.check("--host", "example").stdout.splitlines()
        for name in ("REST API", "Items", "Sitemaps"):
            self.assertIn(f"{name}: (failed: {REFUSED})", out)

    def test_missing_kubectl_is_named_as_the_reason(self):
        self.stub("kubectl", "#!/bin/sh\necho 'sh: 1: kubectl: not found' >&2\nexit 127\n")
        out = self.check("--host", "example").stdout.splitlines()
        for name in ("REST API", "Items", "Things", "Sitemaps"):
            self.assertIn(f"{name}: (failed: sh: 1: kubectl: not found)", out)

    def test_kubectl_container_notice_is_not_taken_for_the_reason(self):
        (self.samples / "items").unlink()
        self.sample("items.err", 'Defaulted container "openhab" out of: openhab, init (init)\n')
        out = self.check("--host", "example").stdout.splitlines()
        self.assertIn("Items: (failed: command terminated with exit code 1)", out)

    def test_silent_rest_failure_is_reported(self):
        self.sample("items", "")
        self.assertIn("Items: (failed: no answer)", self.check("--host", "example").stdout.splitlines())

    def test_unexpected_rest_answer_is_reported(self):
        (self.samples / "things.err").unlink()
        for name, title, valid, answers in (
                ("root", "REST API", "{}", ("<html>", "null", "5", "[]", '"x"')),
                ("items", "Items", "[]", ("<html>", "null", "5", "{}", '"x"')),
                ("things", "Things", "[]", ("<html>", "null", "5", '{"a": 1}', '"x"'))):
            for answer in answers:
                with self.subTest(name=name, answer=answer):
                    self.sample(name, answer)
                    res = self.check("--host", "example")
                    self.assertEqual(res.returncode, 0, res.stderr)
                    self.assertIn(f"{title}: (failed: unexpected answer)", res.stdout.splitlines())
            self.sample(name, valid)

    def test_missing_or_malformed_json_fields_are_shown_as_unknown(self):
        self.sample("root", json.dumps({"runtimeInfo": None}))
        self.sample("things", json.dumps([None, {"label": "Wallbox", "statusInfo": "x"}, {"statusInfo": {}}]))
        (self.samples / "things.err").unlink()
        res = self.check("--host", "example")
        self.assertEqual(res.returncode, 0, res.stderr)
        out = res.stdout.splitlines()
        self.assertIn("REST API: openHAB ?, TZ=?", out)
        start = out.index("Things: 3")
        self.assertEqual(out[start + 1:start + 4], ["  ?: ?", "  Wallbox: ?", "  ?: ?"])

    def test_error_count_is_shown(self):
        self.sample("errors", "17\n")
        self.assertIn("Log errors: 17", self.check("--host", "example").stdout.splitlines())

    def test_unreadable_log_has_no_count(self):
        (self.samples / "errors").unlink()
        self.assertIn("Log errors: ?", self.check("--host", "example").stdout.splitlines())

    def test_inactive_nfs_server_is_not_taken_for_a_lock(self):
        self.stub("systemctl", "#!/bin/sh\necho inactive\nexit 3\n")  # exit code of systemctl is-active
        res = self.check("--host", "example")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("NFS: inactive", res.stdout.splitlines())

    def test_lock_banner_of_a_login_wrapper_is_removed(self):
        self.stub("wrapper", SSH.replace("exec sh", "echo \"example: UNLOCKED for task 'x'\"\nexec sh"))
        res = self.check("--host", "example", "--ssh-command", "wrapper")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("UNLOCKED", res.stdout)
        self.assertIn("Items: 2", res.stdout.splitlines())
        self.assertIn("NFS: active", res.stdout.splitlines())

    def test_lock_banner_with_another_name_of_the_host_is_removed(self):
        self.stub("wrapper", SSH.replace("exec sh", "echo \"example: UNLOCKED for task 'x'\"\nexec sh"))
        res = self.check("--host", "192.0.2.5", "--ssh-command", "wrapper")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("UNLOCKED", res.stdout)
        self.assertIn("Items: 2", res.stdout.splitlines())
        self.assertIn("NFS: active", res.stdout.splitlines())

    def test_http_check_without_url_says_so(self):
        out = self.check("--host", "example").stdout.splitlines()
        self.assertIn("openHAB HTTP: (not checked, no --url)", out)
        self.assertEqual(self.log("curl.log"), [])

    def test_url_is_quoted_for_the_remote_shell(self):
        url = "http://192.0.2.10/;touch${IFS}$SAMPLES/injected"
        res = self.check("--host", "example", "--url", url)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.log("curl.log"), [url])
        self.assertFalse((self.samples / "injected").exists())


if __name__ == "__main__":
    unittest.main()
