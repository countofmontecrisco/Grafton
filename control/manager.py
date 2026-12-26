"""Workspace management. Embedded at build time and run with Python isolated mode."""

import argparse
import base64
import contextlib
import fcntl
import fnmatch
import hmac
import hashlib
import functools
from concurrent.futures import ThreadPoolExecutor
import http.client
import http.server
import ipaddress
import json
import os
import plistlib
import re
import select
import selectors
import shlex
import shutil
import signal
import socket
import socketserver
import stat
import subprocess as sp
import sys
import tempfile
import threading
import time
import urllib.parse
import unicodedata
import uuid
from pathlib import Path

CLI, RUNTIME, CMD, *ARGV = sys.argv[1:]
ROOT = Path.home() / ".grafton"
os.umask(0o077)
ROOT.mkdir(mode=0o700, exist_ok=True)
if (
    ROOT.is_symlink()
    or ROOT.stat().st_uid != os.getuid()
    or ROOT.stat().st_mode & 0o077
):
    sys.exit("Expected a private ~/.grafton directory (mode 700)")


def require(test, reason):
    if not test:
        raise ValueError(reason)


def run(*args, **kw):
    return sp.run(args, check=True, **kw)


def output(*args, **kw):
    return run(*args, stdout=sp.PIPE, **kw).stdout


def save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
    os.replace(tmp.name, path)


def load_policy(path):
    directory = path.parent.lstat()
    require(
        stat.S_ISDIR(directory.st_mode)
        and directory.st_uid == os.getuid()
        and not directory.st_mode & 0o077,
        "Insecure workspace folder",
    )
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as f:
        info = os.fstat(f.fileno())
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and not info.st_mode & 0o077,
            "Insecure policy file",
        )
        return json.load(f)


def validate(name):
    require(re.fullmatch("[a-z][a-z0-9-]{0,39}", name), "Invalid workspace name")
    return name


def guest(*args):
    return [CLI, "exec", name, "--", *args]


def inspect():
    info = json.loads(output(RUNTIME, "inspect", "grafton-" + name))[0]
    conf = info["configuration"]
    require(
        conf["labels"].get("dev.grafton.v1") == name
        and conf["labels"].get("dev.grafton.generation") == policy["generation"],
        "VM identity changed. Revoke the previous policy.",
    )
    require(
        not any(
            conf[k]
            for k in (
                "networks",
                "mounts",
                "publishedSockets",
                "publishedPorts",
                "ssh",
                "virtualization",
                "rosetta",
            )
        ),
        "Unapproved VM configuration",
    )
    require(
        not conf.get("devices") and not conf.get("dns"), "Unexpected devices or DNS"
    )
    return info["status"]["state"]


SSH_GUARDS = [
    "-oPreferredAuthentications=publickey",
    "-oPasswordAuthentication=no",
    "-oKbdInteractiveAuthentication=no",
    "-oControlMaster=no",
    "-oControlPath=none",
    "-oTunnel=no",
    "-oPermitLocalCommand=no",
    "-oForwardX11=no",
    "-oForwardAgent=no",
    "-oAddKeysToAgent=no",
    "-oUpdateHostKeys=no",
    "-oSendEnv=-*",
    "-oGatewayPorts=no",
]


def ssh(*args):
    return [
        "/usr/bin/ssh",
        "-F",
        str(folder / "ssh.conf"),
        "-o",
        "BatchMode=yes",
        *SSH_GUARDS,
        *args,
        "grafton-" + name,
    ]


