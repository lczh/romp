# Critic: plans/rust-page-server.md

Read only. Kernel lines are of main 741a1d433 (with #38); below line 74892 they equal the maps' lines. "Map" = inputs.md / wire.md.

## Verdict

**Step 1: go, with changes. Steps 2 to 5: do not build as written.** Forwarding bytes works at the socket. What fails is above it: the kernel needs
the content of the feed it would forward blind, nothing in Rust decides when a card is stale, and two of the three gains do not arrive with the steps given.
The plan's own recommendation (not for speed; leave it unless wanted) is sound and understated.

## Findings

### Must change before anything is built on it

**1. "The kernel forwards finished frames without looking at them" cannot hold for the feed: the kernel reads the build's result in eight places.**
Step 2 calls them side effects to be "moved to jobs, with Python still building". They are functions of the cards, so a job needs either a Python build
(nothing gained) or the cards back from Rust as data. Step 2 tested over a Python build proves nothing for step 3.
- _build_feed_locked 75140-75163: needs-you sets, counts and rows for the chat. _needs_you_rows 74771 copies 32 card fields, a cut of the tree among them, of every needs-you card into the chat's frame.
- _feed_notifications_diff 76335 (itemId, sid, name, text, category, board, provisional, sessions, absentSids, servingFoldedIds, now), badge 76437.
- _push 73867: the `working`/`awaiting` dots of every chat client. _push 74078 -> _warm_hand_over 68700: the cards' anchors, for the history pages made ready before a click.
- _predict_working 25979: which cards an answer moves. _pure_feed 75275: returns _built_feed as it is while a page is connected, with no freshness test. _feed_servable 75126: a connect takes any stored build.
- clearAll 94248 builds a feed of its own and would go on needing Python's.
With Python building one in twenty, /feed.json, the predictions and a connect after a hand-back would silently serve a feed up to twenty builds old.
*Change:* define the record Rust returns beside each frame (build id, per card the fields above, whole needs-you cards, dots, anchors, views seq) and make step 2 "everything after the build reads that record", first filled by Python. Say what /feed.json, clearAll, _predict_working and the connect arm read.

**2. Nothing in Rust knows when a part is stale, and the comparison so far cannot show it.** Rust is asked only when Python's key moved (build_feed 57464-57477: hit -> no question). The 81 "live" fields are right *when asked*. A Rust that builds alone must decide itself, over the 31 components of _feed_session_key 55375. A port of that memo exists (romp-views/src/memo.rs) but only against recorded facts; romp-read does not use it. If the kernel keeps taking the key, it keeps the store read, the cached parse, the live merge and the closer check for every session at every build, hit or miss (55628-55641).
The failure is a card that stays wrong without a word, and one Python build in twenty finds it late.
*Change:* a step of its own before any frame: Rust says per session and build "stands" or "moved", compared with Python's hit or miss. Moved where Python hit is waste; stands where Python missed ends the trial.

**3. The whole frame cannot be compared fairly as one thing.** Today: files are named with their stamps (`seen`, main.rs 144); anything changed after `since` is `raced` (inputs.rs 297); the tree is held to a digest; what is only in memory is handed over; a store shown otherwise than filed is skipped (rust_shadow.py 581), a parse no longer held too; a tree that differs makes that one session Python's (`apart`). All of that is per session. Joined, one raced, skipped, refused or apart session voids the frame, and so does a move of any of a dozen board files. SPIKE's own figures: a session written twice a second raced in 15 of 20 questions asked half a second late (M3.1); 234 of 384 derivations had live messages (M2.6); 38 of 734 restores differ by an idle span's end. A busy board would count mostly `raced`, and the quiet frames would look clean: silence exactly where the risk is.
*Change:* three comparisons.
  (a) Composition, race-free: hand Rust the very strings Python folded this build (_feed_memo) and the board inputs Python read, and hold the frame, and the split entries of _delta_parts 67402, to the byte.
  (b) The parts, as today.
  (c) Each board-wide key Rust reads itself (order, names, boards, clears...) alone, with its own stamps.
  Report the raced and skipped share by session state, and set a floor of compared frames taken while sessions stream.

**4. "The live tail at each change" hides the merge.** What Rust gets today is not the tail but the merged turns (`shown`, rust_shadow.overlay 814), made by Python's _merge_live_atoms 49485 over Python's own parse. That function hides echoes, holds back textless twins, places stale echoes, reopens turns, and it is also what prunes and settles. There is no Rust port. So either Python keeps parsing and merging every live session (no relief, and Rust is a second holder of the transcripts), or the merge is ported and Rust reports what landed.
*Change:* name it as a piece of work with its own comparison, and say who calls prune_live and settle_echoes with which parse.

**5. The gains are credited to steps that do not deliver them.**
- *Pages through a restart.* Not in steps 1 to 4. In step 5 romp-read is the kernel's child on a pipe and ends with it (its loop over stdin, main.rs 993 ff.; rust_shadow.spawn). Outliving it needs its own lifecycle, a client table given back, and an old Rust speaking to a new kernel, since a restart is usually an update. wire.md 4.2 calls that "a second project"; the plan gives it one line. The visible gain is small: since 2026-09-16 a same-build restart leaves the board on screen (noteVersion 82897, plans/process-split.md stage zero), and with the kernel down Rust has no live rows, so it could only hold the picture the page already holds. A freshly started Rust must also parse every transcript before its first frame (up to 315 ms for one, M3.1), where Python paints the cards without a parse; and those cold cards (sessState unknown, no dots) are not what Rust would make.
- *Pages that do not wait for the interpreter.* Placement (c) passes it three times: the hand-over of rows and tail, the pipe's reader, the client's sender (wire.md 4.3 says two and "not measured"). The first stays in step 5, since the trigger and the live inputs are the kernel's memory. "This would end the kind" is wrong; it holds only for changes that come from files alone.
- *0.4 s.* Correct as a ceiling (10 x a 40 ms build), but it is a constant (finding 12).
*Change:* a table of gain by step. After steps 1 to 4 it reads: up to 0.4 s on a second change on a large board, plus practice for a Rust kernel.

**6. The build id must be claimed by the kernel, not by Rust.** A click's answer names the newest build under way (_ack_card_move 26000; the undo floor, _gesture_store_refusal 53408), and the page takes any payload with a higher id as the kernel's answer (feed.ts 543). If Rust starts build n+1 by itself and the word is still in the pipe when the click lands, the ack says n and the pre-click build n+1 bounces the card back. The plan says "claimed when a build starts" but not by whom.
*Change:* the kernel claims n+1, then sends the request with its inputs; Rust reads no file before it has the request and never builds unasked. (So the pusher's pace stays the trigger, which again limits the gain.)

**7. Moving the bells changes when and whether they ring; the plan does not say which is wanted.**
- *Whether:* bells, phone pushes, badge and needs-you sets run only on a fresh build with a feed, Outline or chat page connected (_feed_audience 75227, _pusher_cycle_jobs 81902). A timeline or shell alone does not count. A job of the kernel's own would ring phones with no page open: likely better, but a change to what a phone does, so the owner's decision.
- *When:* one cycle runs build -> bells -> _turn_notify_tick, in that order on purpose (81933: "so a bell event ... files its buzz first"). A card yields only to a turn's buzz, a turn to any (_buzz_claim 78936). An asynchronous result arrives after the turn tick: the phone sounds for "finished" and the needs-you card comes quiet.
*Change:* decide "no page" explicitly; keep bells and turn tick in one thread and order, with the turn tick waiting (bounded) for the build of that settle.

### Should change

**8. The Outline's rows make the feed's frame partly the chat's.** `ledgers` ride to feed *and* fleet panes, are attached at every push, and move without a feed build (_push 73848-73862; 446 KB when whole, note at 67256). Rust would get them as JSON at each change, decode, split and compare them: the exchange SPIKE found as dear as the Python it replaces.
*Change:* first give them a slot of their own behind a dial term, sent by the kernel. Pages without the term stay on the Python path.

**9. The protocol Rust must own is larger than "a delta names its base".** Missing from the plan:
- Three forms of a frame: whole (no `delta`), `restAll 1` with the ledgers in the remainder (VS Code, linked machines, old pages), `restAll 2` with `led=1` (67595). The page's key order (_client_order 67475). Whole instead of a delta at 60%, judged on an *estimated* size (_LazyWire, 67634).
- `floorPending` is set on the socket's thread under the client's lock (53419) and must reach Rust before its next compare; so must `resync`.
- The repost after 60 s and the tints on the 5 s bucket (_fleet_view_sig) need a clock or a kernel's request; nothing else sends on a quiet board.
- A page that connects between two frames: the whole frame must be queued before `caps`, and `caps.viewsSeq` is read out of the frames the connect push queued (_send_client 67925, 93758). Opaque bytes give none; the fallback is the store's newest seq, which may be newer than the blob in the frame.
- _board_first_sent 79648 releases the cold timeline build; /perf sends and `marks()` 834, by which the board is judged idle, see no forwarded frame.
*Change:* put the list in the plan with an owner for each; run test_view_deltas and the recorded extension stream on Rust's frames before step 3.

**10. One pipe, one thread, one question at a time** (main.rs 993 ff., rust_shadow.loop). A first answer on a large transcript takes 130 to 315 ms, and lanes, rows, units and trees share the queue. For parts Python steps in after 250 ms; a whole page has no such exit.
*Change:* a process, or a thread and pipe, for pages alone; a bound after which Python sends; what a killed or evicted (400 MB) session does to the frame.

**11. The hand-back and the check build are not free.** With Python building one in twenty its memo and, with only a feed open, its parses go cold; the check then re-derives everything that moved, on the pusher, and a fallback is a cold build in the middle of a fault. Today a refusal costs one session; the plan has "any difference hands the page back" for the whole page and no mixed frame, though sessions with a store in a judge pass, a pending rewind or a restored tree are Python's *by design*.
*Change:* mixed frames (Rust composes, some parts from Python) as a requirement; check builds must go through a pure path (no build id, no bells) and on another thread.

**12. A Python change gets the speed.** The wait is max(0.2 s, 10 x build) (74892). REBUILD_COST = 5 makes the worst case 0.2 s at a 40 ms build; REBUILD_MIN_S = 0.1 with it, 0.1 to 0.2 s. Price: a view that changes without end may take 1/6 of the pusher instead of 1/11. Not measured. For the lock: stamp wake, build start, queued and written on each feed frame for a week; that says how much of the delay is waiting for the interpreter, which nobody knows. For restarts: starting the new kernel before the old one lets go of the port would help every page, the chat included; I did not check what stands in the way (one owner of backends and state files).
*Change:* add these as alternatives; do the stamps first, they decide the case.

**13. Order and prerequisites are not told as they stand.** wire.md 4.5 recommends timeline, feed, chat; inputs.md 9 calls the feed easiest to hand over *whole* and the timeline least dangerous as a first page sent. The plan says feed first and does not mention it. plans/rust-migration.md puts the judges second and the page server third, after the parts have served for a clean day and M3.1 (the parse) is served; the plan mentions neither.
My view: feed before timeline is right for deriving (its cards are the only thing derived and compared; 73 of the timeline's 89 fields are missing and its lane state is the chat's chip). It is wrong as a first *sent* page until findings 1 and 8 are done. The chat last is right.

**14. The hand-over list is wrong for the feed.** It leaves out:
- the live rows themselves (state, since, subagents, tasks, retry detail, login);
- the store *as shown* (_goals_snap during a pass, _user_goal_write, _rewind_holds);
- _node_anchor_last, both ways; the parse's clock and cut; whether the kernel holds the parse at all (sessState, cold cards);
- _watches, _pr_watches, _downtime, _STARTED, key on hand, whether the closer runs, login labels;
- _kept_open, _rejournal_owed, the last good copies for unreadable files (_session_order_lkg, cleared), and the previous good part when a derivation raises;
- the list of living sessions with their transcripts and stubs (_alive_sessions 6608); each client's terms.
It names the Compact and model clicks and the retry ladder, which the feed does not read (map 2.1: T and C, C).

### Small

**15. The count is right, its description is not.** 150 = 81 + 37 + 32 adds up from the tables. But of the 32 missing, 12 are notices and settings, 4 are sessions[], 1 the build id and 15 the Outline's rows, not "most of them notices and settings"; `ledger.status` counts as one and stands for 62. Of the 37 "written", 5 are only passed through (type, showDismissed, undoAck, views, stateUnknown).
**16. "81 live" includes two that are wrong with linked machines** (handoffTo, delegTracked: PeerWorld is always default, layer6.rs 364; confirmed). The plan has it as an aside; it must be fixed before step 1 counts anything.
**17. A bug outside the plan, confirmed by reading:** federation.ts 2067 dials linked machines with `delta=1`, but the only decoder in the browser is in _shim (kernel.py 83282, 83394); the linked socket's onmessage (federation.ts 2153) hands frames to inbound() undecoded. Linked feeds then move only on whole frames. Not seen on two running kernels. Bug lane, and before any new sender.
**18.** "Brings back a lane that was dismissed" is build_timeline's (64158), not the feed's.

## Side effects of a feed build against the plan's list

"Plan": named there. "Moves": what changes if a job does it instead.

| effect | where | plan | moves |
|---|---|---|---|
| prune_live, settle_echoes | _merge_live_atoms 49541, 49551, from the key, every session, every build | yes | needs a parse and a merge per live session; without feed, timeline or watching chat nobody does it, as today with no page |
| Stop click taken away (settled, 120 s) | _interrupting 45407, 45413 | no | needs the parse; chat and timeline also do it. Without a reader "interrupting" outlives its cap |
| _node_anchor_last, _node_anchor_rev | _node_anchor_uuids 62034 | no | must come back from Rust, or chat and feed land differently |
| refused login marked | 56509 -> 58372 | no | left to Python today (rust_shadow 335); the backend marks too |
| store faults filed, damaged stores set aside | load_goals_shared_or_fault | no | other readers do it; later |
| part failed: said once, bell row, last good part kept | _feed_derive_complain 54979 | no | needs a Rust twin |
| held mail to card, retired, re-homed | _held_mail_backfill 31883 from _notice_cards 32007 | yes | only a feed build does it today, so a card waits for a page. As a job it is posted at once: better, but new. Must run before the build, or the card is one build late |
| session order written, forks take slot and tags | _ordered 7578, _gc_session_order 7137, via _chat_tab_sessions | no | tabOrder does it too with a chat open; feed alone: only here |
| tags file stamped anew | _timeline_views_display 7967 | no | as above |
| cold sessions parsed, _built_feed emptied, wake | _warm_fleet_bg 45197 | no | feed-only windows lose dots and anchors |
| subagent walk memo trimmed | 57514 | no | the jobs pass has it too |
| needs-you set, rows, counts, wake | 75140-75163 | **no** | chat ring, box and number stop |
| told snapshot, pull ring, mutes pruned | 76335: _notify_prev_write, _push_ring_add, _prune_notify_cards | "bells" | the file prunes by absence: a partial or late list deletes mutes |
| Mac notice, phone, peers, badge | 75165-75194 | yes | finding 7 |
| build id, view stats, /perf | 75133 | id | finding 6 |
| *after it, in _push:* dots, ledgers, history warm, _board_first_sent, `working` frame | 73848-73875, 74078, 73115 | ledgers | finding 1 |

## The 25 fields

Drawn with a fixed seed from the feed's 150. **Rust status:** 25 of 25 as the map says. **Source:** right in all. **Class:** right in 15, too narrow in 10, always toward "a file".
- `summary`, `warns`; tree `log`, `children`, `cleared`, `reviewedEarlier`, `relayNote`: F in the map. They are read off the store _feed_goals_keyed returns, which during a judge pass is the kernel's snapshot from before it, and under a rewind a copy with cards held back (M). The map says so in 2.1, not in the class.
- `interrupted`, tree `summaryAnchorUuid`: F in the map. They come off the parse with the live tail over it, and are empty while the kernel holds none (S, M).
- `order`: the last good copy when the file cannot be read (M), as its own source cell says.
Right: itemId and sid (notice), turnId (parked), retrying, live, sessState, blocked, awaiting, waitingOn, type, stateUnknown, viewsFault, whoColor, placeholder t, ledger.needsInput.
So "95 of 150 from files or the clock alone" is too high by most goal-store fields of the card and its tree. Those are exactly the parts the shadow *skips* today: "live" there means "live outside a pass that touched the store".

## Checked and right

- _ws_sender 64667 writes a `bytes` item as it is, under the client's lock; only the ping is recognized (0x89), data frames start 0x81/0xC1. No deflate context is kept (no_context_takeover both ways), so bytes made elsewhere are legal and one compressed copy serves every client with the same window bits. Rust must make header, RSV1, the plain frame under 1,024 bytes and the plain fallback.
- The queue counts len() of whichever type, so it stays consistent; compressed bytes make the 16 MB rule about six times looser. Send counts are *not* intact: they are taken in _send_client and _send_slot_delta, which a forwarded frame skips.
- The page takes a whole frame at any time and answers a wrong base with needSlot (83282), so a hand-over that starts whole is safe. "Leaves it stale without a word" is wrong for the page's own socket and right for linked ones (17).
- VS Code decodes deltas itself and needs no change with the restAll 1 form.
- #38: held views set the pusher's due time (_paced 74903, _pusher_rest); the ceiling of 0.4 s follows for a 40 ms build.
- Forwarding (c) before handing over sockets (b1), and not a second port, is the right choice.

## What I would build first

The judges, as already recommended elsewhere: a whole process, no page in the path. For this line, in order, each useful if the rest never comes:
1. The time stamps of finding 12 and the pace constant.
2. The record after a feed build (finding 1), Python on both ends; then the Outline's rows in their own slot (finding 8).
3. In Rust, compared only: the composition over Python's own parts (3a), then "stands or moved" (2).
Then decide on sending, with the lock share known.

## Not checked

The live kernel, any timing (1.35 s, 0.8 s, 2.9 ms, "a tenth to a fifth" are taken as given); the other 125 feed fields one by one; the timeline and chat tables beyond what touches the feed; that the 19 rules of wire.md 5 are complete; a hand-over of sockets on macOS; the browser's delta code beyond where it is called; whether a kernel can start beside the old one; the memory of two holders of the transcripts.
