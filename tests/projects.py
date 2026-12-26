"""Project lifecycle and OpenSSH wake-up using an isolated client configuration."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
import runpy
import secrets
import statistics
import subprocess as sp
import sys
import tempfile
import time
from unittest.mock import patch

project = Path(__file__).resolve().parents[1]
cli = Path(os.environ.get("GRAFTON_BIN", project / "grafton")).resolve(strict=True)
name = "project-" + secrets.token_hex(5)
root = Path.home() / ".grafton"
folder = root / name
assert not folder.exists()


def call(*args, denied=False, **kw):
    result = sp.run([cli, *args], capture_output=True, timeout=110, **kw)
    assert bool(result.returncode) == denied, (args, result.returncode, result.stderr[-900:])
    return result.stdout


def cleanup():
    if (folder / "policy.json").is_file():
        state = json.loads(call("status", name))["state"]
        if state != "missing":
            call("down", name)
        call("revoke", name)
        if state != "missing":
            call("delete", name, "--yes")


def benchmark(baseline, profile, vm, work):
    """Alternate clients against the same running disposable VM and pinned keys."""
    clients = [Path(baseline).resolve(strict=True), cli]
    assert not clients[0].samefile(cli)
    samples = {}
    for client in clients:
        ssh = work / (client.parent.name + "-" + str(clients.index(client)) + ".conf")
        ssh.write_bytes(profile(name, folder, vm["generation"], str(client)))
        samples[client] = {
            "ready": ([client, "open", name, "--ready"], b"", f"Ready {name} in /workspace".encode(), []),
            "shell": ([client, "open", name], b"cat current; exit\n", b"guest", []),
            "ssh": (["/usr/bin/ssh", "-T", "-F", ssh, "-oBatchMode=yes", "-oConnectTimeout=10",
                     "grafton-" + name, "id -un; cd /workspace && cat current"], b"", b"agent\nguest", []),
        }
    for i in range(31):
        for action in ("ready", "shell", "ssh"):
            for client in (clients if i % 2 else reversed(clients)):
                command, stdin, expected, values = samples[client][action]
                start = time.perf_counter_ns()
                out = sp.check_output(command, input=stdin, timeout=15)
                elapsed = (time.perf_counter_ns() - start) / 1e6
                assert out.strip() == expected, (command, out)
                if i:
                    values.append(elapsed)
    for client in clients:
        version = sp.check_output([client, "version"], text=True).strip()
        for action, (_, _, _, values) in samples[client].items():
            p95 = statistics.quantiles(values, n=20, method="inclusive")[18]
            print(f"{version} warm {action} n={len(values)} p50={statistics.median(values):.2f} "
                  f"p95={p95:.2f} ms", flush=True)


with contextlib.ExitStack() as stack:
    work = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
    repo = work / "example project"
    repo.mkdir()
    stack.callback(cleanup)

    def git(*args):
        return sp.check_output(["git", "-c", "core.hooksPath=/dev/null", "-C", repo, *args])

    git("init", "-qb", "main")
    git("config", "user.name", "Example")
    git("config", "user.email", "test@example.invalid")
    (repo / "old").write_text("deleted secret")
    git("add", ".")
    git("commit", "-qm", "Private past")
    git("rm", "-q", "old")
    (repo / "current").write_text("committed")
    git("add", ".")
    git("commit", "-qm", "Latest")
    head = git("rev-parse", "HEAD").strip().decode()
    git("update-index", "--add", "--cacheinfo", f"160000,{head},subproject")
    git("commit", "-qm", "Unsupported submodule")
    call("open", ".", "--ready", "--name", name, cwd=repo, denied=True)
    call("up", name, "--repo", repo, "--include", "missing", denied=True)
    assert not folder.exists() and not any(v["name"] == name for v in json.loads(call("ls", "--json")))
    git("rm", "--cached", "-q", "subproject")
    git("commit", "-qm", "Plain checkout")
    (repo / "current").write_text("local edits")
    (repo / "scratch").write_text("untracked")
    call("open", ".", "--ready", "--name", name, cwd=work, denied=True)
    call("open", ".", "--ready", "--name", name, cwd=repo, denied=True,
         env=dict(os.environ, GRAFTON_MIB="256"))
    assert not folder.exists(), "admission refusal kept the name reserved"
    call("open", ".", "--ready", "--name", name, cwd=repo)
    vm = json.loads(call("policy", name))
    assert vm["base"].encode() == git("rev-parse", "HEAD").strip()
    assert vm.get("guest_base") and vm["guest_base"] != vm["base"]
    assert vm["idle_seconds"] == 3600 and not vm.get("create_pending")
    assert not any(vm[k] for k in ("model", "port", "keychain", "files", "allow",
                                   "simulator", "xcode", "mac_tools", "restore"))
    assert not call("exec", name, "--", "git", "status", "--short")
    payload = os.urandom(1048577)
    assert not call("put", name, "upload.bin", input=payload)
    assert call("pull", name, "upload.bin") == payload
    assert not (repo / "upload.bin").exists()
    call("exec", name, "--", "rm", "upload.bin")
    assert not call("exec", name, "--", "git", "status", "--short")
    assert not call("export", name, "--review")
    assert call("ssh", name, input=b"id -un; pwd; exit\n").splitlines()[-2:] == [b"agent", b"/workspace"]
    assert ("Host grafton-" + name).encode() in call("config", name)
    assert call("session", name, input=b'{"command":"pwd"}\n{"command":"git status --short"}\n') == (
        b"0 11 0\n/workspace\n0 0 0\n")
    assert name.encode() in call("projects")
    assert any(row["name"] == name for row in json.loads(call("node", "info"))["workspaces"])
    assert call("exec", name, "--", "sh", "-ec", """
