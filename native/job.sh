exec 2>&1
set -euo pipefail
root=$(mktemp -d)
mkdir "$root/src"
cd "$root/src"
/usr/bin/tar -xf -
# Optional project settings are data, never a sourced shell script.
if [[ -f .grafton-test.env && ! -L .grafton-test.env ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
        [[ -z "$line" || "$line" == "#"* ]] && continue
        [[ "$line" =~ ^TEST_RUNNER_[A-Za-z0-9_]+= ]] || exit 2
        value=${line#*=}
        [[ "$value" != "@workspace" ]] || value=$PWD
        export "${line%%=*}=$value"
    done < .grafton-test.env
fi
action=$1
project=$2
scheme=$3
only=$4
case "$project" in
    *.xcodeproj) kind=-project ;;
    *.xcworkspace) kind=-workspace ;;
    *) exit 2 ;;
esac
args=("$kind" "$project" -scheme "$scheme" -derivedDataPath "$root/DerivedData" -disableAutomaticPackageResolution)
if [[ "$action" == test ]]; then
    device=$(/usr/bin/xcrun simctl list devices available -j | /usr/bin/python3 -c '
import json,sys
devices=json.load(sys.stdin)["devices"]
ids=[d["udid"] for k,v in devices.items() if ".iOS-" in k for d in v if d.get("isAvailable") and "iPhone" in d.get("deviceTypeIdentifier","")]
if not ids: sys.exit("Template needs an available iPhone simulator")
print(ids[0])')
    args+=(-destination "platform=iOS Simulator,id=$device" -parallel-testing-enabled NO -test-timeouts-enabled YES)
    if [[ -n "$only" ]]; then args+=("-only-testing:$only"); fi
else
    args+=(-destination "generic/platform=iOS Simulator")
fi
/usr/bin/xcodebuild "$action" "${args[@]}" CODE_SIGN_IDENTITY=- -quiet
