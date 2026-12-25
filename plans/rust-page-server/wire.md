# How romp's pages travel from the kernel to a browser

Read from `the checkout` at `cb0f0159a` (2026-12-25). Nothing was edited there and no live system was touched.
`name (N)` means the definition or the statement is at line N of `kernel/kernel.py`; other files are named. Every `name (N)` pair was checked by a
script (`scripts/checkrefs.py`). "Unsure" and "not measured" mark what was not proved.

The scripts used are in `scripts/`: `senders.py` (every place a frame is sent, with its function), `frames.py` (frame types and handled client messages),
`browser.py` (what each bundle receives and posts), `feddelta/drive.ts` (one executed check, section 7.1).

## 0. The shape in one page

- One Python process owns one loopback port (`_LoopbackServer` (96225), `BIND` (114), `PORT` (113), 29855). It is an HTTP/1.1 server with a thread per
  connection; `GET /ws` turns a connection into a WebSocket, hand-written on the standard library.
- Every pane is its own page (`/chat`, `/feed`, `/fleet`, `/timeline`, ...) in an iframe of the shell, and **every pane has its own socket**. The shell has one more. So
  "frames of different kinds on one socket" means: all frames of one app for one pane. Order between two panes exists only because one process sends both.
- The browser side of the socket is a script the kernel writes into each page, `_shim` (82929). It dials, watches for silence, redials, applies view deltas, and hands
  whole frames to `federation.js`, which merges the machines and hands them to the pane's bundle.
- One thread, the pusher, builds and sends nearly every page. A connecting page is served by its own thread (its "lane") through the same function, `_push` (73125).
- The three pages are not independent. The chat loop makes the Outline's rows, which ride in the feed frame (`feed["ledgers"]`); the feed's build decides the "needs you"
  marks the chat frames carry; the feed's `working` list goes to the chat sockets as a frame of its own. The order chat, feed, timeline inside one push is part of the contract.

## 1. The life of one update

### 1.1 Who notices

| Source | Path | Latency by design |
|---|---|---|
| A message streamed by Claude | `SdkBackend._forward` (`kernel/sdk_backend.py` 24429): the message becomes an atom in memory, ahead of the disk; then `_wake_push` (same file, 24472), wired to `_pusher_wake.set` | none |
| A queued message is taken; a session connects; any Codex event | `_push_session_soon` (74470): the session's id goes into `_push_first` and the pusher wakes | none |
| A turn ends | the backend's `poke` is `_wake_kernel` (74561): the judges' loop and the pusher | none |
| Claude Code's hooks (Stop, UserPromptSubmit, PostCompact) | `hooks/romp-wake.sh` posts `/tick`, which sets both wakes | one `curl` |
| A click or a kernel decision | `_push_soon` (74533), or `_mark_views_dirty` (74543), which also stamps `_views_dirty` so the floors below do not hold the rebuild | none |
| A tab switch, a redial, a `needSlot` | the socket's own arms set `_pusher_wake` | none |
| **Nothing announced it** (a file another process wrote, a clock) | the pusher's backstop: it wakes by itself after `LOOP_REST_S` (82466) = 0.5 s and compares file stamps (`_chat_build_sig` (44355) per tab, `_producer_sig` (74572) inside `_fleet_view_sig` (74917) for the feed and the timeline) | up to 0.5 s |

There is **no file watch for transcripts**: no kqueue and no FSEvents anywhere. `inotify` is used on Linux only, for subagent directories and task output files. On a Mac a
transcript line that no event announced is found by `os.stat` twice a second.

The content of an update is not only the transcript. `build_session` (50811) merges the backend's in-memory atoms (`Sessions.live_rev` is part of the tab's key), echoes of
messages not yet recorded, parked operations, the live row (state, model, context, pending switches), flags, and the feed's verdicts. A process that reads only files sees the line
later than the user does today.

### 1.2 The pusher's cycle

`_pusher` (82659) loops over `_pusher_cycle` (80438), which reads the liveness map once (`_live_build`) and runs `_pusher_cycle_jobs` (81853), in this order on this one thread:

1. `_board_open` / `_board_stands` (81824): with `STATE/quiet-pace` on, a backstop cycle whose cheap print has not moved skips the push (THE STANDING BOARD).
2. The `/sessions` listing.
3. `_apply_pending_ops` (48266): parked operations are delivered before the push, so their echo rides it.
4. `_push_all` (74171), i.e. `_push` over every client.
5. The Artifacts signal, `_turn_notify_tick`, two boot rows, the shell's API health frame.

Then `_pusher_rest` (82528) waits for the wake or the 0.5 s. A wake that arrives during a cycle leaves the flag set, so the next cycle starts at once: bursts coalesce into
"the cycle in flight, then one more", with no timer.

The judges, the reminders and the other housekeeping run on the `jobs` and `producer` threads; what they decide ends in `_mark_views_dirty`.

### 1.3 Which builds run, in which order (`_push`)

1. Cold kernel only: `_feed_first` (73005) builds and sends the feed before any chat ("cards first").
2. Per chat client: `globalRetryPaused`, then `_resolve_reconnect` (67007) and `_send_tab_order` (67080), then `_send_live_status` (67154). The strip goes before any build.
3. The chat loop, one tab at a time and **sent as built**. First, in strip order: the tabs on screen, the sessions named by `_push_first_drain` (74481) and the sessions with no transcript; then the rest. The set of names is
   read again before every tab, so a queue pop waits at most one tab's build. Per tab:
   - the cold-tab gate and the rest rule: a tab nobody watches is not built (1.4);
   - the key `_chat_build_sig`; if it equals the cached build's, the cached build is served;
   - else one build per tab across threads (`_chat_inflight_claim` (74634)), `build_session`;
   - `_chat_diff` (43188): the first index at which the new event list differs from the last list **every** client was served (`_prev_chat_events`, one per session, shared);
   - `_send_chat_or_status` (67194) for each client; then, and only then, the shared baseline advances.
