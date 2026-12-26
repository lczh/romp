# The judges in Rust: measured, and not now

**Status:** decided against, 2026-12-25, after three maps, a plan and a critic's review. This is the short form, so that nobody measures it again.

A *judge* is a short model call romp makes on its own: caption a stretch of work, file it under a goal, say whether the goal is done or blocked, write a card's summary. There are sixteen kinds. Around the calls stand about 11,000 lines of `kernel/judge.py` that find what is due, write the prompt, and apply the answer to the session's goal store.

## What they cost

| on the live kernel | CPU | of a core |
|---|---|---|
| a quiet stretch, 1.9 hours | 98.7 s | 1.4% |
| a busy one, 30 minutes | 67 s | 3.7% |

The quiet stretch had 2,240 passes. In at least 92 of 100 no transcript had changed, and each still read the same files again for all ten sessions. Five changes in Python end that (2026-12-25): an idle pass takes less than half the instructions, one with a growing transcript a fifth to a half less. What only a faster engine takes away is the walk over the turns of a session that grew: about 0.1% of a core when quiet, 1% when busy.

## What a port would not bring

- **No quicker verdicts.** The median call spends half a second in the API and a quarter in the `claude` program. A pass takes 15 to 60 ms.
- **No memory**, unless the judges run in a process of their own, which is off and was closed on 2026-09-18.
- **Little code gone.** 7,181 lines could go, 3,821 would exist in both languages while the kernel is Python: loading, merging and saving goal stores among them. `judge.py` saves a store at 54 places, `kernel.py` at 17.
- **No tests.** 486 test files reach into `judge.py` and test only the Python.

## If it is ever done

- The goal store changes hands once and late, with the kernel's own writers. Two languages writing it would need the same merge twice, equal for ever.
- Prompts can be compared by hash without a model call, but only with the random mark handed over that every prompt carries: 64 of 64 equal with it, 0 of 64 without.
- Equal prompts are not enough. Whether a judge runs has to be compared too: the costly faults of the past were calls repeated without end.
- The planner is no list of changes to apply: it asks up to three times over one store before it saves. Loading fresh after each call would be a Python step first.
- Order by size: archiver, captioner and gister (three calls in four), unblocker, grouper and consolidator, distiller and briefer, courier, closer, planner last.

## What the measuring found

- A merge of two writers' versions of a store dropped the other side's top-level fields, and two saves at once could lose one. Both fixed on 2026-12-25.
- More than the judges cost the pushes that send nothing and the jobs thread, 164 and 165 of 544 CPU seconds in the same stretch.
