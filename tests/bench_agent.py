"""Compare the same native Codex CLI on macOS and in a disposable Grafton VM.

A loopback Responses fixture issues one fixed, read-only shell call at a time.
No model, saved credentials, project checkout or external endpoint is used.
"""
import argparse
import contextlib
import http.server
import json
import os
from pathlib import Path
import secrets
import select
import shutil
import statistics
import subprocess as sp
import sys
import tempfile
import threading
import time


class Replies(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_error(self, *args, **kwargs):
        self.server.external = True
        super().send_error(*args, **kwargs)

    def do_CONNECT(self):
        self.send_error(403)

    def do_POST(self):
        if self.path != "/v1/responses" or self.headers.get("Authorization"):
            self.send_error(403)
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        index = self.server.step
        if index < self.server.calls:
            command = f"grep '^item-{index} ' records.txt | LC_ALL=C sort | head -n 1"
            options = {"exec_command": {"cmd": command, "login": False},
                       "shell_command": {"command": command, "login": False},
                       "shell": {"command": ["/bin/bash", "-c", command]}}
            names = {tool.get("name") for tool in body["tools"]}
            name = next(k for k in options if k in names)
            item = dict(type="function_call", id=f"fc_{index}", call_id=f"call_{index}",
                        name=name, arguments=json.dumps(options[name]), status="completed")
        else:
            item = dict(type="message", id="msg_done", role="assistant", status="completed",
                        content=[dict(type="output_text", text="complete", annotations=[])])
        self.server.step += 1
        response = dict(id=f"resp_{index}")
        events = [
            dict(type="response.created", response=response),
            dict(type="response.output_item.done", output_index=0, item=item),
            dict(type="response.completed", response=dict(response, status="completed", output=[item])),
        ]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for event in events:
            self.wfile.write(("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n").encode())


def binary(path):
    # Resolve npm's JavaScript launcher on both platforms so both time the native CLI.
    tool = Path(shutil.which(path) or path).resolve(strict=True)
    if tool.suffix == ".js":
        platform = {"darwin": "darwin-arm64", "linux": "linux-arm64"}[sys.platform]
        package = tool.parents[1]
        for scope in (package / "node_modules/@openai", package.parent):
            matches = list(scope.glob(f"codex-{platform}/vendor/*/bin/codex"))
            if len(matches) == 1:
                return str(matches[0])
        raise FileNotFoundError(f"Cannot find native Codex for {platform}. Set GRAFTON_BENCH_CODEX.")
    return str(tool)


def worker(executable):
    executable = binary(executable)
    with (tempfile.TemporaryDirectory(dir=Path.home()) as tmp,
          http.server.HTTPServer(("127.0.0.1", 0), Replies) as server):
        work = Path(tmp) / "project"
        work.mkdir()
        scratch = Path(tmp) / "tmp"
        scratch.mkdir()
        (work / "records.txt").write_text("".join(
            f"item-{i} {word}\n" for i in range(16) for word in ("plum", "apple", "pear")))
        # Both agents get a private home and a loopback proxy that rejects external requests.
        proxy = f"http://127.0.0.1:{server.server_port}"
        env = dict(PATH="/usr/bin:/bin:/usr/sbin:/sbin", HOME=tmp, SHELL="/bin/bash",
                   CODEX_HOME=tmp, TMPDIR=str(scratch), LC_ALL="C", HTTP_PROXY=proxy,
                   HTTPS_PROXY=proxy, http_proxy=proxy, https_proxy=proxy, NO_PROXY="127.0.0.1")
        version = sp.check_output([executable, "--version"], env=env, cwd=work, timeout=15)
        server.external = False
        threading.Thread(target=server.serve_forever, daemon=True).start()
        fixture = ('model_providers.bench={name="Fixture",base_url="http://127.0.0.1:'
                   + str(server.server_port) + '/v1",wire_api="responses",requires_openai_auth=false}')
        print(version.decode().strip(), flush=True)
        for line in sys.stdin:
            calls = int(line)
            if calls not in (1, 4, 8, 16):
                raise ValueError("Invalid workload")
            server.step, server.calls = 0, calls
            p = sp.run([executable, "exec", "--json", "--skip-git-repo-check", "--ephemeral",
                        "--ignore-user-config", "--sandbox", "read-only", "-c", 'approval_policy="never"',
                        "-c", 'web_search="disabled"', "--disable", "plugins", "--disable", "apps",
                        "-c", "analytics.enabled=false", "-c", "feedback.enabled=false",
                        "-c", "check_for_update_on_startup=false", "-c", 'model_provider="bench"', "-c", fixture,
                        "-m", "gpt-5", "--", "Read the sample records."], env=env, cwd=work,
                       stdin=sp.DEVNULL, capture_output=True, timeout=60)
            if p.returncode:
                raise RuntimeError(p.stderr[-600:])
            events = [json.loads(row) for row in p.stdout.splitlines()]
            items = [event["item"] for event in events if event["type"] == "item.completed"]
            commands = [item for item in items if item["type"] == "command_execution"]
            outputs = [(c["exit_code"], c["aggregated_output"].strip()) for c in commands]
            if server.external:
                raise RuntimeError("Unexpected external request during offline benchmark")
            if (server.step != calls + 1 or not items or items[-1].get("text") != "complete"
                    or outputs != [(0, f"item-{i} apple") for i in range(calls)]):
                raise RuntimeError(("Unexpected agent output", items[:1], len(outputs), server.step))
            print("verified", flush=True)
        server.shutdown()


@contextlib.contextmanager
def runner(argv):
    with sp.Popen(argv, stdin=sp.PIPE, stdout=sp.PIPE) as proc:
        try:
            yield proc
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=10)
            except sp.TimeoutExpired:
                proc.kill()
                raise


