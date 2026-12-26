"""Exercise launchd recovery, idle reclamation and local inference admission on real VMs."""

import contextlib
import http.server
import json
import os
import plistlib
import re
import secrets
import select
import socket
import subprocess as sp
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

cli = str(Path(__file__).resolve().parents[1] / "grafton")
domain = f"gui/{os.getuid()}"
root = Path.home() / ".grafton"
one, two = ["limits-" + secrets.token_hex(4) for _ in range(2)]
folder = root / one
login = Path.home() / "Library" / "LaunchAgents" / f"dev.grafton.{one}.plist"


def call(*args, **kw):
    return sp.check_output([cli, *args], stdin=sp.DEVNULL, timeout=40, **kw)


def process_exit(events):
    label = plistlib.loads(login.read_bytes())["Label"]
    service = domain + "/" + label
    status = sp.check_output(["launchctl", "print", service], text=True)
    pid = int(re.search(r"(?m)^\s*pid = (\d+)$", status)[1])
    events.control(
        [
            select.kevent(
                pid,
                filter=select.KQ_FILTER_PROC,
                flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                fflags=select.KQ_NOTE_EXIT,
            )
        ],
        0,
        0,
    )
    return service


def login_again():
    with contextlib.closing(select.kqueue()) as events:
        sp.check_call(["launchctl", "bootout", process_exit(events)])
        assert events.control(None, 1, 15)
    call("stop", one, env=dict(os.environ, GRAFTON_LIFECYCLE="1"))
    notice = folder / "notice"
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(notice))
        sock.listen()
        sock.settimeout(30)
        sp.check_call(["launchctl", "bootstrap", domain, login])
        conn, _ = sock.accept()
        with conn:
            conn.settimeout(5)
            assert conn.recv(16) == b"ready"
    notice.unlink()


def request(name, tokens=8):
    body = json.dumps(
        dict(
            model="fixture",
            messages=[dict(role="user", content="hello")],
            max_tokens=tokens,
        )
    )
    return call(
        "exec",
        name,
        "--",
        "curl",
        "-sS",
        "--max-time",
        "20",
        "-w",
        "%{http_code}",
        "-o",
        "/dev/null",
        "-d",
        body,
        "http://localhost:8766/v1/chat/completions",
    )


class Fixture(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.end_headers()
        started.release()
        assert release.wait(15)
        self.wfile.write(b'{"choices":[{"message":{"content":"passed"}}]}')


started = threading.Semaphore(0)
release = threading.Event()
with contextlib.ExitStack() as stack:
    server = stack.enter_context(
        http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    stack.callback(server.shutdown)
    backend = ["--model", "fixture", "--port", str(server.server_port)]
    for name in [one, two]:
        call("up", name, *backend, *(["--restore"] if name == one else []))
        stack.callback(call, "delete", name, "--yes")
        stack.callback(call, "revoke", name)
        stack.callback(call, "down", name)
    call("exec", one, "--", "touch", "survived")
    keys = (folder / "known").read_bytes()
    login_again()
    assert (folder / "known").read_bytes() == keys
    call("exec", one, "--", "test", "-e", "survived")
    print("Login job restored a stopped VM with pinned SSH and persistent data")
    with ThreadPoolExecutor(2) as pool:
        try:
            jobs = [pool.submit(request, one) for _ in range(2)]
            assert all(started.acquire(timeout=8) for _ in jobs)
            assert request(two) == b"429"
            with sp.Popen(
                [cli, "exec", two, "--", "grafton-tools", "fixture", "probe"],
                stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=sp.PIPE,
            ) as retry:
                try:
                    assert select.select([retry.stderr], [], [], 5)[0]
                    assert b"retrying" in retry.stderr.readline()
                finally:
                    release.set()
                assert retry.communicate(timeout=10)[0] == b"passed\n"
                assert retry.returncode == 0
        finally:
            release.set()
        assert all(j.result() == b"200" for j in jobs)
    assert request(two) == b"200"
    call("configure", one, *backend, "--gpu-slots", "0")
    assert not login.exists() and request(one) == b"429"
    call(
        "configure",
        one,
        *backend,
        "--gpu-slots",
        "1",
        "--gpu-tokens-per-minute",
        "8",
        "--idle-seconds",
        "3",
        "--restore",
    )
    assert request(one, 9) == b"429" and request(one) == b"200"
    assert json.loads((folder / "gpu.json").read_text())[1] == 8
    print("Shared slots, release, denial and token reservations passed")
    with contextlib.closing(select.kqueue()) as events:
        process_exit(events)
        call("exec", one, "--", "sleep", "5")
        assert events.control(None, 1, 18), (folder / "service.log").read_text()[-500:]
    state = json.loads(call("status", one))
    assert state["idle"] and state["state"] == "stopped" and not state["gateway"]
    # Run the same login entry point directly to verify an idle marker prevents revival.
    sp.run(
        plistlib.loads(login.read_bytes())["ProgramArguments"], check=True, timeout=8
    )
    assert json.loads(call("status", one))["state"] == "stopped"
    call("resume", one)
    call("exec", one, "--", "test", "-e", "survived")
    assert not json.loads(call("status", one))["idle"]
    print("Active command protected, idle VM reclaimed and resumed")
