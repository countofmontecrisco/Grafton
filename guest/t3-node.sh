# Executed only inside the selected Linux VM. The archive is supplied on stdin.
set -eu
umask 077
action=$1
version=$2
project=$3
test "$(uname -s)" = Linux && test "$(uname -m)" = aarch64 || exit 70
test "$(id -un)" = agent && test "$HOME" = /home/agent || exit 70
versions=$HOME/.t3/runtime/versions
target=$versions/$version
runtime=$target/t3
ready() {
    test -x "$runtime" &&
    test "$(cat "$target/.install-complete" 2>/dev/null)" = "$version" &&
    test "$(timeout 12 "$runtime" --version 2>/dev/null)" = "t3 v$version"
}

case "$action" in
    probe)
        if ready; then exit 0; fi
        if test -e "$target" || test -L "$target"; then exit 71; fi
        exit 72 ;;
    install)
        mkdir -p "$versions" || exit 77
        stage=$(mktemp -d "$versions/.grafton-XXXXXXXX") || exit 77
        trap 'rm -rf -- "$stage"' EXIT
        # A short stdin transfer must never reach tar or the installed runtime.
        archive=$stage/.transfer
        cat > "$archive" || exit 77
        digest=$(sha256sum < "$archive") || exit 77
        test "${digest%% *}" = "$4" || exit 76
        tar -xzf "$archive" -C "$stage" --strip-components=1 --no-same-owner --no-same-permissions || exit 78
        rm -f -- "$archive"
        test "$(timeout 12 "$stage/t3" --version)" = "t3 v$version" || exit 73
        printf '%s\n' "$version" > "$stage/.install-complete"
        mv -Tn "$stage" "$target"
        ready || exit 73 ;;
    register)
        ready || exit 71
        cd /workspace
        if ! test -e "$HOME/.t3/userdata/environment-id" &&
           ! test -e "$HOME/.t3/userdata/settings.json"; then
            "$runtime" environment name "Grafton / $project" --log-level error || exit 74
        fi
        log=$(mktemp)
        trap 'rm -f -- "$log"' EXIT
        if ! "$runtime" project add /workspace --title "$project" --log-level error > "$log" 2>&1; then
            grep -Fq "ProjectAlreadyExistsError: An active project already exists for '/workspace'." "$log" || exit 75
        fi
        # Preserve existing global and per-user tools. Desktop also resolves the
        # pinned version directly, even when a different system t3 is on PATH.
        if ! command -v t3 >/dev/null 2>&1; then
            mkdir -p "$HOME/.local/bin"
            if ! test -e "$HOME/.local/bin/t3" && ! test -L "$HOME/.local/bin/t3"; then
                ln -s "$runtime" "$HOME/.local/bin/t3"
            fi
        fi ;;
    *) exit 64 ;;
esac
