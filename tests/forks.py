"""Exercise one-to-many project branching with offline, task-owned developer VMs."""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import secrets
import subprocess as sp
import tempfile
import time

CLI = Path(__file__).resolve().parents[1] / "grafton"
COUNT = int(os.getenv("GRAFTON_TEST_FORKS", "2"))
assert 2 <= COUNT <= 5


def call(*args, denied=False):
    result = sp.run([CLI, *args], stdin=sp.DEVNULL, capture_output=True, timeout=180)
    assert bool(result.returncode) == denied, (args, result.returncode, result.stderr[-600:])
    return result.stdout


def guest(vm, *args):
    return call("exec", vm, "--", *args)


def cleanup(vm):
    if (Path.home() / ".grafton" / vm / "policy.json").is_file():
        call("down", vm)
        call("revoke", vm)
        call("delete", vm, "--yes")


with contextlib.ExitStack() as stack:
    tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
    repo = tmp / "repo"
    repo.mkdir()

    def git(*args):
        return sp.check_output(["git", "-C", repo, "-c", "core.hooksPath=/dev/null", *args])

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    (repo / ".gitignore").write_text("deps/\n")
    (repo / "seed").write_text("initial\n")
    (repo / "excluded").write_text("host only\n")
    git("add", ".")
    git("commit", "-qm", "Initial fixture")
    base = git("rev-parse", "HEAD").strip()
    grant = tmp / "file"
    grant.write_text("only-parent")
    tag = "fork-" + secrets.token_hex(5)
    parent = tag + "-src"
    children = [tag + "-" + str(i) for i in range(COUNT)]
    for vm in [parent, *children]:
        assert not (Path.home() / ".grafton" / vm).exists()
        stack.callback(cleanup, vm)
    call("up", parent, "--repo", repo, "--include", ".gitignore", "--include", "seed",
         "--allow", "example.com", "--grant", "spec=" + str(grant), "--mac-tools",
         "--cpus", "1", "--memory", "1024")
    guest(parent, "sh", "-ec", """
printf 'early edit\n' >> seed
git add seed
printf 'later edit\n' >> seed
printf 'untouched\n' > untracked
printf 'outside' > "$HOME/not-for-fork"
ln -s seed link
mkdir deps
dd if=/dev/urandom of=deps/payload bs=1048576 count=32 status=none
python3 -c 'from pathlib import Path
for i in range(3000):
    Path(f"deps/{i}").write_bytes(str(i).encode()*256)'
""")
    before = guest(parent, "git", "status", "--short")
    expected = guest(parent, "sha256sum", "seed", "deps/payload")
    assert b"MM seed" in before
    assert guest(parent, "curl", "-fsS", "http://127.0.0.1:8766/files/spec") == b"only-parent"
    call("fork", parent, children[0], parent, denied=True)
    call("fork", parent, children[0], children[0], denied=True)
    call("fork", parent, children[0], "--allow", "example.org", denied=True)
    call("fork", parent, children[0], "--cpus", "0", denied=True)
    guest(parent, "tmux", "new-session", "-d", "-s", "grafton", "sleep 60")
    call("fork", parent, children[0], denied=True)
    guest(parent, "tmux", "kill-session", "-t", "=grafton")
    for filename in ("lock", "activity"):
        with (Path.home() / ".grafton" / parent / filename).open("r") as guard:
            fcntl.flock(guard, fcntl.LOCK_SH)
            call("fork", parent, children[0], denied=True)
    assert not (Path.home() / ".grafton" / children[0]).exists()
    start = time.monotonic()
    result = call("fork", parent, *children, "--cpus", "1", "--memory", "1024")
    elapsed = time.monotonic() - start
    assert result.count(b"Captured ") == 1 and result.count(b"Ready:") == COUNT
    print(result.splitlines()[0].decode(), f"in {elapsed:.2f}s including startup", flush=True)
    call("fork", parent, children[0], denied=True)
    generations = set()
    batches = set()
    hosts, keys = set(), set()
    for vm in [parent, *children]:
        folder = Path.home() / ".grafton" / vm
        policy = json.loads(call("policy", vm))
        generations.add(policy["generation"])
        keys.add((folder / "identity.pub").read_bytes().split()[1])
        hosts.add((folder / "known").read_bytes().split()[2])
        if vm == parent:
            continue
        assert policy["forked_from"] == parent
        batches.add(policy["fork_batch"])
        assert policy["base"].encode() == base and policy["include"] == [".gitignore", "seed"]
        for key in ("files", "allow", "restore", "mac_tools", "simulator", "sim_control",
                    "sim_screen", "xcode", "model", "keychain", "port", "managed_model"):
            assert not policy[key], key
        assert not list(folder.glob("grant-*"))
        assert guest(vm, "git", "status", "--short") == before
        assert guest(vm, "sha256sum", "seed", "deps/payload") == expected
        guest(vm, "sh", "-ec", """
test ! -e excluded && test ! -e "$HOME/not-for-fork"
test "$(readlink link)" = seed
test "$(ls /sys/class/net)" = lo
test "$(ls deps | wc -l)" -eq 3001
test "$(curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:8766/files/spec)" = 403
test "$(curl -sS -o /dev/null -w '%{http_code}' -H 'X-Grafton-Mac: 1' -d '' http://127.0.0.1:8766/mac/v1/xcode)" = 403
printf '%s\n' "$1" > untracked
printf 'independent' > deps/payload
""", "verify", vm)
    assert len(generations) == len(keys) == len(hosts) == COUNT + 1
    assert len(batches) == 1
    assert guest(parent, "cat", "untracked") == b"untouched\n"
    assert guest(parent, "sha256sum", "seed", "deps/payload") == expected
    for vm in children:
        assert guest(vm, "cat", "untracked").strip().decode() == vm
    first = children[0]
    # A killed manager can leave a VM running. Exercise the C and Python gates.
    cfg = Path.home() / ".grafton" / first / "policy.json"
    original = cfg.read_bytes()
    try:
        for marker in ("fork_pending", "create_pending"):
            cfg.write_text(json.dumps({**json.loads(original), marker: True}))
            for cmd, tail in [("exec", ["--", "true"]), ("shell", []), ("session", []),
                              ("put", ["empty"]), ("pull", ["seed"]), ("get", ["--wait"]),
                              ("resume", []), ("ssh", []), ("agent", ["noop"])]:
                call(cmd, first, *tail, denied=True)
            assert json.loads(call("status", first))[marker]
    finally:
        cfg.write_bytes(original)
    call("down", first)
    call("fork", first, tag + "-stopped", denied=True)
    call("resume", first)
    assert guest(first, "cat", "untracked").strip().decode() == first
    # The link must trigger review. The original selected-import base survives a fork.
    call("export", first, denied=True)
    tree = call("export", first, "--summary").strip().decode()
    call("export", first, "--approve-tree", tree)
    assert git("rev-parse", f"grafton/{first}^").strip() == base
    assert git("show", f"grafton/{first}:excluded") == b"host only\n"
    assert git("show", f"grafton/{first}:untracked").strip().decode() == first
    assert git("status", "--short") == b""
    print("Separate grants, keys, host identities, VM generations, file state and reviewed export passed")
