"""Real Linux VMs. The optional host simulator grant only queries status."""

import contextlib
import json
import os
import secrets
import subprocess as sp
from pathlib import Path

cli = str(Path(__file__).resolve().parents[1] / "grafton")
device = os.environ.get("GRAFTON_TEST_SIMULATOR")
one, two = ["mac-" + secrets.token_hex(4) for _ in range(2)]


def call(*args, denied=False):
    p = sp.run([cli, *args], stdin=sp.DEVNULL, capture_output=True, timeout=50)
    assert bool(p.returncode) == denied, (args, p.returncode, p.stderr[:200])
    return p.stdout


def guest(name, *args, **kw):
    return call("exec", name, "--", *args, **kw)


def status(name, op, *extra):
    return guest(
        name,
        "curl",
        "-sS",
        "-o",
        "/dev/null",
        "-w",
        "%{http_code}",
        "-H",
        "X-Grafton-Mac: 1",
        "-d",
        "",
        *extra,
        "http://127.0.0.1:8766/mac/v1/" + op,
    )


with contextlib.ExitStack() as stack:
    for name in [one, two]:
        call("up", name, *(["--mac-tools"] if name == one else []))
        stack.callback(call, "delete", name, "--yes")
        stack.callback(call, "revoke", name)
        stack.callback(call, "down", name)
    assert guest(one, "xcodebuild", "-version").startswith(b"Xcode ")
    for sdk in ("iphonesimulator", "macosx"):
        assert guest(one, "xcrun", "--sdk", sdk, "--show-sdk-version").strip()
    assert guest(one, "sw_vers", "-productVersion").strip()
    guest(one, "xcrun", "simctl", "spawn", "assigned", "id", denied=True)
    for op in [
        "devices",
        "screen",
        "launch",
        "boot",
        "shutdown",
        "exec",
        "xcode?extra=1",
    ]:
        assert status(one, op) == b"403", op
    assert status(one, "os", "-H", "Origin: null") == b"403"
    assert status(one, "os", "-H", "X-Grafton-Mac: 1") == b"403"
    assert status(one, "os", "-H", "Host: example.invalid") == b"403"
    assert status(one, "os", "-H", "Sec-Fetch-Site: cross-site") == b"403"
    assert status(one, "os", "-d", "body") == b"403"
    assert status(two, "os") == b"403"
    call("configure", two, "--sim-control", denied=True)
    call("configure", two, "--simulator", "booted", denied=True)
    if device:
        call("configure", one, "--simulator", device, "--restore", denied=True)
        call("configure", one, "--simulator", device)
        rows = json.loads(guest(one, "xcrun", "simctl", "list", "devices", "-j"))[
            "devices"
        ]
        assert len(rows) == 1
        (entry,) = next(iter(rows.values()))
        assert (
            set(entry) == {"udid", "name", "state", "isAvailable"}
            and entry["udid"] == device
            and entry["name"] == "assigned"
        )
        assert status(two, "devices") == b"403"
        call("configure", two, "--simulator", device, denied=True)
        print("Scoped live iOS simulator inventory and exclusive allocation passed")
    call("configure", one)
    assert status(one, "devices") == status(one, "os") == b"403"
    guest(one, "xcodebuild", "-version", denied=True)
    print(
        "Real version probes, isolation, invalid grants, raw HTTP restrictions and revocation passed"
    )
