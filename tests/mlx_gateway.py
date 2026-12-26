"""Opt-in test of an existing MLX chat endpoint from disposable project VMs."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import secrets
import subprocess as sp

cli = Path(__file__).resolve().parents[1] / "grafton"
port = os.getenv("GRAFTON_TEST_MLX", "")
model = os.getenv("GRAFTON_TEST_MODEL", "default_model")
if not port.isdecimal() or not 1 <= int(port) <= 65535 or not model:
    raise SystemExit("Set GRAFTON_TEST_MLX to the port of an existing trusted MLX service.")


def call(*args):
    return sp.check_output([cli, *args], stdin=sp.DEVNULL, timeout=220)


def request(name, status, *, chat=None):
    # These are ordinary guest curl requests. Never pass a host address or credentials.
    path = "models" if chat is None else "chat/completions"
    args = [] if chat is None else ["-H", "Content-Type: application/json", "-d", json.dumps(chat)]
    out = call("exec", name, "--", "sh", "-ec",
               'path=$1; shift; exec curl -sS --max-time 190 -w "\\n%{http_code}" "$OPENAI_BASE_URL/$path" "$@"',
               "chat", path, *args)
    body, _, code = out.rpartition(b"\n")
    assert int(code) == status, (path, code, status)
    return json.loads(body) if status == 200 else None


with ExitStack() as stack:
    one, two = ["mlx-test-" + secrets.token_hex(5) for _ in range(2)]
    grant = ["--model", model, "--port", port, "--gpu-slots", "1", "--gpu-tokens-per-minute", "128"]
    for name in (one, two):
        assert not (Path.home() / ".grafton" / name).exists()
        call("up", name, *(grant if name == one else []))
        stack.callback(call, "delete", name, "--yes")
        stack.callback(call, "revoke", name)
        stack.callback(call, "down", name)
        assert call("exec", name, "--", "ls", "/sys/class/net").strip() == b"lo"

    prompt = dict(model=model, max_tokens=64, messages=[dict(role="user", content="Reply with one word: apple")])
    assert [m["id"] for m in request(one, 200)["data"]] == [model]
    request(two, 403)
    request(two, 403, chat=prompt)
    request(one, 403, chat=dict(prompt, model=model + "-other"))
    request(one, 429, chat=dict(prompt, max_tokens=129))
    reply = request(one, 200, chat=prompt)
    assert reply["choices"][0]["message"]["role"] == "assistant"
    assert reply["usage"]["completion_tokens"] > 0
    assert str(Path.home()) not in json.dumps(reply), "Response exposed a Mac home directory"
    assert b"Reply with one word" not in call("audit", one)
    call("configure", one, "--model", model, "--port", port, "--gpu-slots", "0")
    request(one, 429, chat=prompt)
    call("configure", one)
    request(one, 403)
    request(one, 403, chat=prompt)
    call("configure", two, *grant)
    assert request(two, 200, chat=prompt)["usage"]["completion_tokens"] > 0
    print("Live MLX generation, model selection, budget, sibling denial and revocation passed")