4. Per chat client: `comments`, `threadBgOut`, `glossary`, open `subagent` viewers; each on its own slot.
5. The feed: `_cached_feed` (75076) serves the last build, or builds under `_FEED_BUILD_LOCK`; the Outline's `ledgers` are attached from the chat loop's results; the `working` frame goes to the
   chat clients; `_send_feed_frames` (73082) sends to the apps `feed` and `fleet`.
6. The timeline: `_cached_timeline` (79419); the lanes (`{type:"data"}`) go first, then `liveStatus`, and after the build block the bars (`_bars_fill` (79548), `_send_slot`).
7. The history pages behind the cards are handed to a warming thread (`_warm_hand_over` (68700)).

Other threads that send pages: the socket's lane (`_push_one` (95716), the connect push, and up to three `ws-repair` threads for `needFull`), `_push_session_now` (74223) for creates, forks
and promotions, the timeline builder on a cold kernel (`_timeline_send_partial` (79604)), and `_ask_poll` (40976) for question pickers.

### 1.4 What is not built

A chat tab is built only when some page needs it. A page watches the last `WATCHED_TABS` (66713) = 4 tabs it showed. A tab that no connected chat page watches is not built when its key moves:
`_rest_unwatched` (66898) takes it back from every page as a "skeleton" (a `status` frame with `rest: true`), and the page asks for it whole when it is clicked or idle. One page that did not say
`rest=1` when it dialed keeps every tab it holds built for everybody (`_rest_blocker_locked` (66809), the reason `noCap`). **The VS Code chat panel is such a page** (3.4).

### 1.5 How a frame is made

