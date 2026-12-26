"""Interleave direct and managed warm executions on the same VM."""
import secrets
import shutil
import statistics
import subprocess
import time
from pathlib import Path

cli = str(Path(__file__).resolve().parents[1] / "grafton")
name = "bench-" + secrets.token_hex(6)
runtime = shutil.which("container", path="/opt/homebrew/bin:/usr/local/bin")
if not runtime:
    raise SystemExit("Apple Container is required")
guest = "grafton-" + name


def elapsed(argv):
    start = time.perf_counter_ns()
    subprocess.run(argv, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, timeout=60)
    return (time.perf_counter_ns() - start) / 1e6


cases = {
    "direct": [runtime, "exec", "-i", "-w", "/workspace", guest, "true"],
    "grafton": [cli, "exec", name, "--", "true"],
    "inspect": [runtime, "inspect", guest],
}
samples = {key: [] for key in cases}
print("Create + ready (cached if present) %.1f ms" % elapsed([cli, "create", name]))
try:
    for i in range(33):
        for key in (list(cases) if i % 2 else reversed(cases)):
            ms = elapsed(cases[key])
            if i >= 3:
                samples[key].append(ms)
    for key, values in samples.items():
        print("%-9s n=%d p50=%.2f ms p95=%.2f ms" %
              (key, len(values), statistics.median(values),
               statistics.quantiles(values, n=20, method="inclusive")[18]))
finally:
    elapsed([cli, "stop", name])
    elapsed([cli, "delete", name, "--yes"])
