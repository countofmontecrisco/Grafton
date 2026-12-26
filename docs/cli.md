# CLI reference

Start with `grafton help` for project commands or `grafton help all` for the command reference. Use `grafton version` to identify the executable. The commands below run on your Mac.

## Choose a workspace

| Task | Command or guide |
| --- | --- |
| Use a Git project | [`grafton open .`](projects.md#open-your-first-project) |
| Create a developer VM with specific permissions | [`grafton up` and `configure`](api.md) |
| Use Apple commands from project scripts | [`--mac-tools` and `--simulator UUID`](mac-broker.md) |
| Reach an existing MLX service from the VM | [`--model ID --port PORT`](mlx.md) |
| List project VMs | `grafton projects` or `grafton projects --json` |
| Prepare a T3 environment | [`grafton t3 work --node`](nodes.md) |
| Copy a prepared project | [`grafton fork work first second`](workspaces.md#fork-a-prepared-workspace) |
| Review a patch and create a branch | [`grafton export work --review`](workspaces.md#review-and-export) |
| Inspect runtime capacity | `grafton node info` returns local inventory and remaining resource budgets as JSON. |

## Run a command

Use `grafton exec work -- COMMAND ARG...` for a single command in `/workspace`. Arguments after `--` go to the guest. Use a guest shell for pipelines and redirections. For example, `grafton exec work -- sh -c 'pwd && id -un'` runs both commands in Linux. An unquoted host pipe or redirection runs on the Mac.

`exec` returns the command's exit status. `grafton shell work` opens a shell in a running VM. `grafton open work` also handles waking a stopped project. Interactive terminals receive raw guest output. Use pipes for binary streams.

With a terminal attached, `open` starts a Bash login shell. When you pipe a script into `open`, Bash reads it without running login or logout hooks. Running `grafton shell work` directly from your Mac normally starts `/bin/sh`. Set any environment variables your script needs explicitly.

Already in the VM through `open`, SSH or T3? Run commands directly. With `--mac-tools` enabled, `xcodebuild -version` works in the same shell as `git status`. [Mac command pass-through](mac-broker.md) lists the supported forms.

## Repeated commands

Use `grafton session work` in a managed developer VM to send multiple commands over one attachment. This example expects a running project named `work`.

```python
import json
import subprocess

with subprocess.Popen(["grafton", "session", "work"],
                      stdin=subprocess.PIPE, stdout=subprocess.PIPE) as session:
    for command in ["pwd", "git status --short"]:
        session.stdin.write(json.dumps({"command": command}).encode() + b"\n")
        session.stdin.flush()
        status, size, truncated = map(int, session.stdout.readline(64).split())
        if not (0 <= status <= 255 and 0 <= size <= 16384 and truncated in (0, 1)):
            raise ValueError("invalid response")
        data = session.stdout.read(size)
        if len(data) != size:
            raise EOFError("incomplete response")
        print(status, truncated, repr(data))
    session.stdin.close()
    if session.wait(timeout=10):
        raise RuntimeError("session failed")
```

- **Input** is one UTF-8 JSON object per line with a `command` string. The encoded line including LF can be at most 131071 bytes. The decoded command must be under 120000 bytes.
- **Output** starts with `STATUS SIZE TRUNCATED` in decimal, separated by spaces and terminated by LF. Read exactly `SIZE` bytes next. There is no separator after the payload. A flag of `1` means output was cut short. The worker retains the last 16 KiB of combined stdout and stderr.
- **Execution** is sequential. Each request starts a fresh Bash in `/workspace` with stdin connected to `/dev/null`. Files persist across requests. Shell variables and directory changes do not. Ordinary shell commands have a 120-second deadline and five seconds of termination grace.
- **Closing** stdin ends the session and releases the attachment. A broken session can leave the last command's outcome unknown. Check the guest before retrying a write.

Treat every result as untrusted. An external agent that receives only the two pipes can send guest commands. A client that can launch arbitrary host commands has much broader authority.

## Transfer a file

`grafton put work FILE` reads stdin and creates a new file in `/workspace`. `grafton pull work FILE` writes the guest file to stdout. Use a plain filename up to 200 characters long, beginning with an ASCII letter, digit or underscore. Dots and hyphens are also allowed after the first character.

```sh
printf 'hello\n' | grafton put work greeting.txt
grafton pull work greeting.txt
```

`put` streams into a temporary file in the VM. The guest checks the SHA-256 digest against the bytes the Mac read from stdin, then creates the requested filename without overwriting an existing entry. Grafton waits for confirmation before returning success. A stopped producer can still send a shorter input than you intended. Check its exit status too.

If confirmation times out or the connection breaks, check the destination before retrying. After a forced shutdown, check `git status --short` inside the project for leftover `.grafton-put.*` files before exporting. Those temporary files may contain partial data.

`pull` refuses a symlink and checks the byte count reported by the guest. File metadata stays behind. Treat downloads as untrusted because a compromised VM can change or misreport its own files.

For file transfers, prefer `put` over piping data through `exec`. During release testing, a large `exec` input stream ended early in the VM. [T3 setup](nodes.md#runtime-versions) verifies its own archive before extraction.

## Inspect a guest web application

With an HTTP server already running on guest port 8844, run

```sh
grafton browse work http://127.0.0.1:8844
grafton screenshot work http://127.0.0.1:8844 > preview.png
```

`browse` returns JSON with the page title and a snapshot. `--png` returns PNG bytes. Use `--actions` with a JSON array of up to 32 steps. Each step names an action and selector. `fill` and `press` also need a value.

```sh
grafton browse work http://127.0.0.1:8844 \
  --actions '[["fill","input","Browser test"],["press","input","End"],["click","button"],["wait","h1"]]'
```

This example needs an input, button and heading. Each call launches a fresh browser context in Linux. Guest loopback HTTP requires an explicit port of at least 1024 and excludes the gateway ports 8765 and 8766.

`grafton preview work 8844` instead forwards the guest service to the same port on Mac loopback. Treat the page as untrusted and use a separate browser profile. Ctrl-C closes the tunnel.

`grafton screen work --local 5901` starts a display inside Linux and forwards its VNC service. The CLI prints the local address and the command for retrieving the password. Keep the password private. Ctrl-C closes the tunnel. `grafton screen work --stop` stops the guest display service.

## Standalone VMs

For a simple command without a Git project, `create` starts a Linux VM using `python:3.12-slim` with 2 CPUs and 1024 MiB. It accepts `--image`, `--cpus` and `--memory` in MiB. The developer workspace service and session worker belong to managed projects.

For `put` on a custom image, the [guest receiver](../guest/put.sh) uses `/bin/sh`, `mktemp`, `dd` with `iflag=fullblock status=none`, `sha256sum`, `ln -T` and `rm`. The workspace must support hard links.

```sh
grafton create demo
grafton get demo --wait --json
grafton exec demo -- python3 -c 'print("hello")'
grafton stop demo
grafton start demo
grafton stop demo
grafton delete demo --yes
```

The last command permanently deletes the stopped disk. For a foreground file bridge, see [`serve`](api.md#standalone-bridge).

## Machine-readable output

Append `--json` to `doctor`, `images`, `ls`, `create`, `get`, `start`, `stop` or `delete`. Check the exit code before consuming output. `ls` returns the VM list. `get` returns a `vm` object with the name, runtime state, image, digest, CPU count, memory in bytes and `isolated` flag. The flag reports inspected configuration. `--wait` adds a live readiness probe that checks `/workspace` and the loopback interface.

For managed projects, `projects --json` returns `runtime_online` and a `projects` array. `status NAME` and `policy NAME` emit individual JSON objects. `audit NAME` emits [JSON lines](api.md#network-access-and-audit).