**Feed and bars: view deltas** (`_send_slot` (67496), `_send_slot_delta` (67543)).
- `_delta_parts` (67402) splits a payload once per build into keyed collections (`_DELTA_SLOTS` (67245): feed `asks` by `itemId`; bars `turns` by lane and `id`, `judging` by lane and `k`, `messages` by `id`;
  with `led=1` also the feed's `ledgers` by `sid`, `_DELTA_LED` (67259)) and a remainder. Each entry is encoded once to a string; an entry that is the same object as last time keeps its string.
- Per client and slot the kernel holds the strings of what that client was sent (`dstate`). An entry whose string differs goes in `set`, a missing one in `del`, the order only when the client would derive another one.
- The remainder crosses whole when any of it moved, except the clocks `now` and `buildId` (`_DEDUP_VOLATILE` (66112)), which always ride.
- A delta of 60% of the whole or more is sent as the whole (`_DELTA_MAX_FRACTION` (67261)). A whole frame resets the revision to 0.
- Whole frames are serialized only if one goes (`_LazyWire` (66185)).
- Every card carries its age color (`trgb`, stamped per build by `_feed_fold_card` (57224)). A color step changes the card's string, so the whole card crosses for it. There is no separate tint frame in this tree.

**Timeline lanes**: always whole, projected from the cached full build (`_timeline_skeleton`), deduplicated on content without the clock.

**Chat** (`_send_chat_locked` (69560), `_send_chat_proto2` (69277)). Per client and session the kernel holds the two ends of the run the page has (`echat`), the watermark of the build it was given (`echatWm`) and
a digest of the events after its last recorded one (`echatView`). It sends
- `chatTail` when the page holds a base: events after `afterUuid`, starting at the first change, minus what the page already holds; nothing at all when the view is unchanged;
- a full `session` frame (the last `WIRE_TAIL` (43095) = 250 events, moved up to a turn's start) when there is no base, or the base's ends are gone, or the change is above it;
- a `status` frame when the page holds the tab as a skeleton.
The kernel records what a page holds **when it sends**, not when the page applies; there is no acknowledgment. The page checks each delta itself (`baseFp`, `wm`) and asks for the whole with `needFull`.

**Everything else**: `_send_client` (67887). One dedup slot per kind and client in `sent`: `(signature, time)`; an equal signature within 60 s is not sent; after 60 s it is sent again so ages stay right.

### 1.6 Compression, queue, socket

- `client["send"]` (made by `_mk_ws_send` (64700)) only puts the text on the client's own queue. It refuses, and drops the client, when more than `WS_QUEUE_BYTES` (64490) = 16 MB waits beyond the largest queued frame.
- The client's `ws-send` thread, `_ws_sender` (64667), takes one item, compresses it (`_ws_deflate` (64582): raw deflate, level 3, a fresh stream per message, messages of 1,024 bytes and more, the interpreter lock released) and writes it with one `sendall` (`_ws_send` (65565)).
  Each client compresses its own copy, also when several receive the same bytes.
- **An item that is `bytes` is written as it is**, under the same lock. Today only the ping uses that. This is the opening for already finished frames (4.3).
- `TCP_NODELAY` is not set. Effect not measured.

### 1.7 The browser

1. `ws.onmessage` in `_shim`: parse; keepalives end here; a `delta` is applied at once (`applyDelta`), and answered with `needSlot` when its base is not held.
2. The frame joins one queue per page; a newer whole frame of `feed`, `bars`, `data`, `tabOrder`, `working`, `globalRetryPaused` replaces the older one and takes the end position; all other kinds stay in order.
3. A `MessageChannel` task drains the queue, 8 ms at a time (`FLUSH_MS`), so clicks land between slices.
4. `federation.ts` `inbound`: prefixes a linked machine's ids, keeps the last frame per machine, merges, and calls the pane's handler directly.
5. The pane applies the frame at once and paints: the feed synchronously (`feed.ts` `render`), the chat once per animation frame (`render.ts` `scheduleAppendActive`), the timeline synchronously (`update`, `applyBars`).
   Paint is owed, not done, while nobody can see the pane (`paint-gate.ts`), while a card is under the pointer (`feed-freeze.ts`), or while a timeline tip or a pressed pointer holds the picture.

### 1.8 Every delay that is there on purpose

| Delay | Value | Where | Holds |
|---|---|---|---|
| Pusher backstop | 0.5 s | `LOOP_REST_S` (82466) | an update nothing announced |
| Quiet pace (off unless `STATE/quiet-pace`) | up to 5 s, `on` = 2 s, after 8 idle cycles and 10 s without a page's word | `QUIET_PACE_ON_S` (82463), `QUIET_AFTER` (82464), `QUIET_TOUCH_S` (82465) | the same, on a quiet board |
| Standing board (only with the quiet pace) | 3 s, off for 2 s after a page's word | `BOARD_STAND_S` (81774), `BOARD_TOUCH_S` (81775) | what the print does not see |
| Rebuild floor of the feed and of the timeline | 10 times the last build's own time, held to 0.5 to 2 s after that build ended | `REBUILD_MIN_S` (74892), `_rebuild_floor` (74895) | a card or a bar, unless a dirty mark is newer than the last build's start. **Nothing wakes the pusher when the floor ends**, so the 0.5 s backstop can come on top |
| Clock bucket of the view key | 5 s | `_fleet_view_sig` | an unchanged board is rebuilt this often while a page is open |
| Repost of an unchanged frame | 60 s | `_DEDUP_REPOST_S` (66119) | nothing; it refreshes ages |
| Question pickers | 1.2 s poll (the event also sends at once) | `_ask_poll` (40976) | a picker on a page that connected later |
| Judges' loop backstop | 3 s | `_producer` | cards only |
| Jobs pass | 0.5 s | `JOBS_PASS_S` (82553) | cards only |
| Waiting for another thread's build of the same tab | up to 30 s | `CHAT_INFLIGHT_WAIT_S` (74629) | that tab |
| Failing pusher cycle | 0.5, 1, 2, 5 s | `PUSHER_FAIL_BACKOFF_S` (82653) | everything |
| Browser queue slices | 8 ms | `FLUSH_MS` in `_shim` | later frames of a burst |
| Chat paint | one animation frame | `scheduleAppendActive`, `render.ts` | the active tab |
| Hover hold of the feed | until the pointer leaves | `feed-freeze.ts` | the feed's whole payload |
| Keepalive and ping | 10 s | `KEEPALIVE_S` (65751) | nothing |
| Kernel gives a silent peer up | 30 s without a pong, and only when its unsent bytes do not fall | `WS_DEAD_S` (65762) | |
| Page gives a silent kernel up | 30 s (15 s after a thaw), looked at every 5 s | `STALE_MS`, `PROVISIONAL_MS` in `_shim` | |
| Redial | 1 s doubling to 30 s, plus or minus 20%; 250 ms to 2 s around an announced restart or a return to the tab | `redialMs` in `_shim` | |
| Redial of a linked machine's socket | 2 s fixed | `federation.ts` `connect` | |
| Redial of the VS Code extension | 1.5 s; 5 s while `/healthz` fails | `extension.ts` `KernelPipe` | |

Path of a typical chat line: stream event, wake, the rest of the cycle in flight if any, liveness read, strip, this tab's build (the tabs on screen first), queue, compression, socket, one browser task, one animation
frame. No floor applies to the chat. Path of a card: the same plus the whole chat loop of that cycle, plus the floor and, when the floor held it, up to one more backstop.

## 2. The protocol

### 2.1 The dial

`GET /ws?...` (`Handler._ws` (94917)). Terms and what they do:

| Term | Sent by | Effect on the server |
|---|---|---|
| `app` | all | which frames; default `chat` |
| `wid` | all | the dashboard window; aims focus, reveals and refusals (`_send_to_view` (65840)) |
| `iid` | browser | the page's life; a new socket with the same `iid` retires the old one (`_register_ws_client` (64780)) |
| `active` | browser, chat | the tab on screen: built first |
| `delta=1` | browser, extension, linked | view deltas for feed and bars |
| `led=1` | browser, feed and fleet | the feed's ledgers by session |
| `rest=1` | browser, chat | the page takes a tab back as a skeleton |
| `skeleton=1` | browser, chat | serve one tab whole and the rest as skeletons |
| `reconnect=1&proto=N` | browser redial | the page still holds its tabs; stands in for `ready` |
| `provrows=1` | fleet | accepts provisional rows for unbuilt tabs |
| `col` | browser, chat split | logs only |
| `client=ext` | extension | names it a page although it sends no Origin and no User-Agent |
| `relay=1` | the hub's splice | kind `relay` (`_dial_kind` (64813)) |
| `token` | extension, CLI, splice | see 3 |

### 2.2 Kernel to page

K = whole frame, D = change frame, 1 = one-time message. "Slot" is the dedup key; "-" means sent without dedup.

**Every app:** `ka {dv, pv, acks}` every 10 s, `-`; `caps {caps[], viewsSeq}` once per `ready` and **last of the connect push**; `viewOrder {order, stored, folds, foldsBy, foldsSeq, files}` K slot `vieworder`;
`notifySwitches {all, turns}` 1; `restarting {boot, stopping?}` 1; `unknownOp {op, writeId?}` 1; `warn {text, id?}` 1; `spendCeiling {text, ...}` 1; `settingRefused`, `settingStale`, `settingAck`, `tagEditAck` / `viewsAck {writeId, ok, views, seq, error?, refused?}` 1.
`reloadRequired` is understood by the page and sent by nobody.

**feed (and fleet, the Outline, for the first two rows):**

| Frame | Fields | Slot |
|---|---|---|
| `feed` K | `asks[]`, `now`, `buildId`, `working[]`, `awaiting[]`, `stateUnknown[]`, `bgServices`, `boards`, `views`, `judgeLimit`, `order[]`, `sessions[]`, `clearNotices[]`, `sdkNotices[]`, `syncNotices[]`, `dismissedCount`, `canUndoClear`, `undoAck`, `clearedForeign`, `selfHost`, `servingFoldedIds?`, `absentSids?`, `ledgers[]?`, or `off` | `feed` |
| `delta` D | `slot:"feed"`, `base`, `rev`, `rest?`, `restAll?` (1 or 2), `coll:{asks:{set?,del?,order?}, ledgers?}` | `feed` |
| `activeChat` 1 | `id`, `nonce?`, `reaffirm?` | `activeChat` |
| `cardPredict {ids, flavor}`, `cardMoveAck {ids, ok, buildId, why?}`, `undoAck {op, seq?, buildId}` 1 | the answers to card moves | - |
| `hoverCards {keys, eid}`, `revealCards {keys}` 1 | from another pane's hover or click | - |
| `err {title, text, copy?, sid, op, itemId}`, `nodeOverrideResult`, `redistillResult`, `noticeActionDone`, `retryRefused`, `reviveFailed`, `models {rev}` 1; `restarted` / `restartFailed` to the Outline; `detailFailed`, which no page reads any more | | - |

**timeline:** `data {data:{now, sessions[], views, usage, palette, cmapGrad, turns:{}, judging:{}, messages:[] ...}}` K slot `timeline`; `bars {turns, judging, messages, now, warming}` K and `delta` with `slot:"bars"` D, slot `timelinebars`;
`liveStatus {id, thinking, tasks:{}}` slot per session; `hover {ids, nonce}`, `revealEvent {sid, t, id, nonce}`, `openViewsDialog`, `tagEditFailed`, `models` 1.

**chat:**

| Frame | Fields | Slot |
|---|---|---|
| `tabOrder` K | `order[]`, `tabs[{id,name,color}]`, `live[]`, `views`, `selfHost`, `skeleton[]?` | `taborder` |
| `session` K | the build (`id`, `name`, `color`, `events[]`, `status{}`, `ledger`, `bgTasks`, `headCards`, `branch`, `cwd`, `notify` ...), `wm`, and on protocol 2 `proto`, `firstUuid`, `lastUuid`, `headKnown`, `headTotal`, `tailLo`, `pageTurns`, `rebased?` | `chat`, session |
| `chatTail` D | `id`, `afterUuid`, `events[]`, `status`, `notify`, `notifyRaw`, `hideFromFeed`, `postalServiceOff`, `wm`, `baseFp:[n,crc32]`, `ledger?`, `bgTasks?` (protocol 1: `from`, `total` instead of `afterUuid`, `baseFp`) | `chat`, session |
| `status` K | `id`, `status`, `rest?` | `status`, session |
| `liveStatus`, `askLive {id, ask}` / `askLiveClear`, `comments {id, threads[], caps}` (or `error`), `threadBgOut {id, out}`, `glossary`, `subagent {id, agentId, ...}` K | | each its own, per session |
| `working {names[], awaiting[]}`, `globalRetryPaused {value, resumeAt, reason}` K | | one each |
| `chatHead`, `chatWindow`, `chatTurns`, `chatMore`, `chatEpisode` 1 | answers to history asks, with `span`, or `missing`, `fault`, `error` | - |
| `focus {id, anchor?, anchorKind?, anchorT?, anchorEventT?, anchorQuote?, cite?, live?, own?}`, `confirmRevive`, `confirmClose`, `closed {id}`, `renamed`, `moved` / `moveFailed`, `glowTurns`, `dropCitation(s)` 1 | | - |
| `sendAck {id, qid, ok, dup, retry?}`, `cancelResult`, `askLost`, `commentCreated`, `commentCreateFailed`, `commentSendFailed`, `commentSeenAck/Failed`, `mcpResult`, `sessionList`, `createDirMissing`, `dirCompletions`, `dirListing`, `browseResult`, `droppedPath`, `imgData`, `fileSaved` ... 1 | answers to one page | - |

The number of places that send: 31 through `_send_client`, 5 through `_send_slot`, 46 `_send_to_app`, 14 `_send_to_view`, 108 direct `client["send"]`, 22 `_reply`. The last three groups are Python's own and small in bytes, and they share the sockets with the pages.

### 2.3 Page to kernel

About 140 message types (37 drive ops, the rest by pattern). Two roads: a **drive op** (`_is_drive_op` (26129): send, interrupt, answers, session settings, comments) is handled the moment it is read; **all others** run in order on the socket's lane
(`_ws_arm_lane` (65403), `_dispatch_ws` (93515)), behind a running connect push.

**Messages that change what the server builds or sends as pages:**

| Message | Fields | Effect |
|---|---|---|
| `ready` | `proto` | the page's bundle listens: `_client_reset_chat_base` (66336) forgets everything believed held, then the whole connect push. Protocol 1 makes **every** tab build from turn 0 for everybody (`_chat_floor0_of` (68915)) |
| `activeTab` | `id`, `nonce` | watched tab: built first, skeleton released, the window's feed told (`activeChat`) |
| `needFull` | `id`, `why`, `heldTailFirst?` | forgets the page's base for that session and builds it now on a repair thread, the tab on screen first |
| `needSlot` | `slot` | the next push sends that slot whole (`resync`) |
| `loadTurns`, `loadAround`, `loadOlder`, `loadEpisode` | `id` and `lo`/`hi`, `uuid`, `before` | one reply each; may move the base's first end |
| `openSubagent` / `closeSubagent` | `id`, `agentId` | a viewer that is refreshed every push |
| `undoClear` | `seq` | sets `floorPending`: feed frames go whole, with the build id in their signature, until a build newer than the undo has gone |
| `setTaskTracking`, `setWholeChatFrames`, `setColormap`, `setTimelineViews`, `tagEdit`, `setSessionFlag`, `setPalette` | | change the content of pages for everybody |
| `setViewOrder`, `setViewFolds`, `setViewFiles` | opaque | kept and broadcast as `viewOrder` |

Filters of the feed (session, search, board) and any narrowed view live **in the browser**; the server has no such state. The folds and the viewer's order are kept by the server but never read by it.
There are no read marks per client: opening a card (`cardOpened`) only appends a metrics row, and the read mark that exists is per comment thread (`commentSeen`), for everybody.

### 2.4 What the server keeps per client

Made by `_new_ws_client` (64759); all of it dies with the socket.

- Identity: `app`, `wid`, `iid`, `cid`, `kind` (page or relay), `col`, `ext`.
- Socket: `q`, `qbytes`, `qsizes`, `qlock`, `dlock` (the slot lock), `sock`, `deflate` (window bits), `alive`, `closing`, `lastIn`, `pingAt`, `outq`, `inRead`, `lane`, `repairs`.
- Feed and bars: `delta`, `ledgers`, `dstate[slot] = {rev, rest, coll, order, at, parts}`, `resync`, `floorPending`.
- Chat: `proto`, `handshake`, `ready`, `reconnect`, `skeletonOnReady`, `dietSkeleton`, `active`, `recent` (last 16 tabs shown), `restTabs`, `skeleton` + `skeletonOrder`, `askedFull`, `heldTailFirst`, `fullRefused`, `echat`, `echatWm`, `echatView`, `liveShown`, `subagents`, `withheld`.
- All: `sent[slot] = (signature, time)`. For a feed or bars slot the signature is a tuple of every entry's string, so it costs references, not copies.

State **across** clients that a page's content depends on: `_prev_chat_events` (42709) (the shared baseline), `_chat_baseline_raced`, `_ACTIVE_CHAT_BY_WID`, `_PENDING_REVEAL` (79275), `_dropped_creates`, `_feed_build_id` (74907), and the union of all chat clients' watched tabs, skeleton sets and protocols.

## 3. Connection and trust

### 3.1 Who may connect

- `_authorize` (90558), before every gated route, `/ws` included, loopback included. In order: a valid `?token=` (any origin; also sets the cookie); the cookie `romp_token` **and** an accepted Origin; the header `X-Romp-Token`.
- `_origin_ok` (90535): no Origin; `vscode-webview://`; an Origin equal to `http(s)://` + the request's own Host; `http://127.0.0.1:PORT`, `http://localhost:PORT`.
- The cookie is `HttpOnly`, `SameSite=Lax`, one year, and **cookies do not know ports**: a page on any other loopback port rides it, which is why the Origin check stands beside it.
- The token is the file `STATE/serve-token` (0600), read once at start (`_load_token` (3167)).
- Refused dials are written to `client-diag.jsonl` (30 rows a minute); cross-site ones are only counted.

### 3.2 The handshake and the frames

101 with `Sec-WebSocket-Accept`; `permessage-deflate` taken with no context takeover on both sides and the client's window bound respected (`_ws_deflate_offer` (64530), `_ws_deflate_response` (64568)); `ROMP_WS_DEFLATE=0` declines. Sec-WebSocket-Protocol is ignored.
Incoming: fragments joined up to 80 MB (`_WS_MAX_MESSAGE` (65666)), RSV1 rules, inflated in pieces against the same cap. Close codes the kernel sends: 1002, 1007, 1009. A drop for backlog or silence is a bare `shutdown`, so the page reads 1006.
Each accepted socket files a `wsopen` and a `wsend` row with its cause.

### 3.3 A page's life on a socket

First dial: the kernel withholds chat frames until `ready` (`handshake`), because the page's bundle may not be listening yet. `ready` resets, serves, and answers with `caps`. Only after `caps` may the page's later dials say `reconnect=1`.
A redial posts no `ready`; the first tab strip does what `ready` would have done.
A restart is announced with `restarting`; the page then asks `/version` until another boot id answers, and dials. An unchanged build is not reloaded; a newer one is offered (`dv` in every keepalive).

### 3.4 What is different elsewhere

- **VS Code extension.** The extension host (Node, on the kernel's machine) holds the sockets, not the webview: one per panel plus a passive one for the status bar (`vscode-extension/src/extension.ts`, `KernelPipe`). It dials `127.0.0.1` with the token in the query, `client=ext`, `delta=1`, and applies deltas itself (`view-deltas.ts`).
  It sends no `iid`, `active`, `rest`, `led`, `skeleton` or `reconnect`. The webview may only `fetch` the kernel (`connect-src` is the kernel's base alone). After a reconnect it reloads the webview.
- **Linked machines.** The browser opens one more socket per linked machine and pane, to `/remote/HOST/ws` on **its own** kernel, which splices bytes to that machine's kernel through one `ssh -L` port (`_remote_ws` (95096)): no parsing, the far token put in, `relay=1` added, `Origin` and `User-Agent` dropped. Compression is agreed end to end with the far kernel.
- **Phone.** `tailscale serve --bg 29855`: one HTTPS name mapped to one loopback port. Same pages, `wss://`, the cookie on the ts.net name. Hidden panes keep their sockets and hold their paint.
- **Remote desktop.** One `ssh -L` for one port.

### 3.5 Who owns the port

`bin/romp-manager` (Node) spawns `bin/romp-serve --port N`, which `exec`s the Python kernel; the kernel binds. The manager probes `/healthz`, restarts with SIGTERM and 8 s of grace (then SIGKILL), and the kernel follows a vanished manager. The CLI, the hooks, the mail service and other kernels all use the same port.

## 4. Where a Rust process could stand

### 4.0 What every placement has to do

1. **One writer per client and slot.** Two processes that both believe they know what a page holds for `feed` make deltas on a base that is not there. A hand-over in either direction clears `dstate`, `sent`, `echat` for that slot and starts with a whole frame; the page accepts a whole frame at any time.
2. **One queue per socket**, in the process that writes to it, and a way to say "send this after the push of client X is complete" (the reveal, `caps`).
3. **What Python hangs on a feed build** must go on happening: bells and phone pushes (`_feed_notifications` in `_build_feed_locked` (75115)), the app badge, the needs-you sets the chat reads, the wake when they change, `cardPredict` reading `_built_feed`, `/feed.json`, `clearAll` (which builds a feed of its own on the socket's lane), the go for the cold timeline.
4. **One build counter.** `cardMoveAck`, `undoAck` and `floorPending` compare `_feed_build_id`, claimed when a build *starts*.
5. **`/perf` counts sends**, and the pusher decides from them whether a cycle was idle (`marks` (834)), on which the quiet pace, the standing board and the collector's timing rest. Frames sent elsewhere have to be counted back.
6. The union of watched tabs decides what is built, and the Outline's rows come from chat builds. Whoever builds the chat must know every chat client, and whoever sends the feed needs the chat's ledgers.

### 4.1 (a) A second socket straight to Rust on its own port

*Gains.* Python out of the path entirely; the simplest server; restarts of either process independent.

*Breaks.*
- **Every way in is one port**: `tailscale serve` maps one, users' `ssh -L` one, each linked machine's tunnel one, the VS Code port setting one. Each needs a second mapping or the pages do not load there. An `https` page needs `wss`, so the phone needs a second TLS mapping.
- Origin: the page's Origin names the kernel's port and the Host names Rust's, so "same origin" fails and Rust must know the kernel's public origins (the ts.net name included). The cookie itself arrives, being per host.
- Linked machines need a second relay path and a second splice.
- **Order across two sockets is gone** (section 5): a jump can beat the strip that lists its tab; `closed` can beat the strip; `caps` no longer proves the push has landed; `needFull` and its answer travel on different sockets.
- The shim, `federation.ts` and the extension each need a second connection with its own watchdog, redial, "stale" and reload logic. That script is about 500 dense lines, with 39 tests for the redial schedule alone.
- Three to four more sockets per dashboard.

### 4.2 (b) Python hands over the socket, or Rust stands in front

**(b1) Python accepts, checks and hands the socket to Rust** (`socket.send_fds` over a Unix socket; present in the kernel's Python).

*Gains.* One port, one origin, one cookie, tunnels, splice and phone untouched, because Python still does the HTTP part and `_authorize`. The page cannot tell. Finished frames never pass through the interpreter, so a page goes on moving while Python collects garbage or parses. The reader and the sender thread of each such socket leave Python.

*To rebuild.* The WebSocket server in Rust: framing, fragments, deflate both ways, ping and silence, the 16 MB rule, close codes, `restarting`, the `wsopen`/`wsend`/`chatWithheld` rows. The 140 kinds of message still belong to Python, so Rust forwards them in arrival order, and Python's small frames (about 190 send sites) go back through Rust into the same queue: `client["send"]` becomes a message to Rust. Python keeps a client record, since many functions read it.

*Traps seen in the code.*
- `socketserver` ends every request with `shutdown(SHUT_WR)`, which acts on the connection and not on the copy: it would close the socket Rust has just been given. The server needs an override for handed-over sockets.
- Hand over **before** the 101, with the request's terms, and let Rust answer it; then no page bytes can sit in Python's read buffer (`_remote_ws` warns of exactly that buffer).
- From memory and untested: macOS can lose a descriptor whose sender closes it before the receiver has taken it. Close only after an acknowledgment.
- `_reveal_request` reads `pingAt`, `_one_err_pane` reads `lastIn`: liveness must be reported back, or these two decided in Rust.

*Restarts.* If Rust is the kernel's child, as `romp-read` is, a restart closes the sockets as today. If it outlives the kernel, pages could stay open across a restart; that needs the client table given back to the new kernel and a new answer to `restarting`. It is a second project.

*Rust dies.* Its sockets close; pages redial in about a second and Python can serve them itself, if the Python path is kept.

**(b2) Rust owns the port and passes on what is not its own.**

*Gains.* The end state of the migration; the port stays open while Python restarts.

*Breaks or must be rebuilt.* Rust must parse every request on every connection, not only the first: connections are kept alive, and a proxy such as `tailscale serve` may send an upgrade on a connection that carried ordinary requests before (from knowledge of Go's proxy, not tested). Python on an inner port must still judge Host, Origin and `PORT` as the public ones, and must not take a proxied request for a local one.
The manager, `/healthz`, `X-Romp-Boot`, `/busy`, the port record and `romp-serve` all assume the kernel is the listener. A fault in Rust takes the whole dashboard, the CLI, the hooks and the mail with it, not three pages.

### 4.3 (c) The kernel keeps the socket and forwards finished frames

Rust derives, compares per client, frames and compresses; Python reads `(client, slot, bytes)` from a pipe and calls `client["send"](bytes)`.

*Gains.* **The opening exists**: `_ws_sender` writes a `bytes` item untouched. No page, tunnel, phone, extension or test changes; with the setting off, nothing runs. Order on a socket is the order into one queue, which stays where all other senders are. If Rust dies the sockets stay open: as long as Python's own path is kept, it clears that slot's state and sends a whole frame. Python no longer encodes, splits, compares or compresses the pages. The earlier finding that the exchange costs as much as the Python it replaces was about parts passed as JSON and decoded; opaque bytes are only copied.

*What stays.* Two hops that need the interpreter lock (the pipe's reader, then the client's sender), so a frame can still wait for a long collection or a long C call. Not measured.

*To do.* Tell Rust each client's terms, window bits, `needSlot`, `needFull`, `ready`, `activeTab`, history asks and its end. Count compressed bytes in the 16 MB rule (they are about a sixth, so the rule becomes looser). A "push complete" mark in the pipe before `caps`. A ping is recognized by its first byte 0x89, which a data frame (0x81, 0xC1) cannot be mistaken for.

### 4.4 Side by side

| | (a) second port | (b1) hand over the socket | (b2) Rust in front | (c) forward finished frames |
|---|---|---|---|---|
| Origin, cookie | new rules | unchanged | must be carried | unchanged |
| Tunnels, linked machines, phone | each needs a second mapping | unchanged | unchanged | unchanged |
| VS Code | second connection in the host | unchanged | unchanged | unchanged |
| Order on one socket | lost across two | kept, in Rust's queue | kept | kept, in today's queue |
| Python in the last hop | no | no | no | yes, bytes only |
| WebSocket server in Rust | yes | yes | yes, and an HTTP proxy | no |
| Pages through a kernel restart | possible | possible later | possible | no |
| Rust process dies | pages stale until redial | pages redial in about 1 s | everything down | sockets stay, next push is whole |
| Existing tests | shim and dial tests change | keep testing the Python path; served labs test the new | nearly all served labs | unchanged |
| New code before the first page | most | medium | most | least |

### 4.5 Recommendation

**Land (c) first, and build it so that (b1) is only a change of who writes the bytes.** The hard part is the same in both: Rust owns, per client and slot, what the page holds, the revision, the compression and the order. (c) proves that part with one new setting, without a new server, and falls back without closing a socket.
Then measure, on a busy board, the time from "Rust has the frame" to "the socket took it". If that is a few milliseconds, (b1) buys little; if it follows Python's pauses, hand the sockets over, app by app. Do not take (a). (b2) belongs to the day Python no longer serves HTTP.

This does not fully meet "Rust sends to the browser itself" until (b1). If that is wanted at once, (b1) is sound; it costs the WebSocket server and the two-way relay up front, and a fault then closes sockets.

Read beside `measured.md` (the lead's figures: a watched chat tab's frame leaves after about 30 ms, a feed or timeline frame after about 330 ms, mostly the rebuild floor; the browser takes about 3 ms): what a Rust sender can win
is the floor, which exists because a Python build costs 24 to 37 ms, and not the last hop. All placements win that alike, so the cheapest one goes first. By the same figures the chat has little to win in speed.
The floor plus the missing wake at its end (section 7, 3) would also explain a slowest tenth of 660 to 860 ms; that is arithmetic, not a test.

Order of the pages: **timeline, feed, chat.** The timeline has two page frames, no feedback into other pages, few messages, and uses the delta protocol in full. The feed carries the side effects of 4.0 and the chat's ledgers. The chat has most of the per-client state and every ordering rule.

## 5. What must stay in order

Each rule is in the code or its comments; the reason is what went wrong.

1. **Connect push, on one chat socket**: `globalRetryPaused`, `tabOrder`, `liveStatus`, the watched `session`, the rest, `comments` / `glossary`, `working`; then `viewOrder`, `caps`, `notifySwitches`, a parked `focus`, dropped comments. `caps` must follow the push: it is the page's proof that it was served (`_send_caps` (67833)), and the page's next dial depends on it.
2. **A jump after the strip that lists its tab.** `_consume_pending_reveal` (79387) runs after the `ready` push, or right after a redial's first strip. A focus sent before the bundle listens is lost (`_reveal_request` (79301)).
3. **`closed` between two strips** must land before the second, or the closed tab comes back (the browser queue's comment in `_shim`).
4. **A skeleton list before the full that releases it.** Every frame that names the set is queued under the client's slot lock (`_release_skeleton_locked` (66415)). Broken, a loaded tab stays a skeleton, or the reverse.
5. **A `chatTail` only on the full it was cut from**, and the read-decide-send-record step whole under the slot lock against `ready` and `needFull` (`_client_reset_chat_sid` (66307)). Broken, the tab froze until a reconnect.
6. **Never an older build after a newer one** (`_chat_wm_older` (65193), and the page's twin in `frame-guard.ts`). Two builders sent their lists in either order and a landed message vanished until a reload.
7. **The shared baseline advances after the sends**, and only by a push that reaches every client. A connect push that moved it stranded the others.
8. **One thread at a time per client and slot** (`_send_slot`'s docstring). Two threads left the page on build A and the kernel believing B.
9. **`delta` revisions without a gap**: `base` must equal the held revision; else `needSlot`.
10. **Lanes before bars** ("TCP-ordered on the one socket"); a bars frame that comes first is parked by the page. **Never a cold frame after the full build's** (`_tl_cold_frame` (79592)), and never an older cold frame after a newer one, or lanes step back.
11. **`cardMoveAck.buildId` against `feed.buildId`**, the id claimed at the build's start. The order of the two frames does not matter; the numbers do.
12. **After an undo**, the first feed build newer than the floor must go even if it looks the same (`floorPending`).
13. **`activeChat` echoes in order**: the feed clears its pending switch on an echo whose number is at least its own; the code says a second delivery path that reorders would break it (`feed.ts`, the `activeChat` arm).
14. **A new comment's answer before the frame that lists it**, and no older comments frame after the answer (`_send_comments_frame` (23702), under a lock and a generation).
15. **`status` with `rest`** in order with the tab's `session` frames.
16. **Ping stamped before it is written** and never judged while the handler is in a dispatch (`_keepalive_all` (65764)).
17. **Settings queued for a linked machine before anything sent after the reconnect** (`flushPending` in `federation.ts`).
18. `hover` and `revealEvent` carry a rising `nonce`; a lower one is ignored.
19. A **tint frame** does not exist here. If one is made, it changes entries the page already holds, so it must carry the slot's revision or ride the same `base`/`rev` stream: sent apart, it would color a card the next delta replaces, or a card that is not there yet. The kernel must also note the new strings, or the next delta sends every tinted card again.

Across sockets the kernel guarantees only what one process does in sequence: a feed click becomes `focus` on the chat socket and `reveal` on the shell's; `activeTab` on the chat socket becomes `activeChat` on the feed's.

## 6. Tests that hold the wire

Counts by pattern over 1,088 `tests/test_*.py`: 246 drive the wire in the test's process (a stand-in client, `Handler`, or `_push`); 172 start a real kernel; 149 of those with a browser; 22 render `_shim`. 138 TypeScript test files read kernel.py's source.

**Frames and compression:** `test_kernel_ws_deflate.py` (46: offers, window bounds, round trips, caps, close codes), `test_ws_fragmentation.py`, `test_ws_hardening.py`, `test_ws_send_bounded.py` (one stalled client never holds the others; the byte rule), `test_ws_drop_loud.py`, `test_ws_liveness.py`, `test_kernel_ws_heartbeat.py`, `test_heartbeat_thread.py`, `test_ws_push_lane.py` (drive ops never wait; the two op lists are equal), `test_ws_redial.py` (39: the page's schedule, run in node).
**View deltas:** `test_view_deltas.py` (47: kernel encoder against the page's real decoder), `test_ledger_deltas.py`, `test_wire_once_per_build.py`, `test_payload_dedup_invariant.py` (no clock in what is compared), `tests/extension_delta_fixture.py` + `tests/fixtures/extension-view-deltas.json` + `vscode-extension/src/pipe-view-deltas.test.ts` (one recorded stream for both decoders).
**Chat:** `test_chat_delta_resync.py`, `test_chat_resync_kernel.py`, `test_chat_stale_build_guard.py`, `test_needfull_no_dedup.py`, `test_chat_skeleton_reconnect.py` (82), `test_cold_tab_gate.py`, `test_unwatched_tabs.py` (52), `test_chat_pages.py`, `test_chat_proto2_served.py`, `test_history_ask_always_answered.py`, `test_kernel_tabs_first.py`; in `ui/webview`: `chat-delta-resync`, `chat-resync` (the crc equals zlib's), `chat-exact-tail-exec`, `chat-proto2-exec`, `frame-guard`, `needfull-latch-hygiene`, `skeleton-tabs-wiring`.
**Connect and builds:** `test_feed_first_cold_push.py`, `test_connect_push_work.py`, `test_single_flight_builds.py` (72), `test_kernel_timeline_split.py`, `test_build_road_equivalence.py`, `test_outline_provisional_rows.py`, `test_live_status.py`.
**Answers and aiming:** `test_send_ack.py`, `test_tag_edit_ack.py` (107), `test_kernel_active_chat_relay.py`, `test_per_viewer_focus.py`, `test_view_order_store.py`.
**Trust and links:** `test_kernel_auth_hardening.py` (72), `test_kernel_remote_ws_proxy.py`, `test_federated_dial_terms_served.py`, `federation-remote-dial.test.ts`, `federation-reconnect.test.ts`, `multi-kernel-merge.test.ts`, `test_client_diag_reconnect_stamp.py`.
**The page's script:** `pane-shim-stale.test.ts`, `test_pane_shim_return.py`, `test_dashboard_auto_reload.py`, `timeline-boot.test.ts` (the two boots are equal).

For a Rust sender the reusable checks are: the recorded stream above, the page's decoder run on Rust's frames (as `test_view_deltas.py` does), and the browser labs with the setting on. The 246 in-process files say nothing about Rust.

## 7. What was not expected

1. **A linked machine's feed, Outline and timeline drop every delta.** Since `8fe70da07` (2026-09-15) `federation.ts` dials a linked machine with `delta=1`, so that kernel sends deltas after the first whole frame. Only the page's own socket goes through the decoder in `_shim`; a linked socket's frames go straight to `inbound`, which has none. Run with the real `FederationManager` and a stand-in socket (`scripts/feddelta/drive.ts`): after the delta the held feed still says "before", the raw `delta` reaches the pane, and nothing is asked again.
   The feed and the timeline ignore the raw frame. The Outline notices (`fleet.ts` 786) and posts `needSlot`, which `routeOutbound` sends to the **local** kernel. The content recovers only with a whole frame: a reconnect, or a change of 60% or more. The chat is not touched. Not confirmed on two running kernels.
2. **An open VS Code chat panel makes the kernel build every tab it holds**, for everybody: it does not send `rest=1` (1.4). The kernel says so once in the problem center.
3. **Nothing wakes the pusher at the end of the rebuild floor**, so a card can wait the floor plus up to 0.5 s.
4. The sender already writes finished bytes untouched (1.6).
5. A card's color step sends the whole card (1.5).
6. The same frame is compressed once per client.
7. The kernel forgets a page's state with the socket; what a page holds is never confirmed, only checked by the page.
8. Stale words in the tree: `docs/reference.md` 8826 says the VS Code view does not take deltas (it does); `fleet.ts` 788 says linked sockets never dial for deltas (they do); the comment at `kernel.py` 74006 says the timeline's `liveStatus` goes after the bars (it goes before them). The timeline's `activeChat` arm has no sender: that frame goes to the feed and Artifacts panes only.

## 8. Not checked

- No time was measured here. Open: the two hops of (c), Nagle's effect, the cost of a descriptor hand-over.
- macOS behavior of passed descriptors and `tailscale serve`'s reuse of connections are from general knowledge.
- The shell's own socket (badge, API health, reveal) was read only where it touches the three pages; Files, Artifacts and Settings panes were not mapped.
- Field lists name what the builders put in; the inside of `status`, of a card and of a lane was not listed.
- What Rust needs from Python's memory to derive the pages is the subject of the parse map and SPIKE.md, not of this file.
