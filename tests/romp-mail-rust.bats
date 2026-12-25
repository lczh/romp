#!/usr/bin/env bats

# The mail service's suites a second time, with its commands on the Rust program (rust/crates/romp-mail; STATE/rust-mail), which
# becomes the Python one for whatever it does not do: so each suite fails where that is more than it should be. Skipped where the
# program is not built: scripts/build-rust-ext.sh builds it, and CI does not.

HERE="$(cd "$(dirname "$BATS_TEST_FILENAME")" && pwd)"

on_rust() {   # $1 the suite, $2 the least number of tests it must have run
    [ -x "$HERE/../rust/target/ext/romp-mail" ] || skip "scripts/build-rust-ext.sh was not run"
    # a bats inside a bats: none of the outer run's own variables
    run env $(env | sed -n 's/^\(BATS_[A-Za-z_]*\)=.*/-u \1/p') ROMP_MAIL_RUST=1 "$BATS_ROOT/bin/bats" --tap "$HERE/$1"
    printf '%s\n' "$output"
    [ "$status" -eq 0 ]
    [ "$(grep -c '^ok ' <<<"$output")" -ge "$2" ]
    ! grep -q '^not ok \|# skip' <<<"$output"
}

@test "the commands pass on Rust" { on_rust romp-postal.bats 28; }
@test "the drain hook passes on Rust" { on_rust romp-postal-drain-hook.bats 3; }
@test "the ensure hook passes on Rust" { on_rust romp-postal-ensure-hook.bats 14; }
@test "the revive hook passes on Rust" { on_rust romp-postal-revive-hook.bats 9; }
