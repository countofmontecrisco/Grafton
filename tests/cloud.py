"""Run the installed Codex in a disposable VM and replay its request through the real gateway filter."""
import contextlib
import io
import json
import os
import runpy
import secrets
import subprocess as sp
import sys
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

root = Path(__file__).resolve().parents[1]
cli = str(root / "grafton")
name = "cloud-" + secrets.token_hex(5)


def call(*args):
    sp.run([cli, *args], stdin=sp.DEVNULL, check=True, timeout=90)


with contextlib.ExitStack() as stack:
    call("up", name)
    for cmd in (("delete", name, "--yes"), ("revoke", name), ("down", name)):
        stack.callback(call, *cmd)
    data = sp.check_output([cli, "exec", name, "--", "python3", "-"],
                           input=(root / "tests/codex_fixture.py").read_bytes(), timeout=45)
    tmp = stack.enter_context(tempfile.TemporaryDirectory())
    with patch.dict(os.environ, HOME=tmp), patch.object(sys, "argv", ["-", cli, "container", "node"]):
        g = runpy.run_path(str(root / "control/manager.py"))["main"].__globals__
    g.update(folder=Path(tmp), policy={"model": "gpt-5", "keychain": "fixture"},
             output=Mock(return_value=b"fake-token"))
    gw = stack.enter_context(g["Gateway"]("", g["Handler"], False))
    with patch("http.client.HTTPSConnection") as cloud:
        for status in (200, 400, 401, 429, 503, 302):
            provider = cloud.return_value
            response = provider.getresponse.return_value
            response.status = status
            response.read1.side_effect = [b"ok" if status == 200 else b"private", b""]
            request = g["Handler"].__new__(g["Handler"])
            request.server, request.rfile, request.wfile = gw, io.BytesIO(data), io.BytesIO()
            request.command, request.path, request.request_version = "POST", "/v1/responses", "HTTP/1.1"
            request.headers = {"Content-Length": str(len(data))}
            request.do_POST()
            raw = request.wfile.getvalue()
            assert int(raw.split()[1]) == (502 if status == 302 else status), raw[:120]
            assert b"private" not in raw and b"fake-token" not in raw
            _, path, body, headers = provider.request.call_args.args
            assert path == request.path and headers["Authorization"] == "Bearer fake-token"
            assert json.loads(body)["store"] is False
    print("Offline Codex turn, gateway filtering and redacted HTTP errors passed")
