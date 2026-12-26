#!/bin/sh
# Execute inside the template's standard user GUI session.
set -eu
test "$(id -u)" != 0
test "$(sysctl -n kern.hv_vmm_present)" = 1
cd "$(dirname "$0")"
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/.local/bin"
install -m 755 grafton-worker "$HOME/.local/bin/grafton-worker"
job="$HOME/Library/LaunchAgents/dev.grafton.worker.plist"
plutil -create xml1 "$job"
plutil -insert Label -string dev.grafton.worker "$job"
plutil -insert ProgramArguments -json '[]' "$job"
plutil -insert ProgramArguments.0 -string "$HOME/.local/bin/grafton-worker" "$job"
plutil -insert RunAtLoad -bool YES "$job"
plutil -lint "$job"
