# Project workspaces

[Start here](projects.md) · [Grants](api.md) · [T3 and SSH](nodes.md)

Use one VM per project or per group of processes that can safely share files and permissions. Run the commands below on the Mac.

## Import scope

| What you want to share | Command |
| --- | --- |
| The current commit's files, without parent history | `grafton open . --name work --ready` |
| Selected committed paths only | `grafton up subset --repo . --include index.html --include "selected folder"` |
| The current commit and its reachable history | `grafton up history --repo .` |
| A clean developer VM | `grafton up empty` |
| The current commit and its reachable history in an existing empty VM | `grafton import empty .` |

These are separate examples. Replace the example paths with files or directories tracked in your repository. A full-history import can disclose deleted secrets. `import` also accepts repeated `--include PATH` to create a selected snapshot.

Grafton reads committed data from Git. Staged, unstaged and untracked working-copy edits stay on the Mac. Snapshot imports copy tracked blobs, file modes and symlinks into a new single-commit guest repository. A Git LFS pointer stays a pointer. Selected paths are literal and relative to the repository root. Missing paths and selected submodule entries cause an error.

`grafton policy work` shows the original Mac path and commit (`repo` and `base`). Snapshots also record the guest commit (`guest_base`) and selection (`include`). Keep the original repository and base commit available until export. There is no continuous file sync.

## Work and stop

| Command | Effect |
| --- | --- |
| `grafton projects` | List project state, T3 runtime record and SSH alias status. |
| `grafton open work` | Wake the VM if necessary and enter `/workspace`. |
| `grafton exec work -- git status --short` | Run a command in a running VM. |
| `grafton status work` | Read VM state, idle status and service indicators as JSON. |
| `grafton down work` | Unload the workspace service and stop the VM. Files persist. |
| `grafton resume work` | Start the retained VM and reestablish its gateway. |

A new managed VM defaults to 2 CPUs and 4096 MiB. `up` and `fork` accept `--cpus` and `--memory` in MiB. Check `grafton node info` for local capacity. The CPU and memory checks count other running Apple Container VMs too.

`open` sets a one-hour idle interval for new projects. `up` defaults to zero, which disables idle shutdown. To change it, review [how configuration replaces grants](api.md#change-access) first. Active attachments hold a lease. Background processes can keep the VM running. Use `down` when you need a definite stop.

## Fork a prepared workspace

To try independent changes from the same starting point, close active clients and stop guest writers. Keep the source VM running.

```sh
grafton fork work first second
grafton projects
```

Grafton reads `/workspace` once, then unpacks the archive into each new VM. This includes `.git`, the index, local edits, untracked files and ignored files such as build caches. Remove sensitive files before forking. A file previously saved from a grant is just another file. The guest home directory and running processes stay behind.

Each child gets its own disk, VM identity and SSH keys. The children share the original export base and start with empty grants. Prepare T3 separately for each child you want to connect. The CLI rejects a busy source, duplicate names and insufficient capacity. The archive limit is 2 GiB. Keep at least 10 GiB free before capture and allow space for every copy. This Linux operation uses an archive. [APFS cloning](storage.md) applies separately to offline disk templates.

## Review and export

1. Run `grafton policy work` to check the destination repository and base commit. `grafton diff work` gives a quick guest-generated view.
2. Run `grafton export work --review`. The Mac applies the patch to a temporary index based on the original commit, writes Git objects in that repository and prints the candidate tree ID followed by its diff. It creates no branch yet. An empty review produces no output.
3. Inspect the whole diff, including paths outside an original selection, permissions, links, scripts and dependency changes. Review binary data separately in isolation. The proposed content comes from the guest.
4. After review, replace `TREE` with the full 40-character ID in `grafton export work --approve-tree TREE`. If the content changes, repeat the review. Grafton refuses a stale approval.
5. Inspect the resulting branch with `git show --stat grafton/work` in the original checkout.

Export combines guest changes into a single commit whose parent is the original import. It includes nonignored new files and keeps the Mac's checked-out branch, staging area and working files intact. It never pushes. The default branch name is `grafton/work`. To avoid an existing branch, add `--branch grafton/second-review` to the approval command.

`--summary` prints just the tree ID to stdout for a nonempty patch. Changed paths and warnings go to stderr. A plain `grafton export work` can create a branch immediately for ordinary edits. Sensitive changes such as symlinks, executable bits and project instructions require explicit approval. Prefer the review flow for every export. Patches over 128 MiB, empty exports and existing target branches are refused.

## Retire a VM

Export anything you need first. Disconnect clients. If you enabled an alias, remove it with `grafton config work --disable`. Then run

```sh
grafton down work
grafton revoke work
```

**Revocation removes the workspace record, export base, audit files, grants and keys.** It leaves the stopped Linux disk. To permanently erase that disk, run `grafton delete work --yes`. To keep working later, stop after `down` and keep the workspace record.
