# T3 and SSH

[Overview](../README.md) · [Open a project](projects.md) · [Access boundaries](isolation.md)

A Grafton VM can be the SSH environment for a T3 project. The server, workspace and shell commands run in that VM. Grafton also works on its own.

## Prepare the VM

From a trusted repository root on your Mac, run

```sh
grafton open . --name work --ready
grafton t3 work --node
grafton projects
```

If `work` already exists, use `grafton open work --ready` for the first step.

The second command installs a pinned Linux arm64 T3 runtime, registers `/workspace` in the guest and enables the SSH alias `grafton-work` on your Mac. Use that alias as the SSH host in T3. Select `/workspace` in that environment for a new thread. Configure the model in T3. The Grafton command does not move existing threads or copy Mac provider credentials.

**Preparing a node leaves the default VM offline.** A guest process needs [explicit network access](api.md#network-access-and-audit) to reach an external service. The service must support the proxy, and authentication belongs to the T3 environment. Any credential you store in the VM is readable by guest root.

For another project, choose another VM name and use its own alias. All sessions pointed at one alias share that VM's files and grants.

## Use Mac tools and MLX from a thread

Set the grants on the Mac before connecting. The agent runs the same commands as a user at the VM’s shell. For example, with [Mac tools](mac-broker.md) enabled, ask it to run `xcrun --sdk iphonesimulator --show-sdk-version > ios-sdk.txt`. The result appears in `/workspace/ios-sdk.txt` in that VM. A project script can also use [the local MLX endpoint](mlx.md) when granted. This does not switch the model that powers the T3 thread.

## Check the destination

For a shell over the private SSH configuration, run `grafton ssh work` while the VM is running. To test the alias separately from the Mac, check the effective SSH profile and then connect.

```sh
ssh -G grafton-work
ssh -T grafton-work 'hostname; id -un; cd /workspace && pwd'
```

For `work`, the second command should print

```text
grafton-work
agent
/workspace
```

A connection through the alias can wake a stopped VM. The profile uses a dedicated key and a pinned host key. Review effective `sendenv`, `setenv`, `identityfile` and forwarding settings before connecting. Other SSH configuration files can add settings. Avoid forwarding Mac credentials.

## Manage access

- `grafton t3 work --node --no-alias` prepares the guest and leaves your SSH client configuration alone.
- `grafton config work --enable` enables SSH independently of T3. Grafton adds an Include to `~/.ssh/config` pointing at a private file under `~/.grafton`. It refuses to replace an edited profile.
- `grafton config work` prints the workspace SSH configuration. Use `ssh -G grafton-work` to see what the SSH client will apply to the alias.
- `grafton config work --disable` removes the managed alias. Disconnect existing clients separately.
- `grafton down work` stops the VM. Disable the alias first if you want to prevent clients from waking it.

## Runtime versions

The tested runtime versions are `0.1.17` and `0.1.18`. Grafton checks locally installed T3 Desktop app metadata and defaults to `0.1.18` when absent. You can choose a pinned version explicitly.

```sh
grafton t3 work --node --runtime-version 0.1.18
```

The Mac verifies the archive size and SHA-256 and caches it under `~/.grafton/.runtimes`. The VM checks the SHA-256 again before extraction. If the transfer fails that check, Grafton discards it and retries once if the runtime is still absent. This transfer needs no external guest network grant.

Repeating setup checks the installed runtime and registers the project again. An incomplete installation stops setup and preserves the existing guest files.

`grafton projects --json` reports the last prepared `t3_version` and the local `ssh_status`. Verify a live connection separately.

## Loopback access

For an HTTP connection to the guest server from the Mac, run `grafton t3 work --local 3773` after preparing the node. Use a free local port for each VM. Ctrl-C closes the foreground tunnel. `grafton t3 work --stop` stops the guest server started by this command. Keep any pairing information private.

## What the routing test covers

[The T3 test](../tests/t3_nodes.py) prepares two VMs with distinct environment IDs, stops them, then starts concurrent SSH connections and T3 servers. Both threads run the same project script. Only the granted VM returns Mac command output. The test checks that the files stay in the correct VM and the Mac checkout stays clean.

The instructions for the tool call come from a deterministic fixture in each VM. The [optional combined check](operations.md#test-mac-tools-and-mlx-together) runs Apple commands, reads the assigned Simulator’s status and sends a separate chat request to a real MLX service.
