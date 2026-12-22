#!/usr/bin/env python3
"""openHAB health check over SSH: pods, REST API, log errors, NFS server, MQTT pod, web UI.

Runs on any machine with Python 3.10+ (standard library only). It logs in to a cluster node, runs
kubectl there and prints a report. It changes nothing. Before every remote command it asks the
server lock with `<lock command> check <host>` and stops unless that exits 0.
"""
import argparse
import json
import os
import re
import shlex
import subprocess
import sys

NAMESPACE = "mr-do-openhab"
DEPLOYMENT = "mr-do-openhab"
LOG_FILE = "/openhab/userdata/logs/openhab.log"
EXIT_FAILED, EXIT_LOCKED = 1, 3
MAX_TIMEOUT = 86400
RULE = "=" * 60


class Stop(Exception):
    """Ends the run with an exit code and a message."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def seconds(text):
    value = float(text)
    if not 0 < value <= MAX_TIMEOUT:  # also refuses nan
        raise argparse.ArgumentTypeError(f"{text!r} is not above 0 and at most {MAX_TIMEOUT}")
    return value


def parse_args(argv):
    env = os.environ.get
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="exit codes: 0 report printed (read it: a problem in the report does not change the code),\n"
        "1 login failed or timed out, 2 wrong usage, 3 host locked or lock state unknown",
    )
    p.add_argument("--host", default=env("OPENHAB_SSH_HOST"),
                   help="cluster node to log in to, as known to ssh and to the server lock "
                        "(OPENHAB_SSH_HOST; required)")
    p.add_argument("--ssh-command", default=env("OPENHAB_SSH_COMMAND") or "ssh -o BatchMode=yes {host}",
                   help="login command; {host} is replaced, the remote command is appended as one argument. "
                        "A wrapper without {host} must log in to the same host "
                        "(OPENHAB_SSH_COMMAND; default: %(default)s)")
    p.add_argument("--lock-command", default=env("OPENHAB_LOCK_COMMAND") or "server-lock",
                   help="server lock program (OPENHAB_LOCK_COMMAND; default: %(default)s)")
    p.add_argument("--url", default=env("OPENHAB_URL"),
                   help="openHAB web UI address, requested from the cluster node "
                        "(OPENHAB_URL; without it this check is left out)")
    p.add_argument("--timeout", type=seconds, default=env("OPENHAB_SSH_TIMEOUT") or "30",
                   help=f"seconds to wait for each remote command and each lock check, at most {MAX_TIMEOUT} "
                        "(OPENHAB_SSH_TIMEOUT; default: %(default)s)")
    args = p.parse_args(argv)
    if not args.host:
        p.error("no host: use --host or OPENHAB_SSH_HOST")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", args.host):
        p.error("invalid host name")
    try:
        args.login = [part.replace("{host}", args.host) for part in shlex.split(args.ssh_command)]
    except ValueError as exc:
        p.error(f"invalid ssh command: {exc}")
    return args


def check_lock(lock_command, host, timeout):
    """Fails closed: only exit code 0 of the lock program means unlocked."""
    try:
        code = subprocess.run([lock_command, "check", host], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, timeout=timeout, check=False).returncode
    except subprocess.TimeoutExpired:
        raise Stop(EXIT_LOCKED, f"the lock command {lock_command!r} gave no answer within {timeout:g} s: "
                                "treated as locked") from None
    except OSError as exc:
        raise Stop(EXIT_LOCKED, f"cannot run the lock command {lock_command!r} ({exc.strerror}): "
                                "treated as locked") from None
    if code != 0:
        raise Stop(EXIT_LOCKED, f"{host} is locked: no further connection is opened")


class Remote:
    """Runs commands on the cluster node, each one only after a check of the server lock."""

    def __init__(self, login, host, timeout, lock_command):
        self.login = login
        self.host = host
        self.timeout = timeout
        self.lock_command = lock_command

    def run(self, command):
        """(stdout, stderr) of COMMAND. Its own exit code is dropped, so any other code is the login's."""
        check_lock(self.lock_command, self.host, self.timeout)
        try:
            res = subprocess.run([*self.login, f"{command} || true"], stdin=subprocess.DEVNULL,
                                 capture_output=True, text=True, timeout=self.timeout, check=False)
        except subprocess.TimeoutExpired:
            raise Stop(EXIT_FAILED, f"no answer within {self.timeout:g} s") from None
        except OSError as exc:
            raise Stop(EXIT_FAILED, f"cannot run the ssh command ({exc.strerror})") from None
        if res.returncode != 0:
            code = EXIT_LOCKED if res.returncode == EXIT_LOCKED else EXIT_FAILED
            raise Stop(code, f"login failed (exit code {res.returncode}): {res.stderr.strip()}")
        return self.without_lock_banner(res.stdout), res.stderr

    def without_lock_banner(self, text):
        """A login wrapper may print the state of the server lock as the first line.

        The lock prints its own name of the host, which can differ from --host (an alias or an IP).
        """
        first, _, rest = text.partition("\n")
        return rest if re.match(r"\S+: UNLOCKED\b", first) else text

    def rest(self, path, kind):
        """(data, "") from the REST API inside the pod when the data is a KIND, else (None, reason)."""
        out, err = self.run(f"kubectl exec -n {NAMESPACE} deploy/{DEPLOYMENT} -- "
                            f"wget -qO- http://localhost:8080/rest/{path}")
        try:
            data = json.loads(out)
        except ValueError:
            data = None
        if isinstance(data, kind):
            return data, ""
        if " 401 " in err:
            return None, "(HTTP 401: requires authentication)"
        return None, f"(failed: {last_error(err) or ('unexpected answer' if out.strip() else 'no answer')})"