test ! -f old && test ! -f scratch
test "$(git rev-list --count HEAD)" = 1
test "$(cat current)" = committed
printf guest > current
pwd
""").strip() == b"/workspace"
    service = (folder / "service.plist").read_bytes()
    call("open", repo, "--ready")
    call("open", name, "--ready")
    call("open", name, "--terminal", denied=True)
    call("open", name, "--ready", "--local-model", "65535", denied=True)
    assert service == (folder / "service.plist").read_bytes()
    assert call("open", name, input=b"cat current; exit\n").strip() == b"guest"
    for cmd in ("open", "shell"):
        for code in (0, 37):
            script = f"set -e\ncat current\nexit {code}\n".encode()
            result = sp.run([cli, cmd, name], input=script, capture_output=True, timeout=15)
            assert result.returncode == code and result.stdout == b"guest", (cmd, code, result.returncode)
    listing = json.loads(call("projects", "--json"))
    assert "local_models" not in listing
    row, = [x for x in listing["projects"] if x["name"] == name]
    assert not row["ssh_alias"] and row["state"] == "running"
    assert not set(row) & {"repo", "keychain", "generation", "allow", "model", "provider", "revision"}
    assert (repo / "current").read_text() == "local edits"
    print("Project lookup, snapshot-only import, safe retry and idempotent reopen passed", flush=True)

    # Test client editing exclusively in a private temporary HOME. The generated
    # profile points at the disposable VM so SSH traverses the actual ProxyCommand.
    client = work / "client"
    client.mkdir(mode=0o700)
    directory = client / ".ssh"
    directory.mkdir(mode=0o700)
    config = directory / "config"
    original = b"Host unmodified\n    User example\n    HostName example.invalid\n"
    config.write_bytes(original)
    with patch.dict(os.environ, HOME=str(client)), patch.object(sys, "argv",
            ["-", str(cli), "container", "config", name]):
        g = runpy.run_path(str(project / "control/manager.py"))["main"].__globals__
    assert g["ROOT"].parent == client
    g.update(name=name, folder=folder, policy=vm)
    alias, line = g["client_paths"](name)
    for _ in range(2):
        g["set_client"](True)
    assert config.read_bytes() == line + original and g["client_enabled"](name, vm, folder)
    original_profile = alias.read_bytes()
    alias.write_bytes(original_profile.replace(g["CLIENT_AUTH"].encode(), b"    SendEnv -*\n"))
    assert g["client_state"](name, vm, folder) == "stale"
    old_stat = config.stat()
    g["set_client"](True)
    assert alias.read_bytes() == original_profile
    assert old_stat.st_ino == config.stat().st_ino and old_stat.st_mtime_ns == config.stat().st_mtime_ns
    alias.write_bytes(b"# unmanaged edit\n" + original_profile)
    assert not g["client_enabled"](name, vm, folder)
    try:
        g["set_client"](True)
    except ValueError:
        pass
    else:
        raise AssertionError("replaced a modified SSH alias")
    assert alias.read_bytes() == b"# unmanaged edit\n" + original_profile
    alias.write_bytes(original_profile)
    assert (config.stat().st_mode & 0o077) == 0
    untouched = sp.check_output(["/usr/bin/ssh", "-G", "-F", config, "unmodified"],
                                stderr=sp.DEVNULL)
    assert b"hostname example.invalid\n" in untouched and b"\nproxycommand " not in untouched
    assert b"user example\n" in untouched
    effective = sp.check_output(["/usr/bin/ssh", "-G", "-F", config, "grafton-" + name],
                                stderr=sp.DEVNULL).splitlines()
    assert {b"passwordauthentication no", b"kbdinteractiveauthentication no",
            b"preferredauthentications publickey", b"identityagent none", b"forwardagent no"} <= set(effective)
    command = ["/usr/bin/ssh", "-F", config, "-oBatchMode=yes", "grafton-" + name,
               'hostname; id -un; echo "$HOME"; cd /workspace && pwd && cat current']
    with (folder / "service.plist").open("rb") as job:
        try:
            fcntl.flock(job, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise AssertionError("ready service has no live lock")
    if baseline := os.getenv("GRAFTON_BENCH_BASELINE"):
        benchmark(baseline, g["ssh_profile"], vm, work)
    # Warm clients must repeat identity, permissions and incomplete-state checks.
    alias.write_bytes(original_profile.replace(vm["generation"].encode(), b"00000000-0000-0000-0000-000000000000"))
    assert sp.run(command, capture_output=True, timeout=15).returncode
    alias.write_bytes(original_profile)
    cfg = folder / "policy.json"
    original_policy = cfg.read_bytes()
    try:
        for flag in ("create_pending", "fork_pending"):
            g["save"](cfg, json.dumps({**vm, flag: True}).encode())
            call("open", name, "--ready", denied=True)
            call("open", name, input=b"exit\n", denied=True)
            assert sp.run(command, capture_output=True, timeout=15).returncode
        g["save"](cfg, original_policy)
        cfg.chmod(0o644)
        call("open", name, "--ready", denied=True)
        cfg.unlink()
        assert sp.run(command, capture_output=True, timeout=15).returncode
    finally:
        g["save"](cfg, original_policy)
    call("down", name)
    assert json.loads(call("status", name))["state"] == "stopped"
    with ThreadPoolExecutor(2) as pool:
        attempts = [pool.submit(sp.run, command, capture_output=True, timeout=80) for _ in range(2)]
        for future in attempts:
            result = future.result()
            assert not result.returncode, result.stderr[-800:]
            assert result.stdout.splitlines() == [("grafton-" + name).encode(), b"agent",
                                                   b"/home/agent", b"/workspace", b"guest"]
    assert json.loads(call("policy", name)) == vm
    call("down", name)
    alias.write_bytes(alias.read_bytes().replace(vm["generation"].encode(), b"stale"))
    stale = sp.run(command, capture_output=True, timeout=15)
    assert stale.returncode and json.loads(call("status", name))["state"] == "stopped"
    g["set_client"](False)
    assert config.read_bytes() == original and not alias.exists()
    config.unlink()
    config.symlink_to(repo / "scratch")
    try:
        g["set_client"](True)
    except (ValueError, OSError):
        pass
    else:
        raise AssertionError("accepted a symlink config")
    assert (repo / "scratch").read_text() == "untracked"
    call("open", ".", "--ready", cwd=repo)
    assert call("exec", name, "--", "cat", "current") == b"guest"
    assert b"+guest" in call("diff", name)
    review = call("export", name, "--review")
    tree, diff = review.split(b"\n", 1)
    assert len(tree) == 40 and b"+guest" in diff
    call("exec", name, "--", "sh", "-c", "printf changed > current")
    call("export", name, "--approve-tree", tree.decode(), denied=True)
    assert not git("branch", "--list", "grafton/" + name)
    call("exec", name, "--", "sh", "-c", "printf guest > current")
    assert call("export", name, "--approve-tree", tree.decode()).startswith(("grafton/" + name).encode())
    assert git("show", "grafton/" + name + ":current") == b"guest"
    assert b"current" in git("show", "--stat", "grafton/" + name)
    branch = "grafton/" + name + "-second"
    call("export", name, "--branch", branch, "--approve-tree", tree.decode())
    assert git("rev-parse", branch + "^{tree}").strip() == tree
    assert (repo / "current").read_text() == "local edits"
    print("Two simultaneous SSH wake-ups, stale alias refusal, config rollback and export passed")
