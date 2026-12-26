"""Compare warm tool turns, including transport and output validation."""
import argparse
import contextlib
import json
import secrets
import statistics
import subprocess as sp
import time
from pathlib import Path

cli = Path(__file__).resolve().parents[1] / "grafton"
commands = [
    ("printf ready", b"ready"),
    ("printf 'a\\nb\\nc\\n' | grep -x b", b"b\n"),
    ("printf '%s\\n' zebra ant pear | LC_ALL=C sort | head -1", b"ant\n"),
    ("printf 'one two\\n' | awk '{print $2}'", b"two\n"),
]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("name", nargs="?", help="Use a running managed VM. By default use a disposable VM.")
args = parser.parse_args()


def run(argv):
    return sp.check_output(argv, stdin=sp.DEVNULL, stderr=sp.STDOUT, timeout=10)


@contextlib.contextmanager
def workspace():
    if args.name:
        yield args.name
        return
    name = "bench-session-" + secrets.token_hex(6)
    sp.run([cli, "up", name], check=True, stdin=sp.DEVNULL, stdout=sp.DEVNULL, timeout=120)
    try:
        yield name
    finally:
        for action in (["down", name], ["revoke", name], ["delete", name, "--yes"]):
            sp.run([cli, *action], check=True, stdin=sp.DEVNULL, stdout=sp.DEVNULL, timeout=60)


def measure(fn, cmd, expected):
    start = time.perf_counter_ns()
    data = fn(cmd)
    elapsed = (time.perf_counter_ns() - start) / 1e6
    assert data == expected, data
    return elapsed


with workspace() as name:
    # Use the same Bash invocation on both sides. Only the session reuses the VM attachment.
    def session(cmd):
        proc.stdin.write(json.dumps({"command": cmd}).encode() + b"\n")
        proc.stdin.flush()
        code, size, truncated = map(int, proc.stdout.readline(64).split())
        assert code == truncated == 0 and 0 <= size <= 16384
        return proc.stdout.read(size)

    cases = {
        "host bash": lambda cmd: run(["/bin/bash", "-c", cmd]),
        "grafton exec": lambda cmd: run([cli, "exec", name, "--", "/bin/bash", "-c", cmd]),
        "grafton session": session,
    }
    samples = {key: [] for key in cases}
    start = time.perf_counter_ns()
    with sp.Popen([cli, "session", name], stdin=sp.PIPE, stdout=sp.PIPE) as proc:
        first = session("printf ready")
        cold = (time.perf_counter_ns() - start) / 1e6
        assert first == b"ready"
        for i in range(21):
            for cmd, expected in commands:
                for key in (list(cases) if i % 2 else reversed(cases)):
                    elapsed = measure(cases[key], cmd, expected)
                    if i:
                        samples[key].append(elapsed)
        proc.stdin.close()
        proc.wait(timeout=10)
        assert proc.returncode == 0
print(f"Session startup including first command {cold:.2f} ms")
for key, values in samples.items():
    print(f"{key:18} n={len(values)} p50={statistics.median(values):.2f} "
          f"p95={statistics.quantiles(values, n=20, method='inclusive')[18]:.2f} "
          f"total={sum(values):.2f} ms")
