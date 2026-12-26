"""End-to-end Desktop-style SSH transport into two disposable T3 environments."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
from pathlib import Path
import runpy
import secrets
import select
import socket
import subprocess as sp
import sys
import tempfile
import time
from unittest.mock import patch

project = Path(__file__).resolve().parents[1]
cli = project / "grafton"
names = ["t3-test-" + secrets.token_hex(5) for _ in range(2)]
root = Path.home() / ".grafton"
version = os.getenv("GRAFTON_TEST_T3", "0.1.18")


def call(*args, denied=False, **kw):
    result = sp.run([cli, *args], capture_output=True, timeout=300, **kw)
    assert bool(result.returncode) == denied, (args, result.returncode, result.stderr[-400:])
    return result.stdout


def cleanup(name):
    if (root / name / "policy.json").is_file():
        exists = json.loads(call("status", name))["state"] != "missing"
        if exists:
            call("down", name)
        call("revoke", name)
        if exists:
            call("delete", name, "--yes")


def guest(name, *args, **kw):
    return call("exec", name, "--", *args, **kw)


def run_session(name):
    started = time.monotonic()
    host = "grafton-" + name
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    command = (
        'test "$(hostname)" = ' + host + ' && test "$(id -un)" = agent && '
        'test "$HOME" = /home/agent && sh -lc "command -v codex >/dev/null" && '
        'test -z "$SSH_AUTH_SOCK" && exec python3 -u "$HOME/route-test.py" ' + name + " " + version
    )
    # Match the desktop SSH client's non-interactive limits, including the
    # shorter timeout which takes priority over the alias ConnectTimeout.
    with sp.Popen(["/usr/bin/ssh", "-T", "-F", config, "-oBatchMode=yes",
                   "-oConnectTimeout=10", "-oRemoteCommand=none", "-oRequestTTY=no",
                   "-oExitOnForwardFailure=yes", "-L", f"127.0.0.1:{port}:127.0.0.1:3773",
                   host, command], stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.PIPE) as proc:
        try:
            assert select.select([proc.stdout], [], [], 100)[0], "SSH did not become ready"
            ready = proc.stdout.readline()
            if ready != b"Server ready on guest loopback\n":
                raise AssertionError((ready, proc.communicate(timeout=8)[1][-420:]))
            ready_time = time.monotonic() - started
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
            try:
                connection.request("GET", "/")
                response = connection.getresponse()
                assert response.status == 200, response.status
                response.read(1024)
            finally:
                connection.close()
            stdout, stderr = proc.communicate(b"continue\n", timeout=120)
            assert proc.returncode == 0 and b"Session used the VM provider" in stdout, (
                proc.returncode, stdout[-300:], stderr[-500:])
            print(f"Cold VM to T3 in {ready_time:.2f}s, completed in {time.monotonic()-started:.2f}s")
        finally:
            if proc.poll() is None:
                proc.kill()
    return guest(name, "cat", "route-result")


with contextlib.ExitStack() as stack:
    home = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
    repo = home / "fixture"
    repo.mkdir()
    (repo / "readme").write_text("isolated project")
    for args in (["init", "-qb", "main"], ["add", "readme"],
                 ["-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "Test"]):
        sp.run(["git", "-C", repo, "-c", "core.hooksPath=/dev/null", *args], check=True)
    config = home / ".ssh/config"
    with patch.dict(os.environ, HOME=str(home)), patch.object(sys, "argv",
            ["-", str(cli), "container", "config", names[0]]):
        g = runpy.run_path(str(project / "control/manager.py"))["main"].__globals__
    assert g["ROOT"].parent == home
    identities = set()
    for name in names:
        assert not (root / name).exists()
        stack.callback(cleanup, name)
        if name == names[0]:
            call("open", repo, "--name", name, "--ready")
        else:
            call("up", name, "--repo", repo)
        before = json.loads(call("policy", name))
        if name == names[0]:
            # A truncated stream must leave neither a published runtime nor a staging tree.
            release = runpy.run_path(str(project / "control/t3_node.py"))["T3_RELEASES"][version]
            script = (project / "guest/t3-node.sh").read_text()
            bad = sp.run([cli, "exec", name, "--", "/bin/sh", "-c", script, "grafton-node",
                          "install", version, name, release[1]], input=b"short transfer",
                         capture_output=True, timeout=30)
            assert bad.returncode == 76, bad.returncode
            assert not guest(name, "ls", "-A", "/home/agent/.t3/runtime/versions")
        call("t3", name, "--node", "--no-alias", "--runtime-version", version)
        call("t3", name, "--node", "--no-alias", "--runtime-version", version)
        assert before == json.loads(call("policy", name))
        assert not (root / f".ssh-{name}.conf").exists()
        identities.add(guest(name, "cat", "/home/agent/.t3/userdata/environment-id"))
        assert guest(name, "sh", "-ec", 'ls /sys/class/net').strip() == b"lo"
        guest(name, "sh", "-ec", 'umask 077; cat > "$HOME/route-test.py"',
              input=(project / "tests/t3_guest.py").read_bytes())
        g.update(name=name, folder=root/name, policy=before)
        g["set_client"](True)
        call("down", name)
    assert len(identities) == 2 and all(x.strip() for x in identities)
    print("Two distinct T3 environments registered. Both VMs stopped before SSH.", flush=True)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(run_session, names))
    assert len(set(results)) == 2
    assert all(guest(n, "cat", "route-result") == marker for n, marker in zip(names, results))
    assert not (repo / "route-result").exists()
    print("SSH wake, two loopback tunnels, T3 threads and Codex commands in separate guest workspaces passed")
