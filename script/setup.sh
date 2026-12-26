#!/bin/bash
# One-time operator setup. No package installs, project imports or permission changes.
set -euo pipefail
cd "$(dirname "$0")/.."
export PREFIX="${PREFIX:-$HOME/.local}"
stop_setup() { printf 'Grafton setup stopped. %s\n' "$*" >&2; exit 1; }
[[ "$(uname -s)" = Darwin && "$(uname -m)" = arm64 ]] ||
  stop_setup 'Use an Apple silicon Mac and a native shell.'
[[ "$EUID" != 0 ]] || stop_setup 'Run setup from your regular Mac account.'
for tool in cc xcrun xxd container python3; do
  command -v "$tool" >/dev/null || stop_setup "Missing $tool. See docs/projects.md for prerequisites."
done
xcrun -f clang >/dev/null || stop_setup 'Install the Xcode Command Line Tools.'
runtime=/opt/homebrew/bin/container
[[ -x "$runtime" ]] || runtime=/usr/local/bin/container
[[ "$runtime" -ef "$(command -v container)" ]] ||
  stop_setup 'Use Apple Container in /opt/homebrew/bin or /usr/local/bin.'
python=/opt/homebrew/bin/python3
[[ -x "$python" ]] || python=/usr/bin/python3
"$python" -I -c 'import sys; sys.exit(sys.version_info < (3, 11))' ||
  stop_setup 'Install Homebrew Python 3.11 or later.'
json_c=${JSON_C:-/opt/homebrew/opt/json-c}
[[ -f "$json_c/lib/libjson-c.a" && -f "$json_c/include/json-c/json.h" ]] ||
  stop_setup 'Install json-c or set JSON_C to its prefix.'
if ! "$runtime" list -q >/dev/null 2>&1; then
  "$runtime" system start --disable-kernel-install </dev/null ||
    stop_setup 'Finish Apple Container setup with container system start, then retry.'
fi
make grafton
images=$(./grafton images --json)
if ! "$python" -I -c 'import json,sys; sys.exit(not any(i in ("grafton-dev:0.3","docker.io/library/grafton-dev:0.3") for i in json.load(sys.stdin)))' <<< "$images"; then
  printf '%s\n' 'Building the developer image. This step uses the network.'
  make image
fi
make install
"$PREFIX/bin/grafton" doctor --json
printf 'Grafton is ready. From a trusted Git checkout, run %s/bin/grafton open .\n' "$PREFIX"