def reply(proc):
    if not select.select([proc.stdout], [], [], 75)[0]:
        raise TimeoutError("Agent runner stalled")
    line = proc.stdout.readline(200)
    if not line.endswith(b"\n"):
        raise RuntimeError("Agent runner disconnected")
    return line.strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", default=os.environ.get("GRAFTON_BENCH_CODEX", "codex"))
    parser.add_argument("--pairs", type=int, default=24)
    args = parser.parse_args()
    if sys.platform != "darwin" or args.pairs < 2 or args.pairs % 2:
        parser.error("Use macOS and an even number of pairs (at least two)")
    cli = Path(__file__).resolve().parents[1] / "grafton"
    source = Path(__file__).read_text()
    vm = "bench-agent-" + secrets.token_hex(6)

    def grafton(*cmd):
        sp.run([cli, *cmd], check=True, stdin=sp.DEVNULL, stdout=sp.DEVNULL, timeout=150)

    with contextlib.ExitStack() as stack:
        grafton("up", vm)
        stack.callback(grafton, "delete", vm, "--yes")
        stack.callback(grafton, "revoke", vm)
        stack.callback(grafton, "down", vm)
        script = ["-I", "-u", "-c", source, "worker"]
        workers = [stack.enter_context(runner([sys.executable, *script, args.codex])),
                   stack.enter_context(runner([cli, "exec", vm, "--", "python3", *script, "codex"]))]
        mac, linux = map(reply, workers)
        if mac != linux or not mac.startswith(b"codex-cli "):
            raise SystemExit(f"Version mismatch: macOS {mac!r}, guest {linux!r}. Set GRAFTON_BENCH_CODEX.")
        print(mac.decode(), flush=True)
        trials = {n: [[], []] for n in (1, 4, 8, 16)}
        # Warm each side twice. Alternate order and rotate the workloads to reduce time bias.
        for i in range(args.pairs + 2):
            order = list(trials)
            shift = i % len(order)
            for n in order[shift:] + order[:shift]:
                for side in (i % 2, 1 - i % 2):
                    proc = workers[side]
                    start = time.perf_counter_ns()
                    proc.stdin.write(f"{n}\n".encode())
                    proc.stdin.flush()
                    if reply(proc) != b"verified":
                        raise RuntimeError("Verification failed")
                    elapsed = (time.perf_counter_ns() - start) / 1e6
                    if i >= 2:
                        trials[n][side].append(elapsed)
        for n, samples in trials.items():
            print(json.dumps(dict(calls=n, pairs=args.pairs,
                  median_ms=[round(statistics.median(s), 2) for s in samples],
                  macos_ms=[round(x, 2) for x in samples[0]],
                  grafton_ms=[round(x, 2) for x in samples[1]])))


if __name__ == "__main__":
    if sys.argv[1:2] == ["worker"]:
        worker(sys.argv[2])
    else:
        main()