def last_error(err):
    """The last line of the kubectl exec messages ERR that names a reason, or ""."""
    lines = [line.strip() for line in err.splitlines()]
    lines = [line for line in lines if line and not line.startswith("Defaulted container ")]
    if len(lines) > 1 and lines[-1].startswith("command terminated with exit code"):
        lines.pop()  # the line before it is the message of the command itself
    return lines[-1] if lines else ""


def field(data, *keys):
    """The value at the path KEYS in nested JSON objects, or "?"."""
    for key in keys:
        data = data.get(key, "?") if isinstance(data, dict) else "?"
    return data


def report(remote, url):
    pods = remote.run(f"kubectl get pods -n {NAMESPACE} 2>&1")[0]
    print(f"{RULE}\nopenHAB Health Check\n{RULE}")
    print(f"\nPods:\n{pods}")

    info, reason = remote.rest("", dict)
    if info is None:
        print(f"REST API: {reason}")
    else:
        print(f"REST API: openHAB {field(info, 'runtimeInfo', 'version')}, TZ={field(info, 'timezone')}")
    for name in ("Items", "Things", "Sitemaps"):
        data, reason = remote.rest(name.lower(), list)
        print(f"{name}: {reason if data is None else len(data)}")
        if name == "Things":
            for thing in data or []:
                print(f"  {field(thing, 'label')}: {field(thing, 'statusInfo', 'status')}")

    count = remote.run(f"kubectl exec -n {NAMESPACE} deploy/{DEPLOYMENT} -- grep -c ERROR {LOG_FILE}")[0]
    print(f"\nLog errors: {count.strip() or '?'}")
    nfs = remote.run("systemctl is-active nfs-server 2>&1")[0]
    print(f"NFS: {nfs.strip()}")
    phase = remote.run(f"kubectl get pods -n {NAMESPACE} -l app=mqtt "
                       "-o jsonpath='{.items[0].status.phase}' 2>&1")[0]
    print(f"MQTT pod: {phase.strip()}")
    if url:
        code = remote.run("curl -s -o /dev/null -w '%{http_code}' --connect-timeout 5 " + shlex.quote(url))[0]
        print(f"openHAB HTTP: {code.strip()}")
    else:
        print("openHAB HTTP: (not checked, no --url)")
    print(f"\n{RULE}")


def main(argv=None):
    args = parse_args(argv)
    try:
        report(Remote(args.login, args.host, args.timeout, args.lock_command), args.url)
    except Stop as stop:
        sys.stdout.flush()
        print(f"openhab-health-check: {stop}", file=sys.stderr)
        return stop.code
    return 0


if __name__ == "__main__":
    sys.exit(main())
