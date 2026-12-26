# Operations and verification

[Overview](../README.md) · [Installation](projects.md#install) · [Isolation](isolation.md)

## Check a project

```sh
grafton version
grafton doctor --json
grafton projects
grafton status work
grafton policy work
grafton audit work
```

The doctor command checks Apple Container connectivity. `status` reports runtime state, whether the project was stopped for idleness, service registration and the presence of a gateway socket. For an end-to-end check, run `grafton open work --ready` and `grafton exec work -- pwd`. Expect `/workspace`. Keep policy output and service logs private. They can identify local paths and granted resources.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Setup stops before compilation | Check the tool and library paths in [installation](projects.md#install). Run `container list` from the same Mac account. |
| Developer image missing | Run `make setup` in the source directory. `make image` explicitly rebuilds the shared developer image tag. Existing VM disks retain their installed files. |
| Capacity refused | Check `grafton node info` and free space on the home and container volumes. Close unused VMs you own. Admission defaults to half of physical RAM and the Mac’s logical CPU count. |
| Project already imported | Open it by the name from `grafton projects`. An existing disk keeps its own checkout. |
| Project shows `offline` or `missing` | Check Apple Container first. Compare `grafton ls --json` with the saved policy before retrying creation. |
| `blocked`, `incomplete` or an identity error | Preserve the records and disk. Verify the owner, permissions and original VM identity. Avoid editing the generation or substituting a host key. |
| A gateway request fails | Confirm the VM is running. Check `policy`, `audit` and `~/.grafton/work/service.log`. The [gateway](api.md) uses the guest’s loopback address. |
| An Apple command fails inside the VM | Check [supported commands and grants](mac-broker.md), the installed Xcode and the output of `command -v xcrun` in the VM. Restart the project after updating Xcode. |
| Simulator inventory returns HTTP 429 | Run one [inventory check](mac-broker.md#use-an-assigned-ios-simulator) at a time. Share its output between parallel tasks. |
| The model is listed but a chat request fails | Check the [MLX service and request limits](mlx.md#troubleshooting-and-revocation). The model list reflects the grant. |
| An SSH alias is stale | Check `ssh -G grafton-work`, the project identity and the install path. Preserve manual edits before disabling a stale alias. Re-enable it with `grafton config work --enable` only after verifying the destination. |
| A local port is reserved | Use a different port. Grafton records viewer and preview ports to keep browser origins separate between VMs. |
| Fork says the source is busy | Leave the VM running. Close shell sessions and stop active guest processes, including servers. |
| Approval expired or target branch exists | Review the new tree and choose an unused `grafton/BRANCH`. See [export](workspaces.md#review-and-export). |

## Persistence and updates

Project records, SSH keys, file snapshots, caches and logs live under the operator's private `~/.grafton`. Apple Container owns the Linux disks. Preserve both and the original Git repositories while a project is in use. Keep the control directory private with mode `0700`.

`--idle-seconds` accepts 0 through 604800. A positive value sets the check interval. Active commands or gateway requests can defer shutdown. `--restore` registers a per-user LaunchAgent. The recovery test stops a disposable VM and loads the saved job through `launchctl`. It checks that the original files and pinned SSH identity survive. An idle marker keeps a reclaimed VM stopped until explicitly resumed. `down` unloads the workspace job. `resume` restores it when the policy requests it.

To replace an installation, finish active commands, stop your projects and run `make setup` with the same prefix. Check `grafton version` and `grafton doctor` before reopening them. For removal, first [retire each workspace](workspaces.md#retire-a-vm) you intend to discard and check for standalone VMs with `grafton ls`. The install target writes `bin/grafton` and the helper files under `libexec/grafton` in your chosen prefix. Removing those files alone leaves the disks, SSH configuration and saved data.

## Tests

Run these targets from source after setup. Use a logged-in Mac account with Apple Container running. Keep room for several disposable VMs. The live tests allocate randomly named workspaces, per-user services and local ports. SSH client tests use a temporary configuration. The T3 runtime archive and container images can remain cached.

| Command | What it checks |
| --- | --- |
| `make test` | C protocol framing, controller tests, standalone VM lifecycle, stream handling, upload integrity, competing writers and file relay |
| `make test-projects` | Git snapshot, file transfer, command output, SSH wake-up, profile safety and tree approval |
| `make test-t3` | Two guest T3 servers over SSH, one shared test script, separate thread results and Mac access in only one VM |
| `make test-isolation` | Guest root boundaries and sibling grant denial |
| `make test-mac` | Parallel Apple tool calls, denial and revocation. Requires full Xcode at `/Applications/Xcode.app` and the iOS Simulator SDK. |
| `GRAFTON_TEST_MLX="$MLX_PORT" make test-mlx` | Real completions, model selection, budgets and grant removal against an existing MLX service |
| `make test-codex` | Offline guest CLI turn and gateway filtering with fixture responses and a synthetic key |
| `make test-forks test-workspaces` | Independent Linux copies, Git review, browser actions, preview tunnel and VNC handshake |
| `make test-recovery` | Reloading a saved service, idle shutdown and resume |
| `make test-apfs` | Signed helper operating on synthetic APFS template files |
| `make sanitize` | C framing tests and standalone CLI integration under AddressSanitizer and UndefinedBehaviorSanitizer |

The default T3 runtime test uses 0.1.18. Use these commands for the second version and optional network checks.

```sh
GRAFTON_TEST_T3=0.1.17 make test-t3
GRAFTON_TEST_FETCH=1 make test
GRAFTON_TEST_REGISTRY=1 GRAFTON_TEST_T3=0.1.18 make test-workspaces
```

These checks use pinned runtime archives, a fixed HTTPS request to example.com, an npm package download with scripts disabled, and an HTTP check of the guest T3 server.

## Test Mac tools and MLX together

Set `SIMULATOR_UDID` to an available, unassigned [iOS Simulator UUID](mac-broker.md#use-an-assigned-ios-simulator) and `MLX_PORT` to the TCP port of a [trusted local MLX service](mlx.md). The model ID defaults to `default_model`. Set `GRAFTON_TEST_MODEL` if your service uses a different ID. The test sends a short synthetic prompt.

```sh
GRAFTON_TEST_SIMULATOR="${SIMULATOR_UDID:?Set the simulator UUID}" make test-mac
GRAFTON_TEST_MLX="${MLX_PORT:?Set the MLX service port}" make test-mlx
GRAFTON_TEST_MAC_TOOLS=1 GRAFTON_TEST_SIMULATOR="$SIMULATOR_UDID" \
  GRAFTON_TEST_MLX="$MLX_PORT" make test-t3
```

The final command runs a project script through T3. It checks the Apple tool output against the Mac, verifies the SDK file stays inside the VM, reads the assigned device and checks that MLX generated a response. The Simulator stays in its current state.

## Benchmarks

Run `make bench-agent` after setup. The [benchmark](../tests/bench_agent.py) requires the same native Codex CLI version on the Mac and in the developer image. To select another installed executable for the test, set `GRAFTON_BENCH_CODEX` to its absolute path. A version mismatch stops the comparison.

The [README chart](../README.md#where-grafton-saves-time) used Codex CLI 0.180.0 on an Apple M5 Max running macOS 27.2.1 with Apple Container 1.8.0. The running Linux VM had 2 vCPUs and 4096 MiB. Each side launched a fresh read-only agent for each run. A loopback fixture issued identical `grep | sort | head` requests against synthetic records. The harness verified every exit code and output.

The chart reports medians from 24 alternating pairs per workload after two warm-up pairs. Timing includes the agent process and tool calls over established test connections. It excludes provisioning, initial attachment and model generation. No account or model is needed.
