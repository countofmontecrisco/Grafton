# How Grafton works

[Overview](../README.md) · [Isolation](isolation.md) · [CLI](cli.md)

Grafton uses Apple Container to run Linux on an Apple silicon Mac. The C CLI handles runtime inspection, command attachment, file transfers and the foreground relay. The CLI also embeds a Python controller for Git operations, workspace policy, SSH setup and service management.

## From a checkout to a running project

1. `open` resolves the repository path and pins the current commit. The snapshot path validates the selected Git entries before reserving a workspace.
2. The controller creates a private record in `~/.grafton/NAME`. It asks the runtime to start the developer image with a fresh VM identifier, no network adapter, no DNS and no host mounts.
3. The controller sets up SSH credentials, imports the snapshot into `/workspace` and starts a per-user service. The gateway uses a pinned SSH connection to carry guest loopback requests back to the Mac. The VM stays marked incomplete while provisioning is in progress.
4. Subsequent connections check the VM identity and inspected configuration. A running project with a live service can take the shorter C path for `open`. A stopped project goes through the controller to start its disk and service.

## Command execution

`exec` attaches to a running VM and passes the command and arguments to the guest. `session` keeps that attachment open. The C worker in Linux reads one request at a time and spawns Bash for each command. The Mac validates the reply header and length before returning the payload to the caller. A shared activity lock protects attached commands from idle shutdown.

The optional [T3 node](nodes.md) uses SSH to run its server inside Linux. The SSH alias names one VM and pins the expected generation. A separate VM can have different files and policy even if both started from the same commit.

## How a Mac tool appears in the VM

The guest shell resolves `xcrun` on its ordinary `PATH`. A [small C client](../guest/mac.c) maps a supported argument list to an operation and sends an empty request through the project gateway. For example, `xcrun --sdk iphonesimulator --show-sdk-version` requests `ios-sdk`. The Mac validates the operation against the VM’s policy and returns the saved SDK version. [Simulator inventory](mac-broker.md#use-an-assigned-ios-simulator) uses a live, filtered result. The shell handles pipes and redirection entirely in the VM.

[MLX](mlx.md) uses the same gateway with an HTTP interface. The guest sends the chat request to its own loopback address. The Mac checks the selected model and request budget, connects to the configured local service and relays the response.

## Moving data

| Direction | Mechanism |
| --- | --- |
| Mac to guest | Git snapshot or bundle, explicit `put`, or read-only file grant |
| Guest to Mac tools | Fixed operation selected by the guest client and checked by the Mac |
| Guest to MLX | Chat input and output through the selected model’s local service |
| Guest to Mac | Command output, explicit `pull`, or a proposed patch applied to a temporary Git index |
| Guest to an approved external host | An explicitly granted CONNECT tunnel through the gateway |
| Workspace to workspace | Operator-requested capture of `/workspace` into a temporary archive, extracted in new VMs |

A standalone VM created with `create` has no managed project record. Its optional [foreground bridge](api.md#standalone-bridge) uses a separate relay and port. The [APFS storage commands](storage.md) operate on offline template files independently of Linux workspaces.
