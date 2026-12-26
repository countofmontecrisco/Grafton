"""Exercise the real signed clone helper on disposable synthetic template files."""
import fcntl
import json
import os
import shutil
import select
import statistics
import subprocess
import tempfile
import time
from pathlib import Path

cli = Path(__file__).resolve().parents[1] / "grafton"
with tempfile.TemporaryDirectory(dir=os.getenv("GRAFTON_TEST_VOLUME")) as tmp:
    home = Path(tmp).resolve()
    store = home / "storage"
    store.mkdir(mode=0o700)
    root = home / ".grafton"

    def mac(*args, denied=False):
        result = subprocess.run([cli, "mac", *args], env=dict(os.environ, HOME=str(home)),
                                capture_output=True, timeout=15)
        assert bool(result.returncode) == denied, (args, result.stderr)
        return result.stdout.strip()

    mac("storage", "/", denied=True)
    mac("storage", home / "missing", denied=True)
    tmp_link = home / "via-link"
    tmp_link.symlink_to(store, target_is_directory=True)
    mac("storage", tmp_link, denied=True)
    store.chmod(0o755)
    mac("storage", store, denied=True)
    store.chmod(0o700)
    old = root / ".templates" / "previous"
    old.mkdir(parents=True)
    mac("storage", store, denied=True)
    old.rmdir()
    old.parent.rmdir()
    assert not (home / "missing").exists()
    assert json.loads(mac("storage", store))["path"] == str(store)
    mac("storage", store, denied=True)
    marker = store / ".grafton-store"
    original = marker.read_bytes()
    marker.write_text("0" * 64)
    mac("ls", denied=True)
    marker.write_bytes(original)
    for record in [root / ".mac-storage.json", root / ".mac-storage.pin"]:
        record.unlink()
        mac("ls", denied=True)
        mac("storage", store)
        assert record.is_file()
    # An explicit upgrade from the pre-pin format is bound to the original marker.
    (root / ".mac-storage.pin").unlink()
    (root / ".mac-storage.json").write_text(json.dumps(dict(path=str(store), id=original.decode())))
    mac("ls", denied=True)
    mac("storage", store)
    store.chmod(0o755)
    mac("ls", denied=True)
    store.chmod(0o700)
    templates = store / ".templates"
    templates.mkdir(mode=0o700)
    base = templates / "clean"
    base.mkdir(mode=0o700)
    for name in ("hardware", "nvram", "identity", "disk"):
        item = base / name
        item.touch(mode=0o600)
        item.write_bytes(b"original")
    with (base / "disk").open("r+b") as disk:
        disk.seek(4096)
        block = os.urandom(1024 * 1024)
        for _ in range(128):
            disk.write(block)
        disk.truncate(120_000_000_000)
        disk.flush()
        os.fsync(disk.fileno())
    with (root / ".xcode.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        mac("fork", "clean", "busy", denied=True)
        assert json.loads(mac("storage"))["busy"]
        assert json.loads(mac("inspect", "clean"))["logical_bytes"] == 120_000_000_000
    mac("fork", "clean", "../escape", denied=True)
    mac("fork", "clean", "clean", denied=True)
    (base / "extra").write_text("do not copy")
    times = []
    children = [templates / f"test{i}" for i in range(5)]
    for child in children:
        start = time.monotonic()
        assert mac("fork", "clean", child.name).decode() == child.name
        times.append(round((time.monotonic() - start) * 1000, 2))
        assert {f.name for f in child.iterdir()} == {"disk", "nvram", "hardware", "identity"}
    mac("fork", "clean", children[0].name, denied=True)
    assert len({(p / "identity").read_bytes() for p in [base, *children]}) == 6
    assert len({(p / "disk").stat().st_ino for p in [base, *children]}) == 6
    info = [json.loads(mac("inspect", p.name)) for p in [base, *children]]
    assert len({x["clone_id"] for x in info}) == 1 and info[0]["clone_id"] != "0", info
    assert all(x["logical_bytes"] == 120_000_000_000 for x in info)
    print("Five clones, CLI ms", times, "median", statistics.median(times), "disk", info[0])
    for i, child in enumerate(children):
        with (child / "disk").open("r+b") as disk:
            disk.write(bytes([i + 1]) * len(block))
            disk.flush()
            os.fsync(disk.fileno())
        (child / "nvram").write_text(str(i))
    for i, child in enumerate(children):
        with (child / "disk").open("rb") as disk:
            assert disk.read(len(block)) == bytes([i + 1]) * len(block)
            disk.seek(4096 + len(block))
            assert disk.read(len(block)) == block
        assert (child / "nvram").read_text() == str(i)
    with (base / "disk").open("rb") as disk:
        assert disk.read(8) == b"original"
        disk.seek(4096)
        assert disk.read(len(block)) == block
    assert (base / "nvram").read_bytes() == b"original"
    private = [json.loads(mac("inspect", p.name))["private_bytes"] for p in children]
    print("Private disk bytes after 1 MiB write each", private)
    assert all(0 < size <= 2 * len(block) for size in private), private
    helper = cli.parent / ".build/grafton-vz"
    # Stage the same identity for setup. Only a clean exit marker can publish.
    target = children[-1]
    previous = (target / "identity").read_bytes()
    with tempfile.TemporaryDirectory(dir=templates, prefix=".setup-") as stage:
        staging = Path(stage) / "child"
        staging.mkdir(mode=0o700)
        subprocess.run([helper, "stage", target, staging], check=True)
        assert (staging / "identity").read_bytes() == previous
        (staging / "nvram").write_text("new setup")
        assert subprocess.run([helper, "swap", staging, target], capture_output=True).returncode
        assert (target / "nvram").read_text() == "4"
        (staging / ".complete").touch(mode=0o600)
        subprocess.run([helper, "swap", staging, target], check=True)
        assert (staging / "nvram").read_text() == "4"
        assert (target / "nvram").read_text() == "new setup"
        assert (target / "identity").read_bytes() == previous
        assert not (target / ".complete").exists()
    print("Interrupted setup retained the original. Completed setup swapped clones atomically.")
    with tempfile.TemporaryDirectory() as alt:
        if Path(alt).stat().st_dev != store.stat().st_dev:
            stage = Path(alt) / "trial"
            stage.mkdir(mode=0o700)
            result = subprocess.run([helper, "fork", base, stage, Path(alt) / "wrong-volume"],
                                    capture_output=True, timeout=15)
            assert result.returncode and not list(stage.iterdir())
            print("Cross-volume clone refused without full-copy fallback")
    # Emulate an installer that wrote every file, then failed before completion.
    fake = home / "bin/grafton"
    fake.parent.mkdir()
    shutil.copy2(cli, fake)
    stub = home / "libexec/grafton/grafton-vz"
    stub.parent.mkdir(parents=True)
    (stub.parent / "real-vz").symlink_to(helper)
    stub.write_text("""#!/bin/sh
set -eu
case "$1" in
  storage) exec "$(dirname "$0")/real-vz" "$@" ;;
  install)
    for name in disk identity nvram hardware; do printf 'incomplete' > "$2/$name"; done
    printf 'incomplete install' > "$HOME/install-reached"
    exit 17 ;;
  fork)
    printf 'partial' > "$3/disk"
    printf 'ready\n'
    read -r release
    exit 18 ;;
  *) exit 19 ;;
esac
""")
    stub.chmod(0o700)
    restore = home / "mock.ipsw"
    restore.touch()
    env = dict(os.environ, HOME=str(home))
    # Calling mac install normally would perform real capacity admission using
    # Apple Container. A fake CLI home must not access the operator's runtime.
    import runpy
    import sys
    from unittest.mock import patch
    with patch.dict(os.environ, env), patch.object(sys, "argv",
            ["-", str(fake), "container", "mac", "install", "broken", str(restore)]):
        g = runpy.run_path(str(cli.parent / "control/manager.py"))["main"].__globals__
        with patch.dict(g, admit_mac=lambda: None):
            try:
                g["main"]()
            except subprocess.CalledProcessError as e:
                assert e.returncode == 17
            else:
                raise AssertionError("incomplete install accepted")
    assert (home / "install-reached").exists()
    assert not (templates / "broken").exists() and not list(templates.glob(".install-*"))
    with subprocess.Popen([fake, "mac", "fork", "clean", "partial"], env=env,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        assert select.select([proc.stdout], [], [], 10)[0] and proc.stdout.readline() == b"ready\n"
        proc.kill()
        proc.wait(timeout=5)
        assert json.loads(mac("storage"))["busy"], "native lock lost with manager"
        mac("fork", "clean", "busy", denied=True)
        proc.stdin.write(b"release\n")
        proc.stdin.flush()
        assert select.select([proc.stdout], [], [], 10)[0] and proc.stdout.read(1) == b""
    assert not (templates / "partial").exists()
    report = json.loads(mac("storage"))
    assert report["orphan_count"] == 1 and report["orphan_logical_bytes"] == 7, report
    (store / ".job-fake").symlink_to(base, target_is_directory=True)
    assert json.loads(mac("storage"))["orphan_count"] == 1
    assert len(list(templates.glob(".fork-*"))) == 1
    # A malformed source may never be published or leave a new staging directory.
    (base / "identity").write_bytes(b"")
    mac("fork", "clean", "empty", denied=True)
    (base / "identity").write_bytes(b"original")
    assert len(list(templates.glob(".fork-*"))) == 1
    print("Interrupted install, inherited lock, remnant inventory and missing config passed")
    (base / "hardware").unlink()
    (base / "hardware").symlink_to(base / "disk")
    mac("fork", "clean", "unsafe", denied=True)
    assert len(json.loads(mac("ls"))) == 6
    store.rename(home / "offline")
    mac("ls", denied=True)
    assert not store.exists() and not (root / ".templates").exists()
    store.mkdir(mode=0o700)
    shutil.copy2(home / "offline/.grafton-store", store / ".grafton-store")
    mac("ls", denied=True)
    print("Identity, isolation, lock, path rejection and missing storage checks passed")
