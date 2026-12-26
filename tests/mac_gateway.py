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
    # Build scripts can probe the same SDK in many processes in quick succession.
    # All reads should see the gateway's snapshot without taking a live tool slot.
    reads = guest(one, "sh", "-ec",
                  "seq 16 | xargs -P 4 -n 1 sh -ec 'xcrun --sdk iphonesimulator --show-sdk-version'")
    assert reads.splitlines() == [guest(one, "xcrun", "--sdk", "iphonesimulator",
                                        "--show-sdk-version").strip()] * 16
    guest(one, "xcrun", "simctl", "spawn", "assigned", "id", denied=True)
    guest(one, "xcodebuild", "build", denied=True)
    guest(one, "xcodebuild", "test", denied=True)
    guest(one, "xcodebuild", "-version", "extra", denied=True)
    for op in [
        "devices",
        "build",
        "build-for-testing",
        "test",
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
        call("configure", one, "--mac-tools", "--simulator", device)
        guest(one, "sh", "-ec", "for i in 1 2 3 4 5 6 7 8; do sw_vers -productVersion; done")
        rows = json.loads(guest(one, "xcrun", "simctl", "list", "devices", "-j"))[
            "devices"
        ]
        assert len(rows) == 1
        (entry,) = next(iter(rows.values()))
        assert (
            set(entry) == {"udid", "name", "state", "isAvailable"}
            and entry["udid"] == device.upper()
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
