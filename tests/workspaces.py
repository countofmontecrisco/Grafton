"""Integration workflow against the locally built developer image. Optional MLX and registry tests."""

import contextlib
import http.client
import json
import os
import secrets
import select
import signal
import socket
import subprocess as sp
import tempfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

cli = str(Path(__file__).resolve().parents[1] / "grafton")
port = os.getenv("GRAFTON_TEST_MLX")
online = os.getenv("GRAFTON_TEST_REGISTRY")


def call(*args, check=True, **kw):
    proc = sp.run(
        [cli, *args],
        check=False,
        capture_output=True,
        stdin=sp.DEVNULL,
        timeout=220,
        **kw,
    )
    if check and proc.returncode:
        raise RuntimeError((args, proc.returncode, proc.stderr[:512]))
    return proc


def guest(name, *args):
    return call("exec", name, "--", *args).stdout


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def tunnel(name, cmd, local=None):
    local = local or free_port()
    options = [str(local)] if cmd == "preview" else ["--local", str(local)]
    proc = sp.Popen(
        [cli, cmd, name, *options], stdout=sp.PIPE, start_new_session=True
    )
    try:
        if cmd != "preview":
            assert select.select([proc.stdout], [], [], 25)[0] and proc.stdout.readline()
        # Wait on the listening SSH socket startup, not on the guest's process list.
        import time

        time.sleep(1.5 if cmd == "preview" else 0.5)
        assert proc.poll() is None, "tunnel exited before serving"
        if cmd == "screen":
            with socket.create_connection(("127.0.0.1", local), 5) as s:
                assert s.recv(12).startswith(b"RFB ")
        else:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(
                "http://127.0.0.1:" + str(local), timeout=15
            ) as r:
                body = r.read().lower()
                assert (b"grafton" if cmd == "preview" else b"html") in body
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=10)
        proc.stdout.close()
        if cmd != "preview":
            call(cmd, name, "--stop")


