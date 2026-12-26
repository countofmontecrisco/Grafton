# macOS command pass-through

[Overview](../README.md) · [Grants](api.md) · [T3 sessions](nodes.md) · [Isolation](isolation.md)

An agent runs a project script inside its Linux VM. The script calls `xcrun` or `xcodebuild` by name, without a `grafton` prefix. Grafton puts small command-line clients on the VM’s `PATH`. They handle the trip to the Mac and write the result back to the calling process. The agent never needs to select a host or start a second session.

## Enable the tools on the Mac

Use a full Xcode installation at `/Applications/Xcode.app` with the iOS Simulator SDK for these examples. From a trusted Git repository, create a project and give it the Mac tools grant.

```sh
grafton open . --name work --ready
grafton configure work --mac-tools --idle-seconds 3600
grafton open work
```

The first two commands prepare the project. The last opens its shell. If you already have a running project, inspect `grafton policy work` first. [Configuring a VM replaces its grants](api.md#change-access), including any MLX, file or network access you omit.

## Run a script in the VM

Run this in the guest shell, in a project script or in a T3 session attached to the same VM.

```sh
sw_vers -productVersion
xcodebuild -version
xcrun --sdk macosx --show-sdk-version
xcrun --sdk iphonesimulator --show-sdk-version > ios-sdk.txt
cat ios-sdk.txt
git status --short
```

The shell creates `ios-sdk.txt` in the VM’s current directory. A successful call returns zero. A denied, unavailable or unsupported call returns a nonzero status. As with any shell redirection, `>` can create an empty file even when a command fails.

These four forms are the scope of `--mac-tools`. The Mac gathers and validates the versions when the project gateway starts. Parallel scripts can read the saved results without starting new Mac processes or consuming the rate limit for live Simulator calls. If Xcode changes, run `grafton down work` and `grafton resume work` on the Mac to refresh them. A failed probe stays unavailable until the next start.

## Use an assigned iOS Simulator

The operator chooses one available iOS Simulator on the Mac. Set `SIMULATOR_UDID` in the Mac shell to its UUID from Xcode’s Devices and Simulators window. This example keeps the version grant and adds read-only Simulator access.

```sh
grafton configure work --mac-tools --simulator "${SIMULATOR_UDID:?Set the simulator UUID}" --idle-seconds 3600
grafton open work
```

Inside the VM, use the standard command.

```sh
xcrun simctl list devices -j
```

The JSON contains one device named `assigned`, its UUID, iOS runtime, availability and current state. The Mac filters out every other device, the original device name and host filesystem paths. The grant permits inventory only. It cannot launch an app or run a process on the Simulator.

Inventory reads are live. Grafton runs one at a time across the Mac account. Each VM can make a burst of six calls and regains two calls per second. A busy or rate-limited request exits nonzero with HTTP 429. Space out repeated checks and reuse the JSON within a script.

Only one Grafton workspace under the same Mac account can hold the assignment, even while stopped. Remove it before assigning the device elsewhere. Simulator grants cannot be combined with `--restore`.

## Check or remove access

On the Mac, inspect the current configuration and recent gateway requests. The final command removes all grants and keeps the one-hour idle interval.

```sh
grafton policy work
grafton audit work
grafton configure work --idle-seconds 3600
```

A command can remain on the guest’s `PATH` after revocation. The gateway on the Mac checks every call, including requests that bypass the client. It accepts a fixed operation name. A VM cannot supply a shell command, host path, custom environment, extra arguments or another device UUID. The grants above do not authorize Xcode builds or tests on the host.

The [Mac gateway test](../tests/mac_gateway.py) checks the four versions, invalid calls, revocation and optional device isolation. The [T3 test](../tests/t3_nodes.py) runs an identical shell script in two projects and checks the results against the Mac. See [verification commands](operations.md#tests).
