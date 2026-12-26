# Install and open a project

[Overview](../README.md) · [T3 and SSH](nodes.md) · [Project lifecycle](workspaces.md)

## Install

Build from the source directory as the Mac user who will run Grafton. Use a native arm64 shell in a logged-in macOS session. The release checks ran on macOS 27.2.1 with Apple Container 1.8.0 and Python 3.15.3.

| Requirement | What setup checks or uses |
| --- | --- |
| Apple silicon Mac | `uname -m` reports `arm64`. The project service uses your per-user `launchd` domain. |
| Apple Container | `container` on your PATH resolves to the installation under `/opt/homebrew/bin` or `/usr/local/bin`. Complete its initial kernel setup first. |
| Apple development tools | Clang, make, Git, xcrun, codesign, xxd and the macOS SDK. |
| Python | The controller uses `/opt/homebrew/bin/python3` when present and otherwise `/usr/bin/python3`. It needs 3.11 or newer. |
| json-c | The header and static library under `/opt/homebrew/opt/json-c`. Set `JSON_C` to the prefix for another installation. |
| Space | Project creation checks for at least 8 GiB free on the home volume. Allow extra room for images and project data in Apple Container storage. |

Run `container list` first. If the service is stopped, start it with `container system start` and finish any kernel setup. Then run

```sh
make setup
export PATH="$HOME/.local/bin:$PATH"
grafton version
grafton doctor --json
```

Expect `0.14.1` and a JSON response containing `"service":"running"`. Keep the PATH entry in your shell configuration if needed.

Setup builds the host executable and an arm64 Linux relay. It builds the `grafton-dev:0.3` developer image when absent and installs the executable under `~/.local/bin` with helpers under `~/.local/libexec/grafton`. The initial build needs internet access for build dependencies and images. Use `make setup PREFIX="$HOME/tools"` to choose a different prefix, then add its `bin` directory to PATH. Keep the install path stable because the project service and SSH configuration refer to it.

## Open your first project

From the root of a trusted Git checkout, `grafton open .` takes a snapshot of the latest commit, starts a Linux VM and opens a shell in `/workspace`. Type `exit` to leave the shell. The VM stays available until it stops.

For an explicit name and a noninteractive start, use

```sh
grafton open . --name work --ready
grafton projects
grafton exec work -- id -un
grafton exec work -- pwd
grafton exec work -- git status --short
```

The expected account is `agent`. The expected directory is `/workspace`. A fresh snapshot has a clean Git status. The account has passwordless sudo **inside the VM**. Check [what gets copied](workspaces.md#import-scope) before pointing Grafton at sensitive code.

A name starts with a lowercase ASCII letter and contains up to 40 lowercase letters, digits or hyphens. Without `--name`, Grafton derives one from the directory name. A checkout must have a committed SHA-1 HEAD. The default snapshot rejects submodule entries.

## Return to work

```sh
grafton open work
```

An existing name reuses its disk. A directory resolves to the existing project for that path. If there are multiple imports, choose the project by name. Grafton does not refresh the guest when your Mac branch changes.

`grafton open work --ready` wakes a stopped project without opening a shell. `grafton exec` and `grafton session` expect a running VM. Use `grafton down work` to stop it while retaining the disk. Projects created by `open` have a one-hour idle interval by default.

Use [review and export](workspaces.md#review-and-export) to recover edits on the Mac. To connect a coding client, follow [T3 and SSH](nodes.md) or the [session protocol](cli.md#repeated-commands).
