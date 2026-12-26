"""Only for a disposable Linux test VM. T3 and Codex are real, inference is a local fixture."""
import ctypes
import http.server
import json
import os
from pathlib import Path
import select
import signal
import socket
import subprocess as sp
import sys
import tempfile
import threading
import time

home = Path.home()
owner = sys.argv[1]
assert home == Path("/home/agent") and owner.startswith("t3-test-")
assert socket.gethostname() == "grafton-" + owner
assert not Path("/workspace/route-result").exists()
runtime = home / ".t3" / "runtime" / "versions" / sys.argv[2] / "t3"
record = home / ".t3/userdata/server-runtime.json"
assert not record.exists()
os.chdir("/workspace")
if sp.run(["git", "rev-parse", "--verify", "HEAD"], capture_output=True).returncode:
    sp.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "--allow-empty", "-qm", "Fixture"], check=True)

class Responses(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        assert self.path == "/v1/responses"
        assert not self.headers.get("Authorization")
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert body["stream"]
        self.server.requests += 1
        names = {i.get("name") for i in body.get("tools", [])}
        num = self.server.requests
        token = self.server.token
        if not self.server.triggered and names.intersection({"exec_command", "shell_command", "shell"}):
            self.server.triggered = True
            # A deterministic tool call proves that the T3 session's working directory
            # and execution engine are in this VM. No model or account is contacted.
            cmd = 'printf "%s\\n" "' + token + '" > route-result; pwd; hostname; id -un'
            cmd += '; sh check-tools.sh >tool-result; printf "%s\\n" "$?" >tool-status; cat tool-result'
            supported = {"exec_command": {"cmd":cmd}, "shell_command": {"command":cmd},
                         "shell": {"command":["sh", "-c",cmd]}}
            tool = next((k for k in supported if k in names), None)
            assert tool, sorted(n for n in names if n)
            message = dict(id="fc_test", type="function_call", call_id="call_test",
                           name=tool, arguments=json.dumps(supported[tool]), status="completed")
        else:
            outputs = [x.get("output", "") for x in body.get("input", [])
                       if isinstance(x, dict) and x.get("type") == "function_call_output"]
            self.server.saw_workspace |= any("/workspace" in v and "grafton-" + owner in v
                                             and "agent" in v for v in outputs)
            message = dict(id="msg_test", type="message", role="assistant", status="completed",
                           content=[dict(type="output_text", text="route-complete", annotations=[])])
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for event in [
            dict(type="response.created", response=dict(id=f"resp_{num}")),
            dict(type="response.output_item.done", output_index=0, item=message),
            dict(type="response.completed", response=dict(id=f"resp_{num}", status="completed",output=[message])),
        ]:
            self.wfile.write(("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n").encode())


def wait_for_runtime(server):
    # Block on the runtime-file notification or process exit. No interval polling.
    libc = ctypes.CDLL(None, use_errno=True)
    notify = libc.inotify_init1(os.O_CLOEXEC)
    assert notify >= 0 and libc.inotify_add_watch(notify, os.fsencode(record.parent), 8 | 128) >= 0
    pid = os.pidfd_open(server.pid)
    try:
        end = time.monotonic() + 50
        while not record.is_file():
            left = end - time.monotonic()
            assert left > 0, "Timeout while starting the test node"
            ready, _, _ = select.select([notify, pid], [], [], left)
            assert pid not in ready, "Test node exited before readiness"
            assert notify in ready, "No runtime record"
            os.read(notify, 16384)
    finally:
        os.close(pid)
        os.close(notify)


with tempfile.TemporaryDirectory() as tmp, http.server.HTTPServer(("127.0.0.1", 0), Responses) as upstream:
    upstream.requests = 0
    upstream.triggered = False
    upstream.saw_workspace = False
    upstream.token = os.urandom(8).hex()
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    settings = Path(tmp) / "config.toml"
    settings.write_text(f'''model_provider = "fixture"
model = "gpt-5.5"
approval_policy = "never"
web_search = "disabled"
[model_providers.fixture]
name = "Grafton test"
base_url = "http://127.0.0.1:{upstream.server_port}/v1"
wire_api = "responses"
requires_openai_auth = false
[projects."/workspace"]
trust_level = "trusted"
''')
    env = dict(os.environ, CODEX_HOME=tmp, T3CODE_NO_BROWSER="1")
    # Preserve the standard SSH server home. Drop every bootstrap or pairing
    # message rather than publishing any of the server's launch output.
    with sp.Popen([runtime, "serve", "--host", "127.0.0.1", "--port", "3773",
                   "--base-dir", home / ".t3"], env=env, stdin=sp.DEVNULL,
                  stdout=sp.DEVNULL, stderr=sp.DEVNULL, start_new_session=True) as node:
        try:
            wait_for_runtime(node)
            print("Server ready on guest loopback", flush=True)
            assert select.select([sys.stdin], [], [], 45)[0] and sys.stdin.readline().strip() == "continue"
            started = sp.run([runtime, "thread", "start", "/workspace", "Run the offline routing fixture",
                              "--provider", "codex", "--model", "gpt-5.5", "--wait", "--json",
                              "--title", "Offline route fixture", "--log-level", "error"],
                             capture_output=True, timeout=100, env=env)
            assert started.returncode == 0 and b"route-complete" in started.stdout, (
                "Session failed", started.returncode, "fixture requests", upstream.requests)
            assert upstream.saw_workspace and Path("route-result").read_text().strip() == upstream.token
            print("Session used the VM provider, executed under /workspace and returned guest evidence", flush=True)
        finally:
            if node.poll() is None:
                node.terminate()
                try:
                    node.wait(timeout=8)
                except sp.TimeoutExpired:
                    os.killpg(node.pid, signal.SIGKILL)
