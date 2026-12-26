"""Matched fixed shell and model work. Only send synthetic inputs to an operator's local model."""
import argparse
import http.client
import json
import shlex
import statistics
import subprocess as sp
import time
from pathlib import Path

cli = Path(__file__).resolve().parents[1] / "grafton"
p = argparse.ArgumentParser(description=__doc__)
p.add_argument("name")
p.add_argument("--host-port", type=int, required=True)
p.add_argument("--tools", type=int, default=1, choices=range(1, 33), metavar="N")
p.add_argument("--lines", type=int, default=0, help="synthetic source lines in the shared prefix")
args = p.parse_args()
assert 0 <= args.lines <= 1000
prefix = "".join(f"def fn_{i}(x): return x + {i}\n" for i in range(args.lines))
host = http.client.HTTPConnection("127.0.0.1", args.host_port, timeout=60)
assert 0 < args.host_port < 65536


def turn(guest, i):
    port = 8766 if guest else args.host_port
    body = json.dumps(dict(model="default_model", max_tokens=32, temperature=0,
        messages=[dict(role="user", content=prefix + f"Task {i}. Count from 1 to 100 using digits and spaces.")]))
    cmd = ("/usr/bin/curl -fsS --noproxy '*' -H 'Content-Type: application/json' -d " +
           shlex.quote(body) + f" http://127.0.0.1:{port}/v1/chat/completions")

    def execute(command):
        if not guest:
            return sp.check_output(["/bin/bash", "-c", command], timeout=60)
        proc.stdin.write(json.dumps(dict(command=command)).encode() + b"\n")
        proc.stdin.flush()
        code, size, truncated = map(int, proc.stdout.readline(64).split())
        assert code == truncated == 0 and 0 <= size <= 16384
        return proc.stdout.read(size)

    start = time.perf_counter()
    for n in range(args.tools):
        result = execute(f"printf '%s\\n' z{n} a{n} b{n} | LC_ALL=C sort | head -1")
        assert result == f"a{n}\n".encode()
    if guest:
        data = execute(cmd)
    else:
        host.request("POST", "/v1/chat/completions", body, {"Content-Type": "application/json"})
        response = host.getresponse()
        assert response.status == 200, response.status
        data = response.read()
    elapsed = (time.perf_counter() - start) * 1000
    result = json.loads(data)
    assert result["usage"]["completion_tokens"] == 32
    return elapsed, result["choices"][0]["message"]["content"]


samples = [[], []]
with sp.Popen([cli, "session", args.name], stdin=sp.PIPE, stdout=sp.PIPE) as proc:
    for i in range(14):
        results = {}
        for guest in (i % 2, 1 - i % 2):
            ms, results[guest] = turn(guest, i)
            if i >= 2:
                samples[guest].append(ms)
        assert results[0] == results[1], "completion mismatch"
    proc.stdin.close()
    assert proc.wait(timeout=10) == 0
host.close()
for label, values in zip(("host", "session"), samples):
    print(label, f"median {statistics.median(values):.2f} ms total {sum(values):.2f} ms")
