# What the feed, the timeline and the chat are made of (map for sending the pages from Rust)

Worktree the checkout at cb0f0159a, 2026-12-25. Read-only: nothing was run against a live kernel, no page was built.
Line numbers are kernel/kernel.py unless a file is named.

**How it was made.** An index of all functions and module globals of 16 kernel modules (ast), the closure of calls from each builder (956, 808 and 1,008
functions once the backend's constructor, the Codex one, the Rust shadow and the one-session push are cut off), for each closure every module global that some
function writes at run time, split by whether a writer lies outside the closure (that is the list of memory inputs, section 2), every call on a backend object, every disk
write, thread and subprocess. The builders, the keys and the helpers named below were then read. The keys of the payload dicts were taken from the source and
checked against the tables: what is missing there is nested (named in the source column) or internal. Scripts: work/.

**What it can miss.** Calls through a variable that holds a function; attributes of objects the scan does not know; fields added by a page's script. Rates are said by
event, from the code: I measured nothing.

**Classes.** F file under the transcripts' folder or ~/.local/state/romp; M memory of the kernel only; S live state of a session's driver; C the clock; B per browser;
X another process or the network. One class added: **O**, a file outside those two roots (the project's files, .git, CLAUDE.md, ~/.claude/tasks, ~/.claude.json,
task outputs): any process of the user can read it, none tells when it changed. A field with several letters needs all of them.

## 1. The fields

"Rust": *live* = derived by romp-read and compared on the running kernel; *port* = only in romp-views `layer7.rs`, checked on made-up worlds, not in romp-read; *given* = the kernel hands
it over; *no*.

| page | fields | F or C only | also O | need M or S | touch S | touch M | touch C | touch X | touch B | Rust live | port | given | no |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| feed | 150 | 95 | 95 | 53 | 39 | 27 | 30 | 6 | 1 | 81 | 37 | 0 | 32 |
| timeline | 89 | 56 | 56 | 33 | 29 | 14 | 39 | 8 | 0 | 16 | 0 | 0 | 73 |
| chat | 257 | 129 | 132 | 92 | 81 | 23 | 14 | 24 | 18 | 105 | 0 | 6 | 146 |

A field counts once per place it stands in (the 62 fields of the chat's status are not counted again in the feed's ledger rows). Constants count as F.

### 1.1 The feed

**Frame (build_feed 57633-57688, then _build_feed_locked 75115 and _push 73847)**

| field | made in | source | class | Rust |
|---|---|---|---|---|
| type, showDismissed, undoAck | build_feed 57633-57658 | constants | F | port (passed through) |
| asks | build_feed loop 57435, fold _feed_fold_session 57280, joins | the cards below | F S M C X | live per session; port for fold and joins |
| now | build_feed argument | clock, whole seconds from the push; a float from /feed.json | C | port (given) |
| servingFoldedIds | build_feed 57557 | which worker mirror cards folded under a tracker row this build | F S | port |
| absentSids | build_feed 57512 | sessions whose derivation raised with no earlier entry in `_feed_memo` | M | port (without a memo: every raise is absent) |
| views | _views_payload 9046, _views_client 9068 | timeline-views.json; pending-tag-edits.json (memory copy `_PENDING_TAG_CACHE`); other machines' tags `_remotes[host].views` (also in remotes.json, which holds serve tokens) | F M X | passed through in port, else no |
| viewsFault | _views_payload 9063 | the outcome of this read of timeline-views.json | F | no |
| judgeLimit | _judge_limit_view 25125 | judge-limit.json, its reset time, and authLive/auth of every live row | F S C | no |
| working | fold 57346 | names whose turn is open: transcript with the live tail over it | F S C | port (from live entries) |
| awaiting | fold 57348 | names idle but waiting: subagents, background tasks, watches, states log, goal stamps | F S M C | port (from live entries) |
| stateUnknown | _state_unknown_names 54800 | listed sessions with no live row. `alive` is taken from the live map, so as the code stands this is always [] | S | passed through |
| bgServices | fold 57350, _bg_service_descs 38185 | live tasks a judge placed as services | F S C | port (from live entries) |
| boards | _boards_data 75510 | boards/*.json | F | no |
| dismissedCount, canUndoClear | _undo_stack_ids 53346 | cleared.jsonl, and `_rejournal_owed` (also cleared-owed.jsonl) | F M | no |
| clearedForeign | _cleared_foreign 52722 | cleared.jsonl, listings of goals/ and goals-archive/ | F | no |
| order | _session_order 6959 | session-order.json; `_session_order_lkg` while it cannot be read | F | no |
| clearNotices | _boundary_clear_notices 54707 | episodes/*.jsonl, gone/*.json, names/*, a time window | F C | no |
| sdkNotices | _sdk_problem_rows 25179 | `_SDK_BOOT_PROBLEMS`, `_WS_DROPS`, SdkBackend.problems(), `_STARTED` | M S C | no |
| syncNotices | _sync_notice_rows 33104 | `_SYNC_NOTICES`, `_STARTED` | M | no |
| selfHost | _self_host 28784 | ROMP_HOST_NAME of the kernel's environment, the host's name, STATE/self-host | F M | no |
| buildId | _build_feed_locked 75124, _next_feed_build_id 74910 | counter `_feed_build_id`; gestures answered by the kernel name it (_ack_card_move 25988, _gesture_store_refusal 53382) | M | no |
| ledgers | _push 73848 | one row per tab, from the CHAT builds (or _provisional_row); see the last section | F S M | no |
| off | _feed_off_frame 74999 | task-tracking.json off: the frame is replaced by empty lists | F | no |

**sessions[] (build_feed 57670, over _chat_tab_sessions 19873)**

| field | made in | source | class | Rust |
|---|---|---|---|---|
| sid | _chat_tab_sessions 19873 | living sessions, and dead tabs kept open `_kept_open` | F S M | no |
| name, color | _name_color 3348 | names/<sid> | F | no |
| githubRepo | _github_repo_of 49149 | the session's folder, .git files, `git remote get-url` once per change | F O X | no |

**Card (_feed_session_entry 56965; stamps in _feed_fold_card 57225)**

| field | made in | source | class | Rust |
|---|---|---|---|---|
| itemId, turnId | 56966 | goal store goals/<sid>.json + overrides/<sid>.jsonl | F | live |
| sid, name, color | 56966 | names/<sid> | F | live |
| text | _handoff_card_fields 37514 | goal store; for a handoff's title names/ and `_remotes` | F M | live |
| t | 56733-56790 | goal store log rows (settle, block, last touch) | F | live |
| live | 56967 | the session has a live row | S | live (given) |
| trgb | _feed_fold_stamp 57212 | age of t on the colormap file | F C | port |
| notify, notifyRaw | _feed_fold_bell 57203 | notify-cards.json, session-flags.json | F | port |
| origin | 56645-56683 | {peer, peerHost, peerSid, color, live}: goal store, the sender's store, names, cleared.jsonl | F | live |
| handoffTo, delegTracked | _handoff_peer_identities 37413, _peer_identity 37370 | {name, host, sid, color}: goal store, names, postal log, and other machines' sessions `_remotes[host].names/sids` | F M X | live, but wrong for a session on another machine (section 3) |
| satellite | 56977 | origin, and the column | F S | live |
| followupPending, followupAt | 56979 | goal store | F | live |
| doneConfirming | 56986 | the store's `confirming`, and the column | F S | live |
| waitingOn | _wait_for_graph 54520 | timeline/messages.jsonl over the living sessions, names | F S | live (graph given) |
| awaiting | 56992, _session_awaiting 37904 | {why, kind, since, count, peers, items, tasks}: subagents and bgTasks of the row, reg bgLedger, subagents folder, `_watches`, `_pr_watches`, states log, goal stamps, deadlines | F S M C | live (row, watches given) |
| summary, blockSummary, relayNote, briefParts, summaryParts, summaryStale, background | 56997-57009 | goal store | F | live |
| distillState | 56927 | status, API error, judge-auth.json, permission state | F S | live |
| summaryAnchorUuid, summaryAnchorQuote, summaryAnchorsPara | _brief_landing 56300 | goal store and the transcript's segments | F | live |
| warns, failLog | 57026 | goal store | F | live |
| nudged | 57028 | auto-nudge.json, nudge-events.jsonl | F | live (records given) |
| blocked | 57030-57073 | {state, status, text, what, tooLong, spendLimit, modelLimit, authErr, refusal, noRetry, capOffer, mode, login, since}: the transcript's last API error; permission/picker state of the row; judge-auth.json; usage.json with its reset; whether a key is on hand (SdkBackend.key_available) | F S C | live |
| retrying | _session_retrying 38630 | row state, retryCount, retryInfo; states log for `since` | F S | live |
| nudgeFailed | 56917 | auto-nudge.json, goal store | F | live (records given) |
| stalled | 57082 | {why, since, note, blocked}: auto-nudge.json `deferred`, goal store, idle or not | F S | live (records given) |
| interrupting | _interrupting 45366 | `_interrupt_clicked[sid]`, an interrupt record in the transcript, a 120 s cap | F M C | live (click given) |
| interrupted | _interrupted_by 2546 | transcript, states log (spend cut) | F | live |
| column, category | 56913 | store status, and every hard floor above: permission state, API error, judge-auth, stall, awaiting, open turn | F S M C | live |
| board | 57090 | constant "feed" | F | live |
| recheck, rejudging | 56790, 56835 | goal store, last plain prompt in the transcript | F | live |
| judging | 57093, _closer_pending 16586 | judge calls in flight `judge._active`; the closer's settle mark against the last turn | F M S | live (calls given) |
| working | _open_turn_progress 2053 | {since, toolUses} of the open turn, live tail included | F S | live (tail given) |
| sessState | 56103 | open, quiet or unknown; unknown while the kernel has not parsed the transcript | F S M | live |
| warnRows | _card_warn_rows 54680 | judge-errors.jsonl in debug mode (debug-mode.json) | F | live (rows given) |
| sessionStarted | _session_started_face 38921, _heal_session_tops 38940 | goal store, transcript | F | live |
| tree | flatten 56367 | the rows below | F S M C | live |

**Tree row (flatten 56401)**

| field | made in | source | class | Rust |
|---|---|---|---|---|
| id, kind, text, born, status, derived, cleared, reviewedEarlier, qderived, parked, auth, t, last, mt, summary, blockSummary, relayNote, followupPending, log, children | 56401-56456 | goal store (log and born also use the transcript) | F | live |
| who, whoSid, whoColor | 56403 | goal store, names | F | live |
| whoWorking | build_feed 57576 | whether the recipient's turn is open | F S | port |
| anchorUuid, promptAnchorUuid | _node_anchor_uuids 61987 | transcript segments; when the newest has no landing, the last one found: `_node_anchor_last` | F M | live (memory given, new ones handed back) |
| summaryAnchorUuid, summaryAnchorQuote | _brief_landing 56300 | goal store, transcript | F | live |
| trgb | _feed_fold_stamp 57212 | age of the row's last activity | F C | port |

**Placeholder cards (_provisional_card 54186, _blocked_placeholder 54288, _awaiting_card 54222); fields beyond the card's, or with another source**

| field | made in | source | class | Rust |
|---|---|---|---|---|
| itemId, provisional | 54186 | "provisional:/blocked:/awaiting:" + sid | F | live |
| text | 54171, 54269-54287, 54221 | captions/<sid>.jsonl or the prompt; the question the session asks (SdkBackend.current_ask); the wait's words | F S M | live (ask given) |
| t | 54186, 54261, 54216 | the last turn; the build's clock where there is none | F C | live and port |
| judging | 54193 | last turn open or not | F S | live |

**Parked hand-off card (build_feed 57602) and notice card (_notice_cards 32028)**

| field | made in | source | class | Rust |
|---|---|---|---|---|
| parked: itemId, sid, name, color, text, t, turnId, blocked | _parked_handoffs 61495 | timeline/messages.jsonl, postal/mail/<sid>/new/<id>, names, which sessions live | F S | port |
| notice: itemId, sid, name, color, text, t, board, category, column, turnId, notice | _notice_projection 31654 | {producer, key, rev, body, attachment, actions, expiresAt, dismissOnAction, acted}: notices/<sid>.jsonl, cleared.jsonl, expiry | F C | port |
| notice: live | 32032 | session alive | S | port |
| trgb | 57606, 32038 | age | F C | port |

**ledgers[] row (Outline pane; _push 73848, _provisional_row 50311)**

| field | made in | source | class | Rust |
|---|---|---|---|---|
| sid, name, color, postalServiceOff, mailOffWhy | _mail_off_fields 37002 | names, session-flags.json, sdk/<sid>.json | F | no |
| status | from the chat's payload, or _light_status 66501 | the chat's `status` (62 fields, below) | F S M C O X | no |
| ledger.summary, ledger.tree, ledger.recent, ledger.workingNote, ledger.archivedTops | build_session 52304, _fleet_archived_tops 49792 | archive/<sid>.json, goal store, goals-archive, working/<sid>, cleared.jsonl | F | no |
| ledger.current | build_session 52270 | start of the open turn | F S | no |
| ledger.needsInput | _feed_needs_input_of 74864 | the last FEED build's answer, `_feed_needs_input` | M | no |
| provisional | _provisional_row 50316 | whether this tab was built whole for some client | B | no |

### 1.2 The timeline

**Frame (build_timeline 64453; sent as {type:data} and {type:bars}: _skel_fill 79575, _bars_fill 79549)**

| field | made in | source | class | Rust |
|---|---|---|---|---|
| type, activeChat, focus, hover | 64453-64458 | constants (the last three always null) | F | no |
| now | argument | clock | C | no |
| views, viewsFault | _views_payload 9046 | as the feed's | F M X | no |
| palette | _palette_name 3365 | STATE/palette | F | no |
| cmapGrad | 64452 | STATE/colormap | F | no |
| usage | _usage_for_client 60850, _usage 58401 | usage.json, spend.json, ~/.claude.json, the login's kind in ~/.claude/.credentials.json, goal stores (judge failures) and `judge._CALL_HEALTH`; whether a key is on hand; reset times | F S M C O | no |
| bars.warming | _bars_fill 79561 | whether the first full build is done | M | no |

**Lane (build_timeline 64364)**

| field | made in | source | class | Rust |
|---|---|---|---|---|
| id, name | 64365, _timeline_sessions 19902 | living sessions and dead ones of 12 h, less the dismissed (`_dismissed_lanes`, timeline-dismissed.json) | F S C | no |
| live | 64365 | has a live row | S | no |
| color | 64179 | row colour, else names/<sid> | F S | no |
| state | _session_chip 45644 | clearing/compacting brackets of the driver, `_compact_clicked`, `_interrupt_clicked`, API error, row state, open turn, awaiting | F S M C | no |
| awaitingBg, awaitingKind, awaitingCount, awaitingItems, awaitingPeers, awaitingTasks | _session_awaiting 37904 with stamp=True | as the card's `awaiting`, and the durable stamp and delegation, which the port does not answer | F S M C X | no (the feed's variant is live) |
| since | 64373 | row `since`, else the last segment's end | F S | no |
| model, effort, context, modelFallback, subagents | 64374-64394 | the live row | S | no |
| backend | _session_backend 4889 | row, else sdk/<sid>.json | F S | no |
| modelPending | _model_pending_now 45470 | row, or `_model_switch_pending[sid]` for 20 s | S M C | no |
| modelColor, effortColor, modelTone, effortTone, ctxTone, ctxColor | _model_color 69687 ff. | row and STATE/colormap | F S | no |
| awaiting, compacting | _state_intervals 57702 | states/<sid>.jsonl over the last 24 h | F C | no |
| compactions | _lane_segments 63081 | transcript | F | live |
| clears | judge.episode_rows 10011 | episodes/<sid>.jsonl | F | no |
| faded | _idle_faded 10773 | state, `since`, one hour | F S M C | no |
| branch | build_timeline 64168 | sdk/*.json forkedFrom (SdkBackend.fork_children) | F | no (given to the lane question) |
| comments | _comment_markers 23165 | comments/<sid>.json | F | no |
| hideFromFeed, postalServiceOff, notify, notifyRaw | 64407-64410 | session-flags.json, notify-cards.json, sdk/<sid>.json | F | no |

**Bar (turns[sid][], _lane_segments 63218)**

| field | made in | source | class | Rust |
|---|---|---|---|---|
| id, start, end, p, w, r, q, c, m, s, d, t, a, o | 63218-63247 | transcript, captions/<sid>.jsonl, goal store seams, kernel-downtime.jsonl | F | live |
| u | 63238 | the open turn's last bar: live tail | F S | live (tail given) |

**Message connector (messages[], _postal_messages 61313, _bind_message_execs 62229)**

| field | made in | source | class | Rust |
|---|---|---|---|---|
| id, fromId, toId, from, to, sent, exec, hasExec, dmid, originMid, text, fromThreadT, toThreadT | 61352-61385 | timeline/messages.jsonl, names, comments/*.json, bars | F C | no |
| summary | _msg_summaries_scoped 61270 | captions/ joined with every session's transcript | F | no |
| pending | 61363 | and whether the recipient lives | F S | no |

**Judging band (judging[sid][], _run_judging 63961, _compact_judging 62125)**

| field | made in | source | class | Rust |
|---|---|---|---|---|
| k, t, j, t1, kd, x, ms, in, out, s, r | 62151-62166 | judge-usage.jsonl over 24 h; the gloss from captions, goal store, archive | F C | no (the marks that gloss it are live) |
| u | 64071 | calls in flight `judge._active` | M | no |

### 1.3 A session's chat

**Session (build_session 52598)**

| field | made in | source | class | Rust |
|---|---|---|---|---|
| type, id | 52598 | - | F | no |
| name, color | 52598 | names/<sid> | F | no |
| wm | _chat_wm 65169 | {leaf, tx: stat key of the parse, live: SdkBackend._live_rev}: what the page refuses older frames by | F S | no |
| branch, branches | _branch_marker 42768, fork_children | sdk/*.json forkedFrom, names | F | live (the divider row; its facts given) |
| floor | build_session 51044-51060, _follower_floor 42858 | the assembly document's cut, or 0 while a proto-1 page is connected | F M B | no |
| headCards | build_session 52571-52589 | CLAUDE.md files, the transcript's meta, episodes/<sid>.jsonl | F O X | no |
| cwd | _session_cwd 4859 | names/<sid>, else the transcript | F | no |
| gitBranch, workTree, githubRepo | _git_branch 49098, _tree_of 48867, _github_repo_of 49149 | .git files of the folder and of the last edited file's tree; git only when they changed | F O X | no |
| selfHost | _self_host 28784 | as the feed's | F M | no |
| bgTasks | _bg_tasks 39041 | the row's bgTasks joined with the transcript's launches; the last 8 KB of each output file | F S O | no |
| hideFromFeed, postalServiceOff, mailOffWhy, notify, notifyRaw | 52632-52635 | session-flags.json, notify-cards.json, sdk/<sid>.json | F | no |
| firstSeen | 52645 | first turn, else spawnedAt of sdk/<sid>.json | F | no |

**status (build_session 52365; the light twin for unbuilt tabs is _light_status 66501)**

| field | made in | source | class | Rust |
|---|---|---|---|---|
| state | _session_chip 45644, 52353 | as the lane's; "opening" from row.spawning | F S M C | no |
| sinceEpoch | 52325 | open turn's start, else last atom | F S | no |
| faded | 52358 | one idle hour | F S C | no |
| turnOpen | _turn_open 16461 | states log, transcript, row state | F S | live (given) |
| awaitingWhy, awaitingKind, awaitingPeers, awaitingCount, awaitingItems, awaitingTasks, awaitingTaskIds, bgServiceIds | 52377-52399 | _session_awaiting with stamp=True, _bg_service_ids 38172 | F S M C X | no |
| apiTooLong, apiSpendLimit, apiModelLimit, apiAuthErr, apiRefusal | _api_error 40861 | the transcript's last error record; shown only when idle | F S | no (the feed's reading is live) |
| apiNoRetry | 52197, 52223 | the error record, or launch_error | F S | no |
| needsYou, needsYouCount | 74864, 74870 | last FEED build: `_feed_needs_input`, `_feed_needs_input_count` | M | no |
| notices | _chat_notices 31700 | last FEED build's needs-you rows `_feed_needs_rows`; notices/<sid>.jsonl | F M C | no |
| retrySuppressed | _session_retry_suppressed 13417 | retry-suppressed.json | F | no |
| retryNextAt, retryTries | _retry_gate_state 25400 | `_auto_retry_state[sid]`, in no file | M | no |
| spendStill | _spend_still 25652 | `_RETRY_PAUSE_STILL` and the row's billing | S M | no |
| backend | 4889 | row, else sdk/<sid>.json | F S | no |
| model, effort, mode, modePending, fast, fastPending, fastCapable, subagentStandard, subagentStandardOffered, subagentStandardRetry, subagentSpeed, modelFallback, ctx, ctxOver | 52456-52521 | the live row | S | no |
| auth, authOwn, authLive, authPickUnavailable, authLogin, authLoginLive, authPending, relaunchWaits, modelWait, relaunchCuts, effortPending | 52482-52516 | the live row | S | no |
| authBoth, authAvail | 24997, 25065 | key on hand (SdkBackend.key_available), ~/.claude.json, sdk-defaults.json, logins/ | F S O | no |
| authAcct, authLabel | 58047, 58132 | the row's label, else ~/.claude.json and ~/.claude/.credentials.json | S O | no |
| modelPending | 45470 | row or `_model_switch_pending` | S M C | no |
| modelColor, effortColor, modelTone, effortTone, ctxTone, ctxColor | 52524-52533 | row, STATE/colormap | F S | no |

**ledger (build_session 52304, _goal_tree_walk 50120)**

| field | made in | source | class | Rust |
|---|---|---|---|---|
| summary | judge.load_archive 4733 | archive/<sid>.json | F | no |
| tree: id, text, depth, done, derived, cleared, blocked, t, mt, current, onpath, summary, blockSummary, children | 50221 | goal store, cleared.jsonl | F | no |
| tree: promptAnchorUuid, anchorUuid | _node_anchor_uuids 61987 | transcript; `_node_anchor_last` | F M | no |
| current | 52270 | the open turn's start | F S | no |
| recent | 52298, _archive_roots 49907 | goal store, goals-archive/<sid>.json | F | no |
| workingNote | Sessions.working_note 27600 | working/<sid> | F | no |
| needsInput | 74864 | `_feed_needs_input` | M | no |

**Rows from the transcript (loop 51356-51715, finished 51717-51830)**

| field | made in | source | class | Rust |
|---|---|---|---|---|
| user: md, uuid, ts, human, reminders, source, preamble, absorbed, sentAt, blocks, interruptMarker, followUp, goal, fuCtx, canned, tag, romp, rompAuto, rompSystem, gist, spendGuard, images, interruptCause, interruptSpend | 51459-51597, _stamp_interrupt_causes 49996 | transcript (and spend cuts of the states log) | F | live |
| user: qid, qids | 51482, SdkSession.qids_for_landing 7742 | the ledger of what was fed to the CLI, `_fed_meta` and `_landed_qid`. Asking TAKES the entry | S | no (left out, ROW_EXTRAS) |
| user: undelivered, echoT | 51555 | the echo's `dropped` mark in the live tail (also in reg `echoes`) | F S | live (tail given) |
| prose rows: spacePaths, pathLinks, pathPreview, pathPreviewWhy, pathPins | _space_paths 72149, _path_links 72696, _path_preview_verdicts 71584, _path_pins 72182 | the project's files and their git listing; mention-pins/ | F O X | no (ROW_EXTRAS) |
| user: taskOutputs | _task_outputs_for 38852 | transcript, task output files | F O | no (ROW_EXTRAS) |
| teammate: kind, uuid, ts, blocks, source | 51427 | transcript | F | live |
| assistant: md, uuid, ts, command, narration, thinkTokens, interruptSettle, settleUuids, orphaned, orphanOf | 51647, 51327 | transcript, narration/<sid>.jsonl, states log (salvaged replies) | F | live |
| thinking: text, encrypted, uuid, ts, thinkTokens | 51620 | transcript | F | live |
| tool: name, desc, input, output, isError, uuid, ts, toolUseId, file, diff, diffRows, askAnswer, askAnswerFilled, resultUuid, skillMd | 51667 | transcript | F | live |
| tool: running | _stamp_running_tools 40334 | turn open | F S | live (given) |
| tool: agentId, agentAsync, agentSteps, stepsTotal, agentGist, agentRunning | _stamp_agents 40231 | subagents folder of the transcript; the row's subagents and bgTasks for running | F S | given (stamps handed over) |
| compact, modelFallback, apiErrorNote: trigger, preTokens, postTokens, summary, from, to, md, category, explanation, scope, status | 51643, 51699, 51708 | transcript | F | live |
| retried, retryGaveUp, effortApplied, cmdGesture: retries, errorKind, effort, cmd | 51320-51348 | states/<sid>.jsonl | F | live (lists given) |
| postal-service: direction, peer, color, body, summary, intent, mid, mids, t, park, peerHost, status, receipt | _hydrate_postal 41737 | timeline/messages.jsonl, names, captions of the message | F | live (log rows, captions given) |
| branch: fromSid, fromName, cut, ts | 42780 | sdk/<sid>.json, names | F | live (given) |
| any row: tlId, turn, key | 51791-51812, _uniq_event_uuids 42832 | transcript, seams | F | live |
| any row: streamed | 51842 | whether the row came from the live tail and not yet from the file | S | live (given) |

**Rows laid over the end (build_session 51980-52226)**

| field | made in | source | class | Rust |
|---|---|---|---|---|
| todo: tasks, error | _fold_tasks 42166, _read_task_store 42056 | transcript, ~/.claude/tasks/<fsid>/*.json | F O | no |
| compacting | 52007 | SdkSession._compacting; `_compact_clicked` for a driver that cannot say | S M C | no |
| clearing | 52015 | SdkSession._clearing | S | no |
| reconnecting: effort, waits | 52024 | row effortPending, relaunchWaits | S | no |
| retrying: retries, info | 52034 | row retryCount, retryInfo | S | no |
| queued: texts of the driver's queue {md, idx, cancelable, qid, qts, followUp, goal, goalId, fuCtx, paths} | 52050-52090 | SdkSession._pending (reg `queue`, `queueMeta` written at every change); cancelable from queue_recallable | F S | no |
| queued: parked operations {md, park, cancelable, ...} | 52095-52135 | `_pending_ops` (pending-ops.json at every change) | F M | no |
| queued: held | _limit_hold 45837 | launch_error, usage.json, retry-paused.json, API error, the row's billing | F S C | no |
| apiError: text, status | 52196, 52214 | transcript; else launch_error (reg launchError; the missing SDK is memory) | F S | no |
| system: model, cwd, gitBranch, workTree, version, mode, claudemd | 52556 | transcript meta, .git, CLAUDE.md files | F O X | no |
| clear: ts, clearedAt, episodes, dropped | 52580 | episodes/<sid>.jsonl | F | no |

**Page and tail (chatPage 51959; _send_chat_proto2 69277; _send_chat_locked 69560)**

| field | made in | source | class | Rust |
|---|---|---|---|---|
| chatPage: events, lo, hi, n | 51959 | as the rows, no overlays; the range is the browser's | F B | live (rows of a page) |
| headFrom, headTotal, headKnown, firstUuid, lastUuid, tailLo, pageTurns, rebased, proto, from, afterUuid, baseFp, total | 69277-69435 | what this browser holds: c["echat"], c["proto"], c["heldTailFirst"] | B | no |

## 2. What only the kernel has

### 2.1 M: memory of the kernel

"Signal": what already tells of a change. *mark* = `_mark_views_dirty` 74543 (a time stamp and a wake of the pusher); *wake* = `_pusher_wake.set()` or `_push_soon` alone; *none* = nothing, the next cycle finds it.
"On disk": when, against the page that shows it.

| item | written by | how often | signal | on disk | pages |
|---|---|---|---|---|---|
| `_interrupt_clicked[sid]` (time of a Stop) | _drive 26257, do_POST 92312, _spend_guard_stop 59564; taken away by its READER _interrupting 45407, 45413 | a click | mark | no. The driver writes `idle, by interrupt` to states/<sid>.jsonl at the press (sdk_backend 21499), one second back | all |
| `_compact_clicked[sid]` | _mark_compacting 45585; taken away by its reader 45602, 45606 (landed, or 180 s) | a click | mark | no | T, C |
| `_model_switch_pending[sid]` {target, until} | _mark_model_pending 45437; taken away by its reader 45481, and 47762, 48550 | a pick, 20 s | mark | no (reg `modelPending` says the same for a Claude session) | T, C |
| `_pending_ops[sid]` | _park_op_locked 46018, _cancel_parked, _apply_pending_ops 48392-48640, _move_now | an operation parked while a session compacts or is held | mark | pending-ops.json at every change, before the mark | C |
| `_watches`, `_pr_watches` | add_watch 32626, cancel, _watch_tick, _pr_watch_tick 31142 | a watch armed, met or given up | none of its own; key components (`watch`) | watches.json, pr-watches.json at every change | F, T, C |
| `_auto_retry_state[sid]` {n, next} | _note_retry_sent 25413, _clear_retry_backoff 25417 | each automatic retry | none; the send's own echo wakes | **no** | C |
| `_RETRY_PAUSE_STILL` | _set_retry_paused 12927, _spend_retry_refused 25735 | a refused retry under a spend pause | mark | **no** (retry-paused.json has the pause, not this) | C |
| `_rewind_holds[sid]` {cutT, leaf, at} | _arm_rewind_hold 44788 → _rewind_hold_set 44862, cleared at _on_rewind_resolved 45066 | a message taken back | mark | rewind-holds.json at every change | F, C (cards hidden) |
| `_goals_snap`, `_goals_snap_key/_at/_done/_owned` | _begin_goals_pass 42510, _end_goals_pass 42597 | at the start and end of every judge pass | `_judge_gen` 42346, at the end | no. The stores are files, but the feed shows the stores as they were BEFORE a pass under way | F |
| `_user_goal_write[sid]` | _note_user_goal_write 42508 (three gestures) | a gesture on a card | mark | the gesture is in the goal store (or its journal) first | F (lets a gesture through the snapshot) |
| `_node_anchor_last[node]`, `_node_anchor_rev[sid]` | **the builders themselves**: _node_anchor_uuids 62034 | when a node's newest landing is found | the counter, in the keys of feed and chat | **no** (lost at a restart, so a page differs after one) | F, C |
| `judge._active` (calls in flight) | judge.py _active_begin 1649, _active_end 1659 | twice per judge call | `active_change()` 1630 | judge-usage.jsonl when a call ENDS well; a running or failed one nowhere | F (Analyzing), T (open marks) |
| `judge._CALL_HEALTH` | judge.py _mark_call_failed 1113, _mark_call_served | a judge call that failed | none | no | T (usage.judgeFailures) |
| `_feed_needs_input`, `_feed_needs_input_count`, `_feed_needs_rows` | _build_feed_locked 75136-75149 | whenever a card enters or leaves Needs you, or its face changes | a wake | no | C: needsYou, needsYouCount, notices, ledger.needsInput |
| `_feed_build_id` | _next_feed_build_id 74912 | each feed build | it is the signal | no | F, and three answers to gestures |
| `_feed_memo[sid]` as the last good entry | build_feed 57483 | each derivation | - | no | F, when a derivation raises |
| `_remotes[host].sids/.names/.views` | the tunnel supervisor 35530, _cache_remote_views 30624 | a poll a minute per attached machine | mark for views; none for names | remotes.json (0600, it holds each machine's serve token) | F, T, C |
| `_downtime` | _record_suspend 2632 | the machine slept over 90 s | length, in keys | kernel-downtime.jsonl, same call | all (is a turn open) |
| `_kept_open` | "View read-only" 94578, taken away 27066, 94545 | a click | wake | no | F sessions[], C tab list |
| `_dismissed_lanes` | _publish_dismissed_lanes 45543 | a click | mark | timeline-dismissed.json first | T |
| `_rejournal_owed` | the clear and undo roads 53212 ff. | a clear that could not be logged | mark | cleared-owed.jsonl | F |
| `_SDK_BOOT_PROBLEMS`, `_WS_DROPS`, SdkBackend.problems() 19484 | _sdk_problem 24977, _note_ws_drop 66274, the backend's log | a fault | counted (`__sdkp__` in _fleet_view_sig 74916) | the text goes to stderr or the log | F bell |
| `_SYNC_NOTICES` | _sync_notice 33083 (36 callers of _note_state_fault among them) | a sync, a refused write | counted (`__syncn__`) | no | F bell |
| narration marks' revision `narration._NARR_REVS` | record_narration | a note frame of the CLI | the counter | narration/<sid>.jsonl, same call | C |
| `_pending_tag_rows` cache, last known good copies (`_session_order_lkg`, `_flags_cache`, `_notify_cards_cache`, `_CLEARED_MEMO["landed"]`) | readers | - | - | files; the copies matter only while a file cannot be read | F, T, C |
| parse held or not (`judge._PARSE_CACHE`), `_STARTED`, `_RENDER_FLOOR[sid]` | parses; boot; build_session 51058 | - | - | no | F: sessState unknown, cold; notice ids; C: floor |
| ROMP_HOST_NAME | the kernel's environment | never | - | self-host only as a last resort | F, C |

### 2.2 S: the live state of a session's driver

The row (`Sessions.live` 27529; SdkSession.snapshot sdk_backend.py 15459 through _sdk_live_norm 27445; a sleeping session's from its reg file, _live_row 24253). Two signals cover all of it: a wake
(`_LIVE_EVENTS`; 83 places in sdk_backend.py call `_poke` or `_wake_push`) and `listing_rev` 22000 (registry writes, the set of running sessions). `_live_key` 27748 joins them: while it stands, the map read before stands.

| item | attribute, writers in sdk_backend.py | how often | on disk |
|---|---|---|---|
| **live tail** (messages not in the transcript yet, and the sends' echoes) | SdkBackend._live; _forward 24439, _stash_live 24426; revision `_live_rev` (_touch_live 24520) | every message, tool call and result the CLI streams; every send | (a) the transcript, a moment later. (b) hosts/<sid>/journal-*.jsonl: with session hosts (the default) EVERY record the CLI writes, permission asks, hook calls, retries and task events too, queued for the disk just before it is sent to the kernel (session_host.py 1142-1163). No time of arrival in it. (c) echoes: reg `echoes`, written before the wake (send 20610-20612) |
| state, since | inflight, retrying, _interrupted, _pending_ask, since | several times a turn | states/<sid>.jsonl has waiting, working, retrying, permission, picker, written before the wake (_mark 12436). Not there: a session kept "working" by its subagents, and a stop pressed but not settled |
| subagents | _subagents; hooks 14951, 14964, 15131, 15319 | start and end of each agent | not itself; subagents/ beside the transcript shows agents, not which run. The hook calls are in the journal |
| bgTasks | _bg_tasks; _on_task_event 15220, _seed_surviving_work 17148 | start, progress, end | reg `bgTasks` and `bgLedger`, before the wake (15333, then 15337) |
| retryCount, retryInfo | 13416-13468 | each failed attempt | no; in the journal |
| thinkingLive | _thinking 15150 | every progress frame while it thinks | no; in the journal. Not in the three pages: its own small frame, liveStatus |
| compacting, clearing | _compacting 13398-13405, _clearing 13301, 20569 | once each | no; journal for the first |
| connected, spawning | client 11678, 11797 | a start | no |
| current_ask (the question a session stands on) | SdkBackend._pending_ask; _emit_ask 24366, _clear_ask 24380 | each question or permission | only `pendingAsk: true` in the reg. The question is in the journal |
| queue and its ids | _pending; every change through _persist_queue 7983 | each send while busy | reg `queue`, `queueMeta`, same call |
| can a queued message still be taken back (queue_recallable 20505) | inflight, _untaken, _ping_feeding, _rewind_to | turn edges | no |
| ids of fed messages (qids_for_landing 7742) | _fed_meta, _landed_qid | each message fed | no |
| relaunchWaits, relaunchCuts, modelWait, modePending, fastPending, effortPending, authPending, modelPending | computed from the sets above and the pending picks | a pick waiting for a quiet session | reg: effortPending, authPending, modelPending, relaunchWait, stalePick; the words are made in memory |
| model, modelId, effort, mode, fast, fastReason, ctx, ctxOver, auth*, modelFallback, subagentSpeed | the picks and the CLI's reports (_learn_model 12043, _do_refresh_context 9130, _adopt_fast_state 10455, _note_auth_source 19059) | a pick; context after each turn | reg liveModel, liveModelId, effort, mode, liveFast, liveFastReason, liveCtx, liveCtxOver, auth, authLogin, apiKeyAuth, fallbackCause: before the wake where I looked. Mode is what the CLI confirmed, the reg has the pick. The served model's retry clock (`_upgrade_retry`) is not there |
| launch_error | reg launchError; `_sdk_missing` is memory | a failed start | reg, before the wake |
| pending_cut 21447 | _rewind_to, _rewind_leaf, _rewind_bare, _rewind_wait | a message deleted | reg rewindTo, rewindLeaf, rewindBare, rewindWait |
| fork_children 21929 | sdk/*.json | a fork | yes, it is a reading of the files |
| key_available, default login | credentials.py, logins/ | rarely | the login records; whether a key helper works is known to the backend |
| who owns a session (owns, sessions) | SdkBackend.sessions | start, end | reg `alive`; running or not only by the thread (or the host's lease) |

Codex sessions: codex_backend.py live_sessions 1693, live_atoms 3361 (echoes only), queue, launch_error, compacting 1821; codex/registry.json has name, model, effort, mode, dead, launchError, compacting, turn and queue; `state`,
`since`, `context` and the echoes are memory. Their live tail is short: the kernel writes their transcript itself.

A surprise in the row: `interrupting` and `snapT` are made by the snapshot and dropped by _sdk_live_norm, so _interrupting 45366 never sees the driver's own word and waits for the stop record or its 120 s.

**Two of the files hold secrets.** remotes.json (other machines' names and tags) carries each machine's serve token, and the login's kind is read from ~/.claude/.credentials.json (_kind_read 58109). Both pages need one word out of each: better handed over by the kernel than read by a second process.

## 3. What Rust derives today

- **Feed.** romp-read makes every session's entry (all card and row fields of _feed_session_entry), compared, and served behind `serve`. It reads for itself the transcript, states log, goal stores with overrides, captions, names, flags, usage.json, subagents folders and the
  postal log. Handed over (rust_shadow.py `message` 577, `share` 405): the live rows; cleared ids, active judge calls, judge-auth, the wait graph, stalls, nudge records and times, debug rows, downtime; the merged live turns (`shown`, or a digest);
  `mem`: the Stop click, whether interrupting, the question, boot time, whether the closer runs, key on hand, both watch lists, remembered anchors. Of these cleared.jsonl, judge-auth.json, auto-nudge.json, nudge-events.jsonl, judge-errors.jsonl, kernel-downtime.jsonl,
  watches.json, pr-watches.json and the wait graph's postal log are files: it could read them.
- A store is served only as its file has it: with a pending rewind or during a judge pass whose store moved, Python makes the part (`store_as_filed` 55651).
- The fold, tints, bells, the serving join, whoWorking, parked and notice cards and the frame are in romp-views layer7.rs: checked on made-up worlds, not wired into romp-read. Nothing makes the other 15 or so frame keys.
- **Found while reading, not run:** `PeerWorld` (other machines' names, the postal log's far names) is always `default()` in layer6.rs 364 and nothing sends it. A card that names a session on another machine (handoffTo, delegTracked, a peer wait) gets the first eight letters of its id from Rust and
  its name from Python. On a kernel with linked machines that is a difference, and the first one ends the serving.
- **Timeline.** `lane.rs`: bars, segment ends, compactions, the marks that gloss the judging band. Not: every status field of a lane, state intervals, connectors, the judging band itself, usage, views. The awaiting of lanes and chat asks with `stamp=True`, which awaiting.rs says it does not answer.
- **Chat.** `chat/rows.rs` and `finish.rs`: all rows that come from the transcript, a whole page of older turns. Left out by name (ROW_EXTRAS): path links, previews, pins, task outputs, pending marks, queue ids. Not: status, ledger, head cards, background tasks, todo, all rows laid over the end, the fold, windows and deltas.
- **Tree** (light rows) and **judges' units**: compared.

## 4. Per browser (B)

All in the client record `c` of the kernel; none is on disk.

| what | where | what it decides |
|---|---|---|
| c["app"], c["alive"], c["handshake"], c["ready"] | _register_ws_client, Handler._ws | which pages a client gets at all, and which are BUILT: no feed, chat or Outline client, no feed build (75213); no timeline client, no timeline build |
| c["active"], c["recent"], watched-tabs setting | activeTab op; _watched_by 66800 | which tabs are built whole and first; the others rest and get _light_status |
| c["skeleton"], skeletonOrder, askedFull, dietSkeleton, reconnect | _resolve_reconnect 67007, _send_tab_order 67080 | tabs a browser holds as a name only |
| c["proto"] | hello | 1: every chat is built from its first turn (`chat_floor0`) for as long as ONE such client is connected; 2: from the cut, older turns by page |
| c["echat"], echatView, echatWm, heldTailFirst, fullRefused | _send_chat_proto2 69277, _send_chat_locked 69560 | the span of rows a browser holds: delta, full, or refused as older |
| c["sent"], delta state (_send_slot) | _send_client | nothing is sent twice; feed and bars go as parts that changed |
| c["provRows"] | fleet clients | one Outline page without it makes every unwatched tab a full chat build (`_plain_outline` 73293) |
| c["liveShown"], c["wid"], c["col"] | | liveStatus clears; gestures and reveals go to one window |

Read marks, open or closed, narrow or wide are the page's own; the builders read none of it. The feed and the timeline are the same bytes for every client of a kernel, but for deltas. A comment thread's `lastSeenT` is a file.

## 5. Frames that ride with the pages and are not the builders'

Whoever sends the pages must send these, or the kernel must keep a socket of its own to the same browser: tabOrder (names, colours, `views`, live, skeleton) 67080; globalRetryPaused 73234; liveStatus 67119; working {names, awaiting} for the chat, from the FEED's build 73868; status for
skeleton and resting tabs (_light_status 66501: a second derivation of 47 status fields without a parse); comments with their threads (_comments_frame 22936, each thread a build_session over the fork) and their background output 22697; glossary 71535; subagent views 40442; chatPage, chatHead, episode replies;
askLive and askLiveClear, sent by the backend itself (24377, 24383) and again by _ask_poll; badge to the shell 76435; cardPredict, cardMoveAck and the undo answers with a feed build number 25985, 26000, 53455, 53584.

## 6. What building a page does beside the page

"Only here": no other code does it; it stops with the builder.

| effect | where | who relies on it | only here |
|---|---|---|---|
| messages that landed leave the live tail: be.prune_live, and the echoes' copy in the reg | _merge_live_atoms 49541, called by the three builders and _chat_dots_off | the tail's size, every later merge, "is it still unsent" at a restart | **yes** (else only the end of a turn and the overflow cap) |
| a send the CLI passed over is marked undelivered: be.settle_echoes | 49552, sdk_backend 24647 | the "never delivered" bubble, reg `echoes`, forget_fed | **yes** |
| a landed message TAKES its id out of the fed ledger: qids_for_landing | build_session 51482 | the pending bubble in the page is matched by it; a second asker gets the kept answer (512 of them) | **yes** |
| a Stop, Compact or model click that has settled or run out is taken away | _interrupting, _compacting_optimistic, _model_pending_now | all chips; the chat's key asks the same | the readers alone do it |
| the last landing of a card: `_node_anchor_last`, `_node_anchor_rev` | _node_anchor_uuids 61987, from the feed's rows and the chat's ledger tree | either page falls back on what the other found; the counter is in both keys | **yes** |
| a file named in a message is copied as it was: mention-pins/ and its association | _path_links 72726, _space_paths 72170, on a chat build or its key | embeds keep the bytes of that moment; the first build after the message takes them | **yes** (and _notice_attachment) |
| held mail becomes a notice card, and is retired when it leaves postal/quarantine | _notice_cards → _held_mail_backfill 31883 (writes notices/, wakes, may lead to a bell) | the Approve and Deny of a held message | **yes, build_feed alone** |
| a revived session's lane is no longer dismissed: timeline-dismissed.json | build_timeline 64158 | later builds, a restart | **yes** |
| new sessions are filed in the order, gone ones dropped: session-order.json and its audit | _ordered 7578, _gc_session_order 7137 | tab, lane and group order | no: _push and the board print ask too |
| the tags file written by another hand is stamped anew, with a notice | _timeline_views_display 7967 | every reader of tags | no: tabOrder asks too |
| a refused stored login is marked | _feed_session_entry 56517 | the billing menu | no: the backend marks too |
| the markdown of a linked file is parsed and kept (`_SLICE_CACHE`); a listing of the repository is started on a thread | _path_preview_verdicts 71584, _repo_index_spawn 72401 | hover cards | mostly |
| parses fill the shared store, which the judges, the nudges and the retries then hit; folds are written to their checkpoints | judge.parsed_session 4212 | every reader of a parse; the memory bound | no, but the pages are its steadiest customers |
| a dead lane's parse and records are let go | _release_dead_lane 62782 | memory | **yes** |
| cold sessions are parsed on a thread, which empties `_built_feed` and wakes | _warm_fleet_bg 45197 | a board without a chat pane | **yes** |
| faults are said once and filed: _feed_derive_complain 54979, _bars_complain 63907, judge store faults, _note_state_fault | all | stderr, the bell, /perf | partly |
| **after build_feed** (_build_feed_locked 75115): needs-you sets for the chat, a wake when they move, the diff of the bells (_feed_notifications_diff 76321: push-feed.json, `_prune_notify_cards`, the push ring), the Mac's notification, the phone's push, the forward to other machines, the badge | 75126-75179 | the phone, the chat, linked machines | **yes, and only while some page is connected** (_pusher_cycle_jobs 81888 pushes for clients alone; turn ends are told without one): /feed.json does none of it |
| **after build_session** (_push): `_prev_chat_events` and `_prev_chat_ledger` (what changed), the empty-build guard 73549, chat-divergence.jsonl, `_built_chat`, history pages warmed 68700, pending reveals, comment threads whose creation waits (`_retry_parked_creates` 73797, from here alone) | 73125-74082 | the wire, comments | **yes** |

## 7. Who else reads the results

**Callers.** build_feed: _build_feed_locked 75122 (from _cached_feed 75076, from _push 73836 and _feed_first 73057); _pure_feed 75286 (GET /feed.json 91063: scripts, tools, tests; it serves the pusher's own while a browser is there); clearAll 94225, which builds a feed to know WHICH cards to clear.
build_timeline: _cached_timeline 79458, _timeline_cold_lanes 79519, _timeline_build_partial 79678 and _timeline_build_cold 79703 (the thread timeline-build), _push 73953, 73994.
build_session: _push 73475, _push_session_now 74383 (a new, forked or connecting session, from the backend's thread), _chat_history_page 68321 (older turns; also the warm-pages thread), _chat_history_reply 68784, loadOlder 93630, build_episode 52670, build_subagent 40406, _thread_events 22563 (comment threads), the
tail-first shadow 50587, 50602.

**Memos read elsewhere.** `_built_feed`: _predict_working 25979 (which cards an answer moves). `_feed_needs_*`: the chat, its key and _light_status. `_built_chat`: _glow_groups 66045 (hover from feed to chat), _anchor_event_t 65927 (jumps), _follower_floor, the board print, the heap report. `_RENDER_FLOOR`: the history pages and their warmer 68410, 68569.
`_built_timeline`: only its own. `_feed_build_id`: the three answers to gestures.

**Between the pages.** The chat's payload feeds the feed's frame (`ledgers`, 73848) and the feed's build feeds the chat's (`needsYou`, `notices`, the dots). A cycle builds the chats, then the feed; each trails the other by one.

**The phone** takes nothing but the diff of the bells and the badge. **Turn ends** (_turn_notify_tick 79052) are the pusher's own, from the reg. **The VS Code extension** is a WebSocket client like a browser (extension.ts 555); so is a hub that relays a page to a remote kernel (_remote_ws 95201 copies bytes). The merging of machines is in the
page (federation.ts), so each kernel sends its own three pages and every one of them must speak the same wire, build numbers per kernel included. **Jobs** (nudges, retries, the spend guard, idle ends) read parses, stores and rows, not the pages.

**Tests' seams.** 216 test files name a builder. Calls and replacements: build_session 294 and 76, build_feed 228 and 23, build_timeline 54 and 30, _cached_feed 39 and 37, _chat_build_sig 22 and 9. Tools: perf-bench, ui-bench, doc_worker_latency, unwatched_tabs_lab, seven under tools/rust-spike.

## 8. What is ready to be reused

- `_board_print` 81794 is already the short list of "what moves when a session does anything": stamps of 12 folders and 12 files, the row's signature, the tail's revision, parked operations, the anchor counter, the narration counter, the two clicks. What it says it cannot see: a git branch, a CLAUDE.md, a task file of a silent agent.
  Read against section 2 it also lacks the retry ladder, the model click, `judge._active`, remote names, the watches and the driver's brackets that come without a row change; those come with a wake, or within its 3 s.
  Its list names `tags.json`, which no code writes: the tags are in timeline-views.json, so a write to them from outside waits for the 3 s too.
- _feed_session_key 55375 and _chat_build_sig 44355 name every input of a card set and of a tab, each with its reason, and tests hold them to the code. The timeline has no such key as a whole: a lane's segments do (_lane_memo 63279), its badge row, connectors and judging band are made anew at each build, and `_fleet_view_sig` 74916 with a 5 s bucket stands for the rest.
- The timeline carries the clock everywhere: state intervals, the open bar, the judging window.

## 9. Which page is easiest, which hardest

**Easiest to hand over whole: the feed**, once three things that are not the page are cut from it: (1) what follows the build (bells, phone, badge, needs-you sets): Rust would send back which cards stand in which column, with text, and the kernel keeps the diff; (2) the held-mail cards, which must become a job; (3) `ledgers`, which is the chat's and belongs to the Outline.
Its card is the only thing where Rust derives every field and has been compared on the live kernel; the frame around it is ported; its inputs are the best listed of the three; what is left of M is small, and half of what is handed over today is files. The build number has to become the sender's, with the kernel able to ask for it at a gesture.

**The timeline** looks easier than it is. It has no per-browser state, no gestures bound to build numbers and nobody reads its result: as a first proof that a Rust process can SEND a page it is the least dangerous. But of 89 fields Rust makes 16, the rest is not ported (connectors, band, intervals, chips, usage, tags), and every lane's `state` is the chat's chip, with all
its M and S.

**Hardest: the chat.** 81 fields touch the driver, 23 the kernel's memory; about a third of the rows' own extras need the project's files and git; the window each browser holds, page, skeleton and refusal of older frames are state of the sender; it is built from ten places, not one; and building it changes the driver (landed messages leave the tail, ids are taken, undelivered sends
are marked). Its rows are ported, and they are the dear part: rows from Rust with status, overlays and wire in the kernel is a cut the code already has (`ROW_EXTRAS`, `finish`). If the socket moves to Rust, everything in section 5 moves or is relayed.

**One decision comes before all three.** The live tail is in the kernel's memory and changes with every message. Either the kernel hands it over at each wake (the overlay of M2.6, by `_live_rev`), or Rust reads hosts/<sid>/journal-*.jsonl, where every record of the CLI already is in order, and the kernel hands over only the echoes (or their copy in the reg). The second takes the whole of
the driver's live state out of the exchange, but it is a port of SdkSession._on_message, and it leaves sessions without a host and Codex sessions to the first. Either way the side that merges must tell the backend what landed, or the tail grows until its cap.

## 10. Where I am unsure

- Whether every reg field of the row is written before the wake: I checked bgTasks, the queue, echoes, the state log, the context and the model; not auth and fast.
- With the judges in their own process (STATE/judges-process), I found no road by which their calls reach `judge._active` in the kernel; if there is none, Analyzing and the open marks are dark there and that M item is nothing.
- `stateUnknown` is always empty as I read _alive_sessions 6608 (every session it lists is in the live map).
- `_seen_live` is written by _push and read by nobody.
- The time between a record's line in the journal, its frame to the kernel and its line in the transcript: not measured.
- Whether the field counts would be split the same way by another reader: the groups are mine; the letters are per field.
