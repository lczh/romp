#!/usr/bin/env bash
# Build the Rust library the kernel's record store loads (kernel/record_store.py; rust/crates/romp-ext) and the shadow read
# side (kernel/rust_shadow.py; rust/crates/romp-read), the session host (rust/crates/romp-host) and the mail service
# (bin/romp-mail; rust/crates/romp-mail) into rust/target/ext. Offline: every crate it uses is in the checkout (it needs no
# external one). Optional: without the library the store indexes transcripts in Python.
#
# Hooks, commands, the kernel and a running mail bus start what is in rust/target/ext at any moment, and have no way round a
# program that does not run. So cargo builds in rust/target/cargo, every program is run once, and only then does each take its
# place by a rename.
set -euo pipefail
cd "$(dirname "$0")/../rust"
CARGO="${CARGO:-$(command -v cargo || echo "$HOME/.cargo/bin/cargo")}"
built="$PWD/target/cargo/ext" ext="$PWD/target/ext"
CARGO_TARGET_DIR="$PWD/target/cargo" "$CARGO" build --offline --locked -j "${JOBS:-4}" --profile ext -p romp-ext -p romp-read -p romp-host -p romp-mail
mkdir -p "$ext"
trap 'rm -f "$ext"/.*.new.$$' EXIT
new=()
stage() {   # $1 a file cargo made; then, for a program, the arguments it answers to
    local file="$ext/.$1.new.$$"
    cp "$built/$1" "$file"
    if [ $# -gt 1 ] && ! "$file" "${@:2}" </dev/null >/dev/null; then
        echo "build-rust-ext.sh: the new $1 does not run; rust/target/ext stays as it was" >&2
        exit 1
    fi
    new+=("$1")
}
for lib in libromp_ext.dylib libromp_ext.so; do
    [ ! -e "$built/$lib" ] || stage "$lib"
done
stage romp-read ""                  # ends with its input, which is empty
stage romp-host --probe
stage romp-mail --fingerprint
for f in "${new[@]}"; do
    mv -f "$ext/.$f.new.$$" "$ext/$f"
done
(cd "$ext" && ls -l "${new[@]}")
