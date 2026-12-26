# Isolation and trust boundaries

[Overview](../README.md) · [Grant configuration](api.md) · [Export review](workspaces.md#review-and-export)

Grafton is for **one trusted Mac operator** running code in separate Linux VMs. Treat the entire guest, including its root account, as untrusted. Two clients of one VM can read the same files, use the same grants and affect each other's processes. Use different VMs when that would be unsafe.

## What stays on the Mac

A default project VM has no external network interface, published ports or mounted Mac folders. A project snapshot supplies committed file contents. Anything included in the snapshot, including a tracked secret, is available to guest root. Full-history imports expose earlier commits too. Forks can carry ignored files and credentials copied into `/workspace`.

Grafton checks runtime labels and inspected configuration before attaching. Managed projects also have a generation identifier tied to the workspace record. The runtime checks include network interfaces, mounts, published ports and sockets, devices, DNS, Rosetta and nested virtualization. A mismatch can block access. The `isolated` field summarizes configuration.

## What crosses the boundary in the documented workflows

Only the operator should be able to invoke Grafton on the Mac. The command reference describes the tested workflows. It is not an access control list. Existing automation can set additional permissions. Inspect `grafton policy NAME` on any retained VM before giving it to another client. If any grant is unexpected, stop and review it or start a fresh VM.

- **Commands** run in Linux. Hand an agent the guest shell, a VM-specific SSH connection or already opened [session pipes](cli.md#repeated-commands). A tool that runs on the Mac with your account can use other Mac commands too.
- **Files** cross through imports, uploads, downloads, approved snapshots and Git export. Removing a grant cannot recall bytes already sent.
- **Network access** starts closed to external destinations. Each [allowed host](api.md#network-access-and-audit) creates an outbound channel. VMs with access to the same service can communicate through it.
- **[Mac commands](mac-broker.md)** start as ordinary guest programs. The gateway checks each operation against the VM’s policy. The version grant exposes saved version strings. The separate Simulator grant exposes the runtime, UUID, availability and current state of one device.
- **[MLX requests](mlx.md)** can carry workspace content to the selected Mac service. Its operator and logs may see that content. Give a VM access only to a trusted endpoint. Different VMs can share the same service, including any state that service retains.
- **Interactive clients** handle untrusted output. Review SSH forwarding and environment settings. Keep terminal clipboard and remote-control extensions off. Use a separate browser profile for guest pages and disable clipboard and file sharing in remote viewers.
- **Export** writes Git objects to the original repository. Review the full proposed tree before accepting it. Treat the resulting branch as untrusted until you inspect its scripts, links, build rules and configuration. Keep automatic build tools away from unreviewed changes.

## What the tests demonstrate

[The isolation test](../tests/isolation.py) starts two disposable VMs and checks each as guest root. Both see only `lo`, distinct contents at the same path, no tested Mac home or volume paths and no standard Docker or containerd control socket. Each can read its own file grant. Requests for the sibling grant return HTTP 403. Substituting the other VM's generation in a disposable workspace record blocks execution.

[The project tests](../tests/projects.py) exercise stale SSH aliases, incomplete provisioning state, modified permission records, simultaneous wake-ups and changed export trees. [The fork tests](../tests/forks.py) check distinct keys and identities, independent edits and empty inherited grants.

The Mac account, Grafton service, Apple Container, virtualization stack and VM transport remain trusted. The gateway runs with the operator's privileges. These are behavioral tests of specific interfaces. They cannot establish immunity to VM escapes, parser flaws, resource exhaustion or a compromised host.

## If something looks wrong

Disconnect clients, disable the alias with `grafton config work --disable` and stop the VM with `grafton down work`. Preserve the policy, audit records and relevant output privately. Keep credentials and source code out of public reports. Rotate any exposed credentials through their issuer. Investigate an identity mismatch before reconnecting or replacing keys.
