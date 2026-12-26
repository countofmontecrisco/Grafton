# Offline APFS storage

[Overview](../README.md) · [Linux workspace forks](workspaces.md#fork-a-prepared-workspace)

The `mac` storage commands inspect and clone **offline template files** on APFS. They are independent of the Linux disks managed by Apple Container. Skip this guide for normal project work.

## Inspect the store

```sh
grafton mac check
grafton mac storage
grafton mac ls
```

`check` asks the signed helper whether Virtualization.framework is available. `storage` reports the store path, free space, lock state and detected remnant counts. `ls` lists named templates. The default store is under `~/.grafton`.

Before creating templates, `grafton mac storage DIRECTORY` can select an existing empty, private APFS directory. Use an absolute path owned by your account with mode `0700` outside synced folders. The command refuses a symlink or a conflicting store. It pins the directory, volume identity and private marker. Keep `.mac-storage.json` and `.mac-storage.pin` under `~/.grafton` intact. If identity validation fails, verify the original mount and preserve the files.

## Fork an existing template

These commands require an existing offline template listed by `grafton mac ls`. The Linux project installer creates none. Stop all external writers first. For a template named `clean`, run the following commands.

```sh
grafton mac inspect clean
grafton mac fork clean trial
grafton mac inspect trial
```

The destination must be new. The helper stages a clone on the same volume and publishes the finished directory under the chosen name. A failed clone stops the operation. Keep the source and any interrupted staging files until you have checked their ownership and contents.

`inspect` returns disk-only JSON. `logical_bytes` includes sparse regions. `private_bytes` reports blocks private to that disk. `clone_id` can identify matching cloned data on the same volume. Allow space for writes to each copy.

[The APFS test](../tests/apfs.py) uses synthetic sparse files in a temporary store. It checks the signed helper, independent identities, writes to five clones, busy locks, interrupted operations, duplicate names, invalid storage paths and missing records.
