# Project grants and the guest API

[Overview](../README.md) · [Mac tools](mac-broker.md) · [MLX](mlx.md) · [Trust boundaries](isolation.md)

Grafton exposes approved resources on **guest loopback**. Every process in that VM can use them. The Mac operator supplies grants to `grafton up` or `grafton configure`. Scripts inside the VM use the tools or API directly.

| Mac option | What the guest uses |
| --- | --- |
| `--mac-tools` | [`sw_vers`, `xcodebuild` and `xcrun`](mac-broker.md#run-a-script-in-the-vm) for tool and SDK versions |
| `--simulator UUID` | [`xcrun simctl list devices -j`](mac-broker.md#use-an-assigned-ios-simulator) for one assigned device |
| `--model ID --port PORT` | [`GET /v1/models` and `POST /v1/chat/completions`](mlx.md#call-the-service-in-the-vm) through the VM’s MLX endpoint |
| `--grant KEY=FILE` | `GET /files/KEY` for a snapshot of the file, with no directory mount |
| `--allow HOST` | An HTTPS proxy connection to that host on port 443 |

## Managed projects

Create a separate project from the Grafton source directory to try a file grant.

```sh
grafton up sample --grant spec=README.md
grafton exec sample -- curl -fsS http://127.0.0.1:8766/files/spec
grafton policy sample
grafton audit sample
```

`GET /files/KEY` returns the saved bytes as `application/octet-stream` with HTTP 200. An unknown key or a request carrying browser origin, referrer or fetch metadata is denied with 403. Use a command-line HTTP client inside the guest.

Supply up to 16 unique `--grant KEY=FILE` arguments. Use keys with the same format as VM names. A file must be a readable regular file of at most 4 MiB. The final path component cannot be a symlink. Use trusted parent directories. The managed gateway stores snapshots in the private project directory on the Mac. Later edits on the Mac do not change those bytes.

## Change access

**`configure` replaces the options for a running workspace.** Read `policy` first and repeat every grant, restore option and idle setting you want to keep. Omitting the idle interval resets it to zero. Reconfiguration restarts the gateway and can interrupt active clients.

For example, to allow the package registry while keeping the file snapshot and setting a one-hour idle interval, run

```sh
grafton configure sample --grant spec=README.md --allow registry.npmjs.org --idle-seconds 3600
grafton exec sample -- npm install --prefix /tmp/demo --no-fund --no-audit --ignore-scripts --fetch-retries=0 is-number@7.0.0
```

To close both grants and keep the one-hour interval, run `grafton configure sample --idle-seconds 3600`. Files already copied into the VM remain there. For disk removal, see [retiring a VM](workspaces.md#retire-a-vm).

## Network access and audit

The developer image sets proxy variables for the gateway on `127.0.0.1:8766`. Repeat `--allow HOST` for each exact DNS name. The gateway accepts HTTP CONNECT requests for approved hosts on port 443, resolves them on the Mac and checks the IPv4 addresses. It rejects unapproved hosts with 403.

Any guest process can send data to an approved destination. The proxy operates on a TCP connection. It cannot limit paths or accounts on a shared service, or validate the contents of an encrypted session.

`grafton audit sample` prints JSON lines with a Unix timestamp (`time`), method, status and target. Targets use approved keys or names and generic labels for denied destinations. The log rotates at about 2 MiB and retains one previous file. It records gateway requests. Shell activity and transferred file contents are outside this log.

## Standalone bridge

A [standalone VM](cli.md#standalone-vms) can read a file or fetch one fixed HTTPS URL while a foreground bridge runs. From the Grafton source directory, run

```sh
grafton create demo
grafton serve demo --grant spec=README.md --fetch reference=https://example.com/
```

In another Mac terminal, run

```sh
grafton exec demo -- python3 -c 'import urllib.request as u; print(u.urlopen("http://127.0.0.1:8765/files/reference").status)'
```

The relay listens on guest `127.0.0.1:8765`. Use `/files/spec` for the in-memory snapshot and `/files/reference` for a new request to the configured URL. The limit is 16 keys across both resource types. The bridge fixes the full HTTPS URL on the Mac, disables redirects and accepts a 200 response of up to 4 MiB. An unknown key returns 403. An upstream failure returns 502. The bridge serves one request at a time.

Ctrl-C in the first terminal closes the bridge. Stop the VM with `grafton stop demo` and erase it when finished with `grafton delete demo --yes`.