def provision():
    key = folder / "identity"
    run("/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key)
    run(
        *guest(
            "sh",
            "-ec",
            "mkdir -p ~/.ssh; chmod 700 ~/.ssh; umask 077; cat > ~/.ssh/authorized_keys",
        ),
        input=(folder / "identity.pub").read_bytes(),
    )
    # Wait for sshd using one bounded TCP connect with retries inside the VM.
    run(
        *guest("socat", "-", "TCP:127.0.0.1:22,retry=20,interval=0.25"),
        input=b"",
        stdout=sp.DEVNULL,
        timeout=10,
    )
    pub = (
        output(*guest("cat", "/etc/ssh/ssh_host_ed25519_key.pub"), input=b"")
        .decode()
        .split()
    )
    require(
        pub[0] == "ssh-ed25519" and len(base64.b64decode(pub[1], validate=True)) == 51,
        "Bad host key",
    )
    save(folder / "known", f"grafton-{name} ssh-ed25519 {pub[1]}\n".encode())
    write_ssh_config()


CLIENT_AUTH = """    PreferredAuthentications publickey
    PasswordAuthentication no
    KbdInteractiveAuthentication no
"""


def ssh_profile(project, directory, generation=None, binary=CLI):
    key = directory / "identity"
    require(
        not any(c in str(directory) + binary for c in '"\n\r\\%$`*?[]'),
        "Unsupported installation path",
    )
    args = [binary, "_tunnel", validate(project)]
    if generation is not None:
        require(str(uuid.UUID(generation)) == generation, "Invalid project generation")
        args.extend(["--generation", generation])
    return f'''Host grafton-{project}
    HostName grafton-{project}
    User agent
    IdentityFile "{key}"
    UserKnownHostsFile "{directory}/known"
    GlobalKnownHostsFile /dev/null
    StrictHostKeyChecking yes
    IdentitiesOnly yes
    IdentityAgent none
    AddKeysToAgent no
    UpdateHostKeys no
{CLIENT_AUTH}    ForwardAgent no
    ForwardX11 no
    ForwardX11Trusted no
    ControlMaster no
    ControlPath none
    PermitLocalCommand no
    Tunnel no
    GatewayPorts no
    ConnectTimeout {75 if generation is not None else 10}
    ProxyCommand {shlex.join(args)}
'''.encode()


def write_ssh_config():
    save(folder / "ssh.conf", ssh_profile(name, folder))


def client_paths(project):
    alias = ROOT / (".ssh-" + validate(project) + ".conf")
    require(not any(c in str(alias) for c in '"\n\r\\%$`*?[]'), "Unsupported SSH Include path")
    return alias, f'Include "{alias}"\n'.encode()


def read_ssh_config(path):
    require(not path.is_symlink(), "Refusing to edit a symbolic link in SSH configuration")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return b"", None
    with os.fdopen(fd, "rb") as file:
        st = os.fstat(fd)
        require(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid()
                and not st.st_mode & 0o022 and st.st_nlink == 1 and st.st_size <= 1048576,
                "Expected an owned SSH config, at most 1 MiB, without links or shared writes")
        content = file.read(1048577)
        require(len(content) == st.st_size and b"\x00" not in content, "Invalid SSH config")
        return content, (st.st_dev, st.st_ino, st.st_mtime_ns)


def check_ssh_lines(contents, project):
    # No calls to ssh -G here: a client config may contain Match exec. Only
    # inspect direct entries. Includes and system settings remain operator-owned.
    alias, line = client_paths(project)
    managed = re.compile(rb'Include "' + re.escape(os.fsencode(ROOT)) +
                         rb'/\.ssh-[a-z][a-z0-9-]{0,39}\.conf"')
    target = ("grafton-" + project).encode()
    first = active = True
    present = False
    for entry in contents.splitlines():
        if entry == line.rstrip(b"\n"):
            require(first and not present, "Move each Grafton Include to the top of ~/.ssh/config once.")
            present = True
            continue
        if managed.fullmatch(entry) or not entry.strip() or entry.lstrip().startswith(b"#"):
            continue
        first = False
        words = entry.partition(b"#")[0].lower().replace(b"=", b" ").replace(b'"', b"").split()
        if not words:
            continue
        key, *args = words
        if key == b"host":
            active = any(fnmatch.fnmatchcase(target, item) for item in args if not item.startswith(b"!"))
            if any(fnmatch.fnmatchcase(target, item[1:]) for item in args if item.startswith(b"!")):
                active = False
            require(not active or not any(item.startswith(b"grafton-") for item in args),
                    "Resolve the conflicting Grafton Host entry in ~/.ssh/config first.")
        elif key == b"match":
            active = True
        elif key == b"include":
            require(not any(item.endswith((b"/.grafton/" + project.encode() + b"/ssh.conf",
                                           b"/.grafton/" + alias.name.encode())) for item in args),
                    "Resolve the earlier manual Grafton Include first.")
        elif active and key in (b"setenv", b"localforward", b"remoteforward", b"dynamicforward"):
            raise ValueError("Scope SSH environment and forwarding options away from grafton-* hosts.")
        elif active and key == b"sendenv":
            require(all(item in (b"lang", b"lc_*") or item.startswith(b"-") for item in args),
                    "Scope non-locale SSH SendEnv options away from grafton-* hosts.")
    return present


def client_state(project, data, directory=None, contents=None):
    alias, line = client_paths(project)
    try:
        if contents is None:
            contents, _ = read_ssh_config(ROOT.parent / ".ssh/config")
        if not os.path.lexists(alias):
            return "stale" if line.rstrip(b"\n") in contents.splitlines() else "off"
        if not check_ssh_lines(contents, project):
            return "stale"
        profile, _ = read_ssh_config(alias)
        installed = ROOT.parent / ".local/bin/grafton"
        binaries = {CLI, str(installed)} if os.access(installed, os.X_OK) else {CLI}
        valid = any(
            profile == ssh_profile(project, directory or ROOT / project, data["generation"], binary)
            for binary in binaries)
        return "enabled" if valid else "stale"
    except (ValueError, OSError, KeyError, TypeError):
        return "stale"


def client_enabled(project, data, directory=None):
    return client_state(project, data, directory) == "enabled"


def set_client(enabled):
    # Only this explicit action may edit the local user's SSH config. Keep each
    # Include isolated from the rest of the config and never evaluate Match exec.
    directory = ROOT.parent / ".ssh"
    path = directory / "config"
    alias, line = client_paths(name)
    with (ROOT / ".ssh.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        if enabled:
            profile = ssh_profile(name, folder, policy["generation"])
            directory.mkdir(mode=0o700, exist_ok=True)
        if os.path.lexists(directory):
            st = directory.lstat()
            require(stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o022,
                    "Expected an owned ~/.ssh directory without shared writes or links")
        contents, version = read_ssh_config(path)
        original, existing = read_ssh_config(alias)
        created = False
        if enabled:
            present = check_ssh_lines(contents, name)
            changed = contents if present else line + contents
            previous = profile.replace(CLIENT_AUTH.encode(), b"    SendEnv -*\n")
            require(not existing or original in (profile, previous) or client_enabled(name, policy, folder),
                    "SSH alias changed or belongs to a previous VM. Inspect and disable it first.")
            if existing is None or original == previous:
                durable_save(alias, profile)
                created = existing is None
        else:
            changed = b"".join(entry for entry in contents.splitlines(True)
                               if entry.rstrip(b"\r\n") != line.rstrip(b"\n"))
        if changed != contents:
            try:
                require(read_ssh_config(path) == (contents, version),
                        "SSH config changed. Inspect it and retry.")
                durable_save(path, changed)
            except BaseException:
                with contextlib.suppress(OSError, ValueError):
                    if (created and read_ssh_config(path) == (contents, version)
                            and read_ssh_config(alias)[0] == profile):
                        alias.unlink()
                raise
        if not enabled and existing:
            require(read_ssh_config(alias) == (original, existing),
                    "SSH alias changed. Inspect it before retrying.")
            alias.unlink(missing_ok=True)
        print(("SSH alias enabled: " if enabled else "SSH alias removed: ") + "grafton-" + name)
        if enabled:
            print("Client and system Includes may add SendEnv or forwarding options. "
                  "Review effective SSH settings.", file=sys.stderr)


def client_tunnel(generation):
    # Never mix lifecycle diagnostics into a ProxyCommand's SSH data stream.
    saved = os.dup(1)
    try:
        os.dup2(2, 1)
        ensure_project(name, generation)
        sys.stdout.flush()
    finally:
        os.dup2(saved, 1)
        os.close(saved)
    os.environ["GRAFTON_CLIENT_GENERATION"] = generation
    os.execv(CLI, guest("socat", "-", "TCP:127.0.0.1:22,retry=20,interval=0.25"))


def git(*args, repo=None):
    return [
        "/usr/bin/git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-C",
        policy["repo"] if repo is None else repo,
        *args,
    ]


def import_base(repo):
    base = output(*git("rev-parse", "--verify", "HEAD^{commit}", repo=repo)).decode().strip()
    require(re.fullmatch("[0-9a-f]{40}", base), "Expected SHA-1 Git repository")
    return base


def prepare_snapshot(repo, paths):
    # Validate and pin the import before reserving a name, keys or a VM.
    repo = str(Path(repo).resolve(strict=True))
    base = import_base(repo)
    # Use raw tracked blobs. No checkout filters, working tree, excluded blobs or parent commits.
    wanted = {os.fsencode(path.rstrip("/")) for path in paths}
    require(
        all(not set(path.split(b"/")) & {b"", b".", b".."} for path in wanted),
        "Use literal repository-relative paths",
    )
    found, blobs = set(), set()
    index = bytearray()
    for row in output(*git("ls-tree", "-rz", base, repo=repo)).split(b"\0"):
        if not row:
            continue
        meta, path = row.split(b"\t", 1)
        if wanted:
            match = {p for p in wanted if path == p or path.startswith(p + b"/")}
            if not match:
                continue
            found.update(match)
        mode, kind, oid = meta.split()
        require(kind == b"blob", "Submodules require a selective import. Use up --repo DIR --include PATH.")
        blobs.add(oid)
        index.extend(row + b"\0")
    require(
        wanted == found,
        "Missing tracked paths: " + ", ".join(map(os.fsdecode, wanted - found)),
    )
    return repo, base, index, blobs


def selected_import(snapshot, paths):
    repo, base, index, blobs = snapshot
    with tempfile.TemporaryFile(dir=folder) as ids:
        ids.writelines(oid + b"\n" for oid in blobs)
        ids.seek(0)
        with sp.Popen(
            git("pack-objects", "--stdout", "--quiet", repo=repo), stdin=ids, stdout=sp.PIPE
        ) as pack:
            try:
                run(
                    *guest(
                        "sh",
                        "-ec",
                        "test ! -e .git; git init -q -b work; git index-pack --stdin >/dev/null",
                    ),
                    stdin=pack.stdout,
                )
            finally:
                pack.stdout.close()
            require(pack.wait() == 0, "Object transfer failed")
    revision = (
        output(
            *guest(
                "sh",
                "-ec",
                """git update-index -z --index-info
git checkout-index -a
git config user.name Workspace
git config user.email workspace@localhost
git commit --allow-empty -qm "Selected paths from $1"
git rev-parse HEAD""",
                "snapshot",
                base,
            ),
            input=index,
        )
        .decode()
        .strip()
    )
    require(re.fullmatch("[0-9a-f]{40}", revision), "Invalid snapshot revision")
    policy.update(repo=repo, base=base, guest_base=revision, include=sorted(set(paths)))
    save(folder / "policy.json", json.dumps(policy).encode())
    print("Imported", len(blobs), "unique blobs from", base)


def bring(repo, paths, *, snapshot=None):
    require("repo" not in policy, "Workspace already imported")
    if snapshot is not None or paths:
        return selected_import(snapshot or prepare_snapshot(repo, paths), paths)
    policy["repo"] = str(Path(repo).resolve(strict=True))
    base = import_base(policy["repo"])
    with tempfile.TemporaryDirectory(dir=folder) as d:
        bundle = Path(d) / "input.bundle"
        run(*git("bundle", "create", bundle, "HEAD"))
        require(
            output(*git("bundle", "list-heads", bundle, "HEAD")).decode().split()[0]
            == base,
            "HEAD changed during import",
        )
        with bundle.open("rb") as source:
            run(
                *guest(
                    "sh",
                    "-ec",
                    """test ! -e .git
f=$(mktemp)
trap 'rm -f "$f"' EXIT
cat > "$f"
git init -q -b work
git fetch -q "$f" HEAD
git checkout -q -B work FETCH_HEAD
git config user.name 'Workspace'
git config user.email 'workspace@localhost'
""",
                ),
                stdin=source,
            )
    policy["base"] = base
    save(folder / "policy.json", json.dumps(policy).encode())
    print("Imported committed history through", base)


SENSITIVE_NAMES = frozenset("""
    .env .gitmodules .gitattributes .lfsconfig .gitconfig .envrc .npmrc .yarnrc .yarnrc.yml
    agents.md claude.md gemini.md copilot-instructions.md .cursorrules
    package.json package-lock.json pnpm-lock.yaml yarn.lock pyproject.toml setup.py setup.cfg
    requirements.txt pipfile gemfile rakefile podfile package.swift package.resolved
    makefile gnumakefile cmakelists.txt cargo.toml build.rs dockerfile containerfile
    .grafton-test.env .gitlab-ci.yml jenkinsfile .mcp.json conftest.py .pre-commit-config.yaml
    .pre-commit-config.yml justfile .justfile .travis.yml t3.json
""".split())
SENSITIVE_DIRS = frozenset("""
    .git .gitlab .github .githooks .husky .vscode .idea .devcontainer .claude .codex .agents
    .cursor .circleci scripts hooks .build
""".split())


def export_risks(path, before, after):
    parts = unicodedata.normalize("NFKC", os.fsdecode(path)).casefold().split("/")
    risks = []
    if "120000" in (before, after):
        risks.append("symlink")
    if "160000" in (before, after):
        risks.append("gitlink")
    if "100755" in (before, after):
        risks.append("executable")
    if (any(part in SENSITIVE_DIRS or part in SENSITIVE_NAMES or part.startswith("vite.config.") or
            part.endswith((".xcodeproj", ".xcworkspace")) for part in parts)
            or parts[-1].endswith((".sh", ".bash", ".zsh", ".command", ".xcscheme",
                                   ".xcconfig", ".gradle", ".gradle.kts", ".code-workspace"))
            or any(unicodedata.category(c).startswith("C") for part in parts for c in part)):
        risks.append("sensitive path")
    return risks


def review_tree(base, tree, approval, summary):
    # Inspect the host's resulting tree, never guest-supplied diff labels.
    raw = output(*git("diff-tree", "--no-commit-id", "--no-renames", "-r", "--raw",
                      "-z", base, tree, "--"))
    require(raw and raw.endswith(b"\0"), "No exported changes")
    fields = raw[:-1].split(b"\0")
    require(len(fields) % 2 == 0, "Invalid tree comparison")
    warnings = []
    for i in range(0, len(fields), 2):
        before, after, _, _, status = fields[i][1:].decode("ascii").split()
        path = fields[i + 1]
        risks = export_risks(path, before, after)
        entry = " ".join((status, json.dumps(os.fsdecode(path)), ", ".join(risks))).rstrip()
        if risks:
            warnings.append(entry)
        print(entry, file=sys.stderr)
    print("Review tree", tree, file=sys.stderr)
    if summary:
        print(tree, flush=True)
        if summary == "review":
            run(*git("diff", "--no-ext-diff", "--no-textconv", "--no-renames",
                     "--no-color", "--binary", base, tree, "--"), stdin=sp.DEVNULL)
        return False
    require(approval is None or approval == tree, "Approval expired. Review the new tree.")
    require(not warnings or approval == tree,
            "Sensitive changes. Review the diff and use --approve-tree TREE to accept this tree.")
    return True


def changes(branch, approval=None, summary=False):
    require("base" in policy, "Import a repository first")
    base = policy["base"]
    # Include untracked files via a disposable guest index, leaving staging untouched.
    script = """idx=$(mktemp); rm "$idx"; trap 'rm -f "$idx"' EXIT
export GIT_INDEX_FILE="$idx"
git read-tree HEAD
git add -A
git diff --no-ext-diff --no-textconv --binary --cached "$1" --"""
    cmd = guest("sh", "-ec", script, "diff", policy.get("guest_base", base))
    if CMD == "diff":
        run(*cmd, stdin=sp.DEVNULL)
        return
    # The operator may have switched branches or committed during the task.
    # Always derive the review commit from the immutable import, never current HEAD.
    run(*git("cat-file", "-e", base + "^{commit}"))
    branch = branch or "grafton/" + name
    require(re.fullmatch("grafton/[a-zA-Z0-9_-]+", branch), "Use grafton/BRANCH")
    with tempfile.TemporaryDirectory(dir=folder) as d:
        env = {**os.environ, "GIT_INDEX_FILE": d + "/index"}
        patch = Path(d) / "review.patch"
        with (
            patch.open("wb") as out,
            sp.Popen(cmd, stdout=sp.PIPE, stdin=sp.DEVNULL) as proc,
        ):
            try:
                with selectors.DefaultSelector() as sel:
                    sel.register(proc.stdout, selectors.EVENT_READ)
                    end = time.monotonic() + 120
                    while True:
                        require(
                            time.monotonic() < end
                            and sel.select(end - time.monotonic()),
                            "Diff timeout",
                        )
                        data = os.read(proc.stdout.fileno(), 65536)
                        if not data:
                            break
                        require(
                            out.tell() + len(data) <= 128 * 1024**2,
                            "Diff exceeds 128 MiB",
                        )
                        out.write(data)
                require(proc.wait(timeout=10) == 0, "Unable to read guest diff")
            finally:
                if proc.poll() is None:
                    proc.kill()
        if summary == "review" and not patch.stat().st_size:
            return
        require(0 < patch.stat().st_size <= 128 * 1024**2, "Empty or oversized diff")
        run(*git("read-tree", base), env=env)
        run(*git("apply", "--cached", "--whitespace=nowarn", patch), env=env)
        tree = output(*git("write-tree"), env=env).decode().strip()
        if not review_tree(base, tree, approval, summary):
            return
        commit = (
            output(
                *git(
                    "commit-tree",
                    tree,
                    "-p",
                    base,
                    "-m",
                    "Review workspace changes from " + name,
                )
            )
            .decode()
            .strip()
        )
        run(*git("update-ref", "refs/heads/" + branch, commit, "0" * 40))
        print(branch, commit)


def target():
    return "gui/" + str(os.getuid())


def login_job():
    return Path.home() / "Library" / "LaunchAgents" / ("dev.grafton." + name + ".plist")


def bootout(label):
    result = service_status(label)
    if result.returncode == 0:
        pid = re.search(r"(?m)^\s*pid = ([0-9]+)$", result.stdout)
        with contextlib.closing(select.kqueue()) as events:
            if pid:
                try:
                    events.control(
                        [
                            select.kevent(
                                int(pid.group(1)),
                                filter=select.KQ_FILTER_PROC,
                                flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                                fflags=select.KQ_NOTE_EXIT,
                            )
                        ],
                        0,
                        0,
                    )
                except ProcessLookupError:
                    pid = None
            run("/bin/launchctl", "bootout", label, timeout=20)
            if pid:
                require(events.control(None, 1, 12), "Previous service did not exit")
        require(service_status(label).returncode != 0, "Service remains registered. Keeping its records.")


def service_status(label):
    result = sp.run(["/bin/launchctl", "print", label], capture_output=True, text=True,
                    env=dict(os.environ, LC_ALL="C"), timeout=5)
    # A permission failure, missing GUI domain or launchd error is not proof of absence.
    if result.returncode:
        expected = f'Could not find service "{label.rsplit("/", 1)[-1]}" in domain'
        require(result.returncode == 113 and expected in result.stderr,
                "Could not confirm launchd service status. Keeping its records.")
    return result


def verify_gateway_stopped():
    endpoint = folder / "gateway"
    if os.path.lexists(endpoint):
        require(endpoint.is_socket(), "Unknown gateway record. Keeping the policy.")
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(1)
            try:
                sock.connect(str(endpoint))
            except (ConnectionRefusedError, FileNotFoundError):
                return
            raise ValueError("A gateway is still listening. Keeping its policy and keys.")


def unload(previous=None):
    job = folder / "service.plist"
    if job.exists():
        label = target() + "/" + plistlib.loads(job.read_bytes())["Label"]
        bootout(label)
    verify_gateway_stopped()
    if job.exists():
        job.unlink()
    if (previous or policy).get("restore") and login_job().is_file():
        require(
            plistlib.loads(login_job().read_bytes()).get("ProgramArguments")
            == [CLI, "_service", name],
            "Existing login service belongs to a different binary",
        )
        login_job().unlink()


def activate():
    unload()
    inspect()
    write_ssh_config()
    install_tools()
    try:
        install_mac_client()
    except sp.SubprocessError:
        print(
            "Guest Mac client install failed. Granted gateway routes remain active.",
            file=sys.stderr,
        )
    run(
        *guest("sudo", "install", "-m", "755", "/dev/stdin", "/usr/local/bin/grafton-browse"),
        input=("#!/usr/bin/env node\n" + globals()["BROWSE"]).encode(),
        timeout=15, stdout=sp.DEVNULL, stderr=sp.DEVNULL,
    )
    (folder / "idle").unlink(missing_ok=True)
    # All project VMs take attachment leases, even if idle shutdown is off.
    (folder / "activity").touch()
    path = folder / "service.plist"
    spec = {
        "Label": "dev.grafton." + name + "." + os.urandom(4).hex(),
        "ProgramArguments": [CLI, "_service", name],
        "StandardErrorPath": str(folder / "service.log"),
        "RunAtLoad": True,
        "EnvironmentVariables": {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        },
    }
    if policy.get("restore"):
        spec["KeepAlive"] = {"SuccessfulExit": False}
        spec["ThrottleInterval"] = 60
        login_job().parent.mkdir(parents=True, exist_ok=True)
        with login_job().open("xb") as f:
            plistlib.dump(spec, f)
    save(path, plistlib.dumps(spec))
    notice = folder / "notice"
    notice.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(notice))
        sock.listen()
        sock.settimeout(25)
        try:
            run("launchctl", "bootstrap", target(), path, stdout=sp.DEVNULL, stderr=sp.DEVNULL, timeout=25)
            conn, _ = sock.accept()
            with conn:
                conn.settimeout(5)
                require(conn.recv(16) == b"ready", "Service startup failed")
        finally:
            notice.unlink(missing_ok=True)
    print("Ready: grafton ssh", name)


def ensure_runtime():
    # Serialize simultaneous login jobs. Do not install a kernel or request input.
    with (ROOT / ".runtime.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if sp.run([RUNTIME, "list", "-q"], capture_output=True, timeout=12).returncode:
            run(
                RUNTIME,
                "system",
                "start",
                "--disable-kernel-install",
                stdin=sp.DEVNULL,
                stdout=sp.DEVNULL,
                stderr=sp.DEVNULL,
                timeout=45,
            )


def idle_tree(rows):
    # Only the pinned tunnel and the VM's boot processes may remain. Follow
    # sshd's ancestry instead of assuming a particular OpenSSH fork count.
    processes = {}
    for row in rows:
        pid, parent, state, comm, args = row.split(None, 4)
        if not state.startswith(b"Z"):
            processes[int(pid)] = (int(parent), comm, args)
    if 1 not in processes or processes[1][0] != 0:
        return False
    del processes[1]
    cats = [pid for pid, (_, command, args) in processes.items()
            if command == b"cat" and args == b"cat"]
    if len(cats) != 1:
        return False
    pid = processes.pop(cats[0])[0]
    if pid == 1:
        return False
    while pid != 1:
        if pid not in processes:
            return False
        pid, command, _ = processes.pop(pid)
        if command not in (b"sshd", b"sshd-session", b"sshd-auth"):
            return False
    return sorted(processes.values()) == [
        (0, b"ps", b"ps -eo pid=,ppid=,stat=,comm=,args="),
        (0, b"socat", b"socat - TCP:127.0.0.1:22,retry=20,interval=0.25"),
        (1, b"sleep", b"sleep infinity"),
    ]


def quiet_workspace():
    rows = output(RUNTIME, "exec", "grafton-" + name, "ps", "-eo",
                  "pid=,ppid=,stat=,comm=,args=", timeout=6).splitlines()
    return idle_tree(rows)


def reclaim(server, seconds):
    # Probe only after a quiet interval. An unknown process or a failed probe keeps the VM.
    with (folder / "lock").open("a") as guard, (folder / "activity").open("r") as lease:
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if time.time() - os.fstat(lease.fileno()).st_mtime < seconds:
                return False
            if inspect() != "running":
                return False
            if not quiet_workspace():
                return False
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, IndexError, ValueError, sp.SubprocessError):
            return False
        with server.activity_lock:
            if (
                server.active
                or time.monotonic() - server.last_use < seconds
                or time.time() - os.fstat(lease.fileno()).st_mtime < seconds
            ):
                return False
            server.closing = True
        save(folder / "idle", policy["generation"].encode())
        try:
            run(CLI, "stop", name, env=dict(os.environ, GRAFTON_LIFECYCLE="1"))
        except BaseException:
            (folder / "idle").unlink(missing_ok=True)
            raise
        return True


def manage():
    if (folder / "idle").exists():
        return
    if policy.get("restore"):
        ensure_runtime()
    state = inspect()
    if state != "running" and policy.get("restore"):
        run(CLI, "start", name, env=dict(os.environ, GRAFTON_LIFECYCLE="1"))
        state = inspect()
    require(state == "running", "Guest stopped")
    (folder / "sim-boot").unlink(missing_ok=True)
    path = folder / "gateway"
    path.unlink(missing_ok=True)
    with Gateway(str(path), Handler) as server:
        # Probe before the gateway receives any guest bytes. No on-demand fallback.
        server.versions = {}
        if policy.get("mac_tools"):
            for op in PROBES:
                try:
                    server.versions[op] = mac_result(op)
                except (ValueError, OSError, sp.SubprocessError):
                    print("Version unavailable:", op, file=sys.stderr)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        cmd = ssh(
            "-T",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "ServerAliveInterval=15",
            "-oEscapeChar=none",
            "-oServerAliveCountMax=3",
            "-R",
            "127.0.0.1:8766:" + str(path),
        )
        proc = sp.Popen(
            cmd + ["echo ready; exec cat >/dev/null"],
            env=dict(os.environ, GRAFTON_GATEWAY="1"),
            stdin=sp.PIPE,
            stdout=sp.PIPE,
        )

        def stop(*_):
            raise SystemExit(0)

        signal.signal(signal.SIGTERM, stop)
        ready = None
        try:
            require(proc.stdout.readline() == b"ready\n", "SSH forwarding failed")
            # A running launchd job can still be waiting for SSH. Publish readiness
            # only after the forward succeeds. A crash drops the lock automatically.
            ready = (folder / "service.plist").open("rb")
            fcntl.flock(ready, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if (folder / "notice").is_socket():
                with socket.socket(socket.AF_UNIX) as sock:
                    sock.connect(str(folder / "notice"))
                    sock.sendall(b"ready")
            seconds = policy.get("idle_seconds", 0)
            if seconds:
                with contextlib.closing(select.kqueue()) as events:
                    events.control(
                        [
                            select.kevent(
                                proc.pid,
                                filter=select.KQ_FILTER_PROC,
                                flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                                fflags=select.KQ_NOTE_EXIT,
                            )
                        ],
                        0,
                        0,
                    )
                    deadline = time.monotonic() + seconds
                    while not events.control(
                        None, 1, max(0, deadline - time.monotonic())
                    ):
                        if reclaim(server, seconds):
                            return
                        deadline = time.monotonic() + seconds
            else:
                proc.wait()
            raise ValueError("SSH disconnected")
        finally:
            if ready is not None:
                ready.close()
            stop_mac_calls()
            if policy.get("xcode") and server.mac_lock.acquire(timeout=8):
                server.mac_lock.release()
            if policy.get("sim_control") and (folder / "sim-boot").exists():
                try:
                    with server.mac_lock:
                        mac_result("shutdown")
                except (ValueError, KeyError, TypeError, sp.SubprocessError, OSError):
                    print(
                        "Check dedicated simulator shutdown manually",
                        file=sys.stderr,
                        flush=True,
                    )
            proc.terminate()
            proc.wait(timeout=5)
            server.shutdown()
            path.unlink(missing_ok=True)


DEVELOPER = "/Applications/Xcode.app/Contents/Developer"
SIMCTL = DEVELOPER + "/usr/bin/simctl"
PROBES = {
    "os": ("/usr/bin/sw_vers", "-productVersion"),
    "xcode": (DEVELOPER + "/usr/bin/xcodebuild", "-version"),
    "ios-sdk": ("/usr/bin/xcrun", "--sdk", "iphonesimulator", "--show-sdk-version"),
    "mac-sdk": ("/usr/bin/xcrun", "--sdk", "macosx", "--show-sdk-version"),
}


# One gateway per process. Stop accepting new calls before terminating a retiring grant.
mac_guard = threading.Lock()
mac_children = set()
mac_retired = False


def cancel_mac(proc):
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (PermissionError, ProcessLookupError):
            proc.kill()


def stop_mac_calls():
    global mac_retired
    with mac_guard:
        mac_retired = True
        for proc in mac_children:
            cancel_mac(proc)


@contextlib.contextmanager
def mac_child(*args, **kw):
    with mac_guard:
        require(
            not mac_retired or threading.current_thread() is threading.main_thread(),
            "Gateway retired",
        )
        proc = sp.Popen(*args, **kw)
        mac_children.add(proc)
    with proc:
        try:
            yield proc
        finally:
            with mac_guard:
                mac_children.remove(proc)
                cancel_mac(proc)


def mac_run(*args, cap=4096):
    # Fixed executables only. No shell, inherited cwd, project, credentials or stdin.
    env = {
        "HOME": str(Path.home()),
        "PATH": "/usr/bin:/bin",
        "DEVELOPER_DIR": DEVELOPER,
        "LC_ALL": "C",
    }
    deadline = time.monotonic() + 35
    with mac_child(
        args,
        cwd="/",
        env=env,
        stdin=sp.DEVNULL,
        stdout=sp.PIPE,
        stderr=sp.DEVNULL,
        start_new_session=True,
    ) as proc:
        data = bytearray()
        while True:
            left = deadline - time.monotonic()
            require(
                left > 0 and select.select([proc.stdout], [], [], left)[0],
                "Mac operation timed out",
            )
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                break
            require(len(data) + len(chunk) <= cap, "Mac result too large")
            data.extend(chunk)
        require(
            proc.wait(timeout=max(0, deadline - time.monotonic())) == 0,
            "Mac operation failed",
        )
        return bytes(data)


def sim_info(device, dedicated=False):
    require(
        re.fullmatch(r"[0-9A-F]{8}(?:-[0-9A-F]{4}){3}-[0-9A-F]{12}", device),
        "Expected a simulator UUID",
    )
    devices = json.loads(mac_run(SIMCTL, "list", "devices", "-j", cap=4194304))[
        "devices"
    ]
    for runtime, entries in devices.items():
        if not re.fullmatch(
            r"com\.apple\.CoreSimulator\.SimRuntime\.iOS-[0-9-]+", runtime
        ):
            continue
        for entry in entries:
            if entry["udid"] == device and entry.get("isAvailable") is True:
                if dedicated:
                    require(
                        entry.get("name", "").startswith("Grafton-"),
                        "Use a dedicated simulator named Grafton-…",
                    )
                state = entry["state"]
                require(
                    state
                    in ("Booted", "Shutdown", "Booting", "Shutting Down", "Creating"),
                    "Unexpected device state",
                )
                return {
                    "devices": {
                        runtime: [
                            {
                                "udid": device,
                                "name": "assigned",
                                "state": state,
                                "isAvailable": True,
                            }
                        ]
                    }
                }
    raise ValueError("Assigned iOS Simulator unavailable")


def native_tools():
    exe = Path(CLI)
    return (
        exe.parent / ".build"
        if (exe.parent / "Makefile").is_file()
        and (exe.parent / "native/host.m").is_file()
        else exe.parent.parent / "libexec/grafton"
    )


def native_helper():
    tool = native_tools() / "grafton-vz"
    require(
        tool.is_file() and os.access(tool, os.X_OK),
        "Build and install the native VM helper",
    )
    return str(tool)


STORE_CONFIG = ROOT / ".mac-storage.json"
STORE_PIN = ROOT / ".mac-storage.pin"


def durable_save(path, data):
    # Store selection is infrequent. Sync only these records, never every request.
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".grafton-record-", delete=False) as tmp:
        try:
            tmp.write(data)
            tmp.flush()
            fcntl.fcntl(tmp, fcntl.F_FULLFSYNC)
            os.replace(tmp.name, path)
            parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.fcntl(parent, fcntl.F_FULLFSYNC)
            finally:
                os.close(parent)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def store_record(path):
    st = path.lstat()
    require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == os.getuid()
            and not st.st_mode & 0o077 and 0 < st.st_size < 8192,
            "Invalid native store record")
    return path.read_bytes()


