"""Two managed Linux VMs, synthetic grants and a native helper fixture."""

import contextlib
import json
import os
import secrets
import subprocess as sp
import tempfile
from pathlib import Path

cli = str(Path(__file__).resolve().parents[1] / "grafton")


def call(*args, denied=False, **kw):
    r = sp.run([cli, *args], capture_output=True, stdin=sp.DEVNULL, timeout=120, **kw)
    assert bool(r.returncode) == denied, (args, r.returncode, r.stderr[-450:])
    return r.stdout


def guest(vm, *args, **kw):
    return call("exec", vm, "--", *args, **kw)


with contextlib.ExitStack() as stack:
    tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
    repo = tmp / "repo"
    repo.mkdir()
    (repo / "example").write_text("fixture")
    for args in [
        ["init", "-q"],
        ["add", "example"],
        [
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "user.name=Test",
            "commit",
            "-qm",
            "fixture",
        ],
    ]:
        sp.check_call(["git", "-C", repo, *args])
    import shutil

    tools = tmp / "libexec" / "grafton"
    tools.mkdir(parents=True)
    (tmp / "bin").mkdir()
    cli = str(shutil.copy2(cli, tmp / "bin" / "grafton"))
    recorder = tools / "grafton-vz"
    real = Path(__file__).resolve().parents[1] / ".build" / "grafton-vz"
    (tools / "real-vz").symlink_to(real)
    recorder.write_text("""#!/bin/sh
set -eu
if [ "$1" = storage ]; then exec "$(dirname "$0")/real-vz" "$@"; fi
test "$1" = job
test "$5" = Fixture.xcodeproj
test "$6" = "Fixture App"
d=$(dirname "$0")
printf '%s\\n' "$3" >> "$d/jobs"
/usr/bin/wc -c > "$d/bytes"
echo fixture-completed
if [ "$4" = test ]; then exit 1; fi
""")
    recorder.chmod(0o700)
    label = "test-" + secrets.token_hex(6)
    template = Path(json.loads(call("mac", "storage"))["path"]) / ".templates" / label
    template.mkdir(mode=0o700, parents=True)
    stack.callback(shutil.rmtree, template)
    for file in ("disk", "nvram", "identity", "hardware"):
        (template / file).touch(mode=0o600)
        (template / file).write_bytes(b"fixture")
    env = dict(os.environ, PATH="/usr/bin:/bin")
    first, second = ["isol-" + secrets.token_hex(5) for _ in range(2)]
    for vm in (first, second):
        key = tmp / vm
        key.write_text(secrets.token_hex(24))
        flags = (
            [
                "--xcode-template",
                label,
                "--xcode-project",
                "Fixture.xcodeproj",
                "--xcode-scheme",
                "Fixture App",
            ]
            if vm == first
            else []
        )
        call("up", vm, "--repo", repo, "--grant", vm + "=" + str(key), *flags, env=env)
        stack.callback(call, "delete", vm, "--yes")
        stack.callback(call, "revoke", vm)
        stack.callback(call, "down", vm)
        guest(vm, "sh", "-ec", 'printf %s "$1" > /workspace/proof', "proof", vm)
    for vm, other in [(first, second), (second, first)]:
        guest(
            vm,
            "sudo",
            "-n",
            "sh",
            "-ec",
            """test "$(id -u)" = 0
test "$(cat /workspace/proof)" = "$1"
test "$(ls /sys/class/net)" = lo
test ! -e /var/run/docker.sock
test ! -e /run/containerd/containerd.sock
test ! -e /Users
test ! -e /Volumes
test ! -e /dev/kvm
if test -e /dev/vsock; then echo "Guest has runtime vsock device" >&2; fi
test "$(curl -fsS http://127.0.0.1:8766/files/$1)" = "$3"
test "$(curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:8766/files/$2)" = 403
""",
            "check",
            vm,
            other,
            (tmp / vm).read_text(),
        )
    assert (
        guest(
            second,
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
            "http://127.0.0.1:8766/mac/v1/build",
        )
        == b"403"
    )
    # Change only a disposable policy while the test owns the workspace.
    import json

    cfg = Path.home() / ".grafton" / first / "policy.json"
    original = cfg.read_bytes()
    try:
        bad = json.loads(original)
        bad["generation"] = json.loads(
            (cfg.parent.parent / second / "policy.json").read_bytes()
        )["generation"]
        cfg.write_text(json.dumps(bad))
        guest(first, "true", denied=True)
    finally:
        cfg.write_bytes(original)
    print("Guest root isolation and denied cross-workspace grants passed", flush=True)
    assert guest(first, "xcodebuild", "build") == b"fixture-completed\n"
    assert guest(first, "xcodebuild", "test", denied=True) == b"fixture-completed\n"
    jobs = (tools / "jobs").read_text().splitlines()
    assert len(jobs) == len(set(jobs)) == 2
    assert all(Path(job).parent == template.parent.parent for job in jobs)
    assert all(not Path(job).exists() for job in jobs)
    assert int((tools / "bytes").read_text()) > 0
    # Replacing a trusted baseline under the same label must invalidate the grant.
    (template / "identity").write_bytes(b"another-template")
    guest(first, "xcodebuild", "test", denied=True)
    assert (tools / "jobs").read_text().splitlines() == jobs
    print(
        "Separate native job directories, failure propagation and cleanup passed with fixture"
    )
