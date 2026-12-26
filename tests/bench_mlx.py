"""Run synthetic agent turns through two managed workspace gateways."""
import argparse
import contextlib
import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CLI = Path(__file__).resolve().parents[1] / "grafton"
GUEST = """
import http.client, json, sys, time
run, lines = sys.argv[1:]
prefix = run + '\\n' + ''.join(f'def fn_{i}(x): return x + {i}\\n' for i in range(int(lines)))
print("ready", flush=True)
for line in sys.stdin:
    turn = line.strip()
    body = dict(model="default_model", max_tokens=32, temperature=0, messages=[
        dict(role="system", content="Review the supplied module.\\n" + prefix),
        dict(role="user", content="Review " + turn + ". Count upwards from 1 to 100 using digits and spaces.")])
    conn = http.client.HTTPConnection("127.0.0.1", 8766, timeout=120)
    start = time.monotonic()
    conn.request("POST", "/v1/chat/completions", json.dumps(body),
                 {"X-Grafton-Scope": "spoofed", "Content-Type": "application/json"})
    response = conn.getresponse()
    assert response.status == 200, response.status
    result = json.load(response)
    usage = result["usage"]
    assert result["choices"][0]["message"]["content"]
    print(json.dumps([time.monotonic()-start, usage["prompt_tokens"],
                      usage["completion_tokens"], usage["prompt_tokens_details"]["cached_tokens"]]), flush=True)
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("names", nargs=2)
    parser.add_argument("--cached", action="store_true")
    parser.add_argument("--lines", type=int, default=192)
    args = parser.parse_args()
    assert args.names[0] != args.names[1]
    run = "Benchmark module v1"

    with contextlib.ExitStack() as stack:
        workers = {name: stack.enter_context(subprocess.Popen(
            [CLI, "exec", name, "--", "python3", "-c", GUEST, run, str(args.lines)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)) for name in args.names}
        pool = stack.enter_context(ThreadPoolExecutor(2))

        def request(name, turn):
            worker = workers[name]
            print(turn, file=worker.stdin, flush=True)
            return json.loads(worker.stdout.readline(4096))

        # Warm the transport without sending any model requests.
        for worker in workers.values():
            assert worker.stdout.readline(64) == "ready\n"
        total = tokens = 0
        for stage, turns, names in [("cold", [0], args.names), ("single", [1,2,3], args.names[:1]),
                                    ("pair", [4,5,6], args.names)]:
            start = time.monotonic()
            if stage == "cold":
                rows = [request(name, 0) for name in names]
            else:
                rows = [row for turn in turns for row in pool.map(request, names, [turn]*len(names))]
            elapsed = time.monotonic() - start
            total += elapsed
            tokens += sum(row[2] for row in rows)
            print(stage, round(elapsed, 3), "seconds", [[round(r[0],3), *r[1:]] for r in rows], flush=True)
            for row in rows:
                if args.cached and stage != "cold":
                    assert row[3] > row[1] // 2
                else:
                    assert row[3] == 0, "unexpected prefix reuse"
        for worker in workers.values():
            worker.stdin.close()
            assert worker.wait(timeout=10) == 0
        print(f"{total:.3f} seconds, {tokens} output tokens, {tokens/total:.2f} output tokens/s")


if __name__ == "__main__":
    main()
