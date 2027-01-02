# The chat's live page in Rust: what it is made from, and in which pieces

**Status:** plan, 2027-01-01, from a map of the code at `0bb1ef869` (four readers, one who checked them). Pieces 1 (M2.24) and 2 (M2.25) are built, compared only.

## What is known

- Building chats costs the kernel 0.24 percent of a core: 1,481 builds in 2.7 hours, 15 ms each. No piece is justified by speed.
- A watched chat shows a new message about 30 ms after it is written. A question to `romp-read` and its answer cost 5 to 20 ms. **The live page is not to be shown through the pipe**, whatever a comparison says: only once the process gets the live messages itself, keeps its own finished rows and writes the socket.
- Of the status alone 38 of 63 fields are copies of a live row or values only a backend knows. To compare those proves nothing before the drivers move.

## The pieces

### 1. The rows, from the floor to the end (live-rows)

Every transcript row of the open tab: all turns from the render floor to the last, live messages among them, late notes flushed, mail cards, interruption causes, tlId, turn, running calls, streamed, the fork's chip. In effect this is a chat page with hi = the end. The port exists (chat/rows.rs, chat/finish.rs, chat/book.rs). New: the chip outside a page (finish.rs does it under `if a.page`), last_t and last_model in the answer, and one digest per row in place of the rows themselves.

**Handed over.**

- What chat_page already sends (rust_shadow.py:832-857): which parse and its files' stamps, the live turns laid over it, note lists, narration marks, cuts, seams, the open bool, streamed uuids, names and colors, the fork's cut.
- New: the floor, and the cursors, last_t and last_model at the floor (_cursors_before(_turns, _floor, ...), 43181; scalars only). On a fold hit Python holds them for the fold's end, not for the floor.
- The spend cuts counted from the floor's last_t.

**What could go wrong.**

- A chat being written to may be raced nearly always. M3.1 had 15 of 20 questions come to nothing when asked half a second late; M2.21 had 2 to 4 in 100 when asked at once. Asking right after the send should be near the second figure; not measured.
- From the floor Rust needs about 33 ms per 1,300 rows (M2.23). That is fine in the background, but the same process serves feed parts and the timeline, so ask only while it is idle and keep a size limit.
- The check without the fold can be very dear on a long chat with floor 0: a comment at 43135 records 78 s. It needs the same limit.
- json.dumps of large rows holds the interpreter, so hash row by row.

**Size.** Rust about 50, Python about 130, tests about 150

### 2. State, waits and the cards they decide (live-status): built, M2.25

The status dict, 63 keys by my count, and the cards compacting, clearing, reconnecting, retrying and apiError, with the removal of the apiErrorNote of the same uuid.

**Handed over.**

- What asks_row sends already (rust_shadow.py:613): live row, clicks, the backend's word on compacting and clearing, watches, launched, identities, sleeps, colormap.
- New per session: anchor, launch_error(sid) whole, retry {tries, next}, retrySuppressed, spendStill, modelPending, fastCapable, needsYou with its count, notices finished.
- New once per push: authBoth, authAvail, authAcct, the login's label.

**What could go wrong.**

- One Python build reads some facts twice: the wait at 52524 and again in _session_chip, task deadlines by time.time(), clearing at 52373 and again in the chip. Two fields of one message can disagree; count that as raced.
- turnOpen and open_now differ on purpose (echo turns, the states log). Neither may be derived from the other.
- The failed-start card asks the backend, while the chip reads row.launchStop. Both readings must be kept.
- None against false matters: needsYou, notices, authLoginLive.

**Size.** Rust about 170, Python about 100, tests about 200

### 3. The ledger (live-ledger)

ledger: tree (80 nodes at most), recent, current, summary, workingNote.

**Handed over.**

