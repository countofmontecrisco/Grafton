# Grafton

**Run a coding agent in its own Linux VM on your Apple silicon Mac.** Grafton copies the latest commit of a Git project into `/workspace`. Work there from a shell, send commands from a script, or connect a T3 session over SSH. Each VM keeps its files when you stop it.

The default VM has no external network interface or mounted Mac folders. The agent can change its copy of the code. You review the result on the Mac and export it to a new local branch. Your current checkout and staging area stay in place.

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

## Review and bring changes back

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
- [Git imports, forks, exports and cleanup](docs/workspaces.md) · [File and network grants](docs/api.md) · [Mac version queries](docs/mac-broker.md)
- [Isolation and trust boundaries](docs/isolation.md) · [How Grafton works](docs/design.md) · [APFS storage](docs/storage.md)
- [Troubleshooting, tests and benchmarks](docs/operations.md)

[MIT license](LICENSE) · [json-c license](docs/json-c-LICENSE.txt)