def store_settings(path):
    require(path.is_absolute() and path.resolve(strict=True) == path and not path.is_mount(),
            "Choose an existing private subdirectory on the mounted volume")
    st = path.stat()
    require(stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077,
            "Native store must be a private directory (mode 700)")
    marker = store_record(path / ".grafton-store").decode("ascii")
    require(re.fullmatch("[0-9a-f]{64}", marker), "Invalid native store marker")
    volume = output(native_helper(), "storage", path).decode("ascii").strip()
    require(re.fullmatch("[0-9a-f-]{36}", volume), "Update the native storage helper")
    return dict(path=str(path), id=marker, volume=volume, inode=st.st_ino)


def mac_storage():
    if not os.path.lexists(STORE_CONFIG):
        require(not os.path.lexists(STORE_PIN),
                "Native store config missing. Run mac storage with the original directory.")
        return ROOT
    raw = store_record(STORE_CONFIG)
    require(os.path.lexists(STORE_PIN) and store_record(STORE_PIN) == raw,
            "Verify the original storage directory with mac storage DIRECTORY")
    settings = json.loads(raw)
    path = Path(settings["path"])
    require(store_settings(path) == settings, "Native storage unavailable or replaced")
    return path


def configure_storage(directory):
    # Select once. Restore a missing record only against the original store.
    path = Path(directory).absolute()
    require(path.resolve(strict=True) == path and path != ROOT and not path.is_mount(),
            "Use a real subdirectory on the mounted volume")
    records = [store_record(file) for file in (STORE_CONFIG, STORE_PIN)
               if os.path.lexists(file)]
    if records:
        require(len(records) == 1 or records[0] != records[1], "Native storage already configured")
        settings = store_settings(path)
        # Upgrade the original path + marker record, including an interrupted upgrade.
        legacy = dict(path=str(path), id=settings["id"])
        for raw in records:
            require(json.loads(raw) in (legacy, settings), "Original native store not found")
    else:
        old = ROOT / ".templates"
        require(not old.is_symlink() and (not old.exists() or not any(old.iterdir())),
                "Existing templates require explicit migration")
        st = path.stat()
        require(path.is_dir() and st.st_uid == os.getuid() and not st.st_mode & 0o077,
                "Choose a private directory (mode 700)")
        marker = path / ".grafton-store"
        require(all(item == marker or (
            item.name.startswith(".grafton-record-") and stat.S_ISREG(item.lstat().st_mode)
            and item.lstat().st_uid == os.getuid()
        ) for item in path.iterdir()), "Choose an empty directory")
        if not os.path.lexists(marker):
            output(native_helper(), "storage", path)
            durable_save(marker, os.urandom(32).hex().encode())
        settings = store_settings(path)
    data = json.dumps(settings, sort_keys=True).encode()
    durable_save(STORE_PIN, data)
    durable_save(STORE_CONFIG, data)


@contextlib.contextmanager
def native_lock(*, shared=False, reserve=False):
    # Wait for startup admission before taking the native reservation. A queued
    # Mac job must not consume capacity already promised to a Linux fork batch.
    with (ROOT / ".xcode.lock").open("a") as lock:
        with contextlib.ExitStack() as scope:
            if reserve:
                guard = scope.enter_context((Path.home() / ".grafton-admission.lock").open("a"))
                fcntl.flock(guard, fcntl.LOCK_EX)
            try:
                fcntl.flock(lock, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("Another native operation is active") from None
            if reserve:
                admit_mac()
        yield lock


def storage_report(store):
    report = dict(path=str(store), free_bytes=shutil.disk_usage(store).free,
                  busy=False, orphan_count=None, orphan_logical_bytes=None)
    # Only report, never delete. Live helpers retain the same lock if the manager exits.
    with (ROOT / ".xcode.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            report["busy"] = True
            return report
        templates = store / ".templates"
        require(not templates.is_symlink(), "Invalid template root")
        count = size = 0
        for root, prefix in [*((area, ".job-") for area in {ROOT, store}),
                             (ROOT, ".media-"), (templates, ".fork-"),
                             (templates, ".setup-"), (templates, ".install-")]:
            for entry in root.glob(prefix + "*"):
                st = entry.lstat()
                if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
                    continue
                count += 1
                child = entry / "child" if root == templates else entry
                if child.is_symlink() or not child.is_dir():
                    continue
                for item in ("disk", "nvram", "hardware", "identity"):
                    try:
                        info = (child / item).lstat()
                    except FileNotFoundError:
                        continue
                    if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid():
                        size += info.st_size
        report.update(orphan_count=count, orphan_logical_bytes=size)
    return report


def template_dir(label, store=None):
    require(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", label), "Invalid template name"
    )
    return (store or mac_storage()) / ".templates" / label


def validate_template(label, store=None):
    path = template_dir(label, store)
    require(not path.parent.is_symlink(), "Invalid template root")
    require(path.is_dir() and not path.is_symlink(),
            "Native template missing. Use grafton mac install and setup")
    for item in [path, *(path / n for n in ("disk", "nvram", "hardware", "identity"))]:
        st = item.lstat()
        require(
            st.st_uid == os.getuid()
            and not st.st_mode & 0o077
            and (item == path or stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size > 0),
            "Incomplete or insecure template",
        )
    return path


def template_binding(path):
    # The store marker and identity bytes stay local. Replacing a template or
    # finishing a new setup requires explicit reauthorization.
    identity = path / "identity"
    require(identity.lstat().st_size <= 65536, "Oversized native identity")
    pin = (store_record(STORE_PIN) if path.parent.parent != ROOT else
           output(native_helper(), "storage", ROOT) + str(ROOT.lstat().st_ino).encode())
    files = [path / name for name in ("disk", "nvram", "hardware", "identity")]
    metadata = [(s.st_ino, s.st_size, s.st_mtime_ns) for s in map(Path.lstat, files)]
    return hashlib.sha256(pin + identity.read_bytes() + json.dumps(metadata).encode()).hexdigest()


def xcode_config(a):
    if not a.xcode_template:
        require(
            not (a.xcode_project or a.xcode_scheme or a.xcode_only),
            "Supply --xcode-template",
        )
        return None
    require(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", a.xcode_template),
        "Expected a local template",
    )
    require(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._ -]*\.(?:xcodeproj|xcworkspace)", a.xcode_project or "")
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._ -]*", a.xcode_scheme or ""),
        "Specify a root .xcodeproj or .xcworkspace and scheme",
    )
    require(
        not a.xcode_only or re.fullmatch(r"[A-Za-z0-9_./]+", a.xcode_only),
        "Invalid test selector",
    )
    native_helper()
    with native_lock(shared=True):
        binding = template_binding(validate_template(a.xcode_template))
    require(
        all(
            len(v.encode()) < 256
            for v in (a.xcode_project, a.xcode_scheme, a.xcode_only or "")
        ),
        "Xcode argument too long",
    )
    return dict(
        backend="native",
        template=a.xcode_template,
        binding=binding,
        project=a.xcode_project,
        scheme=a.xcode_scheme,
        only=a.xcode_only or "",
    )


def bounded_copy(proc, dst, cap, seconds):
    end = time.monotonic() + seconds
    while True:
        left = end - time.monotonic()
        require(
            left > 0 and select.select([proc.stdout], [], [], left)[0], "Job timed out"
        )
        chunk = os.read(proc.stdout.fileno(), 65536)
        if not chunk:
            break
        require(dst.tell() + len(chunk) <= cap, "Transfer limit exceeded")
        dst.write(chunk)
    return proc.wait(timeout=max(0, end - time.monotonic()))


def receive_archive(src, archive):
    marker = b"GRAFTON_ARCHIVE_COMPLETE"
    status = bounded_copy(src, archive, 2 * 1024**3 + len(marker), 180)
    require(status != 75, "Finish the active agent or session before forking")
    require(status == 0, "Source transfer failed. Stop writers and check file access.")
    length = archive.tell() - len(marker)
    require(length > 0 and length % 512 == 0, "Incomplete source archive")
    archive.seek(length)
    require(archive.read() == marker, "Missing source archive footer")
    archive.truncate(length)
    archive.seek(length)