- The floor: the anchors' segment maps hold only the turns from it on (51690-51704).
- The remembered anchors of this store's nodes as they stood before the walk.
- The cleared set as Python read it.
- Whether the session is muted and tracking is on.
- needsInput, the same value as in piece 2.
- Whether a rewind is held.

**What could go wrong.**

- The memo's key (52633) holds neither the floor nor what the feed wrote into the anchor table. _node_anchor_uuids is called at 56754 without a sid, and rust_shadow.py:379 updates the table directly, so the revision does not move. A memo hit can therefore serve older anchors. By reading, not seen.
- The store is loaded twice in one build (51291 and 52598): a save in between is raced.
- A node without text or t makes Python's build fail: refuse it.
- While a reply streams the memo is bypassed, so the walk runs at every build there.

**Size.** Rust about 240, Python about 80, tests about 180

### 4. The head (live-head)

The top-level fields and headCards: the system card (model, cwd, branch, version, mode, CLAUDE.md texts, work tree), the /clear card with what it dropped, cwd, color, branch, firstSeen, hideFromFeed, notify, notifyRaw, postalServiceOff, mailOffWhy, and wm but for its live part. New to Rust: the carried pass over the transcript for cwd, gitBranch, version, permissionMode and the last edited file (49500-49546), goals-independent reads such as settleFor, and the CLAUDE.md chain (49547).

**Handed over.**

- From git: the folder's branch, the top of the cwd's tree, the top and branch of the last edit's tree, githubRepo. The chat's signature works these out anyway (44826-44846).
- $HOME and the path of the global CLAUDE.md, from the kernel's environment and not Rust's.
- branches (fork_children), selfHost, the live tail's revision, the floor, the name.
- The flags as Python read them if their file has a fault.

**What could go wrong.**

- CLAUDE.md is read as text: CR becomes LF, bad UTF-8 is replaced, and the cut is at 20,000 characters, not bytes.
- The walk up stops only at a .git directory, not at a worktree's .git file.
- A rename within one push is a race.
- firstSeen keeps int or float as the file has it.
- A wrong value here is seen late: these fields reach a page only with a whole frame.

**Size.** Rust about 210, Python about 90, tests about 150

### 5. What the tools left in files: the to-do card and the tasks box (live-tasks)

The todo event or its error card, and bgTasks {count, tasks} with the 8 KB tails of output files. New: reading Claude's task store and the join by content (42207-42337), the fold of TaskCreate and TaskUpdate (42447), and commands, output files and status words in the pairing of background.rs, which keeps none of them today.

