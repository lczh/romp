# The pages sent by Rust: what it would gain, and how

**Status:** design, 2026-12-25, nothing built, second version. The first was reviewed by a fresh critic ([review](rust-page-server/review.md)), who found that it would not have worked as written. Two maps were made for it: [what the pages are made of](rust-page-server/inputs.md) and [how they travel](rust-page-server/wire.md), both read from the code at `cb0f0159a`.

## The question

The kernel builds three pages in Python (feed, timeline, a session's chat) and sends them. `romp-read`, the Rust process beside it, already derives large parts of all three, but answers the kernel over a pipe. Should it build and send the pages itself?

## What there is to gain

Speed was the reason to ask, and most of it turned out to be elsewhere. Measured on 2026-12-25:

| | time |
|---|---|
| a watched chat shows a new message (replay of a busy moment) | about 30 ms |
| the browser applies a feed frame (21,705 of them in three days of use) | 2.9 ms on average |
| a feed or timeline change on its own | about 5 ms in a lab, one build (15 to 40 ms) on a large board |
| a second change 0.15 to 0.45 s after it, before the pace fix | 507 ms |
| the same with the pace fix (#38) | 5 ms in the lab; on a large board up to ten times a build, 0.2 to 0.4 s |

So a page server could still save up to 0.4 s, for a change that follows closely on another on a large board. Halving the pace's cost factor in Python (10 to 5) takes half of that for one changed number. The other gains one would hope for do not come with the first steps:

- **Pages that live through a restart** need the socket in Rust *and* a Rust process that outlives the kernel. Today `romp-read` ends with it, and with no kernel it has no live rows to show. A project of its own.
- **Pages that do not wait for the interpreter.** As long as the kernel hands over the live inputs and forwards the frames, a page still passes through Python three times. How much is lost there today nobody has measured: it would take a stamp at the wake, the build, the queue and the write of each frame, for a week.
- **The way to a Rust kernel.** This is what is left: the server has to move at some point.

What it does not gain is much relief for the kernel: in a replay of a busy moment the feed and the timeline together were between a tenth and a fifth of its work. The chat was about half, and it is the hardest of the three to move.

## Where Rust would stand

The kernel keeps the socket and forwards finished frames, already compressed: its sender writes bytes as they come today, and one compressed copy serves every page with the same terms. A second port needs new rules for cookies and a mapping in every tunnel, and loses the order between frames; Rust in front of everything needs a proxy for all the rest first.

But the kernel cannot forward the feed *without looking*. Eight places read what a build returns: the needs-you list and its counts (32 fields of each such card are shown in the chat), the bells and the badge, the chat's dots, the warming of pages, the prediction shown after a click, `/feed.json`, the first frame of a new page, and Clear all. So Rust has to return, beside each frame, a record with what they need, and the kernel has to read that record and nothing else.

Rules any placement keeps: one writer per page and kind of frame; a hand-over starts with a whole frame; a delta names the revision it builds on; and the kernel claims the build number before Rust reads anything, because a click's answer names the newest build under way, and a frame built from before the click but numbered after it puts the card back.

## Which page first

1. **The feed**, to derive. Of its 150 fields Rust derives 81 live and has 37 more written but not wired; of the 32 missing 15 are the Outline's rows, which only ride along.
2. **The timeline.** Nothing in it differs by browser, but 73 of 89 fields are missing, and each lane's state is the chat's.
3. **The chat**, last, if at all: it leans on the session's driver, on git and project files, keeps a window per browser, and is fast already.

## What the kernel must hand over, and what must not get lost

- **The merged tail.** What a session streams is ahead of its transcript by a moment, and Python merges the two before a card is made (`_merge_live_atoms`). Rust gets the turns already merged. Either that merge is ported, or Python goes on parsing.
- **In no file:** the live rows, the store as it is to be shown (as it was before a judge pass that is running, or before a rewind), the remembered jump targets both ways, watches, what was cleared and not yet journaled, the last good copy of a file that cannot be read now.
- **What building a page does beside the page.** It trims the live tail and marks sends that never landed, turns held mail into a card, brings back a lane that was dismissed, and decides the bells, phone pushes and the badge. It also files the order of new sessions, and prunes mutes by what is absent from the list, so a partial list would delete some. Each needs a place of its own in the kernel before a builder may stop.
- The Outline's rows come from the chat builds and travel in the feed's frame.
- A card that names a session on another machine: Rust has no list of those today and would show a short id.

## Steps, each useful alone and undone by its setting

1. **Measure.** Four time stamps on each feed frame (wake, built, queued, written) on `/perf`. No Rust.
2. **The record.** Everything after a feed build reads a record made beside the frame; Python fills it. The Outline's rows get a frame of their own. No Rust.
3. **Compare the composition.** Rust puts the frame together from Python's own card parts and the board's inputs, to the byte. No race: both sides have the same parts.
4. **Compare the decision.** For each session Rust says "stands" or "moved", held against Python's own key. Today Rust is asked only once Python knows that a card is out of date, so nothing in Rust decides it.
5. **The missing fields**, each compared with its own file's stamps, as the parts are today. A whole frame compared as one would say nothing on a busy board: one session that is being written to voids it.
6. **Only then decide on sending**, from the numbers of step 1.

The bells stay where they are. They ring only while a page is connected, right after the build and before the turn's own push; a job of their own would ring phones with no page open.

## What could go wrong

A frame that is right but out of order (a delta on a revision the page does not hold leaves it stale without a word); a side effect nobody moved (a bell that never rings); two processes that each hold the transcripts (`romp-read` uses about 0.4 to 0.6 GB); a fault that shows only with linked machines, which the live kernel this was measured on does not have.

## Recommendation

Not now. For speed the pace fix took most of it, and one more changed number takes half of the rest. Steps 1 and 2 are worth doing for their own sake if the feed is worked on anyway. The rest waits for a decision that the server itself should move.
