# Grafton

**Run Linux and supported Mac commands in one agent sandbox.** Grafton gives each project a Linux VM on your Apple silicon Mac. The agent works in `/workspace` from a shell or a T3 session. It uses the same commands in both.

With **[macOS command pass-through](docs/mac-broker.md)** enabled, a project script can mix Linux and Apple commands in the same shell. Grafton puts the familiar command names on the VM’s `PATH` and routes supported calls to the Mac automatically. The working directory, pipes and output files stay inside the VM.

```sh
git status --short
xcodebuild -version
xcrun --sdk iphonesimulator --show-sdk-version > ios-sdk.txt
```

You choose what the VM can use. The Mac tools grant covers macOS, Xcode and SDK versions. A separate Simulator grant lets `xcrun simctl` see one assigned device. **[MLX access](docs/mlx.md)** lets software in the VM send chat requests to an existing MLX service on the Mac through a local API. Model execution stays on the Mac.

The default VM has no external network interface or mounted Mac folders. Grafton copies the latest Git commit into the VM. You review the agent’s changes and export them to a new local branch. Your checkout and staging area stay in place.

## Where Grafton saves time

We ran the same version of Codex directly on macOS and inside a running Grafton VM. **macOS was faster for one shell call. Grafton was faster for four, eight and sixteen calls.** With sixteen calls, median elapsed time fell by 35%.

![Median time in ms for Codex on macOS versus in Grafton. One call, 59.2 versus 74.8. Four calls, 101.3 versus 81.3. Eight calls, 155.2 versus 113.8. Sixteen calls, 266.0 versus 171.8.](docs/benchmarks.png)

On an Apple M5 Max, both agents executed the same read-only shell pipelines with fixed replies. Timing includes agent startup and command execution. VM startup and model generation are excluded. [Reproduce the benchmark](docs/operations.md#benchmarks)

## Start a project

You’ll need Apple Container and the Xcode command line tools. The tested setup uses Homebrew Python 3.11 or newer and Homebrew json-c. See [installation and prerequisites](docs/projects.md#install) for paths and setup checks.

From the Grafton source directory, with Apple Container running, install for your user account.

```sh
make setup
export PATH="$HOME/.local/bin:$PATH"
grafton doctor
```

Run these commands from the root of a trusted Git repository with at least one commit.

```sh
grafton open . --name work --ready
grafton exec work -- git status --short
grafton open work
```

You’re now in `/workspace` as `agent`, with sudo inside Linux. Try editing a file. Type `exit` to return to the Mac. Next time, `grafton open work` reopens the same VM. For a one-command start with an automatic name, use `grafton open .`.

**Check what you share.** The first `open` copies committed files, including any tracked secrets. It leaves earlier commits and uncommitted edits behind. Reopening keeps the guest’s changes. See [selecting files](docs/workspaces.md#import-scope) to share a smaller snapshot.

## Make Mac tools available in the VM

For the fresh `work` project above, run this on the Mac after leaving the guest shell. The example needs full Xcode and the iOS Simulator SDK.

```sh
grafton configure work --mac-tools --idle-seconds 3600
grafton open work
```

Run the opening example directly in that shell. A T3 agent can run the same script unchanged. Only the supported command forms cross the VM boundary. The grant gives the agent no Mac shell or permission to run project build scripts on the host.

`configure` replaces the VM’s grants. For an existing project, check `grafton policy work` first and repeat the settings you want to keep. See [adding a Simulator](docs/mac-broker.md#use-an-assigned-ios-simulator) or [combining Mac tools and MLX](docs/mlx.md#grant-access-on-the-mac).

## Review and bring changes back

After you exit the guest shell, run this on the Mac.

```sh
grafton export work --review
```

For a changed project, the Mac prints a Git tree ID and a diff. After reviewing the diff, replace `TREE` with that full ID. Approval fails if the tree changed.

```sh
grafton export work --approve-tree TREE
git show --stat grafton/work
grafton down work
```

The new branch starts at the imported commit. You decide whether to merge it. `down` stops the VM and keeps its disk.

## Use it as a T3 node

```sh
grafton t3 work --node
```

This installs the T3 runtime inside the VM and adds `grafton-work` to your Mac’s SSH configuration. Use that SSH host and `/workspace` for the project in T3. The VM stays offline by default. Configure provider access in T3 and grant only the network access it needs. [T3 setup and connection checks](docs/nodes.md)

## Documentation

- [Install, open and reconnect](docs/projects.md) · [T3 and SSH](docs/nodes.md) · [CLI and session protocol](docs/cli.md)
- [macOS command pass-through and Simulator](docs/mac-broker.md) · [MLX from a VM](docs/mlx.md)
- [Git imports, forks, exports and cleanup](docs/workspaces.md) · [File and network grants](docs/api.md)
- [Isolation and trust boundaries](docs/isolation.md) · [How Grafton works](docs/design.md) · [APFS storage](docs/storage.md)
- [Troubleshooting, tests and benchmarks](docs/operations.md)

[MIT license](LICENSE) · [json-c license](docs/json-c-LICENSE.txt)
