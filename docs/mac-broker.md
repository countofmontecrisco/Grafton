# Read Mac tool versions from Linux

[Overview](../README.md) · [Access policy](api.md) · [Isolation checks](isolation.md)

Grant `--mac-tools` to let one VM read four version strings. The Mac runs fixed probes when the gateway starts and stores the validated results in memory. The guest receives the saved values. It cannot choose a Mac executable, working directory, environment or extra arguments through this grant.

The Xcode and SDK probes require the full `/Applications/Xcode.app` installation. The iOS query also needs the iOS Simulator SDK. Run these commands on the Mac.

```sh
grafton up versions --mac-tools
grafton exec versions -- sw_vers -productVersion
grafton exec versions -- xcodebuild -version
grafton exec versions -- xcrun --sdk iphonesimulator --show-sdk-version
grafton exec versions -- xcrun --sdk macosx --show-sdk-version
```

Inside a shell in `versions`, run the same commands without the `grafton exec versions --` prefix. The commands are Linux clients that address the managed gateway on guest loopback. The host enforces the policy even when a caller skips the client.

## Change or remove the grant

To refresh versions after a toolchain change, restart the workspace with `grafton down versions` and `grafton resume versions`. A failed probe is unavailable to the guest.

Run `grafton configure versions` to clear the options on this example workspace. Subsequent version calls are denied. On an existing project, [repeat the options you want to keep](api.md#change-access).

[The gateway test](../tests/mac_gateway.py) reads all four versions, checks denial in a second VM, sends malformed requests and verifies revocation.
