#!/usr/bin/env bash
# Build the Rust library the kernel's record store loads (kernel/record_store.py; rust/crates/romp-ext) and the shadow read
# side (kernel/rust_shadow.py; rust/crates/romp-read) and the session host (rust/crates/romp-host) into
# rust/target/ext. Offline: every crate it uses is in the checkout (it needs no external one). Optional: without the
# library the store indexes transcripts in Python.
set -euo pipefail
cd "$(dirname "$0")/../rust"
CARGO="${CARGO:-$(command -v cargo || echo "$HOME/.cargo/bin/cargo")}"
CARGO_TARGET_DIR="$PWD/target" "$CARGO" build --offline --locked -j "${JOBS:-4}" --profile ext -p romp-ext -p romp-read -p romp-host
ls -l target/ext/libromp_ext.* target/ext/romp-read target/ext/romp-host
