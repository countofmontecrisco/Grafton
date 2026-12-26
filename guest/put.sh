# Run inside the guest. EOF can arrive early, so only a verified final record
# can publish the file. The destination is a validated basename in /workspace.
set -eu
umask 077
reply() {
    # Wait for the sender to see the final status before closing stdout.
    printf '%s' "$1"
    IFS= read -r unused || :
}
if test -e "$1" || test -L "$1"; then
    reply E
    exit 0
fi
stage=$(mktemp .grafton-put.XXXXXXXXXX)
trap 'rm -f -- "$stage"' EXIT
trap 'exit 1' HUP INT TERM
printf R
{
    while :; do
        IFS= read -r size
        test "$size" = 0 && break
        test "$size" -gt 0 && test "$size" -le 1048576 || exit 1
        # Read exactly one block without consuming any of the next header.
        dd bs="$size" count=1 iflag=fullblock status=none
    done
} > "$stage"
IFS= read -r expected
actual=$(sha256sum < "$stage")
test "${actual%% *}" = "$expected"
# Atomic no-replace, even if another writer created a directory or symlink.
ln -T -- "$stage" "$1"
reply K