def running_resources():
    # Charge all running Apple Container VMs, including other local tools.
    rows = json.loads(output(RUNTIME, "list", "--format", "json"))
    return [vm["configuration"]["resources"] for vm in rows]


def check_pressure():
    probe = sp.run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
                   capture_output=True, timeout=4)
    if not probe.returncode and probe.stdout.strip().isdigit():
        require(int(probe.stdout) < 4,
                "Host memory pressure is critical. Stop unused VMs or models first.")


def admit_mac():
    check_pressure()
    active = running_resources()
    cpu = int(os.environ.get("GRAFTON_CPUS", os.cpu_count()))
    ram = int(output("/usr/sbin/sysctl", "-n", "hw.memsize")) // 1048576
    memory = int(os.environ.get("GRAFTON_MIB", ram // 2))
    require(sum(vm["cpus"] for vm in active) + 4 <= cpu and
            sum(vm["memoryInBytes"] for vm in active) + (12 << 30) <= memory << 20,
            "Insufficient capacity for a 4 CPU, 12 GiB Mac guest")


def xcode_job(action):
    cfg = policy["xcode"]
    require(
        action in ("build", "test", "build-for-testing") and cfg, "Invalid Xcode action"
    )
    require(inspect() == "running", "Source VM not running")
    require(
        cfg.get("backend") == "native",
        "Reconfigure this workspace with a native template",
    )
    helper = native_helper()
    with (
        native_lock(reserve=True) as lock,
        tempfile.TemporaryFile(dir=folder) as archive,
        tempfile.TemporaryFile(dir=folder) as log,
    ):
        template = validate_template(cfg["template"])
        require(cfg.get("binding") == template_binding(template),
                "Native store or template changed. Reconfigure the Xcode grant.")
        store = template.parent.parent
        require(
            shutil.disk_usage(store).free >= 12 * 1024**3
            and shutil.disk_usage(folder).free >= 3 * 1024**3,
            "Insufficient free space for Xcode",
        )
        # The host transports opaque bytes. Only the isolated Mac extracts this archive.
        stream = """idx=$(mktemp); rm "$idx"; trap 'rm -f "$idx"' EXIT
export GIT_INDEX_FILE="$idx"
git read-tree HEAD
git add -A
git ls-files -z | tar -cf - --null --no-recursion -T -
printf GRAFTON_ARCHIVE_COMPLETE"""
        with mac_child(
            guest("bash", "-eo", "pipefail", "-c", stream),
            stdin=sp.DEVNULL,
            stdout=sp.PIPE,
            stderr=sp.DEVNULL,
            start_new_session=True,
        ) as src:
            receive_archive(src, archive)
        archive.seek(0)
        with tempfile.TemporaryDirectory(dir=store, prefix=".job-") as job:
            args = [
                helper,
                "job",
                str(template),
                job,
                action,
                cfg["project"],
                cfg["scheme"],
                cfg["only"],
            ]
            with mac_child(
                args,
                pass_fds=(lock.fileno(),),
                stdin=archive,
                stdout=sp.PIPE,
                stderr=sp.DEVNULL,
                env={"HOME": str(Path.home()), "PATH": "/usr/bin:/bin"},
                start_new_session=True,
            ) as proc:
                status = bounded_copy(proc, log, 8 * 1024**2, 5600)
            require(status in (0, 1), "Native VM startup or transport failed")
            log.seek(0)
            return status, log.read()


XCODE_ACTIONS = ("build", "test", "build-for-testing")


def mac_allowed(op):
    if op in XCODE_ACTIONS:
        return bool(policy.get("xcode"))
    if op in PROBES:
        return policy.get("mac_tools", False)
    if not policy.get("simulator"):
        return False
    return bool(
        {
            "devices": True,
            "boot": policy.get("sim_control"),
            "shutdown": policy.get("sim_control"),
            "screen": policy.get("sim_screen"),
        }.get(op)
    )


def mac_result(op):
    require(mac_allowed(op), "Denied")
    if op in PROBES:
        data = mac_run(*PROBES[op])
        pattern = (
            rb"Xcode [0-9.]+\nBuild version [a-zA-Z0-9]+\n?"
            if op == "xcode"
            else rb"[0-9.]+\n?"
        )
        require(re.fullmatch(pattern, data), "Unexpected version")
        return data, "text/plain"
    device = policy["simulator"]
    info = sim_info(device, op != "devices")
    state = next(iter(info["devices"].values()))[0]["state"]
    if op == "devices":
        return json.dumps(info).encode() + b"\n", "application/json"
    if op == "screen":
        require(state == "Booted", "Device not booted")
        data = mac_run(
            SIMCTL, "io", device, "screenshot", "--type=png", "-", cap=16777216
        )
        require(data.startswith(b"\x89PNG\r\n\x1a\n"), "Invalid screenshot")
        return data, "image/png"
    marker = folder / "sim-boot"
    if op == "boot":
        require(state == "Shutdown", "Expected a stopped simulator")
        mac_run(SIMCTL, "boot", device)
        save(marker, device.encode())
    elif op == "shutdown":
        require(
            marker.is_file() and marker.read_text() == device,
            "Not booted by this service",
        )
        if state != "Shutdown":
            mac_run(SIMCTL, "shutdown", device)
        marker.unlink()
    else:
        raise ValueError("Denied")
    return b"", "text/plain"


def install_tools():
    run(
        *guest(
            "sh",
            "-ec",
            """target=/usr/local/bin/grafton-tools
if test -x "$target" && test "$(cat "$target.sha256" 2>/dev/null || :)" = "$1"; then
    cat >/dev/null
    exit 0
fi
tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT
cc -O3 -Wall -Wextra -Werror -fstack-protector-strong -x c - -lcurl -ljson-c -o "$tmp"
sudo install -m 755 "$tmp" "$target"
printf '%s' "$1" | sudo tee "$target.sha256" >/dev/null""",
            "install", hashlib.sha256(globals()["TOOLS_CLIENT"]).hexdigest(),
        ),
        input=globals()["TOOLS_CLIENT"],
        timeout=25,
        stdout=sp.DEVNULL,
        stderr=sp.DEVNULL,
    )


def install_mac_client():
    if policy.get("mac_tools") or policy.get("simulator") or policy.get("xcode"):
        run(
            *guest(
                "sh",
                "-ec",
                """target=/usr/local/bin/grafton-mac
if test -x "$target" && test "$(cat "$target.sha256" 2>/dev/null || :)" = "$1"; then
    cat >/dev/null
else
tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT
cc -O2 -Wall -Wextra -Werror -x c - -lcurl -o "$tmp"
sudo install -m 755 "$tmp" "$target"
printf '%s' "$1" | sudo tee "$target.sha256" >/dev/null
fi
for cmd in xcrun simctl xcodebuild sw_vers; do
    path=/usr/local/bin/$cmd
    if [ "$(readlink "$path" || :)" != grafton-mac ]; then sudo ln -s grafton-mac "$path"; fi
done""",
                "install", hashlib.sha256(globals()["MAC_CLIENT"]).hexdigest(),
            ),
            input=globals()["MAC_CLIENT"],
            timeout=25,
            stdout=sp.DEVNULL,
            stderr=sp.DEVNULL,
        )


def gpu_capacity():
    path = ROOT / ".gpu-capacity"
    slots = int(path.read_text()) if path.exists() else 2
    require(1 <= slots <= 24, "Invalid host GPU capacity")
    return slots


def set_gpu_capacity(slots):
    require(1 <= slots <= 24, "Use 1 to 24 GPU slots")
    with (ROOT / ".gpu-config.lock").open("a") as lock, contextlib.ExitStack() as held:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for i in range(slots, gpu_capacity()):
            slot = held.enter_context((ROOT / f".gpu-{i}").open("a"))
            try:
                fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("Cannot retire a busy GPU slot") from None
        save(ROOT / ".gpu-capacity", str(slots).encode())


class Gateway(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 32
    slots = threading.BoundedSemaphore(24)

    def __init__(self, *args):
        super().__init__(*args)
        self.activity_lock = threading.Lock()
        self.active = 0
        self.closing = False
        self.last_use = time.monotonic()
        self.inference = threading.BoundedSemaphore(
            policy.get("gpu_slots", 2) if policy.get("port") else 2
        )
        self.cache_scope = os.urandom(32).hex()
        self.audit_lock = threading.Lock()
        self.budget_lock = threading.Lock()
        self.mac_lock = threading.Lock()
        self.mac_change_after = 0
        self.mac_tokens = 6
        self.mac_time = time.monotonic()

    def reserve(self, cleanup, tokens):
        # Independent open descriptions release automatically on process death.
        with (ROOT / ".gpu-config.lock").open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_SH)
            for i in range(gpu_capacity()):
                slot = (ROOT / f".gpu-{i}").open("a")
                try:
                    fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    slot.close()
                    continue
                cleanup.callback(slot.close)
                break
            else:
                return False
        limit = policy.get("gpu_tokens_per_minute", 0)
        if limit:
            with self.budget_lock:
                path = folder / "gpu.json"
                minute = int(time.time() // 60)
                previous, used = (
                    json.loads(path.read_text()) if path.exists() else (minute, 0)
                )
                total = (used if previous >= minute else 0) + tokens
                if total > limit:
                    return False
                save(path, json.dumps([max(previous, minute), total]).encode())
        return True

    def process_request(self, request, address):
        if not self.slots.acquire(False):
            self.shutdown_request(request)
            return
        with self.activity_lock:
            if self.closing:
                self.slots.release()
                self.shutdown_request(request)
                return
            self.active += 1
        super().process_request(request, address)

    def process_request_thread(self, *args):
        try:
            super().process_request_thread(*args)
        finally:
            with self.activity_lock:
                self.active -= 1
                self.last_use = time.monotonic()
            self.slots.release()


def permitted_tool(tool, cloud):
    if not isinstance(tool, dict):
        return False
    if tool.get("type") == "function":
        return True
    if not cloud:
        return False
    if tool.get("type") == "custom":
        return tool.get("name") == "apply_patch"
    children = tool.get("tools")
    return (
        tool.get("type") == "namespace"
        and isinstance(children, list)
        and 0 < len(children) <= 128
        and all(permitted_tool(t, False) for t in children)
    )


def reject_external_references(obj):
    # Only approved client-side function definitions reach this point. JSON
    # Schema property names in their parameters are not provider input items.
    pending = [{k: v for k, v in obj.items() if k != "tools"}]
    for tool in obj.get("tools", []):
        for fn in tool.get("tools", []) if tool.get("type") == "namespace" else [tool]:
            pending.append({k: v for k, v in fn.items()
                            if k != "parameters" or fn.get("type") != "function"})
    while pending:
        item = pending.pop()
        if isinstance(item, list):
            pending.extend(item)
        if isinstance(item, dict):
            require(
                not (
                    {
                        "file_id",
                        "file_url",
                        "image_url",
                        "audio_url",
                        "vector_store_ids",
                        "container_id",
                    }
                    & item.keys()
                )
                and item.get("type")
                not in ("item_reference", "input_file", "input_image", "input_audio"),
                "External reference denied",
            )
            pending.extend(item.values())


def audit_target(path, method):
    # Log only known operations and operator-approved identifiers, never raw URLs.
    if method == "CONNECT":
        host = path.rpartition(":")[0].lower()
        return host if host in policy["allow"] else "ungranted-host"
    if path in ("/v1/models", "/v1/responses", "/v1/chat/completions"):
        return path
    if path.startswith("/files/"):
        return path if path[7:] in policy["files"] else "ungranted-file"
    if path.startswith("/mac/v1/") and mac_allowed(path[8:]):
        return path
    return "other"


class Handler(http.server.BaseHTTPRequestHandler):
    timeout = 20
    def setup(self):
        # CONNECT hands off to the raw socket, so never read ahead on proxy grants.
        self.rbufsize = 0 if policy.get("allow") else -1
        super().setup()

    def log_request(self, code="-", size="-"):
        method = getattr(self, "command", None)
        if method not in ("GET", "POST", "CONNECT"):
            method = "other"
        entry = json.dumps(dict(time=int(time.time()), method=method, status=int(code),
                                target=audit_target(getattr(self, "path", ""), method)))
        audit = folder / "access.jsonl"
        with self.server.audit_lock:
            if audit.exists() and audit.stat().st_size >= 2 * 1024**2:
                audit.replace(folder / "access.previous.jsonl")
            with audit.open("a") as stream:
                stream.write(entry + "\n")

    def log_message(self, *args):
        pass

    def reply(self, code, data, kind="application/json"):
        self.send_response(code)
        self.send_header("Connection", "close")
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_CONNECT(self):
        host, sep, port = self.path.rpartition(":")
        if not sep or port != "443" or host.lower() not in policy["allow"]:
            return self.send_error(403)
        try:
            addresses = socket.getaddrinfo(
                host, 443, socket.AF_INET, socket.SOCK_STREAM
            )
            for entry in addresses:
                addr = ipaddress.ip_address(entry[4][0])
                require(addr.is_global and not addr.is_multicast, "Destination denied")
            with socket.socket(socket.AF_INET) as remote:
                remote.settimeout(10)
                remote.connect(addresses[0][4])
                self.tunneled = True
                self.log_request(200)
                self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                with selectors.DefaultSelector() as sel:
                    sel.register(self.connection, selectors.EVENT_READ, remote)
                    sel.register(remote, selectors.EVENT_READ, self.connection)
                    until = time.monotonic() + 600
                    while time.monotonic() < until:
                        events = sel.select(45)
                        if not events:
                            return
                        for key, _ in events:
                            data = key.fileobj.recv(65536)
                            if not data:
                                return
                            key.data.sendall(data)
        except ValueError:
            self.send_error(403)
        except OSError:
            if not getattr(self, "tunneled", False):
                self.send_error(502)
            self.close_connection = True

    def throttled(self, seconds):
        self.send_response(429)
        if seconds:
            self.send_header("Retry-After", str(seconds))
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def from_browser(self):
        return any(k.lower().startswith("sec-fetch-") or k.lower() in ("origin", "referer")
                   for k in self.headers)

    def do_GET(self):
        if self.from_browser():
            return self.send_error(403)
        if self.path == "/v1/models" and policy.get("model"):
            return self.reply(
                200,
                json.dumps(
                    {
                        "object": "list",
                        "data": [{"id": policy["model"], "object": "model"}],
                    }
                ).encode(),
            )
        if self.path.startswith("/files/") and self.path[7:] in policy["files"]:
            return self.reply(
                200,
                (folder / ("grant-" + self.path[7:])).read_bytes(),
                "application/octet-stream",
            )
        self.send_error(403)

    def mac_request(self):
        self.close_connection = True
        op = self.path[len("/mac/v1/") :]
        if (
            self.headers.get_all("X-Grafton-Mac") != ["1"]
            or self.headers.get_all("Host")
            not in (["127.0.0.1:8766"], ["localhost:8766"])
            or any(
                key in self.headers
                for key in ("Origin", "Referer", "Sec-Fetch-Site", "Expect")
            )
            or self.headers.get_all("Content-Length") != ["0"]
            or "Transfer-Encoding" in self.headers
            or not mac_allowed(op)
        ):
            return self.send_error(403)
        # The snapshot is populated before serving requests and is immutable
        # for this gateway's lifetime. A build can read it in parallel without
        # taking the lock or spending the budget for live Mac processes.
        if op in PROBES:
            saved = self.server.versions.get(op)
            if saved is None:
                return self.send_error(502)
            return self.reply(200, *saved)
        if not self.server.mac_lock.acquire(False):
            return self.send_error(429)
        try:
            now = time.monotonic()
            self.server.mac_tokens = min(
                6, self.server.mac_tokens + (now - self.server.mac_time) * 2
            )
            self.server.mac_time = now
            if self.server.mac_tokens < 1:
                return self.send_error(429)
            self.server.mac_tokens -= 1
            try:
                if op in ("boot", "shutdown"):
                    if now < self.server.mac_change_after:
                        return self.send_error(429)
                    self.server.mac_change_after = now + 5
                if op in XCODE_ACTIONS:
                    status, data = xcode_job(op)
                    return self.reply(422 if status else 200, data, "text/plain")
                with (ROOT / ".mac-broker.lock").open("a") as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        return self.send_error(429)
                    data, kind = mac_result(op)
            except (ValueError, KeyError, TypeError, sp.SubprocessError, OSError) as e:
                print(
                    type(e).__name__,
                    getattr(e, "errno", None),
                    getattr(e, "returncode", None),
                    file=sys.stderr,
                )
                print(
                    int(time.time()),
                    "Mac operation failed:",
                    op,
                    file=sys.stderr,
                    flush=True,
                )
                return self.send_error(502)
        finally:
            self.server.mac_lock.release()
        print(
            int(time.time()),
            "Mac operation completed:",
            op,
            file=sys.stderr,
            flush=True,
        )
        self.reply(200, data, kind)

    def do_POST(self):
        if self.from_browser():
            return self.send_error(403)
        if self.path.startswith("/mac/v1/"):
            return self.mac_request()
        cloud = self.path == "/v1/responses" and policy.get("keychain")
        local = self.path == "/v1/chat/completions" and policy.get("port")
        if not (cloud or local):
            return self.send_error(403)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            require(
                0 < size <= 4194304 and "Transfer-Encoding" not in self.headers,
                "Invalid length",
            )
            body = bytearray()
            while len(body) < size:
                part = self.rfile.read(size - len(body))
                if not part:
                    return
                body.extend(part)
            obj = json.loads(body)
            require(
                isinstance(obj, dict) and obj.get("model") == policy["model"],
                "Wrong model",
            )
            tools = obj.get("tools", [])
            require(
                isinstance(tools, list)
                and len(tools) <= 128
                and all(permitted_tool(t, cloud) for t in tools),
                "Only function tools permitted",
            )
            common = {
                "model",
                "stream",
                "tools",
                "tool_choice",
                "parallel_tool_calls",
                "temperature",
                "top_p",
            }
            if cloud:
                # Never grant access to other files or state associated with the operator's account.
                require(isinstance(obj.get("input"), (list, str)), "Missing input")
                reject_external_references(obj)
                fields = common | {
                    "instructions",
                    "input",
                    "reasoning",
                    "include",
                    "text",
                    "max_output_tokens",
                }
            else:
                fields = common | {"messages", "max_tokens", "stream_options", "stop"}
                messages = obj.get("messages")
                require(
                    isinstance(messages, list) and 1 <= len(messages) <= 1024,
                    "Expected messages",
                )
                for m in messages:
                    require(
                        isinstance(m, dict)
                        and m.get("role") in ("system", "user", "assistant", "tool")
                        and (
                            m.get("content") is None
                            or isinstance(m.get("content"), str)
                        )
                        and not (
                            set(m)
                            - {
                                "role",
                                "content",
                                "tool_calls",
                                "tool_call_id",
                                "name",
                                "reasoning_content",
                            }
                        ),
                        "Text messages only",
                    )
            request = {k: v for k, v in obj.items() if k in fields}
            limit = "max_output_tokens" if cloud else "max_tokens"
            request.setdefault(limit, 4096)
            require(
                type(request[limit]) is int and 1 <= request[limit] <= 16384,
                "Invalid token budget",
            )
            headers = {"Content-Type": "application/json"}
            if cloud:
                request["store"] = False
                headers["Authorization"] = (
                    "Bearer "
                    + output(
                        "/usr/bin/security",
                        "find-generic-password",
                        "-s",
                        policy["keychain"],
                        "-w",
                        stderr=sp.DEVNULL,
                    )
                    .decode()
                    .strip()
                )
                upstream = http.client.HTTPSConnection("api.openai.com", timeout=180)
            else:
                upstream = http.client.HTTPConnection(
                    "127.0.0.1", policy["port"], timeout=180
                )
        except (TypeError, ValueError, RecursionError, sp.SubprocessError):
            return self.send_error(403)
        # Bound outstanding inference per workspace independently of file and network requests.
        if not self.server.inference.acquire(False):
            upstream.close()
            return self.throttled(1 if policy.get("gpu_slots", 2) else 0)
        with contextlib.ExitStack() as cleanup:
            cleanup.callback(self.server.inference.release)
            cleanup.callback(upstream.close)
            if local and not self.server.reserve(cleanup, request[limit]):
                budget = policy.get("gpu_tokens_per_minute", 0)
                return self.throttled(0 if budget and request[limit] > budget else 1)
            sent = False
            try:
                if local and policy.get("managed_model"):
                    check_model_peer(upstream)
                    key = ROOT / f"dev.grafton.mlx.{policy['port']}.key"
                    if key.exists():
                        scope = self.server.cache_scope
                        headers["X-Grafton-Scope"] = scope
                        headers["X-Grafton-MAC"] = hmac.digest(
                            key.read_bytes(), scope.encode(), "sha256"
                        ).hex()
                upstream.request("POST", self.path, json.dumps(request), headers)
                response = upstream.getresponse()
                if response.status != 200:
                    # Do not forward provider bodies, account metadata, or redirects.
                    code = response.status
                    if cloud and code in (400, 401, 403, 404, 408, 409, 413, 422, 429, 500, 502, 503, 504):
                        return self.reply(code, json.dumps({"error": {
                            "message": f"Cloud provider returned HTTP {code}",
                            "code": f"upstream_{code}"}}).encode())
                    return self.send_error(502)
                sse = response.headers.get_content_type() == "text/event-stream"
                self.send_response(200)
                self.send_header(
                    "Content-Type", "text/event-stream" if sse else "application/json"
                )
                self.send_header("Connection", "close")
                self.end_headers()
                sent = True
                while data := response.read1(65536):
                    self.wfile.write(data)
            except (OSError, ValueError, sp.SubprocessError, http.client.HTTPException):
                if not sent:
                    self.send_error(502)


def bind_port(number, owner):
    # A browser origin can retain service workers after a tunnel closes. Never
    # silently assign it to another guest, even after the first VM is deleted.
    with (ROOT / ".ports.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = ROOT / (".origin-" + str(number))
        if path.exists():
            require(
                path.read_text() == owner
                or (owner == "inference" and path.read_text().startswith("node-")),
                "Loopback port reserved. Choose a different local port.",
            )
        elif owner == "inference":
            save(path, owner.encode())
        else:
            require(
                not (ROOT / f"dev.grafton.mlx.{number}.plist").exists(),
                "Port belongs to a model",
            )
            for cfg in ROOT.glob("*/policy.json"):
                require(
                    load_policy(cfg).get("port") != number, "Port granted for inference"
                )
            save(path, owner.encode())


@functools.lru_cache(maxsize=1)
def peer_checker():
    import ctypes
    library = native_tools() / "grafton-peer.dylib"
    if not library.exists():
        return None
    check = ctypes.CDLL(str(library)).peer_matches
    check.argtypes = [ctypes.c_int] * 3
    check.restype = ctypes.c_int
    return check


def check_model_peer(upstream):
    # Authorize the accepted TCP connection before sending any prompt bytes.
    number = policy["port"]
    service = target() + f"/dev.grafton.mlx.{number}"
    upstream.connect()
    info = output("/bin/launchctl", "print", service, timeout=4, stderr=sp.DEVNULL)
    pid = re.search(rb"(?m)^\s*pid = ([0-9]+)$", info)
    require(pid, "Model service offline")
    fd = upstream.sock.fileno()
    check = peer_checker()
    if check is not None:
        require(check(int(pid[1]), fd, number) == 1, "Unexpected model peer")
        return
    verified = output(
        CLI, "_peer", pid[1].decode(), str(fd), str(number),
        pass_fds=(fd,), timeout=4, stderr=sp.DEVNULL,
    )
    require(verified == b"verified\n", "Unexpected model peer")


def port(value):
    n = int(value)
    require(1 <= n <= 65535, "Invalid port")
    return n


def provision_policy(a):
    require(not (a.port and a.keychain), "Choose one model backend per workspace")
    require(
        bool(a.port or a.keychain) == bool(a.model),
        "Supply --model and either --port or --keychain",
    )
    hosts = sorted({h.lower() for h in a.allow})
    for host in hosts:
        require(
            re.fullmatch(r"[a-z0-9][a-z0-9.-]*\.[a-z]{2,63}", host)
            and len(host) <= 253,
            "Use exact DNS names",
        )
    require(0 <= a.idle_seconds <= 604800, "Choose 0–604800 idle seconds")
    require(
        0 <= a.gpu_slots <= 24 and 0 <= a.gpu_tokens_per_minute <= 100000000,
        "Invalid GPU quota",
    )
    require(
        a.port or (a.gpu_slots == 2 and not a.gpu_tokens_per_minute),
        "GPU quotas require a local model",
    )
    require(
        a.simulator or not (a.sim_control or a.sim_screen),
        "Simulator permissions require --simulator UUID",
    )
    if a.simulator is not None:
        a.simulator = a.simulator.upper()
        require(not a.restore, "Simulator access cannot be restored automatically")
        sim_info(a.simulator, a.sim_control or a.sim_screen)
    if a.port:
        bind_port(a.port, "inference")
    policy.update(
        managed_model=bool(
            a.port and (ROOT / f"dev.grafton.mlx.{a.port}.plist").is_file()
        ),
        xcode=xcode_config(a),
        simulator=a.simulator,
        sim_control=a.sim_control,
        sim_screen=a.sim_screen,
        mac_tools=a.mac_tools,
        idle_seconds=a.idle_seconds,
        gpu_slots=a.gpu_slots,
        gpu_tokens_per_minute=a.gpu_tokens_per_minute,
        restore=a.restore,
        allow=hosts,
        model=a.model,
        port=a.port,
        keychain=a.keychain,
        files=[],
    )
    snapshots = {}
    for spec in a.grant:
        key, sep, path = spec.partition("=")
        require(
            sep
            and validate(key)
            and key not in policy["files"]
            and len(policy["files"]) < 16,
            "Invalid grant",
        )
        with os.fdopen(
            os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
        ) as f:
            require(stat.S_ISREG(os.fstat(f.fileno()).st_mode), "Regular files only")
            data = f.read(4194305)
            require(len(data) <= 4194304, "Grant too large")
            snapshots[key] = data
        policy["files"].append(key)
    with (ROOT / ".mac-policy.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if a.simulator:
            for other in ROOT.glob("*/policy.json"):
                if other.parent != folder:
                    require(
                        load_policy(other).get("simulator") != a.simulator,
                        "Simulator already assigned to another workspace",
                    )
        if CMD == "configure":
            previous = load_policy(folder / "policy.json")
            unload(previous)
        for key, data in snapshots.items():
            save(folder / ("grant-" + key), data)
        writer = durable_save if pending(policy) else save
        writer(folder / "policy.json", json.dumps(policy).encode())


def agent(a):
    task = " ".join(a.task)
    require(task, "Supply a task")
    if a.provider == "codex":
        require(
            policy.get("keychain"),
            "Codex needs --keychain SERVICE and --model ID at creation",
        )
        argv = [
            "codex",
            "exec",
            "--sandbox",
            "danger-full-access",
            "-c",
            'web_search="disabled"',
            "-c",
            'approval_policy="never"',
            "-c",
            'model_provider="grafton"',
            "-c",
            'model_providers.grafton={name="Grafton",base_url="http://127.0.0.1:8766/v1",wire_api="responses",requires_openai_auth=false}',
            "-m",
            policy["model"],
            "--",
            task,
        ]
    else:
        require(
            policy.get("port"),
            "Local provider needs --port PORT --model ID at creation",
        )
        if policy.get("xcode"):
            task = (
                "Use only standalone xcodebuild build, xcodebuild build-for-testing or xcodebuild test for isolated iOS jobs. Scheme and destination are preconfigured. "
                + task
            )
        argv = [
            "grafton-tools",
            policy["model"],
            task,
        ]
    # Use tmux's argv mode. Only the guest shell executes agent-selected commands.
    run(
        *guest(
            "sh",
            "-ec",
            "! tmux has-session -t =grafton 2>/dev/null || exit 1; rm -f ~/.grafton-result",
        ),
        stdin=sp.DEVNULL,
    )
    run(
        *guest(
            "tmux",
            "new-session",
            "-d",
            "-s",
            "grafton",
            "-c",
            "/workspace",
            "bash",
            "-c",
            'umask 077; rm -f ~/.grafton-result; "$@" 2>&1 | tee ~/.grafton-log; echo ${PIPESTATUS[0]} > ~/.grafton-result; tmux wait-for -S complete',
            "task",
            *argv,
        ),
        stdin=sp.DEVNULL,
    )
    print("Task started. Use grafton logs", name)


def capabilities():
    machines = json.loads(output(CLI, "ls", "--json"))
    active = running_resources()
    ram = int(output("/usr/sbin/sysctl", "-n", "hw.memsize")) // 1048576
    budget = int(os.environ.get("GRAFTON_MIB", ram // 2))
    cpu = int(os.environ.get("GRAFTON_CPUS", os.cpu_count()))
    with (ROOT / ".xcode.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            cpu -= 4
            budget -= 12288
    try:
        native_disk = shutil.disk_usage(mac_storage()).free // 1048576
    except (OSError, ValueError, sp.SubprocessError, KeyError):
        native_disk = None
    return {
        "native_disk_mib": native_disk,
        "version": output(CLI, "version").decode().strip(),
        "developer": any(
            i in ("grafton-dev:0.3", "docker.io/library/grafton-dev:0.3")
            for i in json.loads(output(CLI, "images", "--json"))
        ),
        "native_mac": (native_tools() / "grafton-vz").is_file(),
        "mlx": bool(shutil.which("mlx_lm.server")),
        "free_mib": budget - sum(v["memoryInBytes"] // 1048576 for v in active),
        "free_cpus": cpu - sum(v["cpus"] for v in active),
        "disk_mib": shutil.disk_usage(ROOT).free // 1048576,
        "workspaces": machines,
    }


def remote(alias, *args, capture=False):
    require(
        re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]*", alias),
        "Use a trusted SSH config alias",
    )
    if alias == "local":
        cmd = [CLI, *args]
    else:
        cmd = [
            "/usr/bin/ssh",
            "-oBatchMode=yes",
            "-oStrictHostKeyChecking=yes",
            *SSH_GUARDS,
            "-oConnectTimeout=10",
            "-oClearAllForwardings=yes",
            "-T",
            alias,
            'exec "$HOME/.local/bin/grafton" ' + shlex.join(args),
        ]
    if capture:
        return json.loads(output(*cmd, stdin=sp.DEVNULL, timeout=25))
    os.execv(cmd[0], cmd)


def node(p):
    p.add_argument(
        "action", choices=["info", "add", "remove", "list", "run", "place", "tunnel"],
        metavar="info", help="Show local resource and VM inventory as JSON"
    )
    p.add_argument(
        "alias",
        nargs="?",
        help=argparse.SUPPRESS,
    )
    p.add_argument("args", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
    a = p.parse_args(ARGV)
    nodes = ROOT / ".nodes.json"
    aliases = json.loads(nodes.read_text()) if nodes.exists() else []
    if a.action == "info":
        print(json.dumps(capabilities()))
        return
    if a.action in ("add", "remove"):
        require(a.alias and a.alias != "local", "Choose a remote SSH alias")
        if a.action == "add":
            info = remote(a.alias, "node", "info", capture=True)
            require(
                info["version"] == capabilities()["version"],
                "Install the same Grafton version on the remote Mac",
            )
            aliases.append(a.alias)
        else:
            aliases.remove(a.alias)
        save(nodes, json.dumps(sorted(set(aliases))).encode())
        return
    if a.action in ("list", "place"):
        def probe(host):
            try:
                return remote(host, "node", "info", capture=True)
            except (ValueError, sp.SubprocessError, OSError):
                return {"offline": True}

        hosts = ["local"] + aliases
        with ThreadPoolExecutor(max_workers=min(8, len(hosts))) as pool:
            inventory = dict(zip(hosts, pool.map(probe, hosts)))
        if a.action == "list":
            print(json.dumps(inventory, indent=2))
            return
        validate(a.alias or "")
        require(not a.args, "place accepts only the new workspace name")
        eligible = [
            (v["free_mib"], v["free_cpus"], host)
            for host, v in inventory.items()
            if v.get("developer")
            and v.get("version") == inventory["local"].get("version")
            and v["free_mib"] >= 4096
            and v["free_cpus"] >= 2
            and v["disk_mib"] >= 8192
        ]
        require(eligible, "No available developer node")
        selected = max(eligible)[2]
        print("Selected", selected, flush=True)
        remote(selected, "up", a.alias)
    require(a.alias in ["local"] + aliases, "Enroll this SSH alias first")
    if a.action == "tunnel":
        require(
            a.alias != "local" and len(a.args) == 2,
            "Use node tunnel ALIAS LOCAL_PORT REMOTE_PORT",
        )
        local, far = map(port, a.args)
        bind_port(local, "node-" + a.alias + "-" + str(far))
        os.execv(
            "/usr/bin/ssh",
            [
                "ssh",
                "-N",
                "-oBatchMode=yes",
                "-oStrictHostKeyChecking=yes",
                *SSH_GUARDS,
                "-oExitOnForwardFailure=yes",
                "-L",
                f"127.0.0.1:{local}:127.0.0.1:{far}",
                a.alias,
            ],
        )
    require(a.args and not a.args[0].startswith("_"), "Specify a Grafton command")
    remote(a.alias, *a.args)


def mac(p):
    p.add_argument("action", choices=["check", "ls", "storage", "inspect", "fork", "install", "setup"],
                   metavar="{check,ls,storage,inspect,fork}")
    p.add_argument("name", nargs="?", help="Template name or an existing private storage directory")
    p.add_argument("ipsw", nargs="?", metavar="DEST", help="New template name for fork")
    p.add_argument(
        "--media", help=argparse.SUPPRESS
    )
    a = p.parse_args(ARGV)
    if a.action == "storage":
        require(not a.ipsw and not a.media, "Use mac storage [DIRECTORY]")
        if a.name:
            with native_lock():
                configure_storage(a.name)
        store = mac_storage()
        print(json.dumps(storage_report(store)))
        return
    if a.action == "ls":
        templates = mac_storage() / ".templates"
        require(not templates.is_symlink(), "Invalid template root")
        print(json.dumps(sorted(
            x.name for x in templates.glob("*")
            if not x.name.startswith(".") and not x.is_symlink() and x.is_dir()
        )))
        return
    tool = native_helper()
    if a.action == "check":
        run(tool, "check")
        return
    if a.action == "inspect":
        require(a.name and not a.ipsw and not a.media, "Use mac inspect NAME")
        run(tool, "inspect", validate_template(a.name))
        return
    with native_lock(reserve=a.action != "fork") as lock:
        store = mac_storage()
        path = template_dir(a.name or "", store)
        templates = path.parent
        if a.action == "fork":
            require(a.ipsw and not a.media, "Use mac fork SOURCE DEST")
            validate_template(a.name, store)
            dest = template_dir(a.ipsw, store)
            require(not os.path.lexists(dest), "Destination already exists")
            with tempfile.TemporaryDirectory(dir=templates, prefix=".fork-") as stage:
                child = Path(stage) / "child"
                child.mkdir(mode=0o700)
                run(tool, "fork", path, child, dest, pass_fds=(lock.fileno(),))
                validate_template(a.ipsw, store)
            print(dest.name)
            return
        if a.action == "install":
            require(a.ipsw and not a.media, "Use mac install NAME LOCAL.ipsw")
            image = Path(a.ipsw).resolve(strict=True)
            require(
                image.is_file() and image.suffix.lower() == ".ipsw",
                "Expected a local IPSW",
            )
            templates.mkdir(exist_ok=True)
            require(not templates.is_symlink(), "Invalid template root")
            require(not os.path.lexists(path), "Destination already exists")
            with tempfile.TemporaryDirectory(dir=templates, prefix=".install-") as stage:
                child = Path(stage) / "child"
                child.mkdir(mode=0o700)
                run(tool, "install", child, image, pass_fds=(lock.fileno(),))
                run(tool, "publish", child, path, pass_fds=(lock.fileno(),))
                validate_template(a.name, store)
        else:
            require(not a.ipsw, "Use mac setup NAME [--media DIR]")
            validate_template(a.name, store)
            require({item.name for item in path.iterdir()} == {"disk", "hardware", "nvram", "identity"},
                    "Unexpected template files. Use a clean named fork for setup.")
            with (tempfile.TemporaryDirectory(dir=ROOT, prefix=".media-") as media,
                  tempfile.TemporaryDirectory(dir=templates, prefix=".setup-") as stage):
                child = Path(stage) / "child"
                child.mkdir(mode=0o700)
                for name in ("grafton-worker", "install-worker.sh"):
                    shutil.copy2(native_tools() / name, Path(media) / name)
                args = [tool, "setup", str(child), media]
                if a.media:
                    extra = Path(a.media).resolve(strict=True)
                    require(extra.is_dir(), "Expected an installer directory")
                    args.append(str(extra))
                run(tool, "stage", path, child, pass_fds=(lock.fileno(),))
                run(*args, pass_fds=(lock.fileno(),))
                original_inode = path.lstat().st_ino
                try:
                    run(tool, "swap", child, path, pass_fds=(lock.fileno(),))
                    validate_template(a.name, store)
                except BaseException:
                    if os.path.lexists(child) and child.lstat().st_ino == original_inode:
                        recovery = Path(tempfile.mkdtemp(dir=templates, prefix=".setup-recovery-"))
                        child.rename(recovery / "child")
                        print("Original template retained at", recovery, file=sys.stderr)
                    raise


def prepare_t3_node(a):
    require(not a.local and not a.stop, "Use --node separately from the web viewer")
    version = desktop_version(a.runtime_version)
    current = policy["generation"]
    ensure_project(name, current)
    with (folder / "lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        latest = load_policy(folder / "policy.json")
        require(latest["generation"] == current
                and inspect() == "running", "Project identity or state changed")
        provision_t3(ROOT, name, version, guest, T3_NODE, current)
        save(folder / "t3-node.json", json.dumps(dict(version=version, generation=current)).encode())
        if not a.no_alias:
            set_client(True)
    print(f"T3 {version} ready inside {name} at /workspace.")
    if not a.no_alias:
        print(f"Add SSH environment grafton-{name} in T3 Desktop.")


def t3_node_version(directory, data):
    record = directory / "t3-node.json"
    if not record.exists():
        return None
    try:
        raw = json.loads(record.read_bytes())
        version = raw["version"]
        if raw["generation"] == data["generation"] and version in T3_RELEASES:
            return version
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def desktop(a):
    screen = CMD == "screen"
    remote_port = 5901 if screen else 3773
    local = a.local or remote_port
    session = "grafton-" + CMD
    if a.stop:
        run(*guest("tmux", "kill-session", "-t", session), stdin=sp.DEVNULL)
        return
    bind_port(local, policy["generation"] + "-" + CMD)
    runtime = "t3"
    if not screen:
        version = t3_node_version(folder, policy)
        if version:
            runtime = "/home/agent/.t3/runtime/versions/" + version + "/t3"
        require(
            sp.run(guest("sh", "-c", 'command -v "$1"', "check", runtime), capture_output=True).returncode
            == 0,
            "Optional T3 client unavailable. Use grafton t3 NAME --node first.",
        )
    if screen:
        script = """set -eu
umask 077
key=$HOME/.grafton-screen
trap 'rm -f "$key"' EXIT
openssl rand -hex 4 > "$key"
xvfb-run -n 86 -s '-screen 0 1440x900x24 -nolisten tcp' sh -c '
    openbox &
    xterm &
    exec x11vnc -nosel -localhost -rfbport 5901 -forever -passwdfile "$1"' sh "$key"
"""
        # Never log a viewer password. A fresh session creates a new one.
    else:
        script = ("umask 077; cd /workspace && exec " + shlex.quote(runtime) +
                  " serve --no-browser --host 127.0.0.1 --port 3773 > ~/.grafton-t3.log 2>&1")
    if sp.run(
        guest("tmux", "has-session", "-t", session),
        check=False,
        stdin=sp.DEVNULL,
        stderr=sp.DEVNULL,
    ).returncode:
        run(
            *guest("tmux", "new-session", "-d", "-s", session, "sh", "-c", script),
            stdin=sp.DEVNULL,
        )
    run(
        *guest("socat", "-", f"TCP:127.0.0.1:{remote_port},retry=60,interval=0.25"),
        input=b"",
        stdout=sp.DEVNULL,
        timeout=20,
    )
    if not screen:
        run(
            *guest(
                "curl",
                "--retry",
                "5",
                "--retry-max-time",
                "18",
                "--max-time",
                "4",
                "-fs",
                "-o",
                "/dev/null",
                "http://127.0.0.1:3773",
            ),
            stdin=sp.DEVNULL,
        )
    print(("vnc" if screen else "http") + "://127.0.0.1:" + str(local), flush=True)
    if screen:
        print(
            f"Viewer password: grafton exec {name} -- cat /home/agent/.grafton-screen",
            flush=True,
        )
    else:
        print("For desktop SSH setup use grafton config " + name, flush=True)
    os.execv(
        "/usr/bin/ssh",
        ssh(
            "-o",
            "ExitOnForwardFailure=yes",
            "-N",
            "-L",
            f"127.0.0.1:{local}:127.0.0.1:{remote_port}",
        ),
    )


def model(p):
    p.add_argument("action", choices=["start", "stop", "status", "slots"])
    p.add_argument("directory", nargs="?")
    p.add_argument("--port", type=port, default=8080)
    p.add_argument("--concurrency", type=int, default=1)
    p.add_argument(
        "--gpu-memory-mib",
        type=int,
        help="MLX soft allocation target in MiB, also bounds free cache",
    )
    p.add_argument(
        "--restore", action="store_true", help="Reload this model on Mac login"
    )
    p.add_argument("--cache-mib", type=int, default=0,
                   help="Managed workspace KV cache budget in MiB (default off)")
    a = p.parse_args(ARGV)
    if a.action == "slots":
        if a.directory is not None:
            set_gpu_capacity(int(a.directory))
        print(gpu_capacity())
        return
    label = "dev.grafton.mlx." + str(a.port)
    key = ROOT / (label + ".key")
    file = ROOT / (label + ".plist")
    service = target() + "/" + label
    login = Path.home() / "Library" / "LaunchAgents" / (label + ".plist")
    if a.action == "stop":
        require(file.exists(), "Unknown managed model")
        bootout(service)
        if login.exists() and "KeepAlive" in plistlib.loads(file.read_bytes()):
            require(
                login.read_bytes() == file.read_bytes(),
                "Login job changed. Retaining both files",
            )
            login.unlink()
        file.unlink()
        key.unlink(missing_ok=True)
        return
    if a.action == "status":
        print(
            json.dumps(
                {
                    "port": a.port,
                    "registered": file.exists(),
                    "scoped_cache": key.exists() and file.exists(),
                    "restore": file.exists()
                    and login.exists()
                    and file.read_bytes() == login.read_bytes(),
                    "running": bool(
                        re.search(
                            r"(?m)^\s*state = running$",
                            sp.run(
                                ["launchctl", "print", service],
                                check=False,
                                capture_output=True,
                                text=True,
                            ).stdout,
                        )
                    ),
                }
            )
        )
        return
    require(
        1 <= a.concurrency <= 32 and a.directory,
        "Choose a local model and 1–32 concurrent requests",
    )
    binary = shutil.which("mlx_lm.server")
    require(binary, "Activate an MLX LM environment before starting the service")
    bind_port(a.port, "inference")
    directory = Path(a.directory).resolve(strict=True)
    require(directory.is_dir(), "Choose a local model directory")
    with socket.socket() as check:
        check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        check.bind(("127.0.0.1", a.port))
    log = ROOT / (label + ".log")
    spec = {
        "Label": label,
        "ProgramArguments": [
            CLI,
            "mlx",
            str(directory),
            "--port",
            str(a.port),
            "--concurrency",
            str(a.concurrency),
        ],
        "RunAtLoad": True,
        "StandardErrorPath": str(log),
        "EnvironmentVariables": {
            "PATH": str(Path(binary).absolute().parent) + ":/usr/bin:/bin"
        },
    }
    require(0 <= a.cache_mib <= 65536, "Invalid cache budget")
    if a.gpu_memory_mib is not None:
        require(1 <= a.gpu_memory_mib <= 1048576, "Invalid MLX memory target")
    if a.gpu_memory_mib is not None and not a.cache_mib:
        python = Path(binary).absolute().parent / "python3"
        require(os.access(python, os.X_OK), "Use an MLX environment containing python3")
        run(
            python,
            "-I",
            "-B",
            "-c",
            "import mlx.core as mx; from mlx_lm.server import main; mx.set_memory_limit; mx.set_cache_limit",
        )
        spec["ProgramArguments"].extend(["--gpu-memory-mib", str(a.gpu_memory_mib)])
    if a.cache_mib:
        python = Path(binary).absolute().parent / "python3"
        runner = globals()["SCOPED_MLX"]
        run(python, "-I", "-B", "-c", runner, "check")
        spec["ProgramArguments"] = [
            str(python), "-I", "-B", "-c", runner, str(key), str(a.cache_mib),
            str(a.gpu_memory_mib or 0), "--host", "127.0.0.1", "--port", str(a.port),
            "--model", str(directory), "--prompt-cache-size", "16",
            "--prompt-cache-bytes", str(a.cache_mib << 20),
            "--prompt-concurrency", str(a.concurrency), "--decode-concurrency",
            str(a.concurrency), "--log-level", "INFO",
        ]
    if a.restore:
        spec["KeepAlive"] = {"SuccessfulExit": False}
        spec["ThrottleInterval"] = 60
        login.parent.mkdir(parents=True, exist_ok=True)
    with file.open("xb") as f:
        plistlib.dump(spec, f)
    created = False
    try:
        if a.cache_mib:
            save(key, os.urandom(32))
        else:
            key.unlink(missing_ok=True)
        if a.restore:
            with login.open("xb") as f:
                created = True
                plistlib.dump(spec, f)
        run("launchctl", "bootstrap", target(), file)
    except BaseException:
        if created:
            login.unlink(missing_ok=True)
        file.unlink(missing_ok=True)
        key.unlink(missing_ok=True)
        raise
    print(f"Load requested. Check {log} for server readiness before granting access.")


def browser_options(url, raw):
    require(len(url) <= 4096 and len(raw) <= 32768, "Browser input too large")
    parsed = urllib.parse.urlsplit(url)
    require(parsed.username is None and parsed.password is None and "\\" not in url
            and not any(ord(c) <= 32 for c in url), "Invalid URL")
    if parsed.scheme == "http":
        require(parsed.hostname in ("localhost", "127.0.0.1")
                and parsed.port and parsed.port >= 1024 and parsed.port not in (8765, 8766),
                "Choose a local guest web server")
    else:
        require(parsed.scheme == "https" and parsed.hostname in policy["allow"]
                and parsed.port in (None, 443), "HTTPS destination not granted")
    actions = json.loads(raw)
    require(isinstance(actions, list) and len(actions) <= 32, "Expected up to 32 actions")
    for step in actions:
        require(isinstance(step, list) and step and all(isinstance(x, str) for x in step)
                and len(step) == {"click": 2, "wait": 2, "fill": 3, "press": 3}.get(step[0]),
                "Expected click, wait, fill or press with a selector")
    return {"url": url, "actions": actions}


def project_policies():
    for cfg in ROOT.glob("*/policy.json"):
        try:
            project = validate(cfg.parent.name)
        except ValueError:
            continue
        try:
            data = load_policy(cfg)
            require(isinstance(data, dict) and isinstance(data.get("generation"), str)
                    and isinstance(data.get("allow", []), list) and isinstance(data.get("files", []), list)
                    and isinstance(data.get("idle_seconds", 0), int), "Invalid project record")
            require(str(uuid.UUID(data["generation"])) == data["generation"], "Invalid VM identity")
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):
            data = None
        yield project, cfg.parent, data


def projects(p):
    p.add_argument("--json", action="store_true")
    a = p.parse_args(ARGV)
    rows = []
    try:
        inventory = sp.run([CLI, "ls", "--json"], capture_output=True, timeout=12, check=True)
        machines = {vm["name"]: vm for vm in json.loads(inventory.stdout)}
        online = True
    except (OSError, sp.SubprocessError, ValueError, KeyError, TypeError):
        machines, online = {}, False
    try:
        config, _ = read_ssh_config(ROOT.parent / ".ssh/config")
    except (OSError, ValueError):
        config = b""
    for project, directory, data in project_policies():
        vm = machines.get(project, {})
        state = vm.get("state", "missing" if online else "offline")
        if data is None:
            data, state = {}, "blocked"
        elif pending(data):
            state = "incomplete"
        if vm and not vm["isolated"]:
            state = "blocked"
        alias = client_state(project, data, contents=config)
        rows.append(dict(
            name=project, state=state, cpus=vm.get("cpus", 0),
            memory_mib=vm.get("memoryBytes", 0) >> 20,
            ssh_alias=alias == "enabled", ssh_status=alias,
            t3_version=t3_node_version(directory, data),
            imported=bool(data.get("base")), parent=data.get("forked_from"),
            network=len(data.get("allow", [])), files=len(data.get("files", [])),
            xcode=bool(data.get("xcode")), simulator=bool(data.get("simulator")),
            mac_tools=bool(data.get("mac_tools")), idle_seconds=data.get("idle_seconds", 0),
        ))
    rows.sort(key=lambda row: row["name"])
    if a.json:
        print(json.dumps(dict(projects=rows, runtime_online=online)))
    elif rows:
        print(f'{"PROJECT":<32} {"STATE":<12} {"T3":<12} SSH')
        for row in rows:
            alias = "grafton-" + row["name"] if row["ssh_alias"] else row["ssh_status"]
            print(f'{row["name"]:<32} {row["state"]:<12} {row["t3_version"] or "-":<12} {alias}')
    else:
        print("Open a project with grafton open . from a Git repository.")


def service_running():
    path = folder / "service.plist"
    if not (folder / "gateway").is_socket() or not path.is_file():
        return False
    label = plistlib.loads(path.read_bytes())["Label"]
    state = sp.run(["/bin/launchctl", "print", target() + "/" + label],
                   capture_output=True, timeout=5)
    return state.returncode == 0 and bool(re.search(rb"(?m)^\s*state = running$", state.stdout))


def resume_workspace(state):
    if state != "running":
        run(CLI, "start", name, env=dict(os.environ, GRAFTON_LIFECYCLE="1"))
    if not (folder / "ssh.conf").exists():
        for key in ["identity", "identity.pub"]:
            (folder / key).unlink(missing_ok=True)
        provision()
    activate()


def ensure_project(project, generation=None):
    global name, folder, policy
    name = validate(project)
    folder = ROOT / name
    require((folder / "policy.json").is_file(), "Unknown project. Use grafton projects or grafton open .")
    with (folder / "lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        policy = load_policy(folder / "policy.json")
        require(not pending(policy) and policy.get("generation"),
                "Incomplete project. Inspect its status before continuing.")
        require(not generation or generation == policy["generation"], "Project identity changed")
        try:
            state = inspect()
        except sp.CalledProcessError:
            ensure_runtime()
            state = inspect()
        if state != "running" or not service_running():
            resume_workspace(state)
        if policy.get("idle_seconds"):
            (folder / "activity").touch()


def project_name(repo):
    slug = re.sub("[^a-z0-9]+", "-", repo.name.lower()).strip("-")
    if not slug or not slug[0].isalpha():
        slug = "project-" + slug
    return validate(slug[:40].rstrip("-"))


def open_project(p):
    p.description = "Open a managed project or import a trusted Git checkout's latest commit once."
    p.add_argument("project", nargs="?", default=".", help="Existing name or a repository path")
    p.add_argument("--name", type=validate, help="Choose a name for a new project")
    p.add_argument("--ready", action="store_true", help="Prepare the VM without attaching")
    a = p.parse_args(ARGV)
    project = None
    if re.fullmatch("[a-z][a-z0-9-]{0,39}", a.project) and (ROOT / a.project / "policy.json").is_file():
        require(not a.name, "Use --name only with a repository path")
        project = a.project
    else:
        path = Path(a.project).expanduser()
        require(path.is_dir(), "Unknown project. Use grafton projects or grafton open .")
        repo = path.resolve(strict=True)
        matches = []
        for candidate, _, data in project_policies():
            if data and data.get("repo") == str(repo) and not data.get("forked_from"):
                matches.append(candidate)
        if matches:
            require(len(matches) == 1, "Multiple imports. Open by name: " + ", ".join(sorted(matches)))
            project = matches[0]
            require(not a.name or a.name == project, "Project already imported as " + project)
        else:
            top = output(*git("rev-parse", "--show-toplevel", repo=repo)).removesuffix(b"\n")
            require(Path(os.fsdecode(top)).resolve() == repo,
                    "Select the root of a trusted Git checkout")
            new = a.name or project_name(repo)
            require(not os.path.lexists(ROOT / new), "Name in use. Choose another with --name NAME.")
            opts = workspace_parser("up").parse_args([new, "--repo", str(repo), "--idle-seconds", "3600"])
            start_workspace(opts, snapshot_only=True)
    if project:
        ensure_project(project)
    if a.ready:
        print("Ready", name, "in /workspace")
    else:
        os.environ["GRAFTON_CLIENT_GENERATION"] = policy["generation"]
        os.execv(CLI, [CLI, "shell", name])


def workspace_parser(command):
    p = argparse.ArgumentParser(prog="grafton " + command)
    if command == "configure":
        p.description = "Replace grants and idle settings. Omitted options return to their defaults."
    p.add_argument("name", type=validate)
    if command == "_tunnel":
        p.add_argument("--generation", help=argparse.SUPPRESS)
    if command == "config":
        mode = p.add_mutually_exclusive_group()
        mode.add_argument("--enable", action="store_true",
                          help="Add an auto-waking SSH alias to your ~/.ssh/config")
        mode.add_argument("--disable", action="store_true",
                          help="Remove the SSH alias for this project")
    if command in ("up", "configure", "xcode"):
        # Keep compatibility options parseable without advertising fixture-only workflows.
        for option in ("--xcode-template", "--xcode-project", "--xcode-scheme", "--xcode-only"):
            p.add_argument(option, help=argparse.SUPPRESS)
    if command == "xcode":
        p.add_argument("action", choices=XCODE_ACTIONS)
    if command in ("up", "configure"):
        p.add_argument(
            "--restore", action="store_true", help="Register a per-user launchd job for this workspace"
        )
        p.add_argument(
            "--idle-seconds",
            type=int,
            default=0,
            help="Stop unused VMs after N seconds (0 disables)",
        )
        p.add_argument(
            "--gpu-slots",
            type=int,
            choices=range(25), metavar="0..24",
            default=2,
            help="Per-VM inference limit (default 2, 0 pauses generation). Shared limit defaults to 2. "
                 "Check grafton model slots.",
        )
        p.add_argument(
            "--gpu-tokens-per-minute",
            type=int,
            default=0,
            help="Limit the sum of requested max_tokens per minute (default 0, unlimited)",
        )
        p.add_argument(
            "--mac-tools",
            action="store_true",
            help="Use sw_vers, xcodebuild and xcrun in the VM for macOS, Xcode and SDK versions",
        )
        p.add_argument("--simulator", metavar="UUID",
                       help="Show one iOS Simulator to xcrun simctl in the VM (read-only, no --restore)")
        p.add_argument("--sim-control", action="store_true", help=argparse.SUPPRESS)
        p.add_argument("--sim-screen", action="store_true", help=argparse.SUPPRESS)
        p.add_argument("--repo", help="Import HEAD with history unless --include is supplied"
                       if command == "up" else argparse.SUPPRESS)
        if command == "up":
            p.add_argument("--cpus", default="2")
            p.add_argument("--memory", default="4096")
        p.add_argument("--allow", action="append", default=[], metavar="HOST",
                       help="Allow connections to this exact DNS name on port 443 (repeatable)")
        p.add_argument("--grant", action="append", default=[], metavar="KEY=FILE",
                       help="Snapshot a regular file for guest reads (repeatable)")
        p.add_argument("--model", metavar="ID", help="Allow one model ID served by the Mac (use with --port)")
        p.add_argument("--port", type=port, help="Existing MLX chat service on Mac loopback (use with --model)")
        p.add_argument("--keychain", help=argparse.SUPPRESS)
    if command in ("up", "import"):
        p.add_argument(
            "--include",
            action="append",
            default=[],
            metavar="PATH",
            help="Import only selected committed files or directories without history (repeatable)",
        )
    if command == "import":
        p.add_argument("repo")
    if command == "export":
        p.add_argument("--branch")
        review = p.add_mutually_exclusive_group()
        review.add_argument("--summary", action="store_true", help="Show changes without publishing")
        review.add_argument("--review", action="store_true", help="Print the review tree and its host-side Git diff")
        review.add_argument("--approve-tree", metavar="TREE", help="Accept exactly this reviewed tree")
    if command in ("screen", "t3"):
        p.add_argument("--local", type=port)
        p.add_argument("--stop", action="store_true")
    if command == "t3":
        p.add_argument("--node", action="store_true",
                       help="Install the pinned Linux runtime inside this VM, register /workspace and enable its SSH alias")
        p.add_argument("--no-alias", action="store_true",
                       help="With --node, leave the Mac SSH config unchanged")
        p.add_argument("--runtime-version", choices=tuple(T3_RELEASES),
                       help="Match a specific desktop version instead of detecting the local app")
    if command == "preview":
        p.add_argument("port", type=port)
    if command in ("screenshot", "browse"):
        p.add_argument("url")
    if command == "browse":
        p.add_argument("--actions", default="[]")
        p.add_argument("--png", action="store_true")
    if command == "agent":
        p.add_argument("--provider", choices=["local", "codex"], default="local")
        p.add_argument("task", nargs="+")
    return p


def pending(data):
    return bool(data.get("create_pending") or data.get("fork_pending"))


def vm_present():
    return any(row["name"] == name for row in json.loads(output(CLI, "ls", "--json", timeout=12)))


@contextlib.contextmanager
def create_workspace(a, *, fork=False, admission=None):
    global name, folder, policy
    name = a.name
    folder = ROOT / name
    cfg = folder / "policy.json"
    policy = {}
    require(not a.include or a.repo, "--include requires --repo")
    require(shutil.disk_usage(ROOT).free >= 8 * 1024**3,
            "Keep 8 GiB free for workspace storage")
    if not fork:
        capacity = capabilities()
        require(capacity["developer"], "Build the developer image with make image first")
        require(name not in {v["name"] for v in capacity["workspaces"]}, "VM already exists")
    require(not os.path.lexists(folder), "Name reserved. Use resume or revoke the existing policy.")
    folder.mkdir()
    with (folder / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            # Commit the expected identity before Apple Container can create anything.
            policy.update(generation=str(uuid.uuid4()), create_pending=True)
            if fork:
                policy["fork_pending"] = True
            provision_policy(a)
            env = dict(os.environ, GRAFTON_PROVISION=policy["generation"])
            fds = [lock.fileno()]
            if admission is not None:
                env["GRAFTON_ADMISSION_FD"] = str(admission.fileno())
                fds.append(admission.fileno())
            try:
                run(CLI, "create", name, "--image", "grafton-dev:0.3",
                    "--cpus", a.cpus, "--memory", a.memory, env=env, pass_fds=fds)
            except sp.CalledProcessError as error:
                # A confirmed refusal must not reserve the name or shadow a VM
                # created by a different command. Keep records on uncertain exits.
                if error.returncode > 0:
                    with contextlib.suppress(OSError, ValueError, sp.SubprocessError, KeyError):
                        if not vm_present() or generation_of(name) != policy["generation"]:
                            cfg.unlink()
                raise
            require(inspect() == "running", "VM did not start")
            yield a, cfg, policy, lock
        except BaseException:
            if not cfg.exists():
                shutil.rmtree(cfg.parent)
            elif pending(load_policy(cfg)):
                try:
                    run(CLI, "stop", a.name, env=dict(os.environ, GRAFTON_LIFECYCLE="1"),
                        timeout=30)
                except (OSError, sp.SubprocessError):
                    print("Could not confirm the incomplete VM was stopped.", file=sys.stderr)
                print("Workspace retained. Inspect grafton status " + a.name, file=sys.stderr)
            raise


def generation_of(project):
    info = json.loads(output(RUNTIME, "inspect", "grafton-" + project, timeout=12))
    require(len(info) == 1, "Uncertain project identity")
    return info[0]["configuration"]["labels"].get("dev.grafton.generation")


def initialize_workspace(created, archive=None, lineage=None, snapshot=None):
    global name, folder, policy
    a, cfg, policy, lock = created
    name, folder = a.name, cfg.parent
    os.environ["GRAFTON_PROVISION"] = policy["generation"]
    try:
        provision()
        if archive is not None:
            # Guest bytes stay opaque to the Mac. Extract only inside a new
            # VM, as the guest user, before opening a gateway or publishing lineage.
            archive.seek(0)
            restored = sp.run(
                guest("/usr/bin/tar", "-C", "/workspace", "--extract", "--file=-", "--no-overwrite-dir", "--no-same-owner",
                      "--no-same-permissions", "--restrict"),
                stdin=archive, stdout=sp.DEVNULL, stderr=sp.DEVNULL,
                pass_fds=(lock.fileno(),), timeout=180)
            require(restored.returncode == 0,
                    "Workspace restore failed. Check guest disk space and source file permissions.")
            policy.update(lineage)
            del policy["fork_pending"]
        elif a.repo:
            bring(a.repo, a.include, snapshot=snapshot)
        del policy["create_pending"]
        save(cfg, json.dumps(policy).encode())
    finally:
        os.environ.pop("GRAFTON_PROVISION", None)
    try:
        activate()
    except BaseException:
        print("Project files retained. Retry with grafton open " + name, file=sys.stderr)
        raise


def start_workspace(a, archive=None, lineage=None, *, snapshot_only=False):
    snapshot = prepare_snapshot(a.repo, a.include) if a.repo and (a.include or snapshot_only) else None
    if snapshot_only:
        ensure_runtime()
        print("Importing the latest committed tree only. Local edits and history stay on the Mac.",
              file=sys.stderr)
    with create_workspace(a, fork=archive is not None) as created:
        initialize_workspace(created, archive, lineage, snapshot)


def fork_workspaces(p):
    global name, folder, policy
    p.description = ("Copy an idle managed /workspace, including ignored files and Git state, "
                     "into fresh VMs with no grants. Stop all writers first.")
    p.add_argument("source", type=validate)
    p.add_argument("destinations", type=validate, nargs="+", metavar="DEST")
    p.add_argument("--cpus", type=int, default=2)
    p.add_argument("--memory", type=int, default=4096, metavar="MIB")
    a = p.parse_args(ARGV)
    name = a.source
    folder = ROOT / name
    targets = a.destinations
    require(1 <= a.cpus <= 16 and 256 <= a.memory <= 32768, "Invalid branch resources")
    require(name not in targets and len(set(targets)) == len(targets),
            "Use distinct new workspace names")
    require((folder / "policy.json").is_file(), "Fork a managed workspace")
    capacity = capabilities()
    require(capacity["developer"], "Build the developer image with make image first")
    existing = {vm["name"] for vm in capacity["workspaces"]}
    for target_name in targets:
        require(target_name not in existing and not os.path.lexists(ROOT / target_name),
                "Destination already exists: " + target_name)
    require(a.cpus * len(targets) <= capacity["free_cpus"]
            and a.memory * len(targets) <= capacity["free_mib"],
            "Insufficient capacity for all requested workspaces")
    require(capacity["disk_mib"] >= 10 * 1024, "Keep 10 GiB free before a workspace fork")

    # One anonymous archive per invocation. No persistent image, home directory,
    # VM-specific SSH keys are requested. Files under /workspace are untrusted.
    with tempfile.TemporaryFile(dir=ROOT) as archive:
        with (folder / "lock").open("a") as lock, (folder / "activity").open("a") as lease:
            try:
                for file in (lock, lease):
                    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("Source busy. Close active sessions before forking.") from None
            policy = load_policy(folder / "policy.json")
            require(not pending(policy) and inspect() == "running",
                    "Use a running, fully provisioned source")
            require(quiet_workspace(), "Close terminals and stop guest processes before forking")
            stream = """/usr/bin/tar -C /workspace --one-file-system -cf - .
printf GRAFTON_ARCHIVE_COMPLETE"""
            with mac_child(guest("bash", "-ec", stream), stdin=sp.DEVNULL,
                           stdout=sp.PIPE, stderr=sp.DEVNULL, start_new_session=True,
                           env=dict(os.environ, GRAFTON_GATEWAY="1")) as src:
                receive_archive(src, archive)
            require(quiet_workspace(), "Source became busy during capture. Stop guest processes first.")
            lineage = {k: policy[k] for k in ("repo", "base", "guest_base", "include") if k in policy}
            lineage.update(forked_from=name, fork_batch=os.urandom(16).hex())
        size = archive.tell()
        print(f"Captured {size} bytes from /workspace once for {len(targets)} VM(s).", flush=True)
        parser = workspace_parser("up")
        with contextlib.ExitStack() as stack:
            created = []
            with (Path.home() / ".grafton-admission.lock").open("a") as guard:
                fcntl.flock(guard, fcntl.LOCK_EX)
                check_pressure()
                capacity = capabilities()
                existing = {v["name"] for v in capacity["workspaces"]}
                require(all(t not in existing and not os.path.lexists(ROOT / t) for t in targets),
                        "Destination appeared during capture. No forks created.")
                require(a.cpus * len(targets) <= capacity["free_cpus"]
                        and a.memory * len(targets) <= capacity["free_mib"],
                        "Capacity changed during capture. No forks created.")
                require(shutil.disk_usage(ROOT).free >= 8 * 1024**3 + size * len(targets),
                        "Insufficient disk headroom for workspace copies")
                for target_name in targets:
                    args = parser.parse_args([target_name, "--cpus", str(a.cpus),
                                              "--memory", str(a.memory)])
                    created.append(stack.enter_context(create_workspace(args, fork=True, admission=guard)))
            # Boot all VMs under admission. Release it before any slow file copy.
            for i, project in enumerate(created):
                try:
                    initialize_workspace(project, archive, lineage)
                except BaseException:
                    if i:
                        print("Earlier forks retained:", ", ".join(targets[:i]), file=sys.stderr)
                    raise


def main():
    global name, folder, policy
    p = argparse.ArgumentParser(prog="grafton " + CMD)
    if CMD == "model":
        return model(p)
    if CMD == "node":
        return node(p)
    if CMD == "mac":
        return mac(p)
    if CMD == "fork":
        return fork_workspaces(p)
    if CMD == "projects":
        return projects(p)
    if CMD == "open":
        return open_project(p)
    a = workspace_parser(CMD).parse_args(ARGV)
    if CMD == "up":
        return start_workspace(a)
    name = a.name
    folder = ROOT / name
    cfg = folder / "policy.json"
    if CMD == "config" and a.disable:
        return set_client(False)
    require(cfg.is_file(), "No managed policy for " + name)
    policy = load_policy(cfg)
    require(not pending(policy) or CMD in ("down", "revoke", "policy", "status"),
            "Incomplete workspace fork or creation. Inspect status and discard the incomplete VM.")
    if CMD == "_service":
        # Services need no interactive environment or inherited credential sockets.
        home = str(Path.home())
        os.environ.clear()
        os.environ.update(HOME=home, PATH="/usr/bin:/bin:/usr/sbin:/sbin", LC_ALL="C")
        os.chdir("/")
        return manage()
    if CMD in ("resume", "down", "revoke", "import", "configure", "export"):
        with (folder / "lock").open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            require(load_policy(cfg) == policy, "Project changed while waiting. Check its status and retry.")
            return dispatch(a, cfg)
    return dispatch(a, cfg)


def dispatch(a, cfg):
    if CMD == "revoke":
        if pending(policy) and vm_present():
            require(inspect() == "stopped", "Stop the incomplete VM before revoking its policy")
        unload()
        shutil.rmtree(folder)
        print("Host grants and keys removed. Guest disk retained.")
        if os.path.lexists(client_paths(name)[0]):
            print(f"Remove the inactive SSH alias with grafton config {name} --disable", file=sys.stderr)
        return
    if CMD == "xcode":
        policy["xcode"] = xcode_config(a) or policy.get("xcode")
        require(policy["xcode"], "Supply an Xcode template, project and scheme")
        status, data = xcode_job(a.action)
        sys.stdout.buffer.write(re.sub(rb"[\x00-\x08\x0b-\x1f\x7f]|\xc2[\x80-\x9f]", b"", data))
        sys.exit(1 if status else 0)
    if CMD == "audit":
        for filename in ("access.previous.jsonl", "access.jsonl"):
            try:
                with (folder / filename).open("rb") as log:
                    shutil.copyfileobj(log, sys.stdout.buffer)
            except FileNotFoundError:
                pass
        return
    if CMD == "policy":
        print(json.dumps(policy, indent=2))
        return
    if CMD == "agent":
        ensure_project(name, policy["generation"])
        os.environ["GRAFTON_CLIENT_GENERATION"] = policy["generation"]
        return agent(a)
    if CMD == "t3":
        if a.node:
            return prepare_t3_node(a)
        require(not a.no_alias and not a.runtime_version, "Use these options with --node")
        if not a.stop:
            ensure_project(name)
    if CMD == "_tunnel" and a.generation is not None:
        require(a.generation == policy["generation"], "Project identity changed")
        return client_tunnel(a.generation)
    if CMD == "config" and a.enable:
        ensure_project(name, policy["generation"])
        with (folder / "lock").open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            require(load_policy(cfg) == policy, "Project changed before enabling SSH")
            return set_client(True)
    if CMD == "resume" and policy.get("restore"):
        ensure_runtime()
    if CMD == "status" and pending(policy) and not vm_present():
        print(json.dumps(dict(name=name, state="missing", create_pending=True, service=False,
                              fork_pending=bool(policy.get("fork_pending")), gateway=False)))
        return
    state = inspect()
    if CMD == "configure":
        require(state == "running", "Resume the VM before updating permissions")
        require(not a.repo, "Use import for repository changes")
        provision_policy(a)
        for item in folder.glob("grant-*"):
            if item.name[6:] not in policy["files"]:
                item.unlink()
        activate()
    elif CMD == "status":
        print(
            json.dumps(
                {
                    "name": name,
                    "state": state,
                    "create_pending": bool(policy.get("create_pending")),
                    "fork_pending": bool(policy.get("fork_pending")),
                    "idle": (folder / "idle").exists() and state != "running",
                    "idle_seconds": policy.get("idle_seconds", 0),
                    "restore": login_job().exists() and policy.get("restore", False),
                    "service": (folder / "service.plist").exists()
                    and sp.run(
                        [
                            "launchctl",
                            "print",
                            target()
                            + "/"
                            + plistlib.loads((folder / "service.plist").read_bytes())[
                                "Label"
                            ],
                        ],
                        check=False,
                        capture_output=True,
                    ).returncode
                    == 0,
                    "gateway": (folder / "gateway").is_socket(),
                }
            )
        )
    elif CMD == "_tunnel":
        os.execv(CLI, guest("socat", "-", "TCP:127.0.0.1:22,retry=20,interval=0.25"))
    elif CMD == "down":
        unload()
        run(CLI, "stop", name, env=dict(os.environ, GRAFTON_LIFECYCLE="1"))
    elif CMD == "resume":
        resume_workspace(state)
    elif CMD == "config":
        print((folder / "ssh.conf").read_text())
    elif CMD == "ssh":
        os.execv("/usr/bin/ssh", ssh("-t") + ["cd /workspace && exec bash -l"])
    elif CMD in ("screen", "t3"):
        desktop(a)
    elif CMD == "preview":
        bind_port(a.port, policy["generation"] + "-preview")
        os.execv(
            "/usr/bin/ssh",
            ssh(
                "-o",
                "ExitOnForwardFailure=yes",
                "-N",
                "-L",
                f"127.0.0.1:{a.port}:127.0.0.1:{a.port}",
            ),
        )
    elif CMD in ("screenshot", "browse"):
        options = browser_options(a.url, getattr(a, "actions", "[]"))
        options["png"] = CMD == "screenshot" or a.png
        result = sp.run(guest("node", "-e", globals()["BROWSE"]),
                        input=json.dumps(options).encode(), timeout=90)
        require(result.returncode == 0, "Browser session failed")
    elif CMD == "import":
        bring(a.repo, a.include)
    elif CMD in ("diff", "export"):
        changes(getattr(a, "branch", None), getattr(a, "approve_tree", None),
                "review" if getattr(a, "review", False) else getattr(a, "summary", False))
    elif CMD == "attach":
        os.execv(
            RUNTIME,
            [
                RUNTIME,
                "exec",
                "-i",
                "-t",
                "grafton-" + name,
                "tmux",
                "attach",
                "-t",
                "grafton",
            ],
        )
    elif CMD == "wait":
        run(
            *guest(
                "sh",
                "-ec",
                'test -f ~/.grafton-result || { tmux has-session -t =grafton && tmux wait-for complete || test -f ~/.grafton-result; }; exit "$(cat ~/.grafton-result)"',
            ),
            stdin=sp.DEVNULL,
        )
    elif CMD == "logs":
        run(
            *guest(
                "sh",
                "-c",
                'if test -f ~/.grafton-log; then cat ~/.grafton-log; else echo "No task has run yet."; fi; '
                'if test -e ~/.grafton-result; then echo "Exit: $(cat ~/.grafton-result)"; fi',
            ),
            stdin=sp.DEVNULL,
        )
    else:
        p.error("Unsupported command")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, sp.SubprocessError, KeyError) as e:
        sys.exit("grafton: " + str(e))
