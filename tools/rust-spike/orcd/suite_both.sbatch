#!/bin/bash
# The whole suite in both modes (suite_both.py). $M/code.tgz is one commit's `git archive`, unpacked on each node's own disk (the
# shared scratch takes minutes over a checkout's files). `sbatch --array=99 …` builds the Rust library into $M first; the
# array 0-11 follows it with --dependency=afterok. Logs and results stay on scratch.
#SBATCH --job-name=romp-fix-m1-suite
#SBATCH --account=mit_general
#SBATCH --partition=mit_preemptable
#SBATCH --exclude=node1305,node1623,node2641,node4301,node4500
#SBATCH --array=0-11
#SBATCH --ntasks=1
#SBATCH --cpus-per-task=8
#SBATCH --mem=16G
#SBATCH --time=01:00:00
#SBATCH --requeue
#SBATCH --output=%x_%A_%a.out
M="$HOME/orcd/scratch/agents/romp_fix/m1"
R="$HOME/orcd/scratch/agents/romp_fix"
[ "$SLURM_JOB_PARTITION" = mit_quicktest ] && SUITE_OF=24     # 15 minutes a job there: smaller shards, --array=0-23%6
export TMPDIR="/tmp/romp-m1-$SLURM_JOB_ID" HF_HOME="$R/hf_cache"
mkdir -p "$TMPDIR/code"
cleanup() { trap '' SIGTERM SIGINT SIGQUIT; rm -rf "$TMPDIR"; kill -TERM -$$ 2>/dev/null; wait; }
trap cleanup SIGTERM SIGINT SIGQUIT
tar -xzf "$M/code.tgz" -C "$TMPDIR/code" || exit 2
cd "$TMPDIR/code" || exit 2
if [ -f "$M/suite_both.py" ]; then cp "$M/suite_both.py" tools/rust-spike/orcd/; fi    # the runner alone, newer than the archive
if [ "$SLURM_ARRAY_TASK_ID" = 99 ]; then
    export CARGO_HOME="$R/cargo" RUSTUP_HOME="$R/rustup" CARGO="$R/cargo/bin/cargo"
    srun --ntasks=1 bash -c 'scripts/build-rust-ext.sh && "$HOME/miniforge3/bin/python3" -m unittest tests.test_record_store' \
        && cp rust/target/ext/libromp_ext.so "$M/libromp_ext.so"
else
    export ROMP_EXT_LIB="$M/libromp_ext.so"
    srun --ntasks=1 --cpus-per-task="$SLURM_CPUS_PER_TASK" "$HOME/miniforge3/bin/python3" tools/rust-spike/orcd/suite_both.py \
        run "$SLURM_ARRAY_TASK_ID" "${SUITE_OF:-12}" "$M/suite"
fi
rc=$?
cd /; rm -rf "$TMPDIR"
if [ $rc -ge 128 ]; then sleep 300; exit 143; fi
exit $rc