**Handed over.** The tasks folder (the kernel's CLAUDE_CONFIG_DIR), the remembered folder of a store found by content (_task_dir_hint), the live row's bgTasks, and the spawn epoch or its two files.

**What could go wrong.**

- Output files of running commands grow all the time, so the box will often be raced exactly when it matters.
- Odd store files (ids that are not text, digits that int() refuses): refuse rather than imitate Python's str().
- The fold joins a result to its call within one turn only. Copy that.
- These files lie outside romp's state folder and can be large: bounded reads only.

**Size.** Rust about 300, Python about 60, tests about 200

### 6. The page put together (live)

The whole {type:"session"} message from pieces 1 to 5: the order of the cards (todo, compacting, clearing, reconnecting, retrying, queued, apiError), the head cards in front at floor 0, the fork's chip, the keys, the key order of the message. One question in place of five.

**Handed over.** All of the above once, from one note filled as the build reads, and the finished `queued` card.

**What could go wrong.**

- Of the status alone 38 of 63 fields are handed over or copied, so 'the same' says less than it seems to.
- One raced part voids the page. This is the critic's third finding about the feed (review.md), and a chat that streams is the worst case.
- Code nobody uses must still follow every change: 16 commits touched build_session from 12-24 to 01-01, 7 of them the Rust work's own.

**Size.** Rust about 140, Python about 90, tests about 150. Write it only when something is about to use it.

## What waits for its state

- The queued bubble with cancelable, ids, held and the parked operations (70 code lines at 52396-52518, with _limit_hold 46145). Python's _parked_md is needed anyway for cancel, and env operations hold secrets that must not be sent. Moves with the drivers.
- relaunchWaits, retry gates, spendStill, fastCapable and the login words: with the drivers and jobs.
- needsYou and notices: with the feed's page, which decides them.
- Links, previews, pins, task outputs, queue ids, agents' stamps: with the file watcher and the driver.
- A kept prefix in Rust, and 'is this tab out of date' (_chat_build_sig): with the facts the signature reads.
- The per-browser sender: pure, could be written like wire.rs, but only with the handed-over connection.

## The order

Piece 1, because it answers what the rest hangs on: can a page be compared while it is written to? Then piece 2, most of which the timeline's row has. Both are built. Piece 3 if the Outline or the feed's page is next. Pieces 4 to 6 wait for the drivers of the sessions: written before, they are code nobody uses that has to follow every change.

## When to stop

I chose these limits; they are not measured.

- **A visible chat gets slower.** With a word on, the time from a written message to its frame rises by more than 1 ms in the middle or 3 ms at the 95th percentile. Take the word off at once.
- **The comparison says nothing where it matters.** After a week of piece 1, fewer than one in five questions about a watched chat with an open turn end in same or different. Then stop the live page here and wait until the live messages reach Rust directly.
- **Python disagrees with itself.** More than one build in a hundred differs because it read one fact twice. First make build_session read it once, which is worth doing anyway. If that is not wanted, stop.
- **The port does not keep up.** Twice in a month a difference comes from a Python change that was not made in Rust. Then add no further piece.
- **A served part suffers.** Feed parts, the timeline's page or older chat pages come late more often with the live words on.
- **Piece 6 before its time.** Do not write it while 38 of the 63 status fields are still copies or handed over and no Rust process holds the live messages.
- **Showing it through the pipe.** Never, whatever the comparison says.

## What was found to be otherwise than it looks

**'Files only' that is not**
- To-do store: where the store is found by content, _task_dir_hint answers first (42207 on) and goes on answering when the store no longer holds all of the transcript's (id, subject) pairs, for example after a task's file is gone. A fresh join would then find nothing and show the error card. So the hint is memory with meaning and must be handed over.
- ledger.recent: its live half comes from the store after _apply_rewind_hold (52599, 52647), which is memory and the backend's pending cut.
- seg_trig and seg_work: cut from session["turns"], the turns after the live merge (51690). For the last turn that includes the backend's messages.
- apiError and the api flags: the record is from the file, but whether it counts hangs on open_now and the wait (52547), which are mixed.
- sinceEpoch is called 'nothing beyond the rows', but open_now chooses between its two values (52674), and that reads the live row and the sleeps.
- Flags, notify-cards and retry-suppressed: files, but the last good copy in memory is served on a fault.

**'Files only' that holds:** CLAUDE.md texts, session meta, goals-archive roots, the working note, episode rows, the API error record itself.

**Who reads the built chat:** the map's list holds. Missing are three places that only ask whether a tab is in _built_chat: 50594, 74097 and 75098. The last two are the cold-tab gate. I found no other reader.

**Callers:** build_session is called in twelve places, not ten. Five return the live list (22739, 69524, 74226, 75134, 94483), three a page, two an override render, and two are the tail-first shadow's (50903, 50918).

**Clicks:** the status map says a click must be noted before the chat's signature. For the message itself, noting it at the top of build_session is right. The signature runs earlier and may settle the click, and the build then sees none, as Rust should.

**Status:** 63 keys, not some 66.

**The rows today:** the live tail's rows are compared, not shown, and the sealed prefix has never been compared (rust_shadow.py:937-945).

**Not in the maps:** qids_for_landing changes the backend when asked (sdk_backend.py:7812 pops the fed entry). A second maker of live rows must not ask it freely.
