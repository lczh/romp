#!/bin/bash
# The whole suite in both modes (suite_both.py), from ~/orcd/scratch/agents/romp_fix/m1 (the code of one commit, `git archive`).
# Build first, once: srun … bash -c 'cd $M/romp && CARGO=… scripts/build-rust-ext.sh'. Logs and results stay on scratch.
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
export TMPDIR="/tmp/romp-m1-$SLURM_JOB_ID" HF_HOME="$HOME/orcd/scratch/agents/romp_fix/hf_cache"
mkdir -p "$TMPDIR"
cleanup() { trap '' SIGTERM SIGINT SIGQUIT; rm -rf "$TMPDIR"; kill -TERM -$$ 2>/dev/null; wait; }
trap cleanup SIGTERM SIGINT SIGQUIT
srun --ntasks=1 --cpus-per-task="$SLURM_CPUS_PER_TASK" "$HOME/miniforge3/bin/python3" "$M/romp/tools/rust-spike/orcd/suite_both.py" \
    run "$SLURM_ARRAY_TASK_ID" "${SUITE_SHARDS:-12}" "$M/suite"
rc=$?
rm -rf "$TMPDIR"
if [ $rc -ge 128 ]; then sleep 300; exit 143; fi
exit $rc