with contextlib.ExitStack() as stack:
    repo = Path(stack.enter_context(tempfile.TemporaryDirectory()))

    def git(*args):
        return sp.check_output(
            ["git", "-C", repo, "-c", "core.hooksPath=/dev/null", *args]
        )

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    page_html = (
        "<h1>Grafton</h1><input>"
        """<button onclick="document.title=document.querySelector('input').value">Go</button>"""
    )
    (repo / "index.html").write_text(page_html)
    (repo / "excluded.txt").write_text("host only")
    (repo / "selected folder").mkdir()
    (repo / "selected folder" / "link").symlink_to("../index.html")
    git("add", "index.html", "excluded.txt", "selected folder")
    git("commit", "-qm", "Initial sample")
    base = git("rev-parse", "HEAD")
    names = ["work-" + secrets.token_hex(4) for _ in range(2)]
    for name in names:
        grant = repo / name
        grant.write_text(name)
        args = ["up", name, "--grant", name + "=" + str(grant)]
        if name == names[1]:
            args += ["--repo", repo, "--include", "index.html", "--include", "selected folder"]
        if online:
            args += ["--allow", "registry.npmjs.org"]
        if port:
            args += ["--model", "default_model", "--port", port]
        call(*args)
        stack.callback(call, "delete", name, "--yes")
        stack.callback(call, "revoke", name)
        stack.callback(call, "down", name)
        if name == names[0]:
            call("import", name, repo)
            assert call("import", name, repo, check=False).returncode
        assert guest(name, "id", "-un").strip() == b"agent"
        if name == names[0]:
            project = Path(cli).parent
            sp.run([cli, "exec", name, "--", "python3", "-c",
                    (project / "tests/tool_deadline.py").read_text()],
                   input=(project / "image/coder.c").read_bytes(), timeout=35, check=True)
        background = sp.check_output(
            [cli, "session", name], input=b'{"command":"sleep 6 & echo done"}\n', timeout=4)
        assert background == b"0 5 1\ndone\n", background
        for flag in ("--cpus", "--memory"):
            invalid = call("configure", name, flag, "4", check=False)
            assert invalid.returncode and b"unrecognized arguments" in invalid.stderr
        requests = [
            "cat; printf ok; exit 17",
            "printf '\\000b' >&2",
            "head -c 65536 /dev/zero; printf end",
            "pwd",
        ]
        frames = b"".join(json.dumps({"command": cmd}).encode() + b"\n" for cmd in requests)
        reply = sp.check_output([cli, "session", name], input=frames, timeout=10)
        assert reply == (
            b"17 2 0\nok0 2 0\n\x00b0 16384 1\n" + b"\0" * 16381 +
            b"end0 11 0\n/workspace\n"
        ), reply[:100]
        for malformed in (b'{"command":"true"}', b'{"command":true}\n', b'x'*131072):
            bad = sp.run([cli, "session", name], input=malformed, capture_output=True, timeout=10)
            assert bad.returncode and not bad.stdout
        assert guest(name, "ls", "/sys/class/net").strip() == b"lo"
        if name == names[1]:
            guest(name, "test", "!", "-e", "excluded.txt")
            assert guest(name, "readlink", "selected folder/link") == b"../index.html\n"
            for obj in (base, git("rev-parse", "HEAD:excluded.txt")):
                assert call(
                    "exec",
                    name,
                    "--",
                    "git",
                    "cat-file",
                    "-e",
                    obj.decode().strip(),
                    check=False,
                ).returncode
            assert not call("diff", name).stdout
        else:
            assert guest(name, "git", "rev-parse", "HEAD") == base
        assert (
            guest(name, "curl", "-fsS", "http://localhost:8766/files/" + name).decode()
            == name
        )
        assert (
            guest(
                name,
                "curl",
                "-s",
                "-o",
                "/dev/null",
                "-w",
                "%{http_code}",
                "http://localhost:8766/files/" + names[1 - names.index(name)],
            )
            == b"403"
        )
        assert (
            b"403"
            in call(
                "exec", name, "--", "curl", "-sS", "https://example.com", check=False
            ).stderr
        )
        if online:
            guest(
                name,
                "npm",
                "install",
                "--prefix",
                "/tmp/demo",
                "--no-fund",
                "--no-audit",
                "--ignore-scripts",
                "--fetch-retries=0",
                "is-number@7.0.0",
            )
        web_port = free_port()
        guest(
            name,
            "tmux",
            "new-session",
            "-d",
            "-s",
            "web",
            f"python3 -m http.server {web_port}",
        )
        guest(name, "socat", "-", f"TCP:127.0.0.1:{web_port},retry=10,interval=0.25")
        url = f"http://127.0.0.1:{web_port}"
        if name == names[0]:
            tunnel(name, "preview", web_port)
        assert call("screenshot", name, url).stdout.startswith(b"\x89PNG")
        assert call("browse", name, url, "--png").stdout.startswith(b"\x89PNG")
        actions = '[["fill","input","Browser test"],["press","input","End"],["click","button"],["wait","h1"]]'
        result = json.loads(call("browse", name, url, "--actions", actions).stdout)
        assert result["title"] == "Browser test" and "Grafton" in result["snapshot"]
        assert json.loads(guest(name, "grafton-browse", url, actions))["title"] == "Browser test"
        for blocked in ("http://localhost:8766/files/" + name, "file:///etc/passwd",
                        "https://forbidden.invalid", "http://127.0.0.1:8765"):
            assert call("browse", name, blocked, check=False).returncode
        assert guest(name, "curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
                     "-H", "Sec-Fetch-Site: cross-site", "http://localhost:8766/files/" + name) == b"403"
        audit = call("audit", name).stdout
        assert b"ungranted-file" in audit and names[1 - names.index(name)].encode() not in audit
        assert any(row["target"] == "/files/" + name and row["status"] == 200
                   for row in map(json.loads, audit.splitlines()))
        print("Workspace, policy and browser passed", name, flush=True)
    assert call(
        "create",
        "budget-" + secrets.token_hex(4),
        check=False,
        env=dict(os.environ, GRAFTON_MIB="256"),
    ).returncode
    if port:
        for name in names:
            call(
                "agent",
                name,
                "Use the shell tool to create double.py with a function double(x) that returns x*2. Use the shell again to test double(21)==42. Then finish.",
            )
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda name: call("wait", name), names))
        for name in names:
            guest(
                name,
                "python3",
                "-B",
                "-c",
                "from double import double;assert double(21)==42",
            )
            print("Local coding task passed", name, flush=True)
    (repo / "parallel.txt").write_text("parallel work")
    git("add", "parallel.txt")
    git("commit", "-qm", "Parallel change")
    advanced = git("rev-parse", "HEAD")
    (repo / "pending.txt").write_text("staged")
    git("add", "pending.txt")
    index_before = git("write-tree")
    for name in names:
        guest(name, "sh", "-c", "echo passed > result.txt")
        assert b"result.txt" in call("diff", name).stdout
        guest(name, "sh", "-ec", "echo review > AGENTS.md; ln -s result.txt link-to-result")
        blocked = call("export", name, check=False)
        assert blocked.returncode and b"sensitive path" in blocked.stderr and b"symlink" in blocked.stderr
        tree = call("export", name, "--summary").stdout.decode().strip()
        assert len(tree) == 40 and not git("branch", "--list", "grafton/" + name)
        guest(name, "sh", "-ec", "echo changed >> AGENTS.md")
        assert call("export", name, "--approve-tree", tree, check=False).returncode
        assert not git("branch", "--list", "grafton/" + name)
        guest(name, "sh", "-ec", "rm AGENTS.md link-to-result")
        if name == names[1]:
            guest(name, "chmod", "+x", "result.txt")
            reviewed = call("export", name, "--summary")
            assert b"executable" in reviewed.stderr
            call("export", name, "--approve-tree", reviewed.stdout.decode().strip())
        else:
            call("export", name)
        assert git("show", "grafton/" + name + ":excluded.txt") == b"host only"
        assert git("show", "grafton/" + name + ":result.txt") == b"passed\n"
        assert git("rev-parse", "HEAD") == advanced and not (repo / "result.txt").exists()
        assert git("rev-parse", "grafton/" + name + "^") == base
        assert git("write-tree") == index_before
        assert call("export", name, check=False).returncode
    call("down", names[0])
    call("resume", names[0])
    assert guest(names[0], "cat", "result.txt") == b"passed\n"
    guest(names[0], "sh", "-ec", "! command -v t3")
    tunnel(names[1], "screen")
    print("Export, restart, standalone CLI and VNC passed")
    if version := os.getenv("GRAFTON_TEST_T3"):
        call("t3", names[0], "--node", "--no-alias", "--runtime-version", version)
        tunnel(names[0], "t3")
        print("T3 web tunnel and guest server shutdown passed")

    # A slow streaming request must not hold up unrelated capabilities.
    import http.server
    import threading

    class Fixture(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert (
                len(body["messages"][0]["content"]) > 100000
                and body["tools"][0]["type"] == "function"
            )
            assert body["messages"][1]["role"] == "tool"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b"data: begin\n\n")
            self.wfile.flush()
            assert delivery.wait(15)
            self.wfile.write(b"data: [DONE]\n\n")

    delivery = threading.Event()
    server = stack.enter_context(http.server.HTTPServer(("127.0.0.1", 0), Fixture))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    stack.callback(server.shutdown)
    call(
        "configure",
        names[1],
        "--grant",
        "visible=" + str(repo / "index.html"),
        "--model",
        "fixture",
        "--port",
        str(server.server_port),
    )
    script = """import http.client,json
c=http.client.HTTPConnection('127.0.0.1',8766,timeout=20)
c.request('POST','/v1/chat/completions',json.dumps(dict(model='fixture',messages=[dict(role='user',content='x'*1048576),dict(role='tool',content='pass')],tools=[{'type':'function'}],stream=True)))
r=c.getresponse()
assert r.status==200
print(r.readline().decode().strip(),flush=True)
assert b'[DONE]' in r.read()
"""
    with sp.Popen(
        [cli, "exec", names[1], "--", "python3", "-c", script],
        stdout=sp.PIPE,
        stdin=sp.DEVNULL,
    ) as stream:
        try:
            assert select.select([stream.stdout], [], [], 10)[0]
            assert stream.stdout.readline().strip() == b"data: begin"
            assert (
                guest(names[1], "curl", "-fsS", "http://127.0.0.1:8766/files/visible")
                == page_html.encode()
            )
        finally:
            delivery.set()
        assert stream.wait(timeout=10) == 0
    print("Large body, tool messages, streaming and concurrent grant passed")
